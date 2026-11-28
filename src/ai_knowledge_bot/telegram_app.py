"""Telegram handlers for the owner-only bot (aiogram 3)."""

import asyncio
import hashlib
import logging
import re
import sqlite3
import uuid

import yt_dlp
from aiogram import Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)

from ai_knowledge_bot.ai import MODE_LABELS
from ai_knowledge_bot.chat import ChatRepository, ChatSession, WebSource
from ai_knowledge_bot.config import Settings
from ai_knowledge_bot.conversation import (
    build_conversation_context,
    select_compaction_batch,
)
from ai_knowledge_bot.db import Database
from ai_knowledge_bot.exports import (
    generate_prompt_export,
    generate_skill_export,
    make_markdown_export,
)
from ai_knowledge_bot.knowledge import (
    KnowledgeCategory,
    KnowledgeItem,
    KnowledgeRepository,
    TemporaryCandidate,
    suggest_category,
)
from ai_knowledge_bot.pending import (
    PendingChatInputs,
    PendingChoices,
    PendingExports,
    PendingLibraryInput,
    PendingLibrarySearches,
    PendingLibraryViews,
)
from ai_knowledge_bot.queue import JobQueue
from ai_knowledge_bot.rag import (
    NO_KNOWLEDGE_MESSAGE,
    RAGService,
    build_source_link,
    render_answer,
)
from ai_knowledge_bot.render import split_text
from ai_knowledge_bot.runtime import run_blocking
from ai_knowledge_bot.security import extract_youtube_links, is_authorized
from ai_knowledge_bot.telegram_client import (
    MENU_ANALYZE,
    MENU_CANCEL,
    MENU_CHATS,
    MENU_HELP,
    MENU_LIBRARY,
    MENU_MORE,
    MENU_QUEUE,
)
from ai_knowledge_bot.verification import VerificationService, render_verification
from ai_knowledge_bot.youtube import YouTubeSource

logger = logging.getLogger(__name__)
STATUS = {
    "queued": "в очереди",
    "running": "обрабатывается",
    "succeeded": "готово",
    "failed": "ошибка",
    "cancelled": "отменено",
}


