"""Bounded local speech recognition and screen-frame extraction."""

import logging
import math
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SpeechTranscript:
    text: str
    language: str
    confidence: float


@dataclass(frozen=True)
class VideoFrame:
    time_sec: int
    path: Path
    ocr_text: str


def cleanup_stale_media(work_dir: str | Path) -> None:
    """Remove only abandoned job directories owned by this application."""
    directory = Path(work_dir)
    if not directory.exists():
        return
    prefixes = ("aikb-subs-", "aikb-audio-", "aikb-video-", "aikb-frames-", "aikb-codex-")
    for path in directory.iterdir():
        if path.is_dir() and not path.is_symlink() and path.name.startswith(prefixes):
            shutil.rmtree(path)


def _load_whisper_model(model_name: str):
    proxy_url = os.getenv("OUTBOUND_PROXY_URL")
    previous_proxy = {key: os.environ.get(key) for key in ("HTTP_PROXY", "HTTPS_PROXY")}
    if proxy_url:
        os.environ["HTTP_PROXY"] = proxy_url
        os.environ["HTTPS_PROXY"] = proxy_url
    try:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise RuntimeError("asr_dependency_missing") from exc
        model_dir = Path(os.getenv("WHISPER_MODEL_DIR", "./data/models"))
        model_dir.mkdir(parents=True, exist_ok=True)
        minimum_free = int(os.getenv("MIN_FREE_DISK_MB", "1024")) * 1024 * 1024
        if shutil.disk_usage(model_dir).free < minimum_free:
            raise RuntimeError("insufficient_disk_space")
        return WhisperModel(
            model_name,
            device="cpu",
            compute_type="int8",
            cpu_threads=1,
            download_root=str(model_dir),
        )
    finally:
        for key, value in previous_proxy.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class WhisperTranscriber:
    """Load a CPU INT8 model only when the no-subtitle path is used."""

    def __init__(self, model_name: str = "base"):
        if model_name not in {"tiny", "base", "small"}:
            raise ValueError("unsupported Whisper model")
        self.model_name = model_name
        self._model = None

    def transcribe(self, audio_path: str | Path) -> SpeechTranscript:
        if self._model is None:
            try:
                self._model = _load_whisper_model(self.model_name)
            except RuntimeError as exc:
                if str(exc) in {"asr_dependency_missing", "insufficient_disk_space"}:
                    raise
                raise RuntimeError("asr_model_unavailable") from None
            except (OSError, ValueError):
                raise RuntimeError("asr_model_unavailable") from None
        model = self._model
        try:
            segments, info = model.transcribe(
                str(audio_path), beam_size=1, vad_filter=True, condition_on_previous_text=False,
            )
            rendered: list[str] = []
            confidences: list[float] = []
            for segment in segments:
                text = " ".join(segment.text.split())
                if not text:
                    continue
                start = max(0, int(segment.start))
                end = max(start, int(segment.end))
                rendered.append(f"[{_format_time(start)}-{_format_time(end)}] {text}")
                confidences.append(max(0.0, min(1.0, math.exp(max(-10.0, segment.avg_logprob)))))
            if not rendered:
                raise LookupError("speech_not_found")
            return SpeechTranscript("\n".join(rendered), str(info.language), sum(confidences) / len(confidences))
        finally:
            self._model = None
            del model


class FrameAnalyzer:
    def __init__(self, max_frames: int = 12, interval_sec: int = 30, timeout_sec: int = 180, ocr_timeout_sec: int = 30):
        if max_frames < 1 or interval_sec < 1 or timeout_sec < 1 or ocr_timeout_sec < 1:
            raise ValueError("frame extraction limits must be positive")
        self.max_frames = max_frames
        self.interval_sec = interval_sec
        self.timeout_sec = timeout_sec
        self.ocr_timeout_sec = ocr_timeout_sec
        self.ocr_failed = False

    def extract(self, video_path: str | Path, output_dir: str | Path, duration_sec: int | None = None) -> list[VideoFrame]:
        started = time.monotonic()
        self.ocr_failed = False
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        sample_interval = max(
            self.interval_sec,
            math.ceil(duration_sec / (self.max_frames * 4)) if duration_sec else self.interval_sec,
        )
        pattern = output / "sample-%05d.jpg"
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(video_path)]
        if duration_sec is not None:
            command.extend(("-t", str(max(1, duration_sec))))
        command.extend((
            "-vf", f"fps=1/{sample_interval},scale=960:-2",
            "-frames:v", str(self.max_frames * 4), "-q:v", "5", "-y", str(pattern),
        ))
        ffmpeg_started = time.monotonic()
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=self.timeout_sec)
        except FileNotFoundError as exc:
            raise RuntimeError("ffmpeg_unavailable") from exc
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("frame_extraction_timeout") from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError("frame_extraction_failed") from exc
        ffmpeg_elapsed = time.monotonic() - ffmpeg_started

        sample_paths = sorted(output.glob("sample-*.jpg"))
        extracted_count = len(sample_paths)
        candidates: list[tuple[int, Path]] = []
        previous: Image.Image | None = None
        for index, path in enumerate(sample_paths):
            try:
                with Image.open(path) as image:
                    current = image.convert("L").resize((32, 18))
                    if previous is not None and _image_difference(previous, current) < 5.0:
                        path.unlink(missing_ok=True)
                        continue
                    previous = current.copy()
            except (OSError, ValueError):
                path.unlink(missing_ok=True)
                continue
            candidates.append((index * sample_interval, path))
        if len(candidates) <= self.max_frames:
            chosen = candidates
        else:
            indexes = [round(index * (len(candidates) - 1) / (self.max_frames - 1)) for index in range(self.max_frames)] if self.max_frames > 1 else [len(candidates) // 2]
            chosen = [candidates[index] for index in indexes]
        selected: list[VideoFrame] = []
        ocr_succeeded = 0
        ocr_started = time.monotonic()
        for time_sec, path in chosen:
            try:
                ocr_text = _read_screen_text(path, self.ocr_timeout_sec)
            except RuntimeError:
                self.ocr_failed = True
                ocr_text = ""
            else:
                ocr_succeeded += 1
            selected.append(VideoFrame(time_sec, path, ocr_text[:2_000]))
        for extra in output.glob("sample-*.jpg"):
            if all(extra != frame.path for frame in selected):
                extra.unlink(missing_ok=True)
        logger.info(
            "visual_frames extracted=%s unique=%s selected=%s ocr_succeeded=%s frame_bytes=%s ffmpeg_sec=%.3f ocr_sec=%.3f elapsed_sec=%.3f",
            extracted_count, len(candidates), len(selected), ocr_succeeded,
            sum(frame.path.stat().st_size for frame in selected if frame.path.exists()),
            ffmpeg_elapsed, time.monotonic() - ocr_started,
            time.monotonic() - started,
        )
        return selected


def _read_screen_text(path: Path, timeout_sec: int = 30) -> str:
    try:
        import pytesseract

        with Image.open(path) as image:
            return " ".join(pytesseract.image_to_string(image, lang="rus+eng", timeout=timeout_sec).split())
    except ImportError as exc:
        raise RuntimeError("ocr_dependency_missing") from exc
    except Exception as exc:
        raise RuntimeError("ocr_failed") from exc


def _image_difference(left: Image.Image, right: Image.Image) -> float:
    differences = ImageStat.Stat(ImageChops.difference(left, right)).mean
    return sum(differences) / len(differences)


def _format_time(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
