"""Environment-backed configuration with no required secrets for local use."""

import importlib.util
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    database_path: Path
    allowed_telegram_user_id: str | None
    bot_token: str | None = None
    ai_provider: str = "codex"
    work_dir: Path = Path("./data/tmp")
    codex_timeout_sec: int = 240
    outbound_proxy_url: str | None = None
    asr_enabled: bool = False
    whisper_model: str = "base"
    max_video_duration_sec: int = 3600
    max_video_size_mb: int = 350
    max_video_frames: int = 12
    frame_interval_sec: int = 30
    min_free_disk_mb: int = 1024
    frame_extraction_timeout_sec: int = 180
    ocr_timeout_sec: int = 30
    max_codex_images: int = 6
    rag_max_sources: int = 5
    rag_source_max_chars: int = 1800
    rag_context_max_chars: int = 9000
    rag_web_max_sources: int = 5
    rag_web_source_max_chars: int = 1800
    rag_web_cache_ttl_sec: int = 900
    knowledge_verification_cache_ttl_sec: int = 30 * 24 * 60 * 60
    chat_context_max_messages: int = 8
    chat_context_max_chars: int = 3600
    chat_summary_trigger_messages: int = 8
    chat_summary_trigger_chars: int = 6000

    @classmethod
    def from_env(cls) -> "Settings":
        owner = os.getenv("ALLOWED_TELEGRAM_USER_ID")
        if owner is not None and not owner.isdecimal():
            raise ValueError("ALLOWED_TELEGRAM_USER_ID must contain only digits")
        provider = os.getenv("AI_PROVIDER", "codex").lower()
        if provider not in {"codex", "mock"}:
            raise ValueError("AI_PROVIDER must be 'codex' or 'mock'")
        timeout = int(os.getenv("CODEX_TIMEOUT_SEC", "240"))
        if not 30 <= timeout <= 900:
            raise ValueError("CODEX_TIMEOUT_SEC must be between 30 and 900")
        outbound_proxy_url = os.getenv("OUTBOUND_PROXY_URL") or None
        if outbound_proxy_url:
            parsed_proxy = urlsplit(outbound_proxy_url)
            if parsed_proxy.scheme not in {"http", "https"} or not parsed_proxy.hostname:
                raise ValueError("OUTBOUND_PROXY_URL must be a valid HTTP or HTTPS proxy URL")
            try:
                _ = parsed_proxy.port
            except ValueError as exc:
                raise ValueError("OUTBOUND_PROXY_URL must contain a valid port") from exc
        whisper_model = os.getenv("WHISPER_MODEL", "base").lower()
        if whisper_model not in {"tiny", "base", "small"}:
            raise ValueError("WHISPER_MODEL must be tiny, base, or small")
        asr_value = os.getenv("ASR_ENABLED", "false").strip().lower()
        if asr_value not in {"true", "false"}:
            raise ValueError("ASR_ENABLED must be 'true' or 'false'")
        asr_enabled = asr_value == "true"
        asr_modules = ("faster_whisper", "ctranslate2", "av")
        if asr_enabled and any(importlib.util.find_spec(module) is None for module in asr_modules):
            raise ValueError(
                "ASR_ENABLED=true requires optional ASR dependencies; install the 'asr' extra "
                "or build the image with INSTALL_ASR=true"
            )
        max_video_duration_sec = _positive_int("MAX_VIDEO_DURATION_SEC", 3600, 60, 7200)
        max_video_size_mb = _positive_int("MAX_VIDEO_SIZE_MB", 350, 20, 1500)
        max_video_frames = _positive_int("MAX_VIDEO_FRAMES", 12, 1, 24)
        frame_interval_sec = _positive_int("FRAME_INTERVAL_SEC", 30, 5, 300)
        min_free_disk_mb = _positive_int("MIN_FREE_DISK_MB", 1024, 128, 4096)
        frame_extraction_timeout_sec = _positive_int("FRAME_EXTRACTION_TIMEOUT_SEC", 180, 15, 600)
        ocr_timeout_sec = _positive_int("OCR_TIMEOUT_SEC", 30, 5, 120)
        max_codex_images = _positive_int("MAX_CODEX_IMAGES", 6, 0, 12)
        rag_max_sources = _positive_int("RAG_MAX_SOURCES", 5, 3, 6)
        rag_source_max_chars = _positive_int("RAG_SOURCE_MAX_CHARS", 1800, 500, 4000)
        rag_context_max_chars = _positive_int("RAG_CONTEXT_MAX_CHARS", 9000, 2000, 18000)
        rag_web_max_sources = _positive_int("RAG_WEB_MAX_SOURCES", 5, 1, 5)
        rag_web_source_max_chars = _positive_int("RAG_WEB_SOURCE_MAX_CHARS", 1800, 500, 1800)
        rag_web_cache_ttl_sec = _positive_int("RAG_WEB_CACHE_TTL_SEC", 900, 60, 3600)
        knowledge_verification_cache_ttl_sec = _positive_int(
            "KNOWLEDGE_VERIFICATION_CACHE_TTL_SEC", 30 * 24 * 60 * 60, 3600, 90 * 24 * 60 * 60,
        )
        chat_context_max_messages = _positive_int("CHAT_CONTEXT_MAX_MESSAGES", 8, 2, 16)
        chat_context_max_chars = _positive_int("CHAT_CONTEXT_MAX_CHARS", 3600, 1500, 6000)
        chat_summary_trigger_messages = _positive_int("CHAT_SUMMARY_TRIGGER_MESSAGES", 8, 4, 24)
        chat_summary_trigger_chars = _positive_int("CHAT_SUMMARY_TRIGGER_CHARS", 6000, 1000, 12000)
        return cls(
            database_path=Path(os.getenv("DATABASE_PATH", "./data/bot.sqlite3")),
            allowed_telegram_user_id=owner,
            bot_token=os.getenv("BOT_TOKEN") or None,
            ai_provider=provider,
            work_dir=Path(os.getenv("WORK_DIR", "./data/tmp")),
            codex_timeout_sec=timeout,
            outbound_proxy_url=outbound_proxy_url,
            asr_enabled=asr_enabled,
            whisper_model=whisper_model,
            max_video_duration_sec=max_video_duration_sec,
            max_video_size_mb=max_video_size_mb,
            max_video_frames=max_video_frames,
            frame_interval_sec=frame_interval_sec,
            min_free_disk_mb=min_free_disk_mb,
            frame_extraction_timeout_sec=frame_extraction_timeout_sec,
            ocr_timeout_sec=ocr_timeout_sec,
            max_codex_images=max_codex_images,
            rag_max_sources=rag_max_sources,
            rag_source_max_chars=rag_source_max_chars,
            rag_context_max_chars=rag_context_max_chars,
            rag_web_max_sources=rag_web_max_sources,
            rag_web_source_max_chars=rag_web_source_max_chars,
            rag_web_cache_ttl_sec=rag_web_cache_ttl_sec,
            knowledge_verification_cache_ttl_sec=knowledge_verification_cache_ttl_sec,
            chat_context_max_messages=chat_context_max_messages,
            chat_context_max_chars=chat_context_max_chars,
            chat_summary_trigger_messages=chat_summary_trigger_messages,
            chat_summary_trigger_chars=chat_summary_trigger_chars,
        )


def _positive_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value