def build_dispatcher(
    settings: Settings, db: Database, queue: JobQueue, source: YouTubeSource,
    knowledge_repository: KnowledgeRepository | None = None, export_provider=None, rag_provider=None,
) -> Dispatcher:
    dispatcher = Dispatcher()
    router = Router()
    pending = PendingChoices()
    library_views = PendingLibraryViews()
    library_input = PendingLibraryInput()
    library_searches = PendingLibrarySearches()
    pending_exports = PendingExports()
    chat_inputs = PendingChatInputs()
    chat_repository = ChatRepository(db)
    rag_service = RAGService(
        knowledge_repository, max_sources=settings.rag_max_sources,
        source_max_chars=settings.rag_source_max_chars,
        context_max_chars=settings.rag_context_max_chars,
        verification_ttl_sec=settings.knowledge_verification_cache_ttl_sec,
    ) if knowledge_repository is not None else None
    verification_service = (
        VerificationService(
            knowledge_repository, rag_provider,
            cache_ttl_sec=settings.knowledge_verification_cache_ttl_sec,
        )
        if knowledge_repository is not None and rag_provider is not None else None
    )
    active_prompt_exports: set[tuple[int, str]] = set()
    session_locks: dict[str, asyncio.Lock] = {}
    menu = _main_menu_keyboard()

    def authorized(user_id: int | None) -> bool:
        return user_id is not None and is_authorized(user_id, settings.allowed_telegram_user_id)

    async def deny_message(message: Message) -> None:
        await message.answer("Доступ закрыт.")

    async def finish_chat_input(message: Message, state) -> None:
        """Create/rename a topic only after the title message is received."""
        title = (message.text or "").strip()
        if not title or len(title) > 128:
            chat_inputs.start(
                message.from_user.id, state.action, state.session_id,
                source_thread_id=state.source_thread_id,
                allowed_thread_ids=state.allowed_thread_ids,
            )
            await message.answer("Название должно содержать от 1 до 128 символов. Попробуйте ещё раз.")
            return
        if state.action == "create":
            if message.message_thread_id and message.message_thread_id in state.allowed_thread_ids:
                session = chat_repository.get_session_by_topic(
                    message.chat.id, message.message_thread_id, message.from_user.id,
                )
                topic_error = False
                try:
                    await message.bot.edit_forum_topic(
                        chat_id=message.chat.id, message_thread_id=message.message_thread_id, name=title,
                    )
                except TelegramAPIError as exc:
                    topic_error = True
                    logger.warning("Telegram user-created topic rename failed type=%s", type(exc).__name__)
                try:
                    if session is None:
                        chat_id = chat_repository.create_session(
                            message.from_user.id, title, message.message_thread_id, message.chat.id,
                        )
                    else:
                        chat_id = session.id
                        if not chat_repository.rename_session(chat_id, message.from_user.id, title):
                            raise LookupError("chat session disappeared")
                except (sqlite3.Error, LookupError, ValueError):
                    logger.exception("chat session persistence failed for Telegram-created topic")
                    await message.answer("Не удалось сохранить чат. Сообщение не добавлено в историю.")
                    return
                text = f"Чат «{title}» создан. История сообщений сохраняется отдельно от библиотеки знаний."
                if topic_error:
                    text += " Название темы в Telegram не удалось изменить; чат всё равно сохранён."
                await message.bot.send_message(
                    chat_id=message.chat.id, message_thread_id=message.message_thread_id,
                    text=text, reply_markup=_chat_controls_keyboard(chat_id),
                )
                return
            try:
                topic = await message.bot.create_forum_topic(chat_id=message.chat.id, name=title)
            except TelegramAPIError as exc:
                logger.warning("Telegram private topic creation failed type=%s", type(exc).__name__)
                await message.answer(
                    "Не удалось создать тему. Включите Threaded Mode в настройках бота через BotFather "
                    "и попробуйте снова."
                )
                return
            try:
                chat_id = chat_repository.create_session(
                    message.from_user.id, title, topic.message_thread_id, message.chat.id,
                )
            except (sqlite3.Error, LookupError, ValueError):
                try:
                    await message.bot.delete_forum_topic(
                        chat_id=message.chat.id, message_thread_id=topic.message_thread_id,
                    )
                except TelegramAPIError as cleanup_exc:
                    logger.warning("unlinked Telegram topic cleanup failed type=%s", type(cleanup_exc).__name__)
                logger.exception("chat session persistence failed after topic creation")
                await message.answer("Не удалось сохранить чат. Попробуйте создать его ещё раз.")
                return
            await message.bot.send_message(
                chat_id=message.chat.id,
                message_thread_id=topic.message_thread_id,
                text=f"Чат «{title}» создан. История сообщений сохраняется отдельно от библиотеки знаний.",
                reply_markup=_chat_controls_keyboard(chat_id),
            )
            return
        session = chat_repository.get_session(state.session_id, message.from_user.id)
        if session is None:
            await message.answer("Этот чат уже удалён или недоступен.")
            return
        try:
            await message.bot.edit_forum_topic(
                chat_id=session.telegram_chat_id, message_thread_id=session.thread_id, name=title,
            )
            updated = chat_repository.rename_session(session.id, message.from_user.id, title)
        except (TelegramAPIError, sqlite3.Error) as exc:
            logger.warning("Telegram topic rename failed type=%s", type(exc).__name__)
            await message.answer("Не удалось переименовать чат. Попробуйте ещё раз.")
            return
        if updated:
            await message.bot.send_message(
                chat_id=session.telegram_chat_id, message_thread_id=session.thread_id,
                text=f"Чат переименован: {title}",
            )
        else:
            await message.answer("Чат уже удалён или недоступен.")

    @router.message(F.forum_topic_created)
    async def topic_created(message: Message) -> None:
        """Link explicit user-created topics, but defer implicit New Chat until useful text."""
        user = message.from_user
        topic = message.forum_topic_created
        thread_id = message.message_thread_id
        if not user or not authorized(user.id) or not topic or not thread_id:
            # Forum topic creation service updates can have no from_user; they are not user messages.
            return
        if message.chat.id != user.id:
            return
        existing = chat_repository.get_session_by_topic(message.chat.id, thread_id, user.id)
        if existing is not None:
            return
        title = (getattr(topic, "name", None) or "Новый чат").strip()[:128] or "Новый чат"
        pending_input = chat_inputs.peek(user.id)
        if getattr(topic, "is_name_implicit", False) and not (
            pending_input is not None and pending_input.action == "create"
        ):
            # Clients may create this topic before sending /start from the New Thread
            # composer. Defer session creation until an actual non-command message.
            return
        try:
            chat_repository.create_session(user.id, title, thread_id, message.chat.id)
        except (sqlite3.Error, LookupError, ValueError):
            # A duplicate service event can race a first text update; recover by the unique topic mapping.
            existing = chat_repository.get_session_by_topic(message.chat.id, thread_id, user.id)
            if existing is None:
                logger.exception("could not link Telegram-created topic to SQLite")
                return
            return
        if pending_input is not None and pending_input.action == "create":
            chat_inputs.allow_topic(user.id, thread_id)
            return

    async def process_topic_input(message: Message, session: ChatSession, user) -> None:
        session_log_id = hashlib.sha256(session.id.encode()).hexdigest()[:12]
        request_id = uuid.uuid4().hex[:12]
        lock = session_locks.setdefault(session.id, asyncio.Lock())
        async with lock:
            if message.text:
                try:
                    inserted = chat_repository.add_user_message_once(
                        session.id, user.id, message.text, getattr(message, "message_id", None),
                    )
                except (LookupError, ValueError):
                    await message.answer("Не удалось сохранить сообщение. Откройте список AI-чатов и выберите чат снова.")
                    return
                if inserted is None:
                    logger.info("duplicate_topic_message_ignored owner_id=%s message_id=%s", user.id, message.message_id)
                    return
                if rag_service is not None and rag_provider is not None:
                    rag_started = asyncio.get_running_loop().time()
                    logger.info(
                        "rag_request_started request_id=%s owner_id=%s session_id=%s mode=%s",
                        request_id, user.id, session_log_id, session.rag_mode,
                    )
                    context_started = asyncio.get_running_loop().time()
                    memory = chat_repository.get_conversation_memory(session.id, user.id)
                    if memory is None:
                        logger.info("conversation_session_deleted_before_context session_id=%s", session_log_id)
                        return
                    recent_messages = chat_repository.list_messages(
                        session.id, user.id, limit=settings.chat_context_max_messages,
                    )
                    prior_source_refs = chat_repository.list_latest_assistant_knowledge_sources(
                        session.id, user.id, limit=settings.rag_max_sources,
                    )
                    prior_source_items = tuple(
                        item for item_id, _title, _answer_id in prior_source_refs
                        if (item := knowledge_repository.get_knowledge(item_id, user.id)) is not None
                    ) if knowledge_repository is not None else ()
                    prior_source_message_id = prior_source_refs[0][2] if prior_source_refs else None
                    messages_after_prior_source = (
                        chat_repository.get_messages_after(
                            session.id, user.id, prior_source_message_id, limit=500,
                        ) if prior_source_message_id is not None else ()
                    )
                    logger.info(
                        "conversation_source_anchor_resolved request_id=%s session_id=%s "
                        "stored_sources=%s reloaded_sources=%s status=%s",
                        request_id, session_log_id, len(prior_source_refs), len(prior_source_items),
                        "ready" if prior_source_items else "none_or_unavailable",
                    )
                    pending_summary_messages = chat_repository.get_messages_after(
                        session.id, user.id, memory.summarized_through_message_id, limit=500,
                    )
                    recent_oldest_id = recent_messages[0].id if recent_messages else inserted
                    batch = select_compaction_batch(
                        pending_summary_messages, recent_oldest_id,
                        trigger_messages=settings.chat_summary_trigger_messages,
                        trigger_chars=settings.chat_summary_trigger_chars,
                    )
                    summary_started = asyncio.get_running_loop().time()
                    compacted = 0
                    summarize = getattr(rag_provider, "summarize_conversation", None)
                    if batch and callable(summarize):
                        try:
                            await message.bot.send_chat_action(
                                chat_id=message.chat.id, action="typing", message_thread_id=session.thread_id,
                            )
                            new_summary = await summarize(memory.summary, batch)
                            saved = chat_repository.save_conversation_summary(
                                session.id, user.id, new_summary, batch[-1].id,
                            )
                            if saved:
                                compacted = len(batch)
                                memory = chat_repository.get_conversation_memory(session.id, user.id)
                                if memory is None:
                                    logger.info("conversation_session_deleted_during_compaction session_id=%s", session_log_id)
                                    return
                        except (TimeoutError, RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
                            logger.warning(
                                "conversation_summary_failed session_id=%s category=%s",
                                session_log_id, type(exc).__name__,
                            )
                    summary_elapsed = asyncio.get_running_loop().time() - summary_started
                    conversation = build_conversation_context(
                        message.text, recent_messages, memory.summary,
                        prior_source_title=prior_source_items[0].title if prior_source_items else "",
                        prior_source_message_id=prior_source_message_id,
                        messages_after_prior_source=messages_after_prior_source,
                        max_messages=settings.chat_context_max_messages,
                        max_chars=settings.chat_context_max_chars,
                    )
                    logger.info(
                        "conversation_context_resolved request_id=%s owner_id=%s session_id=%s context_found=%s "
                        "history_messages_loaded=%s recent_messages=%s summary_present=%s context_chars=%s summary_chars=%s "
                        "compaction_messages=%s compaction_elapsed_sec=%.3f elapsed_sec=%.3f "
                        "followup=%s topic_anchor=%s search_query_ready=%s clarification=%s reason=%s",
                        request_id, user.id, session_log_id, bool(conversation.recent_messages or memory.summary),
                        len(recent_messages), len(conversation.recent_messages), bool(memory.summary), len(conversation.prompt_block),
                        len(memory.summary), compacted, summary_elapsed,
                        asyncio.get_running_loop().time() - context_started, conversation.is_followup,
                        conversation.topic_anchor or "none", bool(conversation.search_query),
                        conversation.needs_clarification, conversation.resolution_reason,
                    )
                    if conversation.needs_clarification:
                        clarification = "Уточни, пожалуйста, о каком объекте или действии идёт речь? В этой теме пока нет подходящего контекста."
                        try:
                            chat_repository.add_assistant_message(session.id, user.id, clarification, ())
                        except (LookupError, ValueError, sqlite3.Error):
                            logger.info("conversation_clarification_not_persisted session_id=%s", session_log_id)
                        else:
                            await message.bot.send_message(
                                chat_id=message.chat.id, message_thread_id=session.thread_id, text=clarification,
                            )
                        return
                    retrieval_query = conversation.search_query or message.text
                    progress_message = None
                    progress_attempted = False
                    async def update_progress(text: str) -> None:
                        nonlocal progress_message, progress_attempted
                        if progress_message is None:
                            if progress_attempted:
                                return
                            progress_attempted = True
                            try:
                                progress_message = await message.bot.send_message(
                                    chat_id=message.chat.id, message_thread_id=session.thread_id, text=text,
                                )
                            except TelegramAPIError:
                                logger.info("rag_progress_unavailable", exc_info=True)
                            return
                        try:
                            await progress_message.edit_text(text)
                        except (AttributeError, TelegramAPIError):
                            logger.info("rag_progress_edit_unavailable", exc_info=True)

                    async def deliver_answer(text: str) -> None:
                        parts = split_text(text, 4000)
                        if progress_message is not None and parts:
                            try:
                                await progress_message.edit_text(parts[0])
                            except (AttributeError, TelegramAPIError):
                                logger.info("rag_progress_final_edit_unavailable", exc_info=True)
                            else:
                                for part in parts[1:]:
                                    await message.bot.send_message(
                                        chat_id=message.chat.id, message_thread_id=session.thread_id, text=part,
                                    )
                                return
                        for part in parts:
                            await message.bot.send_message(
                                chat_id=message.chat.id, message_thread_id=session.thread_id, text=part,
                            )
                    try:
                        retrieval_started = asyncio.get_running_loop().time()
                        await update_progress("Ищу в сохранённых знаниях…")
                        if conversation.resolution_reason == "revalidated_library_source" and prior_source_items:
                            retrieval = await run_blocking(
                                rag_service.retrieve_with_prior_sources, user.id, retrieval_query,
                                tuple(item.id for item in prior_source_items),
                            )
                        else:
                            retrieval = await run_blocking(rag_service.retrieve, user.id, retrieval_query)
                        retrieval_sec = asyncio.get_running_loop().time() - retrieval_started
                        logger.info(
                            "rag_retrieval_complete owner_id=%s session_id=%s mode=%s knowledge_count=%s elapsed_sec=%.3f",
                            user.id, session_log_id, session.rag_mode, len(retrieval.sources), retrieval_sec,
                        )
                    except Exception:
                        logger.exception("rag_retrieval_failed owner_id=%s session_id=%s", user.id, session_log_id)
                        await update_progress("Не удалось выполнить поиск по библиотеке сейчас. Вопрос сохранён в истории.")
                        return
                    assistant_answer = NO_KNOWLEDGE_MESSAGE
                    selected_sources = ()
                    selected_web_sources: tuple[dict, ...] = ()
                    response = None
                    async def keep_typing() -> None:
                        while True:
                            try:
                                await message.bot.send_chat_action(
                                    chat_id=message.chat.id, action="typing",
                                    message_thread_id=session.thread_id,
                                )
                            except Exception:
                                logger.info("typing_status_unavailable", exc_info=True)
                                return
                            await asyncio.sleep(4)

                    typing_task = asyncio.create_task(keep_typing())
                    try:
                        evaluation_started = asyncio.get_running_loop().time()
                        library_citation_rejected = False
                        if retrieval.sources:
                            library_context = conversation.prompt_block
                            logger.info(
                                "rag_prompt_sources_ready request_id=%s session_id=%s library_sources=%s",
                                request_id, session_log_id, len(retrieval.sources),
                            )
                            library_prompt = rag_service.prompt(
                                retrieval, question=message.text, conversation_context=library_context,
                            )
                            response = await rag_provider.answer_rag(library_prompt)
                            try:
                                assistant_answer = render_answer(response, retrieval.sources)
                            except ValueError as exc:
                                logger.warning(
                                    "rag_library_citation_rejected request_id=%s session_id=%s mode=%s category=%s",
                                    request_id, session_log_id, session.rag_mode, type(exc).__name__,
                                )
                                if session.rag_mode == "auto":
                                    # Invalid library citations make the first answer unusable;
                                    # Auto must retrieve web evidence before attempting a grounded answer.
                                    response = None
                                    library_citation_rejected = True
                                else:
                                    try:
                                        await update_progress("Перепроверяю ссылки на сохранённые знания…")
                                        repair_prompt = rag_service.library_citation_repair_prompt(
                                            library_prompt, retrieval.sources,
                                        )
                                        repaired_response = await rag_provider.answer_rag(repair_prompt)
                                        assistant_answer = render_answer(repaired_response, retrieval.sources)
                                    except (TimeoutError, RuntimeError, ValueError, OSError, TypeError) as repair_error:
                                        logger.warning(
                                            "rag_library_citation_repair_failed request_id=%s session_id=%s "
                                            "category=%s",
                                            request_id, session_log_id, type(repair_error).__name__,
                                        )
                                        response = None
                                        assistant_answer = (
                                            "Не удалось безопасно связать ответ с найденной записью. "
                                            "Источники не приложены; попробуйте уточнить вопрос."
                                        )
                                    else:
                                        response = repaired_response
                                        logger.info(
                                            "rag_library_citation_repair_complete request_id=%s session_id=%s",
                                            request_id, session_log_id,
                                        )
                        evaluation_sec = asyncio.get_running_loop().time() - evaluation_started
                        uncovered_verification = rag_service.has_uncovered_verification_part(
                            retrieval_query, retrieval.sources,
                        )
                        uncovered_contextual_part = rag_service.has_uncovered_contextual_part(
                            retrieval_query, retrieval.sources,
                        )
                        needs_fresh_verification = rag_service.requires_fresh_verification(
                            user.id, retrieval.sources,
                        )
                        should_search = session.rag_mode == "auto" and (
                            not retrieval.sources or response is None or response.get("answerable") is not True
                            or response.get("complete") is not True
                            or uncovered_verification or uncovered_contextual_part or needs_fresh_verification
                        )
                        search_reason = (
                            "empty_library" if not retrieval.sources else
                            "invalid_library_citation" if library_citation_rejected else
                            "uncovered_contextual_part" if uncovered_contextual_part else
                            "saved_verification_requires_refresh" if needs_fresh_verification else
                            "uncovered_verification_part" if uncovered_verification else
                            "incomplete_library_answer" if response is None
                            or response.get("answerable") is not True or response.get("complete") is not True else
                            "library_complete"
                        )
                        logger.info(
                            "rag_coverage_decision request_id=%s owner_id=%s session_id=%s mode=%s knowledge_count=%s complete=%s reason=%s elapsed_sec=%.3f",
                            request_id, user.id, session_log_id, session.rag_mode, len(retrieval.sources),
                            response.get("complete") if response else None, search_reason, evaluation_sec,
                        )
                        search_unavailable = False
                        search_returned_no_sources = False
                        if should_search:
                            await update_progress("Проверяю официальную документацию…")
                            search_started = asyncio.get_running_loop().time()
                            logger.info(
                                "web_search_started request_id=%s session_id=%s reason=%s",
                                request_id, session_log_id, search_reason,
                            )
                            try:
                                web_sources = await rag_provider.search_web(retrieval_query)
                            except (TimeoutError, RuntimeError, ValueError, OSError, TypeError) as exc:
                                logger.warning(
                                    "rag_web_search_failed request_id=%s owner_id=%s session_id=%s category=%s elapsed_sec=%.3f",
                                    request_id, user.id, session_log_id, _rag_error_category(exc),
                                    asyncio.get_running_loop().time() - search_started,
                                )
                                logger.info(
                                    "web_search_complete request_id=%s session_id=%s status=failed received=0 validated=0",
                                    request_id, session_log_id,
                                )
                                web_sources = ()
                                search_unavailable = True
                            else:
                                search_returned_no_sources = not web_sources
                                logger.info(
                                    "web_search_complete request_id=%s session_id=%s status=success received=%s validated=%s elapsed_sec=%.3f",
                                    request_id, session_log_id, len(web_sources), len(web_sources),
                                    asyncio.get_running_loop().time() - search_started,
                                )
                            if web_sources:
                                try:
                                    response = await rag_provider.answer_rag(
                                        rag_service.hybrid_prompt(
                                            retrieval, web_sources, question=message.text,
                                            conversation_context=conversation.prompt_block,
                                        ),
                                    )
                                    cited_urls = set(response["web_source_urls"])
                                    selected_web_sources = tuple(
                                        WebSource(
                                            item["title"], item["url"], item["content"],
                                            item.get("source_type", "third_party"),
                                        )
                                        for item in web_sources if item["url"] in cited_urls
                                    )
                                    assistant_answer = render_answer(response, retrieval.sources, web_sources)
                                except (TimeoutError, RuntimeError, ValueError, OSError, TypeError) as exc:
                                    if response is None or response.get("answerable") is not True:
                                        raise
                                    logger.warning("rag_hybrid_answer_failed category=%s", type(exc).__name__)
                                    assistant_answer = render_answer(response, retrieval.sources)
                                    assistant_answer += "\n\nВеб-дополнение не удалось проверить; остальные части ответа не подтверждены."
                                    selected_web_sources = ()
                        if response is not None and not selected_web_sources:
                            if not assistant_answer or assistant_answer == NO_KNOWLEDGE_MESSAGE:
                                assistant_answer = render_answer(response, retrieval.sources)
                            if search_unavailable and response.get("answerable") is True:
                                assistant_answer += "\n\nВеб-поиск временно недоступен; остальные части ответа не проверены."
                        elif response is None and library_citation_rejected and search_unavailable:
                            assistant_answer = (
                                "В библиотеке найдены материалы, но ответ не прошёл проверку ссылок; "
                                "веб-поиск сейчас недоступен, поэтому безопасно подтвердить ответ не удалось. "
                                "Попробуйте позже."
                            )
                        elif response is None and library_citation_rejected and search_returned_no_sources:
                            assistant_answer = (
                                "В библиотеке найдены материалы, но ответ содержал ссылку вне текущих источников. "
                                "Веб-поиск не вернул проверяемых страниц, поэтому ответ не приложен."
                            )
                        elif response is None and search_unavailable:
                            assistant_answer = (
                                "В сохранённой библиотеке нет подходящих материалов, а веб-поиск сейчас недоступен. "
                                "Не могу надёжно подтвердить ответ. Попробуйте позже."
                            )
                        elif response is None and search_returned_no_sources:
                            assistant_answer = (
                                "В сохранённой библиотеке нет подходящих материалов. Веб-поиск был выполнен, "
                                "но проверяемых источников для этого вопроса не найдено."
                            )
                        elif search_returned_no_sources:
                            assistant_answer += "\n\nВеб-поиск выполнен, но проверяемых интернет-источников не найдено."
                        if response is None or response.get("answerable") is not True:
                            fallback_reason = (
                                "web_search_failed" if search_unavailable else
                                "web_search_empty" if search_returned_no_sources else
                                "no_citable_support_after_web" if should_search else
                                "library_only_no_support"
                            )
                            logger.info(
                                "rag_response_fallback request_id=%s session_id=%s mode=%s reason=%s",
                                request_id, session_log_id, session.rag_mode, fallback_reason,
                            )
                        if response is not None:
                            selected_ids = set(response["source_ids"])
                            selected_sources = tuple(item for item in retrieval.sources if item.id in selected_ids)
                        logger.info(
                            "rag_answer_sources_selected request_id=%s session_id=%s library_sources=%s web_sources=%s",
                            request_id, session_log_id, len(selected_sources), len(selected_web_sources),
                        )
                    except Exception:
                        logger.exception(
                            "rag_answer_failed owner_id=%s session_id=%s message_id=%s",
                            user.id, session_log_id, message.message_id,
                        )
                        await update_progress("Не удалось подготовить ответ сейчас. Попробуйте отправить вопрос ещё раз.")
                        return
                    finally:
                        typing_task.cancel()
                        await asyncio.gather(typing_task, return_exceptions=True)
                    if selected_sources and knowledge_repository is not None:
                        verification_notes = []
                        cited_verification_sources = list(selected_web_sources)
                        cited_urls = {source.url for source in cited_verification_sources}
                        for item in selected_sources:
                            report = knowledge_repository.get_current_verification(item.id, user.id)
                            if report is None:
                                continue
                            note = (
                                f"• {item.title[:120]}: {_verification_status_label(report.status)}, "
                                f"проверено {report.checked_at[:10]}"
                            )
                            if report.version and report.version != "unknown":
                                note += f", версия {report.version}"
                            if not report.is_fresh:
                                note += "; отчёт старый и требует повторной проверки"
                            if report.partial:
                                note += "; проверка частичная"
                            verification_notes.append(note)
                            for verified_source in report.sources:
                                if verified_source["url"] not in cited_urls:
                                    cited_verification_sources.append(WebSource(
                                        verified_source["title"], verified_source["url"], verified_source.get("content", ""),
                                        verified_source.get("source_type", "third_party"),
                                    ))
                                    cited_urls.add(verified_source["url"])
                        if verification_notes:
                            assistant_answer += "\n\nСохранённая проверка актуальности:\n" + "\n".join(verification_notes)
                            for verified_source in cited_verification_sources[len(selected_web_sources):]:
                                assistant_answer += f"\n• Документация: {verified_source.url}"
                            selected_web_sources = tuple(cited_verification_sources)
                    try:
                        source_snapshots = tuple(
                            (item, build_source_link(item)) for item in selected_sources
                        )
                        chat_repository.add_assistant_message(
                            session.id, user.id, assistant_answer, source_snapshots, selected_web_sources,
                        )
                    except (LookupError, ValueError, sqlite3.Error):
                        logger.exception("could not persist RAG answer owner_id=%s session_id=%s", user.id, session_log_id)
                        await update_progress("Ответ сформирован, но не удалось сохранить его в истории. Попробуйте позже.")
                        return
                    logger.info(
                        "rag_request_complete owner_id=%s session_id=%s mode=%s elapsed_sec=%.3f library_sources=%s web_sources=%s",
                        user.id, session_log_id, session.rag_mode, asyncio.get_running_loop().time() - rag_started,
                        len(selected_sources), len(selected_web_sources),
                    )
                    await deliver_answer(assistant_answer)
            else:
                await message.bot.send_message(
                    chat_id=message.chat.id, message_thread_id=session.thread_id,
                    text="Пока в AI-чатах поддерживаются текстовые сообщения.",
                )

    @router.message(
        F.message_thread_id,
        lambda message: not (message.text or "").startswith("/"),
    )
    async def topic_message(message: Message) -> None:
        if message.text and message.text.startswith("/"):
            return
        user = message.from_user
        if user is None:
            # Telegram service messages (including topic creation/deletion) are not user input.
            return
        if not authorized(user.id):
            await deny_message(message)
            return
        pending_input = chat_inputs.peek(user.id)
        if pending_input is not None and pending_input.action == "create":
            linked = chat_repository.get_session_by_topic(
                message.chat.id, message.message_thread_id, user.id,
            )
            if linked is None:
                # Some clients may not deliver the topic-created service update before the first text.
                chat_inputs.allow_topic(user.id, message.message_thread_id)
        try:
            state = chat_inputs.take(user.id, thread_id=message.message_thread_id)
        except LookupError:
            state = None
        if state is not None:
            await finish_chat_input(message, state)
            return
        session = chat_repository.get_session_by_topic(
            message.chat.id, message.message_thread_id, user.id,
        )
        if session is None and message.text:
            # Defensive fallback if Telegram's forum_topic_created update was not delivered.
            title = message.text.strip().splitlines()[0][:128] or "Новый чат"
            try:
                session_id = chat_repository.create_session(
                    user.id, title, message.message_thread_id, message.chat.id,
                )
            except (sqlite3.Error, LookupError, ValueError):
                session = chat_repository.get_session_by_topic(
                    message.chat.id, message.message_thread_id, user.id,
                )
                if session is None:
                    logger.exception("could not create SQLite session for incoming Telegram topic")
                    await message.answer("Не удалось привязать тему к истории. Сообщение не сохранено.")
                    return
            else:
                session = chat_repository.get_session(session_id, user.id)
        if session is None:
            await message.answer("Эта тема недоступна. Откройте «AI-чаты» и создайте новый чат.")
            return
        await process_topic_input(message, session, user)

    async def show_management_menu(message: Message) -> None:
        if not authorized(message.from_user.id if message.from_user else None):
            await deny_message(message)
            return
        session = (
            chat_repository.get_session_by_topic(
                message.chat.id, message.message_thread_id, message.from_user.id,
            )
            if message.message_thread_id and message.from_user else None
        )
        if session:
            await _send_menu_message(
                message, f"Управление чатом: {session.title}", _chat_context_keyboard(session.id, session.rag_mode),
            )
            return
        await _send_menu_message(message, "Управление ботом:", menu, use_current_thread=False)

    @router.message(Command("menu"))
    async def menu_command(message: Message) -> None:
        await show_management_menu(message)

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        await show_management_menu(message)

    @router.message(F.text == MENU_ANALYZE)
    async def analyze_prompt(message: Message) -> None:
        if not authorized(message.from_user.id if message.from_user else None):
            await deny_message(message)
            return
        await _send_context_message(message, "Пришлите ссылку на YouTube для быстрого или подробного разбора.")

    @router.message(Command("newchat"))
    async def new_chat_command(message: Message) -> None:
        user = message.from_user
        if not user or not authorized(user.id):
            await deny_message(message)
            return
        chat_inputs.start(user.id, "create")
        await _send_context_message(
            message, "Пришлите название нового чата (до 128 символов).", use_current_thread=False,
        )

    @router.message(Command("help"))
    @router.message(F.text == MENU_HELP)
    async def help_command(message: Message) -> None:
        if not authorized(message.from_user.id if message.from_user else None):
            await deny_message(message)
            return
        await message.answer(
            "Пришлите одну или несколько ссылок YouTube и выберите режим. Готовый разбор придёт в PDF.\n\n"
            "«Очередь» показывает статус заданий.\n"
            "«Отменить ожидающее» снимает самое старое задание из очереди. Откройте /menu для управления.",
        )

    @router.callback_query(F.data.startswith("menu:"))
    async def menu_callback(callback: CallbackQuery) -> None:
        user = callback.from_user
        if not authorized(user.id):
            await callback.answer("Доступ закрыт.", show_alert=True)
            return
        action = (callback.data or "").partition(":")[2]
        if action == "home":
            await callback.answer()
            await _show_callback_message(callback, "Управление ботом:", menu)
        elif action == "analyze":
            await callback.answer()
            await _show_callback_message(
                callback, "Пришлите ссылку на YouTube для быстрого или подробного разбора.",
                _menu_return_keyboard(),
            )
        elif action == "chats":
            await callback.answer()
            await _show_callback_message(
                callback, "Мои AI-чаты:", _chat_list_keyboard(chat_repository.list_sessions(user.id)),
            )
        elif action == "library":
            await callback.answer()
            await _show_callback_message(
                callback, "Библиотека знаний. Здесь хранятся только материалы, которые вы выбрали.",
                _library_menu_keyboard(),
            )
        elif action == "more":
            await callback.answer()
            await _show_callback_message(callback, "Дополнительные действия:", _more_keyboard())
        else:
            await callback.answer("Кнопка устарела. Откройте /menu.", show_alert=True)

    @router.message(F.text == MENU_MORE)
    async def more_command(message: Message) -> None:
        if not authorized(message.from_user.id if message.from_user else None):
            await deny_message(message)
            return
        await message.answer("Дополнительные действия:", reply_markup=_more_keyboard())

    @router.callback_query(F.data.startswith("more:"))
    async def more_callback(callback: CallbackQuery) -> None:
        user = callback.from_user
        if not authorized(user.id):
            await callback.answer("Доступ закрыт.", show_alert=True)
            return
        action = (callback.data or "").partition(":")[2]
        if action == "help":
            await callback.answer()
            if callback.message:
                await _show_callback_message(
                    callback,
                    "Пришлите ссылку YouTube для разбора. Очередь показывает задания; "
                    "отмена снимает самое старое ожидающее.",
                    menu,
                )
            return
        if action == "cancel":
            cancelled = queue.cancel_oldest_queued(user.id)
            await callback.answer("Готово." if cancelled else "Ожидающих заданий нет.")
            if callback.message:
                text = (f"Задание #{cancelled.id} отменено." if cancelled else
                        "Текущее задание уже выполняется и не может быть безопасно прервано."
                        if any(job.status == "running" for job in queue.list_for_user(user.id)) else
                        "Нет ожидающих заданий для отмены.")
                await _show_callback_message(callback, text, menu)
            return
        if action == "queue":
            jobs = queue.list_for_user(user.id)
            text = "Очередь пока пуста." if not jobs else "Очередь заданий:\n" + "\n".join(
                f"#{job.id} · {job.title or job.youtube_id} · {STATUS[job.status]}" for job in jobs[:20]
            )
            await callback.answer()
            if callback.message:
                await _show_callback_message(callback, text, _menu_return_keyboard())
            return
        if action == "back":
            await callback.answer()
            if callback.message:
                await _show_callback_message(callback, "Управление ботом:", menu)
            return
        await callback.answer("Кнопка устарела. Откройте меню ещё раз.", show_alert=True)

    @router.message(Command("queue"))
    @router.message(F.text == MENU_QUEUE)
    async def queue_command(message: Message) -> None:
        user = message.from_user
        if not user or not authorized(user.id):
            await deny_message(message)
            return
        jobs = queue.list_for_user(user.id)
        if not jobs:
            await message.answer("Очередь пока пуста.")
            return
        queued_position = 0
        lines = ["Последние задания:"]
        for job in jobs:
            if job.status == "queued":
                queued_position += 1
                position = f" (позиция {queued_position})"
            else:
                position = f" — {job.progress}" if job.progress and job.status == "running" else ""
            title = (job.title or job.youtube_id)[:80]
            lines.append(f"#{job.id} · {title} · {MODE_LABELS[job.mode]} · {STATUS[job.status]}{position}")
        for chunk in split_text("\n".join(lines), 3800):
            await message.answer(chunk)

    @router.message(Command("cancel"))
    @router.message(F.text == MENU_CANCEL)
    async def cancel_command(message: Message) -> None:
        user = message.from_user
        if not user or not authorized(user.id):
            await deny_message(message)
            return
        cancelled = queue.cancel_oldest_queued(user.id)
        if cancelled:
            await message.answer(f"Задание #{cancelled.id} отменено.")
            return
        if any(job.status == "running" for job in queue.list_for_user(user.id)):
            await message.answer("Текущее задание уже выполняется и сейчас не может быть безопасно прервано.")
        else:
            await message.answer("Нет ожидающих заданий для отмены.")

    @router.message(Command("library"))
    @router.message(F.text == MENU_LIBRARY)
    async def library_command(message: Message) -> None:
        user = message.from_user
        if not user or not authorized(user.id):
            await deny_message(message)
            return
        if knowledge_repository is None:
            await message.answer("Библиотека пока недоступна.")
            return
        await message.answer(
            "Библиотека знаний. Здесь хранятся только материалы, которые вы выбрали.",
            reply_markup=_library_menu_keyboard(),
        )

    @router.message(Command("chats"))
    @router.message(F.text == MENU_CHATS)
    async def chats_command(message: Message) -> None:
        user = message.from_user
        if not user or not authorized(user.id):
            await deny_message(message)
            return
        await message.answer("Ваши отдельные AI-чаты:", reply_markup=_chat_list_keyboard(chat_repository.list_sessions(user.id)))

    @router.message(Command("search"))
    async def search_command(message: Message) -> None:
        user = message.from_user
        if not user or not authorized(user.id):
            await deny_message(message)
            return
        if knowledge_repository is None:
            await message.answer("Поиск библиотеки пока недоступна.")
            return
        _, _, query = (message.text or "").partition(" ")
        if not query.strip():
            library_input.start(user.id, "search")
            await message.answer("Напишите слова для поиска по сохранённым знаниям.")
            return
        await _send_search_results(message, knowledge_repository, user.id, query.strip(), library_searches)

    @router.message(F.text)
    async def text_message(message: Message) -> None:
        user = message.from_user
        if not user or not authorized(user.id):
            await deny_message(message)
            return
        text = message.text or ""
        try:
            chat_state = chat_inputs.take(user.id)
        except LookupError:
            chat_state = None
        if chat_state is not None:
            await finish_chat_input(message, chat_state)
            return
        if knowledge_repository is not None:
            try:
                input_state = library_input.take(user.id)
            except LookupError:
                input_state = None
            if input_state is not None:
                if input_state.action == "search":
                    await _send_search_results(message, knowledge_repository, user.id, text, library_searches)
                elif input_state.item_id and input_state.action in {"edit_title", "edit_body"}:
                    field = "title" if input_state.action == "edit_title" else "body"
                    try:
                        updated = knowledge_repository.update_knowledge(
                            input_state.item_id, user.id, **{field: text}
                        )
                    except ValueError:
                        await message.answer("Текст не подходит по длине или формату. Откройте карточку и попробуйте ещё раз.")
                    else:
                        await message.answer("Изменение сохранено." if updated else "Запись не найдена.")
                return
        if text.startswith("/"):
            await message.answer("Неизвестная команда. Откройте /menu для действий.")
            return
        try:
            links = extract_youtube_links(text)
        except ValueError:
            await message.answer("Принимаются только корректные ссылки YouTube.")
            return
        if not links:
            await message.answer("Пришлите YouTube-ссылку, `/search запрос` или откройте /menu.")
            return
        if len(links) > 10:
            await message.answer("За один раз можно отправить не более 10 ссылок.")
            return
        for link in links:
            try:
                metadata = await run_blocking(source.fetch_metadata, link)
            except (yt_dlp.utils.DownloadError, OSError, ValueError) as exc:
                logger.warning("YouTube metadata lookup failed (%s)", type(exc).__name__)
                await message.answer("Не удалось получить метаданные видео. Проверьте ссылку и попробуйте позже.")
                continue
            token = pending.create(user.id, metadata)
            duration = _duration(metadata.duration_sec)
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=MODE_LABELS["quick"], callback_data=f"mode:{token}:quick")],
                    [InlineKeyboardButton(text=MODE_LABELS["deep"], callback_data=f"mode:{token}:deep")],
                    [InlineKeyboardButton(text="Отмена", callback_data=f"mode:{token}:cancel")],
                ]
            )
            await message.answer(
                f"{metadata.title}\nАвтор: {metadata.channel}\nДлительность: {duration}\n\n"
                "Быстрый — главные тезисы и до трёх находок.\n"
                "Подробный — примеры, шаги и ограничения из субтитров.",
                reply_markup=keyboard,
            )

    @router.callback_query(F.data.startswith("chat:"))
    async def chat_callback(callback: CallbackQuery) -> None:
        user = callback.from_user
        if not authorized(user.id):
            await callback.answer("Доступ закрыт.", show_alert=True)
            return
        try:
            action, value = _parse_chat_callback(callback.data or "")
            if action == "new":
                chat_inputs.start(
                    user.id, "create",
                    source_thread_id=getattr(callback.message, "message_thread_id", None),
                )
                await callback.answer()
                if callback.message:
                    await _show_callback_message(
                        callback, "Пришлите название нового чата (до 128 символов).", None,
                    )
                return
            if action == "list":
                page = value
                sessions = chat_repository.list_sessions(user.id)
                await callback.answer()
                await _show_callback_message(
                    callback, "Мои AI-чаты:", _chat_list_keyboard(sessions, page),
                )
                return
            if action == "ragmode":
                session = chat_repository.get_session(value, user.id)
                if session is None:
                    raise LookupError
                new_mode = "library" if session.rag_mode == "auto" else "auto"
                if not chat_repository.set_rag_mode(session.id, user.id, new_mode):
                    raise LookupError
                await callback.answer("Режим обновлён.")
                if callback.message:
                    label = "Только библиотека" if new_mode == "library" else "Авто: библиотека + веб-поиск"
                    await _show_callback_message(
                        callback, f"Управление чатом: {session.title}\nРежим: {label}",
                        _chat_context_keyboard(session.id, new_mode),
                    )
                return
            if action in {"open", "card"}:
                session = chat_repository.get_session(value, user.id)
                if session is None:
                    raise LookupError
                bot_info = await callback.bot.get_me()
                await callback.answer()
                await _show_callback_message(
                    callback, f"Чат: {session.title}",
                    _chat_detail_keyboard(session, bot_info.username),
                )
                return
            if action == "rename":
                session = chat_repository.get_session(value, user.id)
                if session is None:
                    raise LookupError
                chat_inputs.start(
                    user.id, "rename", session.id,
                    source_thread_id=getattr(callback.message, "message_thread_id", None),
                )
                await callback.answer()
                if callback.message:
                    await _show_callback_message(callback, "Пришлите новое название для этого чата.", None)
                return
            if action == "delete":
                session = chat_repository.get_session(value, user.id)
                if session is None:
                    raise LookupError
                await callback.answer()
                await _show_callback_message(
                    callback, f"Удалить чат «{session.title}» и его историю? Библиотека знаний не изменится.",
                    _chat_delete_keyboard(session.id),
                )
                return
            if action == "delete_no":
                await callback.answer("Удаление отменено.")
                if callback.message:
                    await _show_callback_message(
                        callback, "Мои AI-чаты:", _chat_list_keyboard(chat_repository.list_sessions(user.id)),
                    )
                return
            if action == "delete_yes":
                session = chat_repository.get_session(value, user.id)
                if session is None:
                    raise LookupError
                await callback.answer("Удаляю чат и его историю…")
                deleted = chat_repository.delete_session(session.id, user.id)
                if not deleted:
                    raise LookupError
                try:
                    await callback.bot.delete_forum_topic(
                        chat_id=session.telegram_chat_id, message_thread_id=session.thread_id,
                    )
                except TelegramAPIError as exc:
                    logger.warning("Telegram private topic deletion failed type=%s", type(exc).__name__)
                    await callback.bot.send_message(
                        chat_id=user.id,
                        text="Локальная история удалена. Telegram не подтвердил удаление темы; "
                             "если она осталась в приложении, удалите её вручную.",
                        reply_markup=_chat_list_keyboard(chat_repository.list_sessions(user.id)),
                    )
                    return
                await callback.bot.send_message(
                    chat_id=user.id, text="Чат и его история удалены. Библиотека знаний сохранена.",
                    reply_markup=_chat_list_keyboard(chat_repository.list_sessions(user.id)),
                )
                return
            if action == "back":
                await callback.answer()
                if callback.message:
                    await _show_callback_message(callback, "Управление ботом:", menu)
                return
            raise ValueError
        except LookupError:
            await callback.answer("Чат не найден или кнопка устарела. Откройте список чатов снова.", show_alert=True)
        except (ValueError, IndexError):
            await callback.answer("Кнопка чата устарела. Откройте список чатов снова.", show_alert=True)

    @router.callback_query(F.data.startswith("mode:"))
    async def select_mode(callback: CallbackQuery) -> None:
        user = callback.from_user
        if not authorized(user.id):
            await callback.answer("Доступ закрыт.", show_alert=True)
            return
        try:
            prefix, token, choice = (callback.data or "").split(":", 2)
            if prefix != "mode" or choice not in {"quick", "deep", "cancel"}:
                raise ValueError
            metadata = pending.take(token, user.id)
        except PermissionError:
            await callback.answer("Эта кнопка принадлежит другому пользователю.", show_alert=True)
            return
        except (ValueError, LookupError):
            await callback.answer("Выбор устарел. Пришлите ссылку ещё раз.", show_alert=True)
            return
        if choice == "cancel":
            await callback.answer("Выбор отменён.")
            if callback.message:
                await callback.message.edit_text(f"Разбор отменён: {metadata.title}")
            return
        user_id = db.ensure_user(user.id)
        job_id = queue.enqueue(
            user_id,
            metadata.video_id,
            metadata.url,
            choice,
            title=metadata.title,
            channel=metadata.channel,
            duration_sec=metadata.duration_sec,
        )
        await callback.answer("Добавлено в очередь.")
        if callback.message:
            await callback.message.edit_text(f"Задание #{job_id} в очереди: {metadata.title} · {MODE_LABELS[choice]}")

    @router.callback_query(F.data.startswith("kn:"))
    async def finding_callback(callback: CallbackQuery) -> None:
        user = callback.from_user
        if not authorized(user.id):
            await callback.answer("Доступ закрыт.", show_alert=True)
            return
        if knowledge_repository is None:
            await callback.answer("Библиотека пока недоступна.", show_alert=True)
            return
        data = (callback.data or "").split(":")
        try:
            action = data[1]
            if action == "open" and len(data) == 3:
                job_id = int(data[2])
                candidates = knowledge_repository.list_temporary_candidates(job_id, user.id)
                if not candidates:
                    await callback.answer("Находки истекли или отсутствуют. Запустите анализ ещё раз.", show_alert=True)
                    return
                token = library_views.create(user.id, job_id, [item.candidate_id for item in candidates])
                await callback.answer()
                await _show_callback_message(
                    callback, _finding_list_text(candidates, frozenset()),
                    _finding_list_keyboard(token, candidates, frozenset()),
                )
                return
            if action in {"toggle", "bulk", "card", "save", "back"}:
                token = data[2]
                view = library_views.get(token, user.id)
                notice = None
                if action == "toggle" and len(data) == 4:
                    library_views.toggle(token, user.id, data[3])
                elif action == "bulk":
                    if not view.selected:
                        await callback.answer("Сначала отметьте находки для сохранения.", show_alert=True)
                        return
                    saved_ids = knowledge_repository.save_candidates(view.job_id, view.selected, user.id)
                    notice = f"Сохранено: {len(saved_ids)}"
                elif action == "save" and len(data) == 4:
                    knowledge_repository.save_candidate(view.job_id, data[3], user.id)
                    notice = "Знание сохранено."
                elif action == "card" and len(data) == 4:
                    candidate = knowledge_repository.get_temporary_candidate(view.job_id, data[3], user.id)
                    if candidate is None:
                        await callback.answer("Находка больше недоступна.", show_alert=True)
                        return
                    index = view.candidate_ids.index(candidate.candidate_id)
                    await callback.answer()
                    await _show_callback_message(
                        callback, _finding_card_text(candidate),
                        _finding_card_keyboard(token, candidate, index, view.candidate_ids),
                    )
                    return
                elif action not in {"toggle", "bulk", "save", "back"}:
                    raise ValueError
                current = library_views.get(token, user.id)
                candidates = knowledge_repository.list_temporary_candidates(current.job_id, user.id)
                await callback.answer(notice)
                await _show_callback_message(
                    callback, _finding_list_text(candidates, current.selected),
                    _finding_list_keyboard(token, candidates, current.selected),
                )
                return
        except PermissionError:
            await callback.answer("Эта кнопка принадлежит другому пользователю.", show_alert=True)
        except (ValueError, LookupError, IndexError):
            await callback.answer("Кнопка устарела. Откройте библиотеку или запустите анализ снова.", show_alert=True)

    @router.callback_query(F.data.startswith("exp:"))
    async def export_callback(callback: CallbackQuery) -> None:
        user = callback.from_user
        if not authorized(user.id):
            await callback.answer("Доступ закрыт.", show_alert=True)
            return
        if knowledge_repository is None or export_provider is None:
            await callback.answer("Экспорт сейчас недоступен.", show_alert=True)
            return
        data = (callback.data or "").split(":")
        try:
            action = data[1]
            if action in {"prompt", "prompt_options"} and len(data) in {4, 5}:
                source = data[2]
                identifier = ":".join(data[3:])
                item = _export_item(source, identifier, user.id, knowledge_repository, library_views)
                if action == "prompt":
                    await _generate_prompt_for_callback(
                        callback, user.id, item, export_provider, pending_exports, active_prompt_exports,
                    )
                else:
                    await callback.answer("Выберите формат промпта.")
                    if callback.message:
                        await callback.message.answer(
                            "Выберите формат промпта:",
                            reply_markup=_prompt_target_keyboard(source, identifier),
                        )
                return
            if action == "promptgo" and len(data) in {5, 6}:
                if export_provider is None:
                    await callback.answer("Экспорт сейчас недоступен.", show_alert=True)
                    return
                source = data[2]
                identifier = ":".join(data[3:-1])
                target = data[-1]
                item = _export_item(source, identifier, user.id, knowledge_repository, library_views)
                await _generate_prompt_for_callback(
                    callback, user.id, item, export_provider, pending_exports,
                    active_prompt_exports, target=target,
                )
                return
            if action == "skill" and len(data) in {4, 5}:
                if export_provider is None:
                    await callback.answer("Экспорт сейчас недоступен.", show_alert=True)
                    return
                item = _export_item(data[2], ":".join(data[3:]), user.id, knowledge_repository, library_views)
                await callback.answer("Готовлю SKILL.md…")
                await _run_export(callback, user.id, pending_exports,
                                  await generate_skill_export(export_provider, item))
                return
            if action == "download" and len(data) == 3:
                artifact = pending_exports.take(data[2], user.id)
                if callback.message:
                    await callback.message.answer_document(
                        BufferedInputFile(artifact.data, filename=artifact.filename),
                        caption="Файл создан по запросу. Он не установлен и не запускался.",
                    )
                await callback.answer("Файл отправлен.")
                return
            if action == "save" and len(data) == 3:
                entry = pending_exports.take_entry(data[2], user.id)
                if entry.save_context is None:
                    raise ValueError("this export cannot be saved")
                heading, separator, body = entry.artifact.data.decode("utf-8").partition("\n")
                if not separator or not heading.startswith("# "):
                    raise ValueError("export title is missing")
                saved_id = knowledge_repository.save_generated_prompt(
                    user.id, entry.save_context, heading[2:].strip(), body.strip(),
                )
                if callback.message:
                    await callback.message.answer_document(
                        BufferedInputFile(entry.artifact.data, filename=entry.artifact.filename),
                        caption=f"Промпт сохранён в библиотеке (ID {saved_id[:8]}) и отправлен файлом.",
                    )
                await callback.answer("Промпт сохранён и скачан.")
                return
            if action == "markdown" and len(data) == 4:
                item = _export_item(data[2], data[3], user.id, knowledge_repository, library_views)
                artifact = make_markdown_export(item.title, _knowledge_item_text(item))
                await callback.answer("Готовлю Markdown…")
                await _run_export(callback, user.id, pending_exports, artifact)
                return
            if action == "cancel" and len(data) == 3:
                entry = pending_exports.take_entry(data[2], user.id)
                await callback.answer("Предпросмотр закрыт.")
                if callback.message and entry.save_context is not None:
                    item = knowledge_repository.get_knowledge(entry.save_context.id, user.id)
                    if item is not None:
                        await _show_callback_message(
                            callback, _knowledge_item_text(item), _knowledge_item_keyboard(item),
                        )
                    else:
                        await _show_callback_message(callback, "Предпросмотр закрыт.", None)
                elif callback.message:
                    await _show_callback_message(callback, "Предпросмотр закрыт.", None)
                return
            raise ValueError
        except PermissionError:
            await _notify_export_error(callback, "Эта кнопка принадлежит другому пользователю.")
        except LookupError:
            await _notify_export_error(callback, "Экспорт или находка устарели. Откройте их снова.")
        except (ValueError, IndexError):
            await _notify_export_error(callback, "Кнопка устарела или данные не прошли проверку.")
        except (RuntimeError, TimeoutError, OSError) as exc:
            logger.warning("knowledge export failed type=%s", type(exc).__name__)
            await _notify_export_error(callback, "Не удалось подготовить экспорт. Попробуйте позже.")

    @router.callback_query(F.data.startswith("lib:"))
    async def library_callback(callback: CallbackQuery) -> None:
        user = callback.from_user
        if not authorized(user.id):
            await callback.answer("Доступ закрыт.", show_alert=True)
            return
        if knowledge_repository is None:
            await callback.answer("Библиотека пока недоступна.", show_alert=True)
            return
        data = (callback.data or "").split(":")
        try:
            action = data[1]
            if action == "home":
                await callback.answer()
                await _show_callback_message(callback, "Библиотека знаний.", _library_menu_keyboard())
            elif action in {"all", "recent"}:
                page = int(data[2]) if len(data) == 3 else 0
                items = knowledge_repository.list_knowledge(user.id, limit=11, offset=page * 10)
                await callback.answer()
                await _show_item_list(callback, items, page, action)
            elif action == "verify_list" and len(data) == 3:
                page = int(data[2])
                items = knowledge_repository.list_needs_verification(user.id, limit=11, offset=page * 10)
                await callback.answer()
                await _show_callback_message(
                    callback, "Знания, отмеченные для проверки:",
                    _item_list_keyboard(items, page, "verify_list", has_more=len(items) > 10),
                )
            elif action == "categories":
                await callback.answer()
                await _show_callback_message(
                    callback, "Выберите категорию:", _category_list_keyboard(knowledge_repository.list_categories())
                )
            elif action == "category" and len(data) == 4:
                category_index, page = int(data[2]), int(data[3])
                categories = knowledge_repository.list_categories()
                category = categories[category_index]
                items = knowledge_repository.list_knowledge(user.id, category=category.slug, limit=11, offset=page * 10)
                await callback.answer()
                await _show_item_list(callback, items, page, "category", category, category_index)
            elif action == "search":
                library_input.start(user.id, "search")
                await callback.answer()
                await _show_callback_message(callback, "Введите запрос для поиска по сохранённым знаниям.", None)
            elif action == "search_categories" and len(data) == 3:
                token = data[2]
                library_searches.get(token, user.id)
                categories = knowledge_repository.list_categories()
                rows = [[InlineKeyboardButton(
                    text=category.name, callback_data=f"lib:search_category:{token}:{index}"
                )] for index, category in enumerate(categories)]
                rows.append([InlineKeyboardButton(text="Без фильтра", callback_data=f"lib:search_category:{token}:-1")])
                rows.append([InlineKeyboardButton(text="Назад", callback_data=f"lib:results:{token}:0")])
                await callback.answer()
                await _show_callback_message(callback, "Фильтр поиска по категории:", InlineKeyboardMarkup(inline_keyboard=rows))
            elif action == "search_category" and len(data) == 4:
                token, raw_index = data[2], int(data[3])
                categories = knowledge_repository.list_categories()
                category = None if raw_index == -1 else categories[raw_index]
                library_searches.set_category(token, user.id, category.slug if category else None)
                await callback.answer()
                await _show_search_page(callback, knowledge_repository, library_searches, user.id, token, 0)
            elif action == "results" and len(data) == 4:
                token, page = data[2], int(data[3])
                library_searches.get(token, user.id)
                await callback.answer()
                await _show_search_page(callback, knowledge_repository, library_searches, user.id, token, page)
            elif action == "item" and len(data) == 3:
                item = knowledge_repository.get_knowledge(data[2], user.id)
                if item is None:
                    await callback.answer("Запись не найдена.", show_alert=True)
                    return
                await callback.answer()
                verification = knowledge_repository.get_latest_verification(item.id, user.id)
                await _show_callback_message(
                    callback, _knowledge_item_text(item, verification), _knowledge_item_keyboard(item, verification),
                )
            elif action in {"verify", "verify_force"} and len(data) == 3:
                item = knowledge_repository.get_knowledge(data[2], user.id)
                if item is None:
                    await callback.answer("Запись не найдена.", show_alert=True)
                    return
                if verification_service is None or not hasattr(rag_provider, "verify_knowledge"):
                    await callback.answer("Проверка документации сейчас недоступна.", show_alert=True)
                    return
                if verification_service.is_running(item.id, user.id):
                    await callback.answer("Проверка этого знания уже выполняется.")
                    return
                await callback.answer("Проверяю официальные документы…")
                try:
                    report = await verification_service.check(
                        item, user.id, force=action == "verify_force",
                    )
                    text = render_verification(report)
                    markup = _verification_keyboard(item.id)
                except Exception as exc:  # noqa: BLE001 - convert provider/parser failures to a user-visible fallback
                    logger.warning("knowledge verification failed item_id=%s category=%s", item.id, type(exc).__name__)
                    previous = knowledge_repository.get_current_verification(item.id, user.id)
                    text = "Не удалось завершить проверку по документации. Исходная находка и предыдущий отчёт сохранены. Попробуйте позже."
                    if previous:
                        text += f"\n\nПредыдущая проверка: {previous.checked_at[:10]}, статус — {previous.status}."
                    markup = _verification_keyboard(item.id)
                await _show_callback_message(callback, text, markup)
            elif action in {"prompt", "skill"} and len(data) == 3:
                item = knowledge_repository.get_knowledge(data[2], user.id)
                if item is None:
                    await callback.answer("Запись не найдена.", show_alert=True)
                    return
                if action == "prompt":
                    await callback.answer()
                    await _show_callback_message(callback, "Для чего подготовить промпт?", _prompt_target_keyboard("lib", item.id))
                else:
                    if export_provider is None:
                        await callback.answer("Экспорт сейчас недоступен.", show_alert=True)
                        return
                    await callback.answer("Готовлю SKILL.md…")
                    await _run_export(callback, user.id, pending_exports,
                                      await generate_skill_export(export_provider, item))
            elif action == "delete_ask" and len(data) == 3:
                if knowledge_repository.get_knowledge(data[2], user.id) is None:
                    await callback.answer("Запись не найдена.", show_alert=True)
                    return
                await callback.answer()
                await _show_callback_message(callback, "Удалить это знание?", _delete_confirm_keyboard(data[2]))
            elif action == "delete_yes" and len(data) == 3:
                deleted = knowledge_repository.delete_knowledge(data[2], user.id)
                await callback.answer("Удалено." if deleted else "Запись не найдена.")
                await _show_callback_message(
                    callback, "Запись удалена." if deleted else "Запись не найдена.", _library_menu_keyboard()
                )
            elif action in {"rename", "edit_body"} and len(data) == 3:
                item_id = data[2]
                if knowledge_repository.get_knowledge(item_id, user.id) is None:
                    await callback.answer("Запись не найдена.", show_alert=True)
                    return
                library_input.start(user.id, "edit_title" if action == "rename" else "edit_body", item_id)
                await callback.answer()
                prompt = "Отправьте новое название." if action == "rename" else "Отправьте новый текст знания."
                await _show_callback_message(callback, prompt, None)
            elif action == "category_pick" and len(data) == 3:
                item_id = data[2]
                if knowledge_repository.get_knowledge(item_id, user.id) is None:
                    await callback.answer("Запись не найдена.", show_alert=True)
                    return
                await callback.answer()
                await _show_callback_message(
                    callback, "Выберите новую категорию:",
                    _item_category_keyboard(item_id, knowledge_repository.list_categories()),
                )
            elif action == "category_set" and len(data) == 4:
                item_id, category_index = data[2], int(data[3])
                categories = knowledge_repository.list_categories()
                category = categories[category_index]
                if not knowledge_repository.update_knowledge(item_id, user.id, category=category.slug):
                    await callback.answer("Запись не найдена.", show_alert=True)
                    return
                item = knowledge_repository.get_knowledge(item_id, user.id)
                await callback.answer("Категория изменена.")
                await _show_callback_message(callback, _knowledge_item_text(item), _knowledge_item_keyboard(item))
            else:
                raise ValueError
        except (ValueError, LookupError):
            await callback.answer("Кнопка устарела. Откройте библиотеку снова.", show_alert=True)

    dispatcher.include_router(router)
    return dispatcher


