import os
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from ai_knowledge_bot.media import (
    FrameAnalyzer,
    WhisperTranscriber,
    _load_whisper_model,
    cleanup_stale_media,
)


def test_faster_whisper_is_pinned_away_from_pyav_19():
    project_file = Path(__file__).parents[1] / "pyproject.toml"
    project = tomllib.loads(project_file.read_text(encoding="utf-8"))
    media_dependencies = project["project"]["optional-dependencies"]["media"]

    assert "av>=11,<19" in media_dependencies


def test_asr_import_is_lazy_and_media_extra_is_optional():
    assert "faster_whisper" not in sys.modules
    assert "av" not in sys.modules


def test_whisper_loads_cpu_int8_model_only_when_transcription_is_requested(monkeypatch, tmp_path):
    imported = []

    class Model:
        def __init__(self, name, **kwargs):
            imported.append((name, kwargs))

        def transcribe(self, path, **kwargs):
            return iter((SimpleNamespace(start=1.2, end=3.4, text=" пример ", avg_logprob=-0.1),)), SimpleNamespace(language="ru")

    monkeypatch.setattr("ai_knowledge_bot.media._load_whisper_model", lambda name: Model(name, device="cpu", compute_type="int8", cpu_threads=1))
    transcriber = WhisperTranscriber("tiny")
    assert imported == []

    result = transcriber.transcribe(tmp_path / "audio.m4a")

    assert result.language == "ru"
    assert result.text == "[00:01-00:03] пример"
    assert result.confidence > 0.8
    assert imported == [("tiny", {"device": "cpu", "compute_type": "int8", "cpu_threads": 1})]


def test_whisper_reports_silence_without_fabricating_transcript(monkeypatch, tmp_path):
    class Model:
        def transcribe(self, path, **kwargs):
            return iter(()), SimpleNamespace(language="en")

    monkeypatch.setattr("ai_knowledge_bot.media._load_whisper_model", lambda name: Model())

    with pytest.raises(LookupError, match="speech_not_found"):
        WhisperTranscriber("base").transcribe(tmp_path / "audio.m4a")


def test_model_download_uses_configured_proxy_and_restores_process_environment(monkeypatch, tmp_path):
    observed = {}
    fake_module = ModuleType("faster_whisper")

    def model_factory(name, **kwargs):
        observed["model"] = (name, kwargs)
        observed["proxy"] = (os.environ.get("HTTP_PROXY"), os.environ.get("HTTPS_PROXY"))
        return object()

    fake_module.WhisperModel = model_factory
    monkeypatch.setitem(sys.modules, "faster_whisper", fake_module)
    monkeypatch.setenv("OUTBOUND_PROXY_URL", "http://proxy-user:proxy-pass@example.test:1080")
    monkeypatch.setenv("HTTP_PROXY", "http://old.example:8080")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(tmp_path / "models"))
    monkeypatch.setenv("MIN_FREE_DISK_MB", "128")

    _load_whisper_model("base")

    assert observed["proxy"] == (
        "http://proxy-user:proxy-pass@example.test:1080",
        "http://proxy-user:proxy-pass@example.test:1080",
    )
    assert observed["model"][1]["compute_type"] == "int8"
    assert os.environ["HTTP_PROXY"] == "http://old.example:8080"
    assert "HTTPS_PROXY" not in os.environ


def test_frame_analyzer_caps_frames_and_includes_ocr_timecodes(monkeypatch, tmp_path, caplog):
    caplog.set_level("INFO")
    video = tmp_path / "video.mp4"
    video.touch()
    calls = {}

    def fake_run(args, **kwargs):
        calls["args"] = args
        calls["timeout"] = kwargs["timeout"]
        for index in range(1, 5):
            (tmp_path / f"sample-{index:05d}.jpg").write_bytes(bytes([index]))
        return SimpleNamespace(returncode=0)

    class FakeImage:
        def __init__(self, value):
            self.value = value

        def convert(self, _mode):
            return self

        def resize(self, _size):
            return self

        def copy(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("ai_knowledge_bot.media.subprocess.run", fake_run)
    monkeypatch.setattr("ai_knowledge_bot.media.Image.open", lambda path: FakeImage(path.read_bytes()[0]))
    monkeypatch.setattr("ai_knowledge_bot.media._image_difference", lambda left, right: 20)
    monkeypatch.setattr("ai_knowledge_bot.media._read_screen_text", lambda path, timeout_sec: "docker compose up")

    frames = FrameAnalyzer(max_frames=2, interval_sec=10).extract(video, tmp_path, duration_sec=30)

    assert len(frames) == 2
    assert frames[0].time_sec == 0
    assert frames[-1].time_sec == 30
    assert frames[0].ocr_text == "docker compose up"
    assert "visual_frames extracted=4 unique=4 selected=2 ocr_succeeded=2" in caplog.text
    assert calls["timeout"] > 0
    assert "-frames:v" in calls["args"]


def test_startup_cleanup_removes_only_known_stale_job_directories(tmp_path):
    stale = tmp_path / "aikb-frames-stale"
    keep = tmp_path / "operator-notes"
    stale.mkdir()
    keep.mkdir()
    (stale / "frame.jpg").write_bytes(b"image")

    cleanup_stale_media(tmp_path)

    assert not stale.exists()
    assert keep.is_dir()
