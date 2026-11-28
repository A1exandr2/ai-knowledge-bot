"""Offline checks for runtime dependencies and bundled prompt assets."""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ai_knowledge_bot.config import Settings

logger = logging.getLogger(__name__)

CheckStatus = Literal["ok", "optional", "error"]


@dataclass(frozen=True)
class ComponentResult:
    component: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    results: tuple[ComponentResult, ...]

    @property
    def ok(self) -> bool:
        return all(result.status != "error" for result in self.results)


_REQUIRED_MODULES = {
    "aiogram": "aiogram",
    "aiohttp_socks": "aiohttp_socks",
    "reportlab": "reportlab",
    "yt-dlp": "yt_dlp",
    "Pillow": "PIL",
    "pytesseract": "pytesseract",
}
_VERSIONED_TOOLS = ("sops", "ffmpeg", "tesseract")
_VERSION_RE = re.compile(r"\b(v?\d+(?:\.\d+){0,3}(?:[-+][A-Za-z0-9.+~-]+)?)\b")
_SKILL_MAX_BYTES = 32_000


def resolve_skills_dir(skills_dir: str | Path | None = None) -> Path:
    """Find the shipped prompt assets consistently in source and container runs."""
    configured = skills_dir or os.getenv("AIKB_SKILLS_DIR")
    if configured:
        return Path(configured).expanduser()
    working_tree = Path.cwd() / "skills"
    if working_tree.is_dir():
        return working_tree
    return Path(__file__).resolve().parents[2] / "skills"


def _skill_path(skills_dir: str | Path | None = None) -> Path:
    return resolve_skills_dir(skills_dir) / "video-analyzer" / "SKILL.md"


def _validate_skill(path: Path) -> tuple[bool, str]:
    try:
        if path.is_symlink() or not path.is_file():
            return False, "required_file_missing_or_not_regular"
        size = path.stat().st_size
        if not 1 <= size <= _SKILL_MAX_BYTES:
            return False, "required_file_size_invalid"
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False, "required_file_unreadable"

    if not content.startswith("---\n") or "\n---\n" not in content[4:]:
        return False, "frontmatter_invalid"
    frontmatter, body = content[4:].split("\n---\n", maxsplit=1)
    fields = {}
    for line in frontmatter.splitlines():
        key, separator, value = line.partition(":")
        if separator:
            fields[key.strip()] = value.strip().strip("\"'")
    if fields.get("name") != "video-analyzer" or not fields.get("description"):
        return False, "frontmatter_fields_invalid"
    if not body.strip():
        return False, "instructions_missing"
    return True, "loaded"


def load_video_analyzer_skill(skills_dir: str | Path | None = None) -> str:
    path = _skill_path(skills_dir)
    valid, reason = _validate_skill(path)
    if not valid:
        raise RuntimeError(f"video-analyzer Skill is unavailable: {reason}")
    return path.read_text(encoding="utf-8")


def _module_available(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def _version(
    executable: str, version_args: tuple[str, ...] = ("--version",)
) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            [executable, *version_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return False, "version_check_timeout"
    except (OSError, subprocess.SubprocessError):
        return False, "version_check_failed"
    if result.returncode != 0:
        return False, f"version_command_failed_exit_{result.returncode}"

    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    match = _VERSION_RE.search(output)
    return True, f"version={match.group(1)}" if match else "present_version_unreported"


def _writable_location(path: Path) -> bool:
    candidate = path.expanduser().resolve(strict=False)
    if candidate.exists() and candidate.is_file():
        candidate = candidate.parent
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate.is_dir() and os.access(candidate, os.W_OK | os.X_OK)


def run_preflight(settings: Settings, *, skills_dir: str | Path | None = None) -> PreflightReport:
    """Check required local components; do not install, download, or call services."""
    results: list[ComponentResult] = []

    skill_path = _skill_path(skills_dir)
    valid, skill_detail = _validate_skill(skill_path)
    results.append(ComponentResult("video-analyzer-skill", "ok" if valid else "error", skill_detail))

    for display_name, module in _REQUIRED_MODULES.items():
        available = _module_available(module)
        results.append(ComponentResult(
            f"python:{display_name}", "ok" if available else "error",
            "import_available" if available else "dependency_missing_rebuild_image",
        ))

    for tool in _VERSIONED_TOOLS:
        executable = shutil.which(tool)
        if not executable:
            results.append(ComponentResult(tool, "error", "required_executable_missing"))
            continue
        version_args = ("-version",) if tool == "ffmpeg" else ("--version",)
        valid_version, detail = _version(executable, version_args)
        results.append(ComponentResult(tool, "ok" if valid_version else "error", detail))

    node_required = settings.ai_provider == "codex"
    node = shutil.which("node")
    if not node:
        results.append(ComponentResult(
            "node", "error" if node_required else "optional",
            "required_executable_missing" if node_required else "not_required_for_mock_provider",
        ))
    else:
        node_ok, node_detail = _version(node)
        results.append(ComponentResult(
            "node", "ok" if node_ok else ("error" if node_required else "optional"),
            node_detail,
        ))

    for tool, required in (("gosu", True), ("codex", settings.ai_provider == "codex"),
                           ("bwrap", settings.ai_provider == "codex"), ("ffmpeg", True),
                           ("tesseract", True)):
        if tool in _VERSIONED_TOOLS:
            continue
        available = shutil.which(tool) is not None
        status: CheckStatus = "ok" if available else ("error" if required else "optional")
        detail = "executable_available" if available else (
            "required_executable_missing" if required else "not_required_for_mock_provider"
        )
        results.append(ComponentResult(tool, status, detail))

    if settings.ai_provider == "codex":
        codex = shutil.which("codex")
        if codex:
            available, detail = _version(codex)
            results.append(ComponentResult("codex-version", "ok" if available else "error", detail))
        else:
            results.append(ComponentResult("codex-version", "error", "required_executable_missing"))
    else:
        results.append(ComponentResult("codex-version", "optional", "not_required_for_mock_provider"))

    asr_modules = ("faster_whisper", "ctranslate2", "av")
    if settings.asr_enabled:
        available = all(_module_available(module) for module in asr_modules)
        results.append(ComponentResult(
            "optional-asr", "ok" if available else "error",
            "dependencies_available" if available else "asr_enabled_dependency_missing_rebuild_image",
        ))
    else:
        results.append(ComponentResult("optional-asr", "optional", "disabled_by_configuration"))

    paths_ok = _writable_location(settings.database_path.parent) and _writable_location(settings.work_dir)
    results.append(ComponentResult(
        "runtime-paths", "ok" if paths_ok else "error",
        "database_and_work_directories_writable" if paths_ok else "required_directory_not_writable",
    ))
    return PreflightReport(tuple(results))


def log_preflight(report: PreflightReport) -> None:
    for result in report.results:
        log = logger.error if result.status == "error" else logger.info
        log("startup_preflight component=%s status=%s detail=%s", result.component, result.status, result.detail)


def main() -> int:
    try:
        settings = Settings.from_env()
    except (OSError, TypeError, ValueError):
        logger.error("startup_preflight component=configuration status=error detail=invalid_configuration")
        return 2
    report = run_preflight(settings)
    log_preflight(report)
    return 0 if report.ok else 2


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(main())