def _duration(seconds: int | None) -> str:
    if seconds is None:
        return "неизвестна"
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def _parse_chat_callback(data: str) -> tuple[str, str | int | None]:
    parts = data.split(":")
    if parts == ["chat", "new"]:
        return "new", None
    if parts == ["chat", "back"]:
        return "back", None
    if parts == ["chat", "list"]:
        return "list", 0
    if len(parts) == 3 and parts[:2] == ["chat", "list"]:
        try:
            page = int(parts[2])
        except ValueError as exc:
            raise ValueError("invalid chat list page") from exc
        if not 0 <= page <= 100_000:
            raise ValueError("invalid chat list page")
        return "list", page
    if len(parts) == 3 and parts[0] == "chat" and parts[1] in {
        "open", "card", "rename", "delete", "delete_yes", "delete_no", "ragmode",
    }:
        try:
            session_id = str(uuid.UUID(parts[2]))
        except (ValueError, AttributeError) as exc:
            raise ValueError("invalid chat session id") from exc
        return parts[1], session_id
    raise ValueError("invalid chat callback")


def _library_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Все знания", callback_data="lib:all:0")],
        [InlineKeyboardButton(text="Категории", callback_data="lib:categories")],
        [InlineKeyboardButton(text="Поиск", callback_data="lib:search")],
        [InlineKeyboardButton(text="Недавно сохранённые", callback_data="lib:recent:0")],
        [InlineKeyboardButton(text="Знания для проверки", callback_data="lib:verify_list:0")],
    ])


