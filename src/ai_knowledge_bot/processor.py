"""Processing pipeline for queued jobs, independent from Telegram handlers."""

import asyncio
import logging
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Protocol

import yt_dlp

from ai_knowledge_bot.ai import MODE_LABELS, AIProvider
from ai_knowledge_bot.knowledge import KnowledgeRepository
from ai_knowledge_bot.media import FrameAnalyzer, SpeechTranscript, WhisperTranscriber
from ai_knowledge_bot.queue import Job, JobQueue
from ai_knowledge_bot.render import render_analysis_pdf
from ai_knowledge_bot.runtime import run_blocking
from ai_knowledge_bot.worker import PermanentJobError
from ai_knowledge_bot.youtube import YouTubeSource

logger = logging.getLogger(__name__)


class MessageSender(Protocol):
    async def send_message(self, chat_id: int, text: str) -> object: ...


def make_job_handler(
    queue: JobQueue, source: YouTubeSource, provider: AIProvider, sender: MessageSender,
    send_pdf: Callable[[int, bytes, str, str], Awaitable[object]],
    transcriber: WhisperTranscriber | None = None,
    frame_analyzer: FrameAnalyzer | None = None,
    *,
    asr_enabled: bool = False,
    knowledge_repository: KnowledgeRepository | None = None,
    findings_keyboard_factory: Callable[[int], object] | None = None,
):
    async def process(job: Job) -> None:
        job_started = time.monotonic()
        visual_context = None
        frames = ()
        try:
            queue.update_progress(job.id, "получение расшифровки")
            await sender.send_message(
                job.telegram_id,
                f"Задание #{job.id}: получаю субтитры" + (" или распознаю речь локально." if asr_enabled else "."),
            )
            warnings: list[str] = []
            transcript_result: SpeechTranscript | None = None
            try:
                if asr_enabled and hasattr(source, "fetch_transcript_or_asr"):
                    transcript_result = await run_blocking(
                        source.fetch_transcript_or_asr, job.url, transcriber or WhisperTranscriber()
                    )
                    transcript = transcript_result.text
                else:
                    transcript = await run_blocking(source.fetch_transcript, job.url)
            except LookupError as exc:
                await sender.send_message(
                    job.telegram_id,
                    "В видео нет доступных русских или английских субтитров. "
                    + ("Не удалось распознать речь." if asr_enabled else "Whisper отключён; попробуйте другое видео."),
                )
                raise PermanentJobError("speech_not_found") from exc
            except RuntimeError as exc:
                error = str(exc)
                if error in {"asr_dependency_missing", "insufficient_disk_space", "asr_model_unavailable"}:
                    messages = {
                        "asr_dependency_missing": "Локальное распознавание речи включено, но зависимости ASR не установлены. Установите extra 'asr'.",
                        "insufficient_disk_space": "Недостаточно свободного места для безопасной обработки медиа и модели речи.",
                        "asr_model_unavailable": "Не удалось загрузить локальную модель распознавания речи. Попробуйте позже или выберите меньшую модель.",
                    }
                    text = messages[error]
                    await sender.send_message(job.telegram_id, text)
                    code = "insufficient_disk_space" if error == "insufficient_disk_space" else "asr_unavailable"
                    raise PermanentJobError(code) from exc
                raise

            if transcript_result is not None and transcript_result.confidence < 0.45:
                warnings.append("Локальное распознавание речи имеет низкую уверенность; проверьте формулировки и команды вручную.")

            analysis_transcript = transcript
            if transcript_result is not None and transcript_result.language != "unknown":
                analysis_transcript = (
                    f"[Язык локального распознавания: {transcript_result.language}; "
                    f"оценка уверенности: {transcript_result.confidence:.2f}]\n{transcript}"
                )
            if job.mode == "deep" and frame_analyzer is not None and hasattr(source, "prepare_visual_context"):
                queue.update_progress(job.id, "извлечение кадров и OCR")
                await sender.send_message(job.telegram_id, f"Задание #{job.id}: выбираю кадры и читаю экран.")
                try:
                    preparation = asyncio.create_task(run_blocking(
                        source.prepare_visual_context, job.url, frame_analyzer, job.duration_sec
                    ))
                    try:
                        visual_context = await asyncio.shield(preparation)
                    except asyncio.CancelledError as cancellation:
                        try:
                            abandoned_context = await asyncio.shield(preparation)
                        except (OSError, LookupError, RuntimeError, TimeoutError, ValueError, yt_dlp.utils.DownloadError) as exc:
                            logger.warning("job %s media preparation stopped during cancellation", job.id)
                            raise cancellation from exc
                        else:
                            await run_blocking(shutil.rmtree, abandoned_context.directory)
                        raise
                    frames = visual_context.frames
                    if getattr(frame_analyzer, "ocr_failed", False):
                        warnings.append("OCR не смог прочитать часть кадров; доступные изображения всё ещё переданы для анализа.")
                    observations = [
                        f"[{_format_time(frame.time_sec)}] [OCR кадра: {frame.ocr_text}]"
                        for frame in frames if frame.ocr_text
                    ]
                    if observations:
                        analysis_transcript += "\n" + "\n".join(observations)
                    if not frames:
                        warnings.append("Не удалось выбрать информативные кадры; подробный разбор использовал только речь.")
                except (OSError, RuntimeError, TimeoutError, ValueError):
                    logger.warning("job %s visual analysis unavailable; continuing with transcript", job.id)
                    warnings.append("Не удалось обработать видеоряд; подробный разбор использовал только речь.")

            queue.update_progress(job.id, "анализ текста")
            await sender.send_message(job.telegram_id, f"Задание #{job.id}: анализирую речь и материалы видео.")
            if frames and hasattr(provider, "analyze_multimodal"):
                result = await provider.analyze_multimodal(
                    analysis_transcript, job.title or job.youtube_id, job.mode, frames
                )
            else:
                result = await provider.analyze(analysis_transcript, job.title or job.youtube_id, job.mode)
            if warnings:
                result = replace(result, warnings=tuple(dict.fromkeys((*result.warnings, *warnings)))[:10])
            if knowledge_repository is not None:
                knowledge_repository.save_temporary_analysis(
                    job.id, job.telegram_id, result.knowledge_candidates
                )
            pdf = await run_blocking(render_analysis_pdf, result, job.youtube_id)
            await send_pdf(
                job.telegram_id, pdf, f"Разбор-{job.id}.pdf", MODE_LABELS[job.mode],
                reply_markup=findings_keyboard_factory(job.id) if findings_keyboard_factory is not None else None,
            )
        except PermanentJobError:
            raise
        except Exception:
            if job.attempts < 2:
                await sender.send_message(job.telegram_id, f"Задание #{job.id}: временная ошибка, повторяю один раз.")
            else:
                await sender.send_message(job.telegram_id, f"Задание #{job.id} не удалось обработать после повтора. Отправьте ссылку снова позже.")
            raise
        finally:
            if visual_context is not None:
                await run_blocking(shutil.rmtree, visual_context.directory, True)
            logger.info(
                "job_finished job_id=%s mode=%s elapsed_sec=%.3f visual_frames=%s",
                job.id, job.mode, time.monotonic() - job_started, len(frames),
            )

    return process


def _format_time(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
