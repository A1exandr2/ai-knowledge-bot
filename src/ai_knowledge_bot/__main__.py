"""Start the owner-only Telegram bot and one sequential background worker."""

import asyncio
import logging
import os
import shutil
import signal
from functools import partial

from ai_knowledge_bot.config import Settings
from ai_knowledge_bot.preflight import log_preflight, run_preflight


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings.from_env()
    if not settings.bot_token:
        raise RuntimeError("BOT_TOKEN is missing; decrypt it from the SOPS age secrets file at service startup")
    if not settings.allowed_telegram_user_id:
        raise RuntimeError("ALLOWED_TELEGRAM_USER_ID must be set")
    if settings.ai_provider == "codex" and not os.environ.get("CODEX_AUTH_JSON"):
        raise RuntimeError("CODEX_AUTH_JSON must be supplied through the encrypted SOPS file")
    preflight = run_preflight(settings)
    log_preflight(preflight)
    if not preflight.ok:
        raise RuntimeError("startup_preflight_failed; see component diagnostics above")

    from ai_knowledge_bot.ai import CodexCLIProvider, MockAIProvider
    from ai_knowledge_bot.auth import prepare_codex_auth
    from ai_knowledge_bot.db import Database
    from ai_knowledge_bot.knowledge import KnowledgeRepository
    from ai_knowledge_bot.media import (
        FrameAnalyzer,
        WhisperTranscriber,
        cleanup_stale_media,
    )
    from ai_knowledge_bot.processor import make_job_handler
    from ai_knowledge_bot.queue import JobQueue
    from ai_knowledge_bot.runtime import shutdown_blocking_runner
    from ai_knowledge_bot.telegram_app import build_dispatcher
    from ai_knowledge_bot.telegram_client import (
        configure_bot_menu,
        create_telegram_bot,
        make_report_keyboard,
        send_pdf_report,
    )
    from ai_knowledge_bot.worker import Worker
    from ai_knowledge_bot.youtube import YouTubeSource

    codex_home_to_remove = prepare_codex_auth()
    db = None
    bot = None
    dispatcher = None
    polling_task = None
    worker_task = None
    shutdown_task = None
    stop = asyncio.Event()
    try:
        db = Database(settings.database_path)
        db.initialize()
        settings.work_dir.mkdir(parents=True, exist_ok=True)
        cleanup_stale_media(settings.work_dir)
        queue = JobQueue(db)
        knowledge_repository = KnowledgeRepository(db)
        knowledge_repository.cleanup_expired_analyses()
        source = YouTubeSource(
            settings.work_dir, settings.outbound_proxy_url,
            settings.max_video_duration_sec, settings.max_video_size_mb, settings.min_free_disk_mb,
        )
        provider = MockAIProvider() if settings.ai_provider == "mock" else CodexCLIProvider(
            settings.work_dir, settings.codex_timeout_sec, max_images=settings.max_codex_images,
            web_max_sources=settings.rag_web_max_sources,
            web_source_max_chars=settings.rag_web_source_max_chars,
            web_cache_ttl_sec=settings.rag_web_cache_ttl_sec,
        )
        transcriber = WhisperTranscriber(settings.whisper_model) if settings.asr_enabled else None
        frame_analyzer = FrameAnalyzer(
            settings.max_video_frames, settings.frame_interval_sec,
            settings.frame_extraction_timeout_sec, settings.ocr_timeout_sec,
        )
        bot = create_telegram_bot(settings.bot_token, settings.outbound_proxy_url)
        dispatcher = build_dispatcher(
            settings, db, queue, source, knowledge_repository,
            export_provider=provider, rag_provider=provider,
        )
        await configure_bot_menu(bot)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        polling_task = asyncio.create_task(dispatcher.start_polling(bot, handle_signals=False, close_bot_session=False))
        handler = make_job_handler(
            queue, source, provider, bot, partial(send_pdf_report, bot), transcriber, frame_analyzer,
            asr_enabled=settings.asr_enabled,
            knowledge_repository=knowledge_repository,
            findings_keyboard_factory=make_report_keyboard,
        )
        worker_task = asyncio.create_task(Worker(queue, handler).run(stop))
        shutdown_task = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait({polling_task, shutdown_task, worker_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        stop.set()
        if shutdown_task:
            shutdown_task.cancel()
        if polling_task and not polling_task.done():
            try:
                await dispatcher.stop_polling()
            except RuntimeError:
                polling_task.cancel()
        tasks = [task for task in (polling_task, worker_task) if task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if bot:
            await bot.session.close()
        shutdown_blocking_runner()
        if db:
            db.close()
        if codex_home_to_remove:
            shutil.rmtree(codex_home_to_remove, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