def _more_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Очередь", callback_data="more:queue")],
        [InlineKeyboardButton(text="Отменить ожидающее", callback_data="more:cancel")],
        [InlineKeyboardButton(text="Справка", callback_data="more:help")],
        [InlineKeyboardButton(text="Назад", callback_data="more:back")],
    ])


def _main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 Разбор видео", callback_data="menu:analyze"),
         InlineKeyboardButton(text="💬 AI-чаты", callback_data="menu:chats")],
        [InlineKeyboardButton(text="📚 Библиотека", callback_data="menu:library"),
         InlineKeyboardButton(text="⚙️ Дополнительно", callback_data="menu:more")],
    ])


def _menu_return_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="В меню", callback_data="menu:home")],
    ])


def _chat_list_keyboard(sessions: tuple[ChatSession, ...], page: int = 0) -> InlineKeyboardMarkup:
    start = max(0, page) * 8
    page = max(0, page)
    rows = []
    for session in sessions[start:start + 8]:
        rows.append([InlineKeyboardButton(
            text=session.title[:48], callback_data=f"chat:card:{session.id}",
        )])
    paging = []
    if page:
        paging.append(InlineKeyboardButton(text="‹", callback_data=f"chat:list:{page - 1}"))
    if start + 8 < len(sessions):
        paging.append(InlineKeyboardButton(text="›", callback_data=f"chat:list:{page + 1}"))
    if paging:
        rows.append(paging)
    rows.extend([
        [InlineKeyboardButton(text="➕ Создать чат", callback_data="chat:new")],
        [InlineKeyboardButton(text="🔙 Назад", callback_data="chat:back")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _chat_detail_keyboard(session: ChatSession, bot_username: str) -> InlineKeyboardMarkup:
    safe_username = bot_username.lstrip("@")
    topic_url = f"https://t.me/{safe_username}/{session.thread_id}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📂 Открыть чат", url=topic_url)],
        [InlineKeyboardButton(text="✏️ Переименовать", callback_data=f"chat:rename:{session.id}"),
         InlineKeyboardButton(text="🗑 Удалить", callback_data=f"chat:delete:{session.id}")],
        [InlineKeyboardButton(text="🔙 К списку", callback_data="chat:list")],
    ])


