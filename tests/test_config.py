from ai_knowledge_bot.config import Settings


def test_settings_reads_optional_outbound_proxy(monkeypatch):
    monkeypatch.setenv("OUTBOUND_PROXY_URL", "http://host.docker.internal:10809")

    settings = Settings.from_env()

    assert settings.outbound_proxy_url == "http://host.docker.internal:10809"


def test_asr_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ASR_ENABLED", raising=False)
    import pytest

    from ai_knowledge_bot import config

    monkeypatch.setattr(config.importlib.util, "find_spec", lambda name: pytest.fail(f"unexpected lookup: {name}"))

    assert Settings.from_env().asr_enabled is False


def test_asr_requires_optional_dependencies_when_enabled(monkeypatch):
    import pytest

    from ai_knowledge_bot import config

    monkeypatch.setenv("ASR_ENABLED", "true")
    monkeypatch.setattr(config.importlib.util, "find_spec", lambda name: None)

    with pytest.raises(ValueError, match="ASR_ENABLED=true.*asr"):
        Settings.from_env()


def test_asr_enabled_accepts_installed_optional_dependencies(monkeypatch):
    from ai_knowledge_bot import config

    monkeypatch.setenv("ASR_ENABLED", "true")
    monkeypatch.setattr(config.importlib.util, "find_spec", lambda name: object())

    assert Settings.from_env().asr_enabled is True


def test_asr_enabled_rejects_invalid_value(monkeypatch):
    import pytest

    monkeypatch.setenv("ASR_ENABLED", "sometimes")

    with pytest.raises(ValueError, match="ASR_ENABLED"):
        Settings.from_env()


def test_settings_preserves_proxy_credentials_from_sops(monkeypatch):
    proxy_url = "http://user:secret@host.docker.internal:10809"
    monkeypatch.setenv("OUTBOUND_PROXY_URL", proxy_url)

    assert Settings.from_env().outbound_proxy_url == proxy_url


def test_settings_loads_and_validates_media_limits(monkeypatch):
    monkeypatch.setenv("WHISPER_MODEL", "tiny")
    monkeypatch.setenv("MAX_VIDEO_DURATION_SEC", "1800")
    monkeypatch.setenv("MAX_VIDEO_SIZE_MB", "350")
    monkeypatch.setenv("MAX_VIDEO_FRAMES", "8")
    monkeypatch.setenv("MIN_FREE_DISK_MB", "512")
    monkeypatch.setenv("MAX_CODEX_IMAGES", "4")
    monkeypatch.setenv("RAG_MAX_SOURCES", "6")
    monkeypatch.setenv("RAG_SOURCE_MAX_CHARS", "1200")
    monkeypatch.setenv("RAG_CONTEXT_MAX_CHARS", "7000")

    settings = Settings.from_env()

    assert settings.whisper_model == "tiny"
    assert settings.max_video_duration_sec == 1800
    assert settings.max_video_size_mb == 350
    assert settings.max_video_frames == 8
    assert settings.min_free_disk_mb == 512
    assert settings.max_codex_images == 4
    assert settings.rag_max_sources == 6
    assert settings.rag_source_max_chars == 1200
    assert settings.rag_context_max_chars == 7000


def test_settings_load_and_bound_chat_memory_limits(monkeypatch):
    monkeypatch.setenv("CHAT_CONTEXT_MAX_MESSAGES", "10")
    monkeypatch.setenv("CHAT_CONTEXT_MAX_CHARS", "2800")
    monkeypatch.setenv("CHAT_SUMMARY_TRIGGER_MESSAGES", "9")
    monkeypatch.setenv("CHAT_SUMMARY_TRIGGER_CHARS", "6500")

    settings = Settings.from_env()

    assert settings.chat_context_max_messages == 10
    assert settings.chat_context_max_chars == 2800
    assert settings.chat_summary_trigger_messages == 9
    assert settings.chat_summary_trigger_chars == 6500


def test_settings_load_and_bound_knowledge_verification_cache_ttl(monkeypatch):
    import pytest

    monkeypatch.setenv("KNOWLEDGE_VERIFICATION_CACHE_TTL_SEC", "86400")
    assert Settings.from_env().knowledge_verification_cache_ttl_sec == 86400
    monkeypatch.setenv("KNOWLEDGE_VERIFICATION_CACHE_TTL_SEC", "60")
    with pytest.raises(ValueError, match="KNOWLEDGE_VERIFICATION_CACHE_TTL_SEC"):
        Settings.from_env()


def test_settings_rejects_unsupported_whisper_model(monkeypatch):
    monkeypatch.setenv("WHISPER_MODEL", "large")

    import pytest

    with pytest.raises(ValueError, match="WHISPER_MODEL"):
        Settings.from_env()
