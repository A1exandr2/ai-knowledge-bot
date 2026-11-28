import importlib
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_knowledge_bot.config import Settings


def _preflight():
    spec = importlib.util.find_spec("ai_knowledge_bot.preflight")
    assert spec is not None, "runtime startup preflight module has not been added"
    return importlib.import_module("ai_knowledge_bot.preflight")


def _settings(tmp_path: Path, *, provider: str = "codex", asr: bool = False) -> Settings:
    return Settings(
        database_path=tmp_path / "bot.sqlite3",
        allowed_telegram_user_id="123456",
        ai_provider=provider,
        work_dir=tmp_path / "work",
        asr_enabled=asr,
    )


def _skill(directory: Path, *, body: str = "Analyze trusted transcript data safely.") -> Path:
    target = directory / "video-analyzer" / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.write_text(
        "---\nname: video-analyzer\ndescription: Analyze video transcripts safely.\n---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return target


def _fake_runtime(monkeypatch, preflight, *, missing=()):
    present = {"aiogram", "aiohttp_socks", "reportlab", "yt_dlp", "PIL", "pytesseract"}
    missing = set(missing)
    monkeypatch.setattr(preflight, "_module_available", lambda name: name in present - missing)
    monkeypatch.setattr(
        preflight.shutil,
        "which",
        lambda name: None if name in missing else f"/fake/bin/{name}",
    )
    calls = []

    def version(command, **kwargs):
        calls.append(command)
        assert command[-1] == ("-version" if command[0].endswith("/ffmpeg") else "--version")
        return subprocess.CompletedProcess(command, 0, stdout=f"{command[0]} 1.2.3\n", stderr="")

    monkeypatch.setattr(preflight.subprocess, "run", version)
    return calls


def test_preflight_module_exists():
    assert _preflight().__name__ == "ai_knowledge_bot.preflight"


def test_entrypoint_import_does_not_require_runtime_dependencies_before_preflight():
    app = importlib.import_module("ai_knowledge_bot.__main__")
    assert callable(app.main)


def test_preflight_accepts_installed_runtime_and_valid_skill(tmp_path, monkeypatch):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    _skill(skill_dir)
    _fake_runtime(monkeypatch, preflight)

    report = preflight.run_preflight(_settings(tmp_path), skills_dir=skill_dir)

    assert report.ok
    assert all(result.status != "error" for result in report.results)
    assert next(result for result in report.results if result.component == "optional-asr").status == "optional"


def test_preflight_finds_skill_in_configured_image_path(tmp_path, monkeypatch):
    preflight = _preflight()
    configured = tmp_path / "app" / "skills"
    _skill(configured)
    monkeypatch.setenv("AIKB_SKILLS_DIR", str(configured))

    assert preflight.resolve_skills_dir() == configured
    assert "Analyze video transcripts safely" in preflight.load_video_analyzer_skill()


@pytest.mark.parametrize("contents", ["", "---\nname: other\ndescription: x\n---\nbody\n", "---\nname: video-analyzer\n---\nbody\n"])
def test_preflight_rejects_missing_or_malformed_required_skill(tmp_path, monkeypatch, contents):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    target = skill_dir / "video-analyzer" / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.write_text(contents, encoding="utf-8")
    _fake_runtime(monkeypatch, preflight)

    report = preflight.run_preflight(_settings(tmp_path), skills_dir=skill_dir)

    assert not report.ok
    skill_result = next(result for result in report.results if result.component == "video-analyzer-skill")
    assert skill_result.status == "error"


def test_missing_required_tool_fails_codex_mode_but_mock_mode_does_not_require_codex(tmp_path, monkeypatch):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    _skill(skill_dir)
    _fake_runtime(monkeypatch, preflight, missing={"codex", "bwrap"})

    codex_report = preflight.run_preflight(_settings(tmp_path), skills_dir=skill_dir)
    mock_report = preflight.run_preflight(_settings(tmp_path, provider="mock"), skills_dir=skill_dir)

    assert not codex_report.ok
    assert mock_report.ok
    assert any(result.status == "optional" for result in mock_report.results if result.component in {"codex", "bwrap"})


def test_preflight_keeps_asr_optional_when_disabled(tmp_path, monkeypatch):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    _skill(skill_dir)
    _fake_runtime(monkeypatch, preflight, missing={"faster_whisper", "ctranslate2", "av"})

    report = preflight.run_preflight(_settings(tmp_path, provider="mock", asr=False), skills_dir=skill_dir)

    assert report.ok


def test_missing_required_python_package_is_reported_without_network_install(tmp_path, monkeypatch):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    _skill(skill_dir)
    calls = _fake_runtime(monkeypatch, preflight)
    monkeypatch.setattr(preflight, "_module_available", lambda module: module != "aiogram")

    report = preflight.run_preflight(_settings(tmp_path, provider="mock"), skills_dir=skill_dir)

    assert not report.ok
    result = next(item for item in report.results if item.component == "python:aiogram")
    assert result.detail == "dependency_missing_rebuild_image"
    assert all(call[-1] == ("-version" if call[0].endswith("/ffmpeg") else "--version") for call in calls)


def test_preflight_diagnostics_never_echo_secrets_or_run_network_commands(tmp_path, monkeypatch, caplog):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    _skill(skill_dir)
    calls = _fake_runtime(monkeypatch, preflight)
    secret = "preflight-test-secret-marker"

    report = preflight.run_preflight(
        Settings(
            database_path=tmp_path / "bot.sqlite3",
            allowed_telegram_user_id="123456",
            bot_token=secret,
            ai_provider="codex",
            work_dir=tmp_path / "work",
        ),
        skills_dir=skill_dir,
    )
    preflight.log_preflight(report)

    assert report.ok
    assert all(command[-1] == ("-version" if command[0].endswith("/ffmpeg") else "--version") for command in calls)
    assert secret not in caplog.text


def test_preflight_reports_unwritable_runtime_paths(tmp_path, monkeypatch):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    _skill(skill_dir)
    _fake_runtime(monkeypatch, preflight)
    monkeypatch.setattr(preflight.os, "access", lambda _path, _mode: False)

    report = preflight.run_preflight(_settings(tmp_path), skills_dir=skill_dir)

    assert not report.ok
    assert any(result.component == "runtime-paths" and result.status == "error" for result in report.results)


def test_failed_preflight_aborts_before_codex_auth_and_database(tmp_path, monkeypatch):
    app = importlib.import_module("ai_knowledge_bot.__main__")
    assert hasattr(app, "run_preflight"), "main must run preflight before database initialization"
    assert not hasattr(app, "Database"), "database must be imported only after preflight passes"
    settings = _settings(tmp_path, provider="mock")
    settings = Settings(
        database_path=settings.database_path,
        allowed_telegram_user_id=settings.allowed_telegram_user_id,
        bot_token="test-token-marker",
        ai_provider="mock",
        work_dir=settings.work_dir,
    )
    monkeypatch.setattr(app.Settings, "from_env", classmethod(lambda _cls: settings))
    monkeypatch.setattr(app, "run_preflight", lambda _settings: SimpleNamespace(ok=False))
    monkeypatch.setattr(app, "log_preflight", lambda _report: None)

    with pytest.raises(RuntimeError, match="startup_preflight_failed"):
        import asyncio
        asyncio.run(app.main())


def test_node_is_optional_for_mock_provider_but_required_for_codex(tmp_path, monkeypatch):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    _skill(skill_dir)
    _fake_runtime(monkeypatch, preflight, missing={"node"})

    mock_report = preflight.run_preflight(_settings(tmp_path, provider="mock"), skills_dir=skill_dir)
    codex_report = preflight.run_preflight(_settings(tmp_path, provider="codex"), skills_dir=skill_dir)

    assert mock_report.ok
    assert not codex_report.ok
    assert next(item for item in mock_report.results if item.component == "node").status == "optional"


def test_ffmpeg_debian_715_preflight_uses_supported_flag_and_stderr_version(tmp_path, monkeypatch):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    _skill(skill_dir)
    _fake_runtime(monkeypatch, preflight)
    calls = []
    output = (
        "ffmpeg version 7.1.5-0+deb13u1 Copyright (c) 2000-2025 the FFmpeg developers\n"
        "built with gcc 14 (Debian 14.2.0-19)\n"
        "configuration: --enable-gpl --enable-libx264\n"
        "libavutil      59. 39.100 / 59. 39.100\n"
    )

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[0].endswith("/ffmpeg"):
            if command[-1] != "-version":
                return subprocess.CompletedProcess(command, 8, stdout="", stderr="Unrecognized option '--version'\n")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr=output)
        return subprocess.CompletedProcess(command, 0, stdout="tool 1.2.3\n", stderr="")

    monkeypatch.setattr(preflight.subprocess, "run", run)
    report = preflight.run_preflight(_settings(tmp_path), skills_dir=skill_dir)

    ffmpeg = next(item for item in report.results if item.component == "ffmpeg")
    assert ffmpeg.status == "ok"
    assert ffmpeg.detail == "version=7.1.5-0+deb13u1"
    ffmpeg_call = next(command for command, _kwargs in calls if command[0].endswith("/ffmpeg"))
    assert ffmpeg_call == ["/fake/bin/ffmpeg", "-version"]