def _chat_context_keyboard(session_id: str, mode: str = "auto") -> InlineKeyboardMarkup:
    label = "Переключить на «Только библиотека»" if mode == "auto" else "Переключить на «Авто»"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Переименовать", callback_data=f"chat:rename:{session_id}"),
         InlineKeyboardButton(text="🗑 Удалить", callback_data=f"chat:delete:{session_id}")],
        [InlineKeyboardButton(text="Все AI-чаты", callback_data="chat:list")],
        [InlineKeyboardButton(text=label, callback_data=f"chat:ragmode:{session_id}")],
        [InlineKeyboardButton(text="Главное меню бота", callback_data="menu:home")],
    ])


def _chat_controls_keyboard(session_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Переименовать", callback_data=f"chat:rename:{session_id}"),
         InlineKeyboardButton(text="🗑 Удалить", callback_data=f"chat:delete:{session_id}")],
        [InlineKeyboardButton(text="Мои AI-чаты", callback_data="chat:list")],
        [InlineKeyboardButton(text="Режим ответов: Авто / Только библиотека", callback_data=f"chat:ragmode:{session_id}")],
    ])


def _chat_delete_keyboard(session_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, удалить чат", callback_data=f"chat:delete_yes:{session_id}"),
        InlineKeyboardButton(text="Отмена", callback_data=f"chat:delete_no:{session_id}"),
    ]])


