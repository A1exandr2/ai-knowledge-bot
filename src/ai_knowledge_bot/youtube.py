"""YouTube metadata and subtitle-only ingestion using yt-dlp."""

import logging
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from html import unescape
from pathlib import Path

import yt_dlp

from ai_knowledge_bot.security import youtube_video_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VideoMetadata:
    video_id: str
    url: str
    title: str
    channel: str
    duration_sec: int | None


@dataclass(frozen=True)
class PreparedVisualContext:
    directory: Path
    frames: tuple[object, ...]


def parse_vtt(content: str) -> str:
    """Convert WebVTT cues to deduplicated text with deterministic timecodes."""
    cues: list[tuple[int, list[str]]] = []
    current_time: int | None = None
    current_lines: list[str] = []
    skipping = False

    def flush() -> None:
        nonlocal current_time, current_lines
        if current_time is not None and current_lines:
            lines = list(dict.fromkeys(line for line in current_lines if line))
            if lines:
                cues.append((current_time, lines))
        current_time, current_lines = None, []

    for raw_line in content.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        if not line:
            flush()
            skipping = False
            continue
        if line.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            flush()
            skipping = True
            continue
        if skipping:
            continue
        if "-->" in line:
            flush()
            timestamp = line.split("-->", 1)[0].strip().split(" ", 1)[0]
            current_time = _timestamp_seconds(timestamp)
            continue
        if current_time is not None:
            clean = unescape(re.sub(r"<[^>]*>", "", line)).strip()
            clean = re.sub(r"\s+", " ", clean)
            if clean and (not current_lines or clean != current_lines[-1]):
                current_lines.append(clean)
    flush()

    rendered: list[str] = []
    previous: tuple[str, ...] | None = None
    for seconds, lines in cues:
        text = " ".join(lines)
        fingerprint = tuple(lines)
        if fingerprint == previous:
            continue
        previous = fingerprint
        rendered.append(f"[{_format_time(seconds)}] {text}")
    return "\n".join(rendered)


def _timestamp_seconds(value: str) -> int:
    parts = value.replace(",", ".").split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
    elif len(parts) == 2:
        hours, minutes, seconds = "0", *parts
    else:
        raise ValueError("invalid WebVTT timestamp")
    return int(hours) * 3600 + int(minutes) * 60 + int(float(seconds))