def test_version_check_reports_timeout_nonzero_exit_and_safe_text_decoding(monkeypatch):
    preflight = _preflight()

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("ffmpeg", 5)

    monkeypatch.setattr(preflight.subprocess, "run", timeout)
    assert preflight._version("/usr/bin/ffmpeg", ("-version",)) == (False, "version_check_timeout")

    def nonzero(command, **kwargs):
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"
        return subprocess.CompletedProcess(command, 8, stdout="", stderr="bad option")

    monkeypatch.setattr(preflight.subprocess, "run", nonzero)
    assert preflight._version("/usr/bin/ffmpeg", ("-version",)) == (
        False,
        "version_command_failed_exit_8",
    )


def test_preflight_reports_missing_ffmpeg_binary(tmp_path, monkeypatch):
    preflight = _preflight()
    skill_dir = tmp_path / "skills"
    _skill(skill_dir)
    _fake_runtime(monkeypatch, preflight, missing={"ffmpeg"})

    report = preflight.run_preflight(_settings(tmp_path), skills_dir=skill_dir)

    ffmpeg = next(item for item in report.results if item.component == "ffmpeg")
    assert ffmpeg.status == "error"
    assert ffmpeg.detail == "required_executable_missing"


def test_version_check_reads_stderr_even_when_stdout_has_content(monkeypatch):
    preflight = _preflight()

    def run(command, **_kwargs):
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="diagnostic banner\n",
            stderr="ffmpeg version 7.1.5-0+deb13u1 Copyright (c) FFmpeg developers\n",
        )

    monkeypatch.setattr(preflight.subprocess, "run", run)
    assert preflight._version("/usr/bin/ffmpeg", ("-version",)) == (
        True,
        "version=7.1.5-0+deb13u1",
    )


def test_version_check_replaces_invalid_utf8_without_failing():
    preflight = _preflight()
    code = "import sys; sys.stderr.buffer.write(b'ffmpeg version 7.1.5-0+deb13u1\\xff\\n')"

    valid, detail = preflight._version(sys.executable, ("-c", code))

    assert valid
    assert detail == "version=7.1.5-0+deb13u1"