def _category_list_keyboard(categories: tuple[KnowledgeCategory, ...]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=item.name, callback_data=f"lib:category:{index}:0")]
            for index, item in enumerate(categories)]
    rows.append([InlineKeyboardButton(text="Назад", callback_data="lib:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _item_category_keyboard(item_id: str, categories: tuple[KnowledgeCategory, ...]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=item.name, callback_data=f"lib:category_set:{item_id}:{index}")]
            for index, item in enumerate(categories)]
    rows.append([InlineKeyboardButton(text="Назад", callback_data=f"lib:item:{item_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _item_list_keyboard(
    items: tuple[KnowledgeItem, ...], page: int, section: str,
    *, category_index: int | None = None, has_more: bool = False,
) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=item.title[:56], callback_data=f"lib:item:{item.id}")]
            for item in items[:10]]
    paging = []
    if page > 0:
        previous = page - 1
        paging.append(InlineKeyboardButton(
            text="‹", callback_data=(f"lib:category:{category_index}:{previous}" if section == "category"
                                      else f"lib:{section}:{previous}"),
        ))
    if has_more:
        following = page + 1
        paging.append(InlineKeyboardButton(
            text="›", callback_data=(f"lib:category:{category_index}:{following}" if section == "category"
                                      else f"lib:{section}:{following}"),
        ))
    if paging:
        rows.append(paging)
    if section == "category":
        rows.append([InlineKeyboardButton(text="К категориям", callback_data="lib:categories")])
    rows.append([InlineKeyboardButton(text="В библиотеку", callback_data="lib:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _search_result_keyboard(
    items: tuple[KnowledgeItem, ...], token: str, page: int, has_more: bool, category: str | None,
) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=item.title[:56], callback_data=f"lib:item:{item.id}")]
            for item in items[:10]]
    paging = []
    if page > 0:
        paging.append(InlineKeyboardButton(text="‹", callback_data=f"lib:results:{token}:{page - 1}"))
    if has_more:
        paging.append(InlineKeyboardButton(text="›", callback_data=f"lib:results:{token}:{page + 1}"))
    if paging:
        rows.append(paging)
    label = f"Фильтр: {_category_label(category)}" if category else "Фильтр по категории"
    rows.append([InlineKeyboardButton(text=label, callback_data=f"lib:search_categories:{token}")])
    rows.append([InlineKeyboardButton(text="В библиотеку", callback_data="lib:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _knowledge_item_keyboard(item: KnowledgeItem, verification=None) -> InlineKeyboardMarkup:
    seconds = item.video_start_sec
    source = f"https://youtu.be/{item.video_id}" + (f"?t={seconds}" if seconds is not None else "")
    is_cached = verification is not None and verification.is_current and verification.is_fresh
    verify_label = "Показать проверку" if is_cached else "Проверить актуальность"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Открыть источник", url=source)],
        [InlineKeyboardButton(text=verify_label, callback_data=f"lib:verify:{item.id}")],
        [InlineKeyboardButton(text="Создать промпт", callback_data=f"exp:prompt:lib:{item.id}"),
         InlineKeyboardButton(text="Создать Codex Skill", callback_data=f"exp:skill:lib:{item.id}")],
        [InlineKeyboardButton(text="Другой формат промпта", callback_data=f"exp:prompt_options:lib:{item.id}")],
        [InlineKeyboardButton(text="Экспортировать .md", callback_data=f"exp:markdown:lib:{item.id}")],
        [InlineKeyboardButton(text="Изменить категорию", callback_data=f"lib:category_pick:{item.id}")],
        [InlineKeyboardButton(text="Переименовать", callback_data=f"lib:rename:{item.id}"),
         InlineKeyboardButton(text="Изменить текст", callback_data=f"lib:edit_body:{item.id}")],
        [InlineKeyboardButton(text="Удалить", callback_data=f"lib:delete_ask:{item.id}")],
        [InlineKeyboardButton(text="Назад", callback_data="lib:all:0")],
    ])


def _verification_keyboard(item_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Проверить заново", callback_data=f"lib:verify_force:{item_id}")],
        [InlineKeyboardButton(text="К знанию", callback_data=f"lib:item:{item_id}")],
    ])