def _format_time(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


class YouTubeSource:
    def __init__(
        self,
        work_dir: str | Path,
        outbound_proxy_url: str | None = None,
        max_video_duration_sec: int = 3600,
        max_video_size_mb: int = 350,
        min_free_disk_mb: int = 1024,
    ):
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.outbound_proxy_url = outbound_proxy_url
        self.max_video_duration_sec = max_video_duration_sec
        self.max_video_size_bytes = max_video_size_mb * 1024 * 1024
        self.min_free_disk_bytes = min_free_disk_mb * 1024 * 1024

    def _base_options(self) -> dict[str, object]:
        options: dict[str, object] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "js_runtimes": {"node": {}},
            "socket_timeout": 30,
            "retries": 1,
            "fragment_retries": 1,
            "extractor_retries": 1,
        }
        if self.outbound_proxy_url:
            options["proxy"] = self.outbound_proxy_url
        return options

    def fetch_metadata(self, url: str) -> VideoMetadata:
        video_id = youtube_video_id(url)
        options = self._base_options()
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        return VideoMetadata(
            video_id=video_id,
            url=f"https://www.youtube.com/watch?v={video_id}",
            title=str(info.get("title") or "Без названия")[:300],
            channel=str(info.get("channel") or info.get("uploader") or "Канал неизвестен")[:200],
            duration_sec=int(info["duration"]) if info.get("duration") is not None else None,
        )

    def fetch_transcript(self, url: str) -> str:
        video_id = youtube_video_id(url)
        with tempfile.TemporaryDirectory(prefix="aikb-subs-", dir=self.work_dir) as temp_dir:
            options = self._base_options() | {
                "writesubtitles": True,
                "writeautomaticsub": True,
                "subtitleslangs": ["ru", "en"],
                "subtitlesformat": "vtt/best",
                # YouTube can return 429 for an auto-translated track while
                # still allowing an original-language track to download.
                "ignoreerrors": True,
                "outtmpl": str(Path(temp_dir) / "%(id)s.%(ext)s"),
            }
            canonical_url = f"https://www.youtube.com/watch?v={video_id}"
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.extract_info(canonical_url, download=True)
            files = sorted(Path(temp_dir).glob(f"{video_id}*.vtt"))
            if not files:
                raise LookupError("Russian or English subtitles are unavailable")
            transcript = parse_vtt(files[0].read_text(encoding="utf-8", errors="replace"))
            if not transcript.strip():
                raise LookupError("subtitles contain no readable text")
            return transcript

    def fetch_transcript_or_asr(self, url: str, transcriber):
        """Prefer subtitles; download audio and run the lazy ASR only when absent."""
        from ai_knowledge_bot.media import SpeechTranscript

        try:
            transcript = self.fetch_transcript(url)
        except LookupError:
            with self.download_audio(url) as audio_path:
                return transcriber.transcribe(audio_path)
        return SpeechTranscript(transcript, "unknown", 1.0)

    def prepare_visual_context(self, url: str, frame_analyzer, duration_sec: int | None = None) -> PreparedVisualContext:
        """Keep only selected frames in a task directory; remove the downloaded video immediately."""
        directory = Path(tempfile.mkdtemp(prefix="aikb-frames-", dir=self.work_dir))
        try:
            with self.download_video(url) as video_path:
                frames = frame_analyzer.extract(video_path, directory, duration_sec)
            return PreparedVisualContext(directory, tuple(frames))
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise

    @contextmanager
    def download_audio(self, url: str):
        """Yield a size- and duration-limited audio file in an auto-cleaned directory."""
        video_id = youtube_video_id(url)
        self._check_free_disk()
        with tempfile.TemporaryDirectory(prefix="aikb-audio-", dir=self.work_dir) as temp_dir:
            template = str(Path(temp_dir) / f"{video_id}.%(ext)s")

            def duration_filter(info: dict) -> str | None:
                duration = info.get("duration")
                if duration is not None and duration > self.max_video_duration_sec:
                    return "video duration exceeds the configured limit"
                return None

            options = self._base_options() | {
                "skip_download": False,
                "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio",
                "max_filesize": self.max_video_size_bytes,
                "match_filter": duration_filter,
                "outtmpl": template,
            }
            canonical_url = f"https://www.youtube.com/watch?v={video_id}"
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(canonical_url, download=True)
            if not info:
                raise LookupError("audio_download_failed")
            duration = info.get("duration")
            if duration is not None and duration > self.max_video_duration_sec:
                raise ValueError("video_duration_limit")
            files = sorted(Path(temp_dir).glob(f"{video_id}.*"))
            if not files:
                raise LookupError("audio_download_failed")
            audio_path = files[0]
            if audio_path.stat().st_size > self.max_video_size_bytes:
                raise ValueError("media_size_limit")
            yield audio_path

    @contextmanager
    def download_video(self, url: str):
        """Yield a bounded-resolution video file for deep visual analysis."""
        started = time.monotonic()
        video_id = youtube_video_id(url)
        self._check_free_disk()
        with tempfile.TemporaryDirectory(prefix="aikb-video-", dir=self.work_dir) as temp_dir:
            template = str(Path(temp_dir) / f"{video_id}.%(ext)s")

            def duration_filter(info: dict) -> str | None:
                duration = info.get("duration")
                if duration is not None and duration > self.max_video_duration_sec:
                    return "video duration exceeds the configured limit"
                return None

            options = self._base_options() | {
                "skip_download": False,
                "format": "best[height<=720]/best[height<=480]/worst",
                "max_filesize": self.max_video_size_bytes,
                "match_filter": duration_filter,
                "outtmpl": template,
                "merge_output_format": "mp4",
            }
            canonical_url = f"https://www.youtube.com/watch?v={video_id}"
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(canonical_url, download=True)
            if not info:
                raise LookupError("video_download_failed")
            duration = info.get("duration")
            if duration is not None and duration > self.max_video_duration_sec:
                raise ValueError("video_duration_limit")
            files = sorted(Path(temp_dir).glob(f"{video_id}.*"))
            if not files:
                raise LookupError("video_download_failed")
            video_path = files[0]
            if video_path.stat().st_size > self.max_video_size_bytes:
                raise ValueError("media_size_limit")
            logger.info(
                "visual_video_download duration_sec=%s bytes=%s elapsed_sec=%.3f",
                duration or 0, video_path.stat().st_size, time.monotonic() - started,
            )
            yield video_path

    def _check_free_disk(self) -> None:
        if shutil.disk_usage(self.work_dir).free < self.max_video_size_bytes + self.min_free_disk_bytes:
            raise RuntimeError("insufficient_disk_space")