def _delete_confirm_keyboard(item_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, удалить", callback_data=f"lib:delete_yes:{item_id}"),
        InlineKeyboardButton(text="Отмена", callback_data=f"lib:item:{item_id}"),
    ]])


def _finding_list_keyboard(token: str, candidates: tuple[TemporaryCandidate, ...], selected: frozenset[str]) -> InlineKeyboardMarkup:
    rows = []
    for index, candidate in enumerate(candidates, start=1):
        state = "✅" if candidate.saved else ("☑" if candidate.candidate_id in selected else "☐")
        title = candidate.title[:44]
        rows.append([
            InlineKeyboardButton(
                text=f"{index}. {title}", callback_data=f"kn:card:{token}:{candidate.candidate_id}"
            ),
            InlineKeyboardButton(
                text=state, callback_data=f"kn:toggle:{token}:{candidate.candidate_id}"
            ),
        ])
    rows.append([InlineKeyboardButton(text="Сохранить выбранное", callback_data=f"kn:bulk:{token}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _finding_card_keyboard(
    token: str, candidate: TemporaryCandidate, index: int, candidate_ids: tuple[str, ...],
) -> InlineKeyboardMarkup:
    rows = []
    rows.append([InlineKeyboardButton(
        text="Создать промпт", callback_data=f"exp:prompt:kn:{token}:{candidate.candidate_id}"
    )])
    rows.append([InlineKeyboardButton(
        text="Другой формат промпта", callback_data=f"exp:prompt_options:kn:{token}:{candidate.candidate_id}"
    )])
    rows.append([InlineKeyboardButton(
        text="Создать Codex Skill", callback_data=f"exp:skill:kn:{token}:{candidate.candidate_id}"
    )])
    if not candidate.saved:
        rows.append([InlineKeyboardButton(
            text="Сохранить", callback_data=f"kn:save:{token}:{candidate.candidate_id}"
        )])
    navigation = []
    if index > 0:
        navigation.append(InlineKeyboardButton(
            text="‹ Предыдущая", callback_data=f"kn:card:{token}:{candidate_ids[index - 1]}"
        ))
    if index + 1 < len(candidate_ids):
        navigation.append(InlineKeyboardButton(
            text="Следующая ›", callback_data=f"kn:card:{token}:{candidate_ids[index + 1]}"
        ))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(text="К списку", callback_data=f"kn:back:{token}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _finding_list_text(candidates: tuple[TemporaryCandidate, ...], selected: frozenset[str]) -> str:
    lines = ["Находки из видео — сохраните только выбранные:"]
    for index, item in enumerate(candidates, start=1):
        marker = "✅" if item.saved else ("☑" if item.candidate_id in selected else "▫️")
        category = _category_label(suggest_category(item.title, item.body, item.kind))
        lines.append(f"{marker} {index}. [{_kind_label(item.kind)}] {_safe_line(item.title, 180)} · {category}")
    if not candidates:
        lines.append("Находок нет или срок временного результата истёк.")
    return "\n".join(lines)


def _finding_card_text(candidate: TemporaryCandidate) -> str:
    time_label = _timestamp(candidate.video_start_sec)
    source_label = {"transcript": "речь", "frame": "кадр/OCR", "both": "речь + кадр/OCR"}.get(candidate.source_basis, "неизвестен")
    verification = "нужно проверить" if candidate.needs_verification else "не помечено для дополнительной проверки"
    return (
        f"{_safe_line(candidate.title, 300)}\n"
        f"Тип: {_kind_label(candidate.kind)}\n"
        f"Предлагаемая категория: {_category_label(suggest_category(candidate.title, candidate.body, candidate.kind))}\n"
        f"Источник: {_safe_line(candidate.video_title, 300)} · {time_label}\n"
        f"Основание: {source_label}; уверенность: {candidate.confidence}; {verification}.\n\n"
        f"\n{candidate.body}"
    )


def _knowledge_item_text(item: KnowledgeItem, verification=None) -> str:
    source_label = {"speech": "речь", "frame": "кадр", "ocr": "OCR", "combined": "комбинированный анализ"}.get(item.source_basis, item.source_basis)
    verification_label = "помечено для проверки · не проверено" if item.needs_verification else "не проверено"
    text = (
        f"{_safe_line(item.title, 300)}\n"
        f"Тип: {_kind_label(item.kind)}\n"
        f"Категория: {_category_label(item.category)}\n"
        f"Источник: {_safe_line(item.video_title, 300)} · {_timestamp(item.video_start_sec)}\n"
        f"Основание: {source_label}; уверенность: {item.confidence}. {verification_label}.\n"
        f"Сохранено: {_safe_line(item.created_at[:10], 10)}\n\n"
        f"\n{item.body}"
    )
    if verification is not None:
        if verification.is_current:
            status = _verification_status_label(verification.status)
            age_note = " · отчёт устарел" if not verification.is_fresh else ""
            text += f"\n\nПроверка: {status} от {verification.checked_at[:10]}{age_note}."
        else:
            text += "\n\nПредыдущая проверка относится к другой редакции текста."
    return text


def _verification_status_label(status: str) -> str:
    return {
        "confirmed": "подтверждено", "discrepancy": "есть расхождения", "outdated": "устарело",
        "version_dependent": "зависит от версии", "unverified": "не удалось проверить",
    }.get(status, "не проверено")


def _kind_label(kind: str) -> str:
    return {
        "command": "Команда", "instruction": "Инструкция", "prompt": "Промпт",
        "tool": "Инструмент", "tip": "Совет", "idea": "Идея Codex Skill", "skill_idea": "Идея Codex Skill",
    }.get(kind, "Материал")


def _category_label(slug: str) -> str:
    return {
        "ai-llm": "AI / LLM", "codex-skills": "Codex / Skills", "devops": "DevOps",
        "linux": "Linux", "docker-kubernetes": "Docker / Kubernetes", "ci-cd": "CI/CD",
        "python-development": "Python / Разработка", "security": "Безопасность",
        "automation": "Автоматизация", "other": "Другое",
    }.get(slug, slug)


def _timestamp(seconds: int | None) -> str:
    return "не указан" if seconds is None else f"{seconds // 60}:{seconds % 60:02d}"


async def _show_callback_message(callback: CallbackQuery, text: str, markup) -> None:
    message = callback.message
    if message is None:
        return
    if getattr(message, "document", None):
        await message.answer(text, reply_markup=markup)
    else:
        try:
            await message.edit_text(text, reply_markup=markup)
        except TelegramAPIError as exc:
            if "message is not modified" in str(exc).casefold():
                logger.info("telegram_callback_message_unchanged")
                return
            logger.warning("telegram_callback_edit_failed type=%s category=%s",
                           type(exc).__name__, _telegram_error_category(exc))
            await _send_callback_fallback(message, text, markup)


async def _send_callback_fallback(message, text: str, markup) -> None:
    try:
        await message.answer(text, reply_markup=markup)
    except TelegramAPIError as exc:
        logger.error("telegram_callback_fallback_failed type=%s category=%s",
                     type(exc).__name__, _telegram_error_category(exc))
        raise


def _telegram_error_category(error: TelegramAPIError) -> str:
    message = str(error).casefold()
    if "message to edit not found" in message:
        return "message_not_found"
    if "message can't be edited" in message:
        return "message_not_editable"
    if "message is too long" in message:
        return "message_too_long"
    return "other_api_error"


async def _send_menu_message(
    message: Message, text: str, markup: InlineKeyboardMarkup, *, use_current_thread: bool = True,
) -> None:
    """Remove legacy reply keyboards, then put compact inline controls on that same message."""
    kwargs = {
        "chat_id": message.chat.id,
        "text": text,
        "reply_markup": ReplyKeyboardRemove(),
    }
    if use_current_thread and message.message_thread_id:
        kwargs["message_thread_id"] = message.message_thread_id
    sent = await message.bot.send_message(**kwargs)
    try:
        await sent.edit_reply_markup(reply_markup=markup)
    except TelegramAPIError as exc:
        logger.warning("inline menu attachment failed type=%s", type(exc).__name__)
        # ReplyKeyboardRemove can't always be replaced in-place on older clients.
        # Change the first message so the fallback doesn't repeat its menu heading.
        try:
            await sent.edit_text("Старая клавиатура скрыта.")
        except TelegramAPIError as edit_exc:
            logger.warning("legacy menu message cleanup failed type=%s", type(edit_exc).__name__)
        fallback = {"chat_id": message.chat.id, "text": text, "reply_markup": markup}
        if use_current_thread and message.message_thread_id:
            fallback["message_thread_id"] = message.message_thread_id
        await message.bot.send_message(**fallback)


async def _send_context_message(message: Message, text: str, *, use_current_thread: bool = True) -> None:
    kwargs = {"chat_id": message.chat.id, "text": text}
    if use_current_thread and message.message_thread_id:
        kwargs["message_thread_id"] = message.message_thread_id
    await message.bot.send_message(**kwargs)


async def _show_item_list(callback: CallbackQuery, items: tuple[KnowledgeItem, ...], page: int, section: str,
                         category: KnowledgeCategory | None = None, category_index: int | None = None) -> None:
    shown = items[:10]
    if category:
        heading = f"Категория: {category.name}"
    else:
        category_index = None
        heading = "Недавно сохранённые:" if section == "recent" else "Все знания:"
    lines = [heading]
    lines.extend(f"{index + 1 + page * 10}. [{_kind_label(item.kind)}] {_safe_line(item.title, 180)}"
                 for index, item in enumerate(shown))
    if not shown:
        lines.append("Записей пока нет.")
    await _show_callback_message(
        callback, "\n".join(lines),
        _item_list_keyboard(shown, page, section, category_index=category_index, has_more=len(items) > 10),
    )
def _search_result_text(items: tuple[KnowledgeItem, ...], page: int, category: str | None) -> str:
    heading = "Результаты поиска" + (f" · {_category_label(category)}" if category else "") + ":"
    lines = [heading]
    lines.extend(f"{index + 1 + page * 10}. [{_kind_label(item.kind)}] {_safe_line(item.title, 180)}"
                 for index, item in enumerate(items[:10]))
    if not items:
        lines.append("Ничего не найдено. Попробуйте другие слова или категорию.")
    return "\n".join(lines)


async def _show_search_page(
    callback: CallbackQuery, repository: KnowledgeRepository, searches: PendingLibrarySearches,
    telegram_id: int, token: str, page: int,
) -> None:
    state = searches.get(token, telegram_id)
    items = repository.search_knowledge(
        telegram_id, state.query, category=state.category, limit=11, offset=page * 10,
    )
    await _show_callback_message(
        callback, _search_result_text(items, page, state.category),
        _search_result_keyboard(items[:10], token, page, len(items) > 10, state.category),
    )


async def _send_search_results(
    message: Message, repository: KnowledgeRepository, telegram_id: int, query: str,
    searches: PendingLibrarySearches,
) -> None:
    try:
        token = searches.create(telegram_id, query)
        items = repository.search_knowledge(telegram_id, query, limit=11)
    except ValueError:
        await message.answer("Запрос слишком длинный. Ограничьте его 300 символами.")
        return
    await message.answer(
        _search_result_text(items, 0, None),
        reply_markup=_search_result_keyboard(items[:10], token, 0, len(items) > 10, None),
    )


def _rag_error_category(error: Exception) -> str:
    if isinstance(error, TimeoutError):
        return "timeout"
    message = str(error)
    match = re.search(r"category=([a-z_]+)", message)
    if match:
        return match.group(1)
    if "did not invoke" in message:
        return "tool_not_invoked"
    if isinstance(error, OSError):
        return "io_error"
    return "invalid_response" if isinstance(error, ValueError) else "runtime_failure"


def _safe_line(value: str, limit: int) -> str:
    return " ".join(value.replace("\x00", "").split())[:limit]


def _prompt_target_keyboard(source: str, identifier: str) -> InlineKeyboardMarkup:
    prefix = f"exp:promptgo:{source}:{identifier}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Для Codex", callback_data=f"{prefix}:codex")],
        [InlineKeyboardButton(text="Для ChatGPT", callback_data=f"{prefix}:chatgpt")],
        [InlineKeyboardButton(text="Практическая инструкция", callback_data=f"{prefix}:instruction")],
    ])


def _export_item(
    source: str, identifier: str, telegram_id: int, repository: KnowledgeRepository,
    views: PendingLibraryViews,
) -> KnowledgeItem:
    if source == "lib":
        item = repository.get_knowledge(identifier, telegram_id)
        if item is None:
            raise LookupError("knowledge item expired")
        return item
    if source != "kn":
        raise ValueError("unsupported export source")
    token, candidate_id = identifier.split(":", 1)
    view = views.get(token, telegram_id)
    candidate = repository.get_temporary_candidate(view.job_id, candidate_id, telegram_id)
    if candidate is None:
        raise LookupError("temporary candidate expired")
    return KnowledgeItem(
        id=candidate.candidate_id, title=candidate.title, kind=candidate.kind,
        body=candidate.body, category="other", tags=(), video_id=candidate.video_id,
        video_title=candidate.video_title, video_url=candidate.video_url,
        video_start_sec=candidate.video_start_sec, video_end_sec=None,
        source_basis={"transcript": "speech", "frame": "frame", "both": "combined"}.get(
            candidate.source_basis, "combined"), confidence=candidate.confidence,
        needs_verification=candidate.needs_verification, created_at="", updated_at="", favourite=False,
    )


async def _run_export(
    callback: CallbackQuery, owner_id: int, pending: PendingExports, artifact,
    *, save_context: KnowledgeItem | None = None,
) -> None:
    token = pending.create(owner_id, artifact, save_context)
    preview = artifact.data.decode("utf-8", errors="replace")[:1800]
    text = f"Подготовлен файл {artifact.filename}. Предпросмотр:\n\n{preview}"
    rows = [[InlineKeyboardButton(text="Скачать файл", callback_data=f"exp:download:{token}")]]
    if save_context is not None:
        rows.append([InlineKeyboardButton(
            text="Сохранить промпт в библиотеку и скачать", callback_data=f"exp:save:{token}"
        )])
    rows.append([InlineKeyboardButton(text="Закрыть", callback_data=f"exp:cancel:{token}")])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    if callback.message:
        await callback.message.answer(text, reply_markup=markup)


async def _notify_export_error(callback: CallbackQuery, text: str) -> None:
    if callback.message:
        await callback.message.answer(text)
    else:
        await callback.answer(text, show_alert=True)


async def _generate_prompt_for_callback(
    callback: CallbackQuery, owner_id: int, item: KnowledgeItem, provider,
    pending: PendingExports, active: set[tuple[int, str]], *, target: str = "codex",
) -> None:
    key = (owner_id, item.id)
    if key in active:
        await callback.answer("Промпт для этого знания уже готовится.")
        return
    active.add(key)
    try:
        await callback.answer("Генерирую промпт…")
        if callback.message:
            await callback.message.answer("Генерирую промпт для Codex…" if target == "codex" else "Генерирую промпт…")
        artifact = await generate_prompt_export(provider, item, target)
        await _run_export(callback, owner_id, pending, artifact, save_context=item)
    except TimeoutError:
        logger.warning("prompt export timed out")
        await _notify_export_error(callback, "Codex не успел подготовить промпт. Попробуйте позже.")
    except ValueError:
        logger.warning("prompt export validation failed")
        await _notify_export_error(callback, "Ответ Codex не прошёл проверку. Попробуйте создать промпт ещё раз.")
    except RuntimeError:
        logger.warning("prompt export failed type=RuntimeError")
        await _notify_export_error(callback, "Не удалось выполнить запрос к Codex. Проверьте его доступность и авторизацию.")
    except OSError:
        logger.warning("prompt export failed type=OSError")
        await _notify_export_error(callback, "Не удалось подготовить файл из-за ошибки среды. Попробуйте позже.")
    except Exception as exc:  # noqa: BLE001 - return a safe user message for unexpected provider/API failures
        logger.warning("prompt export failed type=%s", type(exc).__name__)
        await _notify_export_error(callback, "Не удалось подготовить промпт. Попробуйте позже.")
    finally:
        active.discard(key)
