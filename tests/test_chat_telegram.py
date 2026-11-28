import asyncio
import importlib
import logging
import sys
from types import ModuleType, SimpleNamespace

from ai_knowledge_bot.ai import KnowledgeCandidate
from ai_knowledge_bot.chat import ChatRepository
from ai_knowledge_bot.config import Settings
from ai_knowledge_bot.db import Database
from ai_knowledge_bot.knowledge import KnowledgeRepository
from ai_knowledge_bot.queue import JobQueue


def _dispatcher(monkeypatch, db, rag_provider=None):
    class Filter:
        def __getattr__(self, name):
            return self

        def __eq__(self, other):
            return self

        def startswith(self, prefix):
            return self

    class Router:
        def __init__(self):
            self.message_handlers = []
            self.callback_handlers = []

        def message(self, *filters):
            return lambda function: self.message_handlers.append(function) or function

        def callback_query(self, *filters):
            return lambda function: self.callback_handlers.append(function) or function

    class Dispatcher:
        def __init__(self):
            self.router = None

        def include_router(self, router):
            self.router = router

    class Button:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class Markup:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    aiogram = ModuleType("aiogram")
    aiogram.Dispatcher = Dispatcher
    aiogram.Router = Router
    aiogram.F = Filter()
    filters = ModuleType("aiogram.filters")
    filters.Command = lambda *args: Filter()
    filters.CommandStart = lambda *args: Filter()
    types = ModuleType("aiogram.types")
    for name in ("BufferedInputFile", "CallbackQuery", "Message"):
        setattr(types, name, object)
    types.InlineKeyboardButton = Button
    types.InlineKeyboardMarkup = Markup
    types.KeyboardButton = Button
    types.ReplyKeyboardMarkup = Markup
    types.ReplyKeyboardRemove = lambda: "remove-reply-keyboard"
    exceptions = ModuleType("aiogram.exceptions")
    exceptions.TelegramAPIError = type("TelegramAPIError", (Exception,), {})
    exceptions.TelegramBadRequest = type("TelegramBadRequest", (exceptions.TelegramAPIError,), {})
    monkeypatch.setitem(sys.modules, "aiogram", aiogram)
    monkeypatch.setitem(sys.modules, "aiogram.filters", filters)
    monkeypatch.setitem(sys.modules, "aiogram.types", types)
    monkeypatch.setitem(sys.modules, "aiogram.exceptions", exceptions)
    monkeypatch.setitem(sys.modules, "yt_dlp", ModuleType("yt_dlp"))
    render = ModuleType("ai_knowledge_bot.render")
    render.split_text = lambda text, limit: [text]
    monkeypatch.setitem(sys.modules, "ai_knowledge_bot.render", render)
    sys.modules.pop("ai_knowledge_bot.telegram_app", None)
    app = importlib.import_module("ai_knowledge_bot.telegram_app")
    dispatcher = app.build_dispatcher(
        Settings(database_path=db.path, allowed_telegram_user_id="101"), db,
        JobQueue(db), object(), KnowledgeRepository(db), rag_provider=rag_provider,
    )
    return app, dispatcher.router


def test_topic_lifecycle_routes_messages_by_thread_and_keeps_owner_scoped_history(tmp_path, monkeypatch):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    class Bot:
        def __init__(self):
            self.calls = []

        async def create_forum_topic(self, **kwargs):
            self.calls.append(("create", kwargs))
            return SimpleNamespace(message_thread_id=9300)

        async def send_message(self, **kwargs):
            self.calls.append(("send", kwargs))

        async def edit_forum_topic(self, **kwargs):
            self.calls.append(("edit", kwargs))

        async def delete_forum_topic(self, **kwargs):
            self.calls.append(("delete", kwargs))

    bot = Bot()

    class CallbackMessage:
        def __init__(self, thread_id=None):
            self.message_thread_id = thread_id

        async def answer(self, text, **kwargs):
            pass

        async def edit_text(self, text, **kwargs):
            pass

    class Callback:
        from_user = SimpleNamespace(id=101)
        def __init__(self, data, thread_id=None):
            self.data = data
            self.message = CallbackMessage(thread_id)

        async def answer(self, *args, **kwargs):
            pass

    class IncomingMessage:
        chat = SimpleNamespace(id=101)

        def __init__(self, text, thread_id=None, *, user_id=101, forum_topic_created=None):
            self.text = text
            self.message_thread_id = thread_id
            self.from_user = SimpleNamespace(id=user_id) if user_id else None
            self.forum_topic_created = forum_topic_created

        async def answer(self, text, **kwargs):
            pass

    Callback.bot = bot
    IncomingMessage.bot = bot

    _app, router = _dispatcher(monkeypatch, db)
    callback = next(handler for handler in router.callback_handlers if handler.__name__ == "chat_callback")
    text_message = next(handler for handler in router.message_handlers if handler.__name__ == "text_message")
    topic_message = next(handler for handler in router.message_handlers if handler.__name__ == "topic_message")

    async def scenario():
        await callback(Callback("chat:new"))
        await text_message(IncomingMessage("Docker"))
        repository = ChatRepository(db)
        [session] = repository.list_sessions(101)
        assert session.thread_id == 9300
        assert ("create", {"chat_id": 101, "name": "Docker"}) in bot.calls

        calls_before_command = len(bot.calls)
        await topic_message(IncomingMessage("/start", thread_id=9300))
        assert repository.list_messages(session.id, 101) == ()
        assert len(bot.calls) == calls_before_command

        calls_before_message = len(bot.calls)
        await topic_message(IncomingMessage("first question", thread_id=9300))
        assert [message.content for message in repository.list_messages(session.id, 101)] == ["first question"]
        assert len(bot.calls) == calls_before_message

        await callback(Callback(f"chat:rename:{session.id}", thread_id=9300))
        await topic_message(IncomingMessage("Containers", thread_id=9300))
        assert repository.get_session(session.id, 101).title == "Containers"
        assert any(call[0] == "edit" and call[1]["name"] == "Containers" for call in bot.calls)

        await callback(Callback(f"chat:delete:{session.id}"))
        await callback(Callback(f"chat:delete_yes:{session.id}"))
        assert repository.get_session(session.id, 101) is None
        assert repository.list_messages(session.id, 101) == ()
        assert any(call[0] == "delete" and call[1]["message_thread_id"] == 9300 for call in bot.calls)

    asyncio.run(scenario())
    db.close()


def test_telegram_created_topic_is_linked_and_pending_title_renames_it_without_duplicate(monkeypatch, tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    _app, router = _dispatcher(monkeypatch, db)
    callback = next(handler for handler in router.callback_handlers if handler.__name__ == "chat_callback")
    topic_created = next(handler for handler in router.message_handlers if handler.__name__ == "topic_created")
    topic_message = next(handler for handler in router.message_handlers if handler.__name__ == "topic_message")
    repository = ChatRepository(db)

    class Bot:
        def __init__(self):
            self.calls = []

        async def create_forum_topic(self, **kwargs):
            self.calls.append(("create", kwargs))
            return SimpleNamespace(message_thread_id=9400)

        async def edit_forum_topic(self, **kwargs):
            self.calls.append(("edit", kwargs))

        async def send_message(self, **kwargs):
            self.calls.append(("send", kwargs))

    topic_bot = Bot()

    class UserMessage:
        chat = SimpleNamespace(id=101)

        def __init__(self, text, thread_id=None, *, user_id=101, event=None):
            self.text = text
            self.message_thread_id = thread_id
            self.from_user = SimpleNamespace(id=user_id) if user_id else None
            self.forum_topic_created = event

        async def answer(self, text, **kwargs):
            topic_bot.calls.append(("answer", {"text": text, **kwargs}))

    UserMessage.bot = topic_bot

    class CallbackMessage:
        async def answer(self, *args, **kwargs):
            pass

        async def edit_text(self, *args, **kwargs):
            pass

    class Callback:
        from_user = SimpleNamespace(id=101)
        message = CallbackMessage()
        data = "chat:new"

        async def answer(self, *args, **kwargs):
            pass

    async def scenario():
        await callback(Callback())

        event = SimpleNamespace(name="New Chat", is_name_implicit=True)
        await topic_created(UserMessage("", 9400, event=event))
        [initial] = repository.list_sessions(101)
        assert initial.thread_id == 9400

        await topic_message(UserMessage("Docker QA", 9400))
        [renamed] = repository.list_sessions(101)
        assert renamed.id == initial.id
        assert renamed.title == "Docker QA"
        assert not any(name == "create" for name, _ in topic_bot.calls)
        assert any(name == "edit" and args["name"] == "Docker QA" for name, args in topic_bot.calls)

        sends_before_message = len(topic_bot.calls)
        await topic_message(UserMessage("question one", 9400))
        assert [row.content for row in repository.list_messages(renamed.id, 101)] == ["question one"]
        assert len(topic_bot.calls) == sends_before_message

        await topic_created(UserMessage("", 9500, event=event))
        second = repository.get_session_by_topic(101, 9500, 101)
        assert second is None
        sends_before_message = len(topic_bot.calls)
        await topic_message(UserMessage("first Linux question", 9500))
        second = repository.get_session_by_topic(101, 9500, 101)
        assert second is not None
        assert [row.content for row in repository.list_messages(second.id, 101)] == ["first Linux question"]
        assert len(topic_bot.calls) == sends_before_message

        calls_before_service = len(topic_bot.calls)
        await topic_created(UserMessage("", 9600, user_id=None, event=event))
        assert len(topic_bot.calls) == calls_before_service
        assert len(repository.list_sessions(101)) == 2

    asyncio.run(scenario())
    db.close()


def test_topic_question_gets_grounded_answer_once_in_own_session_and_persists_sources(monkeypatch, tmp_path):
    from ai_knowledge_bot.ai import KnowledgeCandidate

    db = Database(tmp_path / "rag-topic.sqlite3")
    db.initialize()
    repo = KnowledgeRepository(db)
    queue = JobQueue(db)
    user_id = db.ensure_user(101)
    job_id = queue.enqueue(user_id, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Docker Compose background", "Use docker compose up -d and docker compose ps.",
        33, "transcript", "high", False,
    )])
    candidate = repo.list_temporary_candidates(job_id, 101)[0]
    item_id = repo.save_candidate(job_id, candidate.candidate_id, 101)
    class Provider:
        def __init__(self):
            self.calls = []

        async def answer_rag(self, prompt):
            self.calls.append(prompt)
            return {"answerable": True, "complete": True, "answer": "Запустите `docker compose up -d`.", "source_ids": [item_id], "web_source_urls": []}

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    topic_message = next(handler for handler in router.message_handlers if handler.__name__ == "topic_message")
    chats = ChatRepository(db)
    first_id = chats.create_session(101, "Docker", 9700)
    second_id = chats.create_session(101, "Linux", 9800)

    class Bot:
        def __init__(self): self.calls = []
        async def send_chat_action(self, **kwargs): self.calls.append(("typing", kwargs))
        async def send_message(self, **kwargs):
            self.calls.append(("send", kwargs))
            async def edit_text(text): self.calls.append(("edit", text))
            return SimpleNamespace(edit_text=edit_text)

    bot = Bot()
    class UserMessage:
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        def __init__(self, message_id, text, thread_id):
            self.message_id, self.text, self.message_thread_id = message_id, text, thread_id
            self.bot = bot
        async def answer(self, text, **kwargs): bot.calls.append(("answer", {"text": text, **kwargs}))

    async def scenario():
        question = UserMessage(777, "Как поднять контейнеры в фоне?", 9700)
        await topic_message(question)
        await topic_message(question)  # simulate retry of same Telegram update
        first_messages = chats.list_messages(first_id, 101)
        assert [message.role for message in first_messages] == ["user", "assistant"]
        assert "youtube.com/watch?v=dQw4w9WgXcQ&t=33s" in first_messages[-1].content
        [source] = db.connection.execute(
            "SELECT knowledge_item_id,source_url_snapshot FROM chat_message_sources WHERE message_id=?",
            (first_messages[-1].id,),
        ).fetchall()
        assert source["knowledge_item_id"] == item_id
        assert source["source_url_snapshot"].endswith("t=33s")
        assert chats.list_messages(second_id, 101) == ()
        assert len(provider.calls) == 1
        assert len([call for call in bot.calls if call[0] == "send"]) == 1

    asyncio.run(scenario())
    db.close()


def test_unknown_question_is_saved_without_calling_provider_or_inventing_sources(monkeypatch, tmp_path):
    db = Database(tmp_path / "rag-empty.sqlite3")
    db.initialize()
    class Provider:
        def __init__(self): self.calls = 0
        async def answer_rag(self, _prompt): self.calls += 1
        async def search_web(self, _query): self.calls += 1; return ()
    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    topic_message = next(handler for handler in router.message_handlers if handler.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "PostgreSQL", 9900)
    class Bot:
        def __init__(self): self.calls = []
        async def send_message(self, **kwargs): self.calls.append(kwargs)
    bot = Bot()
    class UserMessage:
        message_id = 888
        text = "How to configure PostgreSQL logical replication?"
        message_thread_id = 9900
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        def __init__(self): self.bot = bot

    asyncio.run(topic_message(UserMessage()))
    messages = chats.list_messages(session_id, 101)
    assert [message.role for message in messages] == ["user", "assistant"]
    assert "нет подходящих материалов" in messages[-1].content
    assert provider.calls == 1
    assert "Источники:" not in messages[-1].content
    assert bot.calls[0]["message_thread_id"] == 9900
    db.close()


def test_knowledge_card_can_verify_and_reuse_saved_report(monkeypatch, tmp_path):
    db = Database(tmp_path / "verify-ui.sqlite3")
    db.initialize()
    repository = KnowledgeRepository(db)
    user_id = db.ensure_user(101)
    job_id = JobQueue(db).enqueue(
        user_id, "abcdefghijk", "https://www.youtube.com/watch?v=abcdefghijk", "quick",
    )
    repository.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        kind="command", title="Docker Compose background", body="docker compose up -d",
        video_start_sec=10, source_basis="transcript", confidence="high", needs_verification=False,
    )])
    candidate = repository.list_temporary_candidates(job_id, 101)[0]
    item_id = repository.save_candidate(job_id, candidate.candidate_id, 101)

    related_ids = []
    for video_id, title, body in (
        ("bcdefghijkl", "Docker Compose Dockerfile Python dependencies", "Build Dockerfile and run Docker Compose for Python"),
        ("cdefghijklm", "Docker Compose Dockerfile Python entrypoint", "Configure Python Dockerfile for Docker Compose"),
    ):
        related_job = JobQueue(db).enqueue(
            user_id, video_id, f"https://www.youtube.com/watch?v={video_id}", "quick",
        )
        repository.save_temporary_analysis(related_job, 101, [KnowledgeCandidate(
            kind="instruction", title=title, body=body, video_start_sec=20,
            source_basis="transcript", confidence="high", needs_verification=False,
        )])
        related_candidate = repository.list_temporary_candidates(related_job, 101)[0]
        related_ids.append(repository.save_candidate(related_job, related_candidate.candidate_id, 101))
    main_item = repository.get_knowledge(item_id, 101)
    assert len(repository.find_related_knowledge(item_id, 101, main_item.title, main_item.body)) == 2

    class Provider:
        def __init__(self):
            self.search_calls = 0
            self.verify_calls = 0
            self.prompts = []
            self.fail_verification = False

        async def search_web(self, _query):
            self.search_calls += 1
            return ({"url": "https://docs.docker.com/reference/cli/docker/compose/up/",
                     "title": "Docker Compose up", "content": "The detached mode runs containers in background.",
                     "source_type": "third_party"},)

        async def verify_knowledge(self, _prompt):
            self.verify_calls += 1
            self.prompts.append(_prompt)
            if self.fail_verification:
                raise AttributeError("simulated malformed provider result")
            return {
                "product": "Docker Compose", "version": "unknown", "status": "confirmed", "partial": False,
                "explanation": "Команда подтверждается официальной документацией.",
                "claims": [{"claim": "docker compose up -d запускает сервисы в фоне", "status": "confirmed",
                            "explanation": "Подтверждено документацией.",
                            "source_urls": ["https://docs.docker.com/reference/cli/docker/compose/up/"],
                            "evidence": "detached mode runs containers in background"}],
                "conflicts": [{
                    "knowledge_id": related_ids[0], "relation": "alternatives",
                    "explanation": "Связанная запись описывает другой допустимый способ.",
                    "source_urls": ["https://docs.docker.com/reference/cli/docker/compose/up/"],
                    "evidence": "detached mode runs containers in background",
                }],
            }

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(h for h in router.callback_handlers if h.__name__ == "library_callback")

    class CallbackMessage:
        def __init__(self): self.edits = []
        async def edit_text(self, text, **kwargs): self.edits.append((text, kwargs))
        async def answer(self, text, **kwargs): self.edits.append((text, kwargs))

    class Callback:
        from_user = SimpleNamespace(id=101)
        def __init__(self, data): self.data, self.message, self.answers = data, CallbackMessage(), []
        async def answer(self, *args, **kwargs): self.answers.append((args, kwargs))

    async def scenario():
        first = Callback(f"lib:verify:{item_id}")
        await handler(first)
        assert provider.search_calls == provider.verify_calls == 1
        assert "Подтверждено" in first.message.edits[-1][0]
        assert "docs.docker.com" in first.message.edits[-1][0]
        assert "допустимые альтернативы" in first.message.edits[-1][0]
        saved = repository.get_current_verification(item_id, 101)
        assert saved.status == "confirmed"
        assert saved.conflicts[0]["knowledge_id"] == related_ids[0]
        assert all(related_id in provider.prompts[0] for related_id in related_ids)

        cached = Callback(f"lib:verify:{item_id}")
        await handler(cached)
        assert provider.search_calls == provider.verify_calls == 1

        card = Callback(f"lib:item:{item_id}")
        await handler(card)
        assert "Проверка: подтверждено" in card.message.edits[-1][0]
        assert any(getattr(button, "callback_data", None) == f"lib:verify:{item_id}"
                   for row in card.message.edits[-1][1]["reply_markup"].inline_keyboard for button in row)

        forced = Callback(f"lib:verify_force:{item_id}")
        await handler(forced)
        assert provider.search_calls == provider.verify_calls == 2

        count_before_failure = db.connection.execute(
            "SELECT count(*) FROM knowledge_verifications WHERE knowledge_item_id=?", (item_id,),
        ).fetchone()[0]
        provider.fail_verification = True
        failed = Callback(f"lib:verify_force:{item_id}")
        await handler(failed)
        assert "Не удалось завершить проверку" in failed.message.edits[-1][0]
        assert repository.get_current_verification(item_id, 101).status == "confirmed"
        assert db.connection.execute(
            "SELECT count(*) FROM knowledge_verifications WHERE knowledge_item_id=?", (item_id,),
        ).fetchone()[0] == count_before_failure

    asyncio.run(scenario())
    db.close()


def test_callback_edit_handles_unchanged_and_falls_back_for_other_telegram_errors(monkeypatch, tmp_path):
    db = Database(tmp_path / "callback-edit.sqlite3")
    db.initialize()
    app, _router = _dispatcher(monkeypatch, db)
    from aiogram.exceptions import TelegramAPIError, TelegramBadRequest

    class CallbackMessage:
        document = None
        def __init__(self, error): self.error, self.answers = error, []
        async def edit_text(self, *_args, **_kwargs): raise self.error
        async def answer(self, text, **kwargs): self.answers.append((text, kwargs))

    class Callback:
        def __init__(self, message): self.message = message

    unchanged = CallbackMessage(TelegramBadRequest("Bad Request: message is not modified"))
    asyncio.run(app._show_callback_message(Callback(unchanged), "same", None))
    assert unchanged.answers == []

    stale = CallbackMessage(TelegramBadRequest("Bad Request: message can't be edited"))
    asyncio.run(app._show_callback_message(Callback(stale), "final report", "controls"))
    assert stale.answers == [("final report", {"reply_markup": "controls"})]

    network_failure = CallbackMessage(TelegramAPIError("network unavailable"))
    asyncio.run(app._show_callback_message(Callback(network_failure), "final report", None))
    assert network_failure.answers == [("final report", {"reply_markup": None})]
    db.close()


def test_auto_mode_searches_only_when_library_answer_is_incomplete_and_saves_web_source(monkeypatch, tmp_path):
    db = Database(tmp_path / "hybrid-telegram.sqlite3")
    db.initialize()
    repo = KnowledgeRepository(db)
    job_queue = JobQueue(db)
    user_id = db.ensure_user(101)
    job_id = job_queue.enqueue(user_id, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Запуск Compose в фоне", "Используйте docker compose up -d.", 33, "transcript", "high", False,
    )])
    item_id = repo.save_candidate(job_id, repo.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)
    web_url = "https://docs.docker.com/reference/cli/docker/compose/ps/"

    class Provider:
        def __init__(self): self.answer_calls = []; self.search_calls = []
        async def answer_rag(self, prompt):
            self.answer_calls.append(prompt)
            if len(self.answer_calls) == 1:
                return {"answerable": False, "complete": True, "answer": "",
                        "source_ids": [], "web_source_urls": []}
            return {"answerable": True, "complete": True, "answer": "Проверьте контейнеры командой docker compose ps.",
                    "source_ids": [item_id], "web_source_urls": [web_url]}
        async def search_web(self, query):
            self.search_calls.append(query)
            return ({"url": web_url, "title": "docker compose ps", "content": "List containers.",
                     "source_type": "official"},)

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Docker", 9911)
    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): pass
    class Message:
        message_id = 994
        text = "Как запустить Compose в фоне и проверить контейнеры?"
        message_thread_id = 9911
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [saved_answer] = [message for message in chats.list_messages(session_id, 101) if message.role == "assistant"]
    assert provider.search_calls == [Message.text]
    assert len(provider.answer_calls) == 2
    assert web_url in saved_answer.content
    source = db.connection.execute(
        "SELECT publisher_type FROM chat_message_web_sources WHERE message_id=?", (saved_answer.id,),
    ).fetchone()
    assert source["publisher_type"] == "official"
    db.close()


def test_auto_mode_searches_uncovered_verification_part_even_if_model_marks_answer_complete(monkeypatch, tmp_path):
    db = Database(tmp_path / "hybrid-verification.sqlite3")
    db.initialize()
    repo = KnowledgeRepository(db)
    queue = JobQueue(db)
    user_id = db.ensure_user(101)
    job_id = queue.enqueue(user_id, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Запуск Compose в фоне", "Запустите docker compose up -d для фонового старта сервисов.",
        33, "transcript", "high", False,
    )])
    item_id = repo.save_candidate(job_id, repo.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)
    web_url = "https://docs.docker.com/reference/cli/docker/compose/ps/"

    class Provider:
        def __init__(self): self.answer_calls = 0; self.search_calls = []
        async def answer_rag(self, _prompt):
            self.answer_calls += 1
            if self.answer_calls == 2:
                return {"answerable": True, "complete": True,
                        "answer": "Запустите Compose в фоне, затем проверьте контейнеры через docker compose ps.",
                        "source_ids": [item_id], "web_source_urls": [web_url]}
            return {"answerable": True, "complete": True, "answer": "Запуск: docker compose up -d.",
                    "source_ids": [item_id], "web_source_urls": []}
        async def search_web(self, query):
            self.search_calls.append(query)
            return ({"url": web_url, "title": "Compose ps", "content": "List containers.",
                     "source_type": "official"},)

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Docker", 9913)
    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): pass
    class Message:
        message_id = 996
        text = "Как запустить Docker Compose в фоне и проверить состояние всех контейнеров?"
        message_thread_id = 9913
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [saved_answer] = [message for message in chats.list_messages(session_id, 101) if message.role == "assistant"]
    assert provider.search_calls == [Message.text]
    assert provider.answer_calls == 2
    assert web_url in saved_answer.content
    db.close()


def test_auto_mode_rechecks_a_saved_outdated_knowledge_report(monkeypatch, tmp_path):
    from ai_knowledge_bot.verification import VerificationReport, content_fingerprint

    db = Database(tmp_path / "hybrid-outdated.sqlite3")
    db.initialize()
    repo = KnowledgeRepository(db)
    queue = JobQueue(db)
    user_id = db.ensure_user(101)
    job_id = queue.enqueue(user_id, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Запуск Compose в фоне", "Запустите docker compose up -d.",
        33, "transcript", "high", False,
    )])
    item_id = repo.save_candidate(job_id, repo.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)
    item = repo.get_knowledge(item_id, 101)
    repo.save_verification(item_id, 101, content_fingerprint(item), VerificationReport(
        "Docker Compose", "unknown", "outdated", False, "Сохранённое описание не совпадает с документацией.",
        (), (), ({"url": "https://docs.docker.com/reference/cli/docker/compose/up/",
                  "title": "Docker docs", "content": "detached mode", "source_type": "official"},),
    ))
    web_url = "https://docs.docker.com/reference/cli/docker/compose/ps/"

    class Provider:
        def __init__(self): self.answer_calls = 0; self.search_calls = []
        async def answer_rag(self, _prompt):
            self.answer_calls += 1
            if self.answer_calls == 2:
                return {"answerable": True, "complete": True, "answer": "Команда подтверждена документацией.",
                        "source_ids": [item_id], "web_source_urls": [web_url]}
            return {"answerable": True, "complete": True, "answer": "Локальный ответ без свежей сверки.",
                    "source_ids": [item_id], "web_source_urls": []}
        async def search_web(self, query):
            self.search_calls.append(query)
            return ({"url": web_url, "title": "Compose ps", "content": "List containers.",
                     "source_type": "official"},)

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Docker", 9917)
    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): pass
    class Message:
        message_id = 997
        text = "Как запустить Docker Compose в фоне?"
        message_thread_id = 9917
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [answer] = [message for message in chats.list_messages(session_id, 101) if message.role == "assistant"]
    assert provider.answer_calls == 2
    assert len(provider.search_calls) == 1
    assert web_url in answer.content
    assert "Сохранённая проверка актуальности" in answer.content
    db.close()


def test_auto_mode_skips_web_when_saved_sources_cover_launch_and_status(monkeypatch, tmp_path):
    db = Database(tmp_path / "hybrid-covered.sqlite3")
    db.initialize()
    repo = KnowledgeRepository(db)
    queue = JobQueue(db)
    user_id = db.ensure_user(101)
    job_id = queue.enqueue(user_id, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Запуск и проверка Compose", "docker compose up -d; проверьте состояние через docker compose ps -a.",
        33, "transcript", "high", False,
    )])
    item_id = repo.save_candidate(job_id, repo.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)

    class Provider:
        async def answer_rag(self, _prompt):
            return {"answerable": True, "complete": True, "answer": "Запустите `docker compose up -d`; проверьте через `docker compose ps -a`.",
                    "source_ids": [item_id], "web_source_urls": []}
        async def search_web(self, _query): raise AssertionError("complete library answer should not search")

    _app, router = _dispatcher(monkeypatch, db, Provider())
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Docker", 9915)
    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): return None
    class Message:
        message_id = 998
        text = "Как запустить Docker Compose в фоне и проверить состояние всех контейнеров?"
        message_thread_id = 9915
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [answer] = [item for item in chats.list_messages(session_id, 101) if item.role == "assistant"]
    assert "docker compose ps -a" in answer.content
    db.close()


def test_auto_mode_searches_web_for_git_worktree_when_library_is_empty(monkeypatch, tmp_path):
    db = Database(tmp_path / "hybrid-git-worktree.sqlite3")
    db.initialize()
    url = "https://git-scm.com/docs/git-worktree"

    class Provider:
        def __init__(self): self.search_calls = []; self.answer_calls = []
        async def search_web(self, query):
            self.search_calls.append(query)
            return ({"url": url, "title": "git-worktree Documentation",
                     "content": "Create a working tree linked to the current repository.",
                     "source_type": "official"},)
        async def answer_rag(self, prompt):
            self.answer_calls.append(prompt)
            return {"answerable": True, "complete": True, "answer": "git worktree позволяет работать с несколькими деревьями.",
                    "source_ids": [], "web_source_urls": [url]}

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Git", 9914)
    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): pass
    class Message:
        message_id = 997
        text = "Как использовать git worktree для работы с несколькими ветками?"
        message_thread_id = 9914
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [saved_answer] = [message for message in chats.list_messages(session_id, 101) if message.role == "assistant"]
    assert provider.search_calls == [Message.text]
    assert len(provider.answer_calls) == 1
    assert url in saved_answer.content
    db.close()


def test_auto_web_search_failure_is_logged_and_saves_honest_fallback(monkeypatch, tmp_path, caplog):
    db = Database(tmp_path / "hybrid-web-error.sqlite3")
    db.initialize()

    class Provider:
        async def search_web(self, _query): raise TimeoutError("network timeout")
        async def answer_rag(self, _prompt): raise AssertionError("no sources exist to answer from")

    caplog.set_level(logging.INFO, logger="ai_knowledge_bot.telegram_app")
    _app, router = _dispatcher(monkeypatch, db, Provider())
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Git", 9928)

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs):
            async def edit_text(_text): pass
            return SimpleNamespace(edit_text=edit_text)

    class Message:
        message_id = 1213
        text = "Как применять git worktree?"
        message_thread_id = 9928
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [answer] = [item for item in chats.list_messages(session_id, 101) if item.role == "assistant"]
    assert "веб-поиск сейчас недоступен" in answer.content.lower()
    assert "web_search_started" in caplog.text
    assert "web_search_complete" in caplog.text and "status=failed" in caplog.text
    assert "network timeout" not in caplog.text
    db.close()


def test_followup_uses_current_chat_memory_for_web_search_and_answer(monkeypatch, tmp_path):
    db = Database(tmp_path / "conversation-followup.sqlite3")
    db.initialize()
    url = "https://git-scm.com/docs/git-worktree"

    class Provider:
        def __init__(self): self.search_queries = []; self.prompts = []
        async def search_web(self, query):
            self.search_queries.append(query)
            return ({"url": url, "title": "git-worktree Documentation",
                     "content": "git worktree remove removes a working tree.", "source_type": "official"},)
        async def answer_rag(self, prompt):
            self.prompts.append(prompt)
            return {"answerable": True, "complete": True,
                    "answer": "Используйте git worktree remove для удаления рабочего каталога.",
                    "source_ids": [], "web_source_urls": [url]}

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Git", 9920)
    chats.add_message(session_id, 101, "user", "Как использовать git worktree для работы с несколькими ветками?")
    chats.add_message(session_id, 101, "assistant", "Worktree создаёт отдельный рабочий каталог для ветки.")

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs):
            async def edit_text(_text): pass
            return SimpleNamespace(edit_text=edit_text)

    class Message:
        message_id = 1100
        text = "А как удалить один из них?"
        message_thread_id = 9920
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [answer] = [item for item in chats.list_messages(session_id, 101) if item.role == "assistant"][-1:]
    assert len(provider.search_queries) == 1
    assert "git worktree" in provider.search_queries[0].lower()
    assert "remove" in provider.search_queries[0].lower()
    assert "А как удалить один из них?" in provider.prompts[0]
    assert "Как использовать git worktree" in provider.prompts[0]
    assert "удаления рабочего каталога" in answer.content
    assert url in answer.content
    db.close()


def test_new_chat_ambiguous_followup_asks_without_using_another_chat_context(monkeypatch, tmp_path):
    db = Database(tmp_path / "conversation-isolation.sqlite3")
    db.initialize()

    class Provider:
        async def answer_rag(self, _prompt): raise AssertionError("ambiguous follow-up must clarify")
        async def search_web(self, _query): raise AssertionError("ambiguous follow-up must not search")

    _app, router = _dispatcher(monkeypatch, db, Provider())
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    previous_chat = chats.create_session(101, "Git", 9921)
    chats.add_message(previous_chat, 101, "user", "Как использовать git worktree?")
    current_chat = chats.create_session(101, "Новый чат", 9922)
    sent = []

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): sent.append(kwargs)

    class Message:
        message_id = 1101
        text = "А как его удалить?"
        message_thread_id = 9922
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [answer] = [item for item in chats.list_messages(current_chat, 101) if item.role == "assistant"]
    assert "уточни" in answer.content.lower()
    assert "уточни" in sent[0]["text"].lower()
    assert chats.list_messages(previous_chat, 101)[0].content == "Как использовать git worktree?"
    db.close()


def test_contextual_followup_uses_fts_and_does_not_repeat_web_search(monkeypatch, tmp_path):
    db = Database(tmp_path / "conversation-fts.sqlite3")
    db.initialize()
    owner = db.ensure_user(101)
    job_id = JobQueue(db).enqueue(owner, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repository = KnowledgeRepository(db)
    repository.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Список Git worktree", "Чтобы вывести список рабочих деревьев Git, выполните git worktree list.",
        90, "transcript", "high", False,
    )])
    item_id = repository.save_candidate(job_id, repository.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)

    class Provider:
        def __init__(self): self.prompts = []
        async def answer_rag(self, prompt):
            self.prompts.append(prompt)
            return {"answerable": True, "complete": True, "answer": "Выполните git worktree list.",
                    "source_ids": [item_id], "web_source_urls": []}
        async def search_web(self, _query): raise AssertionError("complete saved source needs no new search")

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Git", 9923)
    chats.add_message(session_id, 101, "user", "Как использовать git worktree для работы с несколькими ветками?")
    chats.add_message(session_id, 101, "assistant", "Отдельный worktree позволяет открыть другую ветку рядом.")

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs):
            async def edit_text(_text): pass
            return SimpleNamespace(edit_text=edit_text)

    class Message:
        message_id = 1102
        text = "А как посмотреть их список?"
        message_thread_id = 9923
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    assert len(provider.prompts) == 1
    assert "Список Git worktree" in provider.prompts[0]
    assert "Как использовать git worktree" in provider.prompts[0]
    [answer] = [item for item in chats.list_messages(session_id, 101) if item.role == "assistant"][-1:]
    assert "git worktree list" in answer.content
    assert "youtube.com/watch?v=dQw4w9WgXcQ&t=90s" in answer.content
    db.close()


def test_library_note_followups_reuse_owner_checked_source_for_two_turns(monkeypatch, tmp_path):
    db = Database(tmp_path / "note-followups.sqlite3")
    db.initialize()
    owner = db.ensure_user(101)
    repo = KnowledgeRepository(db)
    job_id = JobQueue(db).enqueue(owner, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "tip", "Что написать в сообщении коммита",
        "При добавлении новой функции опишите, что она делает. Исправление ошибки описывайте отдельно, "
        "а рефакторинг оформляйте отдельным коммитом.",
        202, "transcript", "high", False,
    )])
    item_id = repo.save_candidate(job_id, repo.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)

    class Provider:
        def __init__(self): self.prompts = []; self.search_calls = 0; self.answer_calls = 0
        async def answer_rag(self, prompt):
            self.prompts.append(prompt)
            self.answer_calls += 1
            if self.answer_calls == 2:
                return {"answerable": False, "complete": False, "answer": "", "source_ids": [], "web_source_urls": []}
            return {
                "answerable": True, "complete": True,
                "answer": "Вторая рекомендация: опишите, что делает новая функция. "
                          "Пример, составленный ботом: `Добавить проверку формата входных данных`.",
                "source_ids": [item_id], "web_source_urls": [],
            }
        async def search_web(self, _query):
            self.search_calls += 1
            raise AssertionError("library-only follow-ups must not use web search")

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Коммиты", 9926)
    assert chats.set_rag_mode(session_id, 101, "library")
    isolated_session = chats.create_session(101, "Другой чат", 9927)
    chats.add_assistant_message(
        isolated_session, 101, "Другая тема", ((repo.get_knowledge(item_id, 101), "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=202s"),),
    )
    assert chats.list_latest_assistant_knowledge_sources(session_id, 101) == ()

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs):
            async def edit_text(_text): pass
            return SimpleNamespace(edit_text=edit_text)

    bot = Bot()

    async def send(active_handler, message_id, text):
        class Message:
            message_thread_id = 9926
            chat = SimpleNamespace(id=101)
            from_user = SimpleNamespace(id=101)
            def __init__(self):
                self.message_id, self.text, self.bot = message_id, text, bot
        await active_handler(Message())

    async def scenario():
        await send(handler, 7001, "Найди в моей библиотеке знание «Что написать в сообщении коммита» и перечисли советы.")
        await send(handler, 7002, "А можешь подробнее объяснить второй совет из этой заметки и привести пример хорошего сообщения коммита?")

    asyncio.run(scenario())
    messages = chats.list_messages(session_id, 101)
    answers = [item for item in messages if item.role == "assistant"]
    assert len(answers) == 2
    assert "youtube.com/watch?v=dQw4w9WgXcQ&t=202s" in answers[0].content
    assert "недостаточно данных" in answers[1].content.lower()
    assert len(provider.prompts) == 2
    assert "При добавлении новой функции" in provider.prompts[1]
    assert "второй совет" in provider.prompts[1].lower()
    assert provider.search_calls == 0
    assert all(chats.list_latest_assistant_knowledge_sources(session_id, 101))
    db_path = db.path
    db.close()
    reopened = Database(db_path)
    reopened.initialize()
    reopened_chats = ChatRepository(reopened)
    assert reopened_chats.list_latest_assistant_knowledge_sources(session_id, 101)[0][0] == item_id
    _app, reopened_router = _dispatcher(monkeypatch, reopened, provider)
    reopened_handler = next(item for item in reopened_router.message_handlers if item.__name__ == "topic_message")
    asyncio.run(send(reopened_handler, 7003, "А можешь пояснить второй совет из этой заметки ещё раз?"))
    reopened_messages = reopened_chats.list_messages(session_id, 101)
    final_answer = [item for item in reopened_messages if item.role == "assistant"][-1]
    assert "youtube.com/watch?v=dQw4w9WgXcQ&t=202s" in final_answer.content
    assert "При добавлении новой функции" in provider.prompts[-1]
    assert provider.search_calls == 0
    reopened.close()


def test_auto_searches_when_topical_library_match_lacks_requested_command(monkeypatch, tmp_path):
    db = Database(tmp_path / "contextual-coverage.sqlite3")
    db.initialize()
    owner = db.ensure_user(101)
    job_id = JobQueue(db).enqueue(owner, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repository = KnowledgeRepository(db)
    repository.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "instruction", "Основы Git worktree", "Рабочие деревья позволяют держать несколько каталогов одного репозитория.",
        90, "transcript", "high", False,
    )])
    item_id = repository.save_candidate(job_id, repository.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)
    url = "https://git-scm.com/docs/git-worktree"

    class Provider:
        def __init__(self): self.prompts = []; self.queries = []
        async def answer_rag(self, prompt):
            self.prompts.append(prompt)
            if len(self.prompts) == 1:
                return {"answerable": True, "complete": True, "answer": "Worktree list shows the directories.",
                        "source_ids": [item_id], "web_source_urls": []}
            return {"answerable": True, "complete": True, "answer": "Выполните git worktree list.",
                    "source_ids": [], "web_source_urls": [url]}
        async def search_web(self, query):
            self.queries.append(query)
            return ({"url": url, "title": "git-worktree Documentation", "content": "git worktree list",
                     "source_type": "official"},)

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Git", 9925)
    chats.add_message(session_id, 101, "user", "Как использовать git worktree?")
    chats.add_message(session_id, 101, "assistant", "Он создаёт связанные рабочие каталоги.")

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): return None

    class Message:
        message_id = 1215
        text = "А как посмотреть их список?"
        message_thread_id = 9925
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    assert provider.queries == ["git worktree list"]
    assert len(provider.prompts) == 2
    assert url in chats.list_messages(session_id, 101)[-1].content
    db.close()


def test_auto_followup_after_reopen_uses_session_context_and_hybrid_sources(monkeypatch, tmp_path, caplog):
    path = tmp_path / "context-reopen.sqlite3"
    db = Database(path)
    db.initialize()
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Git worktree", 9930)
    chats.add_message(session_id, 101, "user", "Как использовать git worktree для нескольких веток?")
    chats.add_message(
        session_id, 101, "assistant",
        "Рабочие каталоги связаны с одним репозиторием. Источник: https://git-scm.com/docs/git-worktree",
    )
    db.close()

    db = Database(path)
    db.initialize()
    chats = ChatRepository(db)
    url = "https://git-scm.com/docs/git-worktree"

    class Provider:
        def __init__(self): self.queries = []; self.prompts = []
        async def search_web(self, query):
            self.queries.append(query)
            return ({"url": url, "title": "git-worktree Documentation",
                     "content": "git worktree list; git worktree remove <worktree>",
                     "source_type": "official"},)
        async def answer_rag(self, prompt):
            self.prompts.append(prompt)
            return {"answerable": True, "complete": True,
                    "answer": "Список: git worktree list. Удаление: git worktree remove <path>.",
                    "source_ids": [], "web_source_urls": [url]}

    provider = Provider()
    caplog.set_level(logging.INFO, logger="ai_knowledge_bot.telegram_app")
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs):
            async def edit_text(_text): pass
            return SimpleNamespace(edit_text=edit_text)

    class Message:
        message_id = 1214
        text = "А как удалить один из них?"
        message_thread_id = 9930
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    assert provider.queries == ["git worktree remove path uncommitted changes"]
    assert "Как использовать git worktree" in provider.prompts[0]
    assert "ВОПРОС ПОЛЬЗОВАТЕЛЯ:\nА как удалить один из них?" in provider.prompts[0]
    [answer] = [item for item in chats.list_messages(session_id, 101) if item.role == "assistant"][-1:]
    assert "git worktree remove <path>" in answer.content
    assert url in answer.content
    events = caplog.text
    assert "conversation_context_resolved" in events
    assert "topic_anchor=git worktree" in events
    assert "web_search_started" in events and "web_search_complete" in events
    assert "А как удалить один из них?" not in events
    db.close()


def test_long_conversation_summary_is_saved_without_deleting_original_messages(monkeypatch, tmp_path):
    path = tmp_path / "conversation-summary.sqlite3"
    db = Database(path)
    db.initialize()
    summary_text = "Тема: Git worktree. Пользователь уточняет безопасное удаление рабочего каталога."
    url = "https://git-scm.com/docs/git-worktree"

    class Provider:
        def __init__(self): self.summary_batches = []; self.search_queries = []
        async def summarize_conversation(self, old_summary, messages):
            self.summary_batches.append((old_summary, messages))
            return summary_text
        async def search_web(self, query):
            self.search_queries.append(query)
            return ({"url": url, "title": "git-worktree Documentation", "content": "Use git worktree remove.",
                     "source_type": "official"},)
        async def answer_rag(self, _prompt):
            return {"answerable": True, "complete": True, "answer": "Используйте git worktree remove.",
                    "source_ids": [], "web_source_urls": [url]}

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Git", 9924)
    for index in range(15):
        role = "user" if index % 2 == 0 else "assistant"
        content = "Как работать с git worktree?" if index == 0 else f"Ранее обсуждённый шаг {index}."
        chats.add_message(session_id, 101, role, content)

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs):
            async def edit_text(_text): pass
            return SimpleNamespace(edit_text=edit_text)

    class Message:
        message_id = 1103
        text = "А как его удалить?"
        message_thread_id = 9924
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [memory_batch] = provider.summary_batches
    saved = chats.get_conversation_memory(session_id, 101)
    assert memory_batch[0] == ""
    assert len(memory_batch[1]) == 8
    assert saved.summary == summary_text
    assert saved.summarized_through_message_id == memory_batch[1][-1].id
    assert len(chats.list_messages(session_id, 101, limit=100)) == 17
    assert "git worktree" in provider.search_queries[0].lower()
    db.close()
    db = Database(path)
    db.initialize()
    assert ChatRepository(db).get_conversation_memory(session_id, 101).summary == summary_text
    assert len(ChatRepository(db).list_messages(session_id, 101, limit=100)) == 17
    db.close()


def test_library_mode_never_calls_web_search_when_library_has_no_match(monkeypatch, tmp_path):
    db = Database(tmp_path / "library-only.sqlite3")
    db.initialize()
    class Provider:
        async def search_web(self, _query): raise AssertionError("network search must stay disabled")
    _app, router = _dispatcher(monkeypatch, db, Provider())
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "PostgreSQL", 9912)
    assert chats.set_rag_mode(session_id, 101, "library")
    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): pass
    class Message:
        message_id = 995
        text = "How to configure PostgreSQL replication?"
        message_thread_id = 9912
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()
    asyncio.run(handler(Message()))
    [answer] = [item for item in chats.list_messages(session_id, 101) if item.role == "assistant"]
    assert "нет подходящих знаний" in answer.content
    assert db.connection.execute("SELECT count(*) FROM chat_message_web_sources").fetchone()[0] == 0
    db.close()


def test_codex_failure_keeps_question_but_never_saves_partial_answer(monkeypatch, tmp_path):
    db = Database(tmp_path / "rag-error.sqlite3")
    db.initialize()
    owner = db.ensure_user(101)
    job_id = JobQueue(db).enqueue(owner, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo = KnowledgeRepository(db)
    from ai_knowledge_bot.ai import KnowledgeCandidate
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Docker Compose", "docker compose up -d", 10, "transcript", "high", False,
    )])
    candidate = repo.list_temporary_candidates(job_id, 101)[0]
    repo.save_candidate(job_id, candidate.candidate_id, 101)
    class Provider:
        async def answer_rag(self, _prompt): raise TimeoutError("private detail")
    _app, router = _dispatcher(monkeypatch, db, Provider())
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Docker", 9910)
    class Bot:
        def __init__(self): self.calls = []
        async def send_chat_action(self, **kwargs): self.calls.append(("typing", kwargs))
        async def send_message(self, **kwargs):
            self.calls.append(("send", kwargs))
            async def edit_text(text): self.calls.append(("edit", {"text": text}))
            return SimpleNamespace(edit_text=edit_text)
    bot = Bot()
    class UserMessage:
        message_id = 889
        text = "How do I run Docker?"
        message_thread_id = 9910
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        def __init__(self): self.bot = bot
    asyncio.run(handler(UserMessage()))
    rows = chats.list_messages(session_id, 101)
    assert [row.role for row in rows] == ["user"]
    [error] = [value for kind, value in bot.calls if kind == "edit"]
    assert "private detail" not in error["text"]
    assert "подготовить ответ сейчас" in error["text"].lower()
    db.close()


def test_more_menu_keeps_rare_actions_out_of_main_keyboard(monkeypatch, tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    app, _router = _dispatcher(monkeypatch, db)
    rows = app._more_keyboard().inline_keyboard
    assert [[button.callback_data for button in row] for row in rows] == [
        ["more:queue"], ["more:cancel"], ["more:help"], ["more:back"],
    ]
    db.close()


def test_start_in_general_removes_legacy_keyboard_without_creating_topic(tmp_path, monkeypatch):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    _app, router = _dispatcher(monkeypatch, db)
    start = next(handler for handler in router.message_handlers if handler.__name__ == "start")
    topic_message = next(handler for handler in router.message_handlers if handler.__name__ == "topic_message")

    class SentMessage:
        async def edit_reply_markup(self, *, reply_markup):
            self.inline_markup = reply_markup

    class Bot:
        def __init__(self):
            self.calls = []

        async def send_message(self, **kwargs):
            self.calls.append(kwargs)
            self.sent = SentMessage()
            return self.sent

    bot = Bot()

    class Message:
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        message_thread_id = None
        text = "/start"

        async def answer(self, *args, **kwargs):
            raise AssertionError("/start should send one menu response, not a second reply")

    Message.bot = bot

    async def scenario():
        await start(Message())
        [delivery] = bot.calls
        assert delivery["chat_id"] == 101
        assert delivery["reply_markup"] == "remove-reply-keyboard"
        assert len(bot.calls) == 1
        assert len(bot.sent.inline_markup.inline_keyboard) == 2
        await topic_message(Message())
        assert ChatRepository(db).list_sessions(101) == ()

    asyncio.run(scenario())
    db.close()


def test_menu_in_general_shows_main_menu_without_thread_or_session(tmp_path, monkeypatch):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    _app, router = _dispatcher(monkeypatch, db)
    menu_command = next(handler for handler in router.message_handlers if handler.__name__ == "menu_command")

    class SentMessage:
        async def edit_reply_markup(self, *, reply_markup):
            self.inline_markup = reply_markup

    class Bot:
        def __init__(self):
            self.calls = []

        async def send_message(self, **kwargs):
            self.calls.append(kwargs)
            self.sent = SentMessage()
            return self.sent

    bot = Bot()

    class Message:
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        message_thread_id = None
        text = "/menu"

    Message.bot = bot

    async def scenario():
        await menu_command(Message())
        [delivery] = bot.calls
        assert delivery["chat_id"] == 101
        assert "message_thread_id" not in delivery
        assert delivery["reply_markup"] == "remove-reply-keyboard"
        assert [button.callback_data for row in bot.sent.inline_markup.inline_keyboard for button in row] == [
            "menu:analyze", "menu:chats", "menu:library", "menu:more",
        ]
        assert ChatRepository(db).list_sessions(101) == ()

    asyncio.run(scenario())
    db.close()


def test_menu_command_in_unlinked_implicit_topic_does_not_create_session(tmp_path, monkeypatch):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    _app, router = _dispatcher(monkeypatch, db)
    topic_created = next(handler for handler in router.message_handlers if handler.__name__ == "topic_created")
    menu_command = next(handler for handler in router.message_handlers if handler.__name__ == "menu_command")

    class SentMessage:
        async def edit_reply_markup(self, *, reply_markup):
            self.inline_markup = reply_markup

    class Bot:
        def __init__(self):
            self.calls = []

        async def send_message(self, **kwargs):
            self.calls.append(kwargs)
            self.sent = SentMessage()
            return self.sent

    bot = Bot()

    class Message:
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        message_thread_id = 9950
        text = "/menu"
        forum_topic_created = SimpleNamespace(name="New Chat", is_name_implicit=True)

    Message.bot = bot

    async def scenario():
        await topic_created(Message())
        assert ChatRepository(db).list_sessions(101) == ()
        await menu_command(Message())
        [delivery] = bot.calls
        assert delivery["chat_id"] == 101
        assert "message_thread_id" not in delivery
        assert ChatRepository(db).list_sessions(101) == ()

    asyncio.run(scenario())
    db.close()


def test_menu_in_owned_topic_shows_context_actions_in_that_topic(tmp_path, monkeypatch):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    repository = ChatRepository(db)
    session_id = repository.create_session(101, "Docker", 9700, 101)
    _app, router = _dispatcher(monkeypatch, db)
    menu_command = next(handler for handler in router.message_handlers if handler.__name__ == "menu_command")

    class SentMessage:
        async def edit_reply_markup(self, *, reply_markup):
            self.inline_markup = reply_markup

    class Bot:
        def __init__(self):
            self.calls = []

        async def send_message(self, **kwargs):
            self.calls.append(kwargs)
            self.sent = SentMessage()
            return self.sent

        async def get_me(self):
            return SimpleNamespace(username="knowledge_bot")

    bot = Bot()

    class Message:
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        message_thread_id = 9700
        text = "/menu"

    Message.bot = bot

    async def scenario():
        await menu_command(Message())
        [delivery] = bot.calls
        assert delivery["message_thread_id"] == 9700
        assert delivery["text"] == "Управление чатом: Docker"
        buttons = [button for row in bot.sent.inline_markup.inline_keyboard for button in row]
        callbacks = {button.callback_data for button in buttons if hasattr(button, "callback_data")}
        assert callbacks == {
            f"chat:rename:{session_id}", f"chat:delete:{session_id}", "chat:list",
            f"chat:ragmode:{session_id}", "menu:home",
        }
        assert all(not hasattr(button, "url") or button.url is None for button in buttons)
        assert repository.get_session(session_id, 101) is not None
        assert repository.list_messages(session_id, 101) == ()

    asyncio.run(scenario())
    db.close()


def test_menu_in_foreign_topic_denies_access_and_never_loads_another_owner_session(tmp_path, monkeypatch):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    ChatRepository(db).create_session(202, "Private", 9800, 202)
    _app, router = _dispatcher(monkeypatch, db)
    menu_command = next(handler for handler in router.message_handlers if handler.__name__ == "menu_command")
    replies = []

    class Message:
        chat = SimpleNamespace(id=202)
        from_user = SimpleNamespace(id=202)
        message_thread_id = 9800
        text = "/menu"

        async def answer(self, text, **kwargs):
            replies.append(text)

    async def scenario():
        await menu_command(Message())
        assert replies == ["Доступ закрыт."]
        assert ChatRepository(db).list_sessions(202)[0].title == "Private"

    asyncio.run(scenario())
    db.close()


def test_reply_keyboard_fallback_does_not_repeat_management_text(tmp_path, monkeypatch):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    app, _router = _dispatcher(monkeypatch, db)
    deliveries = []

    class SentMessage:
        message_id = 123
        text = ""

        async def edit_reply_markup(self, *, reply_markup):
            raise app.TelegramAPIError("legacy reply markup cannot be edited")

        async def edit_text(self, text, *, reply_markup=None):
            self.text = text

    class Bot:
        def __init__(self):
            self.sent_messages = []

        async def send_message(self, **kwargs):
            deliveries.append(kwargs)
            sent = SentMessage()
            sent.text = kwargs["text"]
            self.sent_messages.append(sent)
            return sent

    class Message:
        chat = SimpleNamespace(id=101)
        message_thread_id = None
        bot = Bot()

    async def scenario():
        await app._send_menu_message(Message(), "Управление ботом:", app._main_menu_keyboard())
        assert len(deliveries) == 2
        assert Message.bot.sent_messages[0].text == "Старая клавиатура скрыта."
        assert deliveries[1]["text"] == "Управление ботом:"

    asyncio.run(scenario())
    db.close()


def test_library_mode_repairs_stale_web_citations_without_search_or_cross_chat_sources(
    monkeypatch, tmp_path, caplog,
):
    from ai_knowledge_bot.chat import WebSource

    db = Database(tmp_path / "library-citation-repair.sqlite3")
    db.initialize()
    repo = KnowledgeRepository(db)
    queue = JobQueue(db)
    owner = db.ensure_user(101)
    job_id = queue.enqueue(owner, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Git commit message: что написать",
        "Сохранённый материал советует кратко описать цель изменения в повелительном наклонении.",
        73, "transcript", "high", False,
    )])
    candidate = repo.list_temporary_candidates(job_id, 101)[0]
    knowledge_id = repo.save_candidate(job_id, candidate.candidate_id, 101)
    previous_auto_url = "https://docs.example.test/previous-auto-result"
    other_chat_url = "https://docs.example.test/another-chat-result"

    class Provider:
        def __init__(self):
            self.prompts = []
            self.search_calls = []
            self.answer_calls = 0

        async def answer_rag(self, prompt):
            self.prompts.append(prompt)
            self.answer_calls += 1
            if self.answer_calls == 1:
                return {
                    "answerable": True, "complete": True,
                    "answer": "Укажите цель изменения.",
                    "source_ids": [knowledge_id], "web_source_urls": [previous_auto_url],
                }
            return {
                "answerable": True, "complete": True,
                "answer": "В сохранённой находке рекомендуется кратко описать цель изменения.",
                "source_ids": [knowledge_id], "web_source_urls": [],
            }

        async def search_web(self, query):
            self.search_calls.append(query)
            raise AssertionError("library mode must not search the web")

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Коммиты", 9931)
    chats.add_message(session_id, 101, "user", "Как оформить Git commit message?")
    chats.add_assistant_message(
        session_id, 101, f"Ответ из интернета: {previous_auto_url}", (),
        (WebSource("Предыдущий результат Auto", previous_auto_url, "старое содержимое", "official"),),
    )
    assert chats.set_rag_mode(session_id, 101, "library")

    other_session_id = chats.create_session(101, "Другая тема", 9932)
    chats.add_message(other_session_id, 101, "user", "Другой чат.")
    chats.add_assistant_message(
        other_session_id, 101, f"Ссылка: {other_chat_url}", (),
        (WebSource("Другой чат", other_chat_url, "не переносить", "third_party"),),
    )

    class Bot:
        def __init__(self): self.calls = []
        async def send_chat_action(self, **kwargs): self.calls.append(("typing", kwargs))
        async def send_message(self, **kwargs):
            self.calls.append(("send", kwargs))
            async def edit_text(text): self.calls.append(("edit", text))
            return SimpleNamespace(edit_text=edit_text)

    bot = Bot()

    class Message:
        message_id = 1234
        text = "А что дальше было в Git commit message? Укажи источник из библиотеки."
        message_thread_id = 9931
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        def __init__(self): self.bot = bot

    caplog.set_level(logging.INFO, logger="ai_knowledge_bot.telegram_app")
    asyncio.run(handler(Message()))

    saved = chats.list_messages(session_id, 101)
    [answer] = [item for item in saved if item.role == "assistant" and item.content.startswith("В сохранённой находке")]
    assert provider.answer_calls == 2
    assert provider.search_calls == []
    assert "web_source_urls=[]" in provider.prompts[1]
    assert "Допустимые source_ids" in provider.prompts[1]
    assert previous_auto_url not in provider.prompts[0]
    assert other_chat_url not in provider.prompts[0]
    assert "Тема уточнения: Git" not in provider.prompts[0]
    assert "История может помочь определить" in provider.prompts[0]
    assert previous_auto_url not in answer.content
    assert other_chat_url not in answer.content
    assert "www.youtube.com/watch?v=dQw4w9WgXcQ&t=73s" in answer.content
    assert db.connection.execute(
        "SELECT count(*) FROM chat_message_web_sources WHERE message_id=?", (answer.id,),
    ).fetchone()[0] == 0
    assert db.connection.execute(
        "SELECT knowledge_item_id FROM chat_message_sources WHERE message_id=?", (answer.id,),
    ).fetchone()[0] == knowledge_id
    assert "history_messages_loaded=3" in caplog.text
    assert "context_found=True" in caplog.text
    assert "rag_library_citation_repair_complete" in caplog.text
    db.close()


def test_library_mode_rejects_unknown_ids_after_one_repair_and_saves_no_fake_citation(monkeypatch, tmp_path):
    db = Database(tmp_path / "library-invalid-citations.sqlite3")
    db.initialize()
    repo = KnowledgeRepository(db)
    queue = JobQueue(db)
    owner = db.ensure_user(101)
    job_id = queue.enqueue(owner, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Commit message", "Keep the subject concise.", 12, "transcript", "high", False,
    )])
    item_id = repo.save_candidate(job_id, repo.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)

    class Provider:
        def __init__(self): self.calls = 0; self.search_calls = 0
        async def answer_rag(self, _prompt):
            self.calls += 1
            return {
                "answerable": True, "complete": True, "answer": "Unsupported answer.",
                "source_ids": ["unknown-library-id"],
                "web_source_urls": ["https://fake.example/not-retrieved"],
            }
        async def search_web(self, _query): self.search_calls += 1; return ()

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Git", 9933)
    chats.set_rag_mode(session_id, 101, "library")

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): pass

    class Message:
        message_id = 1235
        text = "Расскажи о сохранённом знании Commit message."
        message_thread_id = 9933
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [answer] = [item for item in chats.list_messages(session_id, 101) if item.role == "assistant"]
    assert provider.calls == 2
    assert provider.search_calls == 0
    assert "Не удалось безопасно связать ответ" in answer.content
    assert "fake.example" not in answer.content
    assert db.connection.execute("SELECT count(*) FROM chat_message_sources").fetchone()[0] == 0
    assert db.connection.execute("SELECT count(*) FROM chat_message_web_sources").fetchone()[0] == 0
    assert chats.get_session(session_id, 101).rag_mode == "library"
    assert item_id
    db.close()


def test_auto_retrieves_web_sources_when_library_answer_has_invalid_citation(monkeypatch, tmp_path):
    db = Database(tmp_path / "auto-invalid-library-citation.sqlite3")
    db.initialize()
    repo = KnowledgeRepository(db)
    queue = JobQueue(db)
    owner = db.ensure_user(101)
    job_id = queue.enqueue(owner, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Compose startup", "Use docker compose up -d.", 20, "transcript", "high", False,
    )])
    item_id = repo.save_candidate(job_id, repo.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)
    valid_url = "https://docs.docker.com/reference/cli/docker/compose/ps/"
    invented_url = "https://docs.example.test/not-retrieved"

    class Provider:
        def __init__(self): self.calls = 0; self.searches = []
        async def answer_rag(self, _prompt):
            self.calls += 1
            if self.calls == 1:
                return {"answerable": True, "complete": True, "answer": "Проверьте статус.",
                        "source_ids": [item_id], "web_source_urls": [invented_url]}
            return {"answerable": True, "complete": True, "answer": "Статус сервисов выводит docker compose ps.",
                    "source_ids": [item_id], "web_source_urls": [valid_url]}
        async def search_web(self, query):
            self.searches.append(query)
            return ({"url": valid_url, "title": "Compose ps", "content": "List service status.",
                     "source_type": "official"},)

    provider = Provider()
    _app, router = _dispatcher(monkeypatch, db, provider)
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Compose", 9934)

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): pass

    class Message:
        message_id = 1236
        text = "Как проверить состояние Docker Compose?"
        message_thread_id = 9934
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [answer] = [item for item in chats.list_messages(session_id, 101) if item.role == "assistant"]
    assert provider.calls == 2
    assert provider.searches == [Message.text]
    assert valid_url in answer.content
    assert invented_url not in answer.content
    assert db.connection.execute(
        "SELECT source_url_snapshot FROM chat_message_web_sources WHERE message_id=?", (answer.id,),
    ).fetchone()[0] == valid_url
    db.close()


def test_auto_invalid_library_citation_and_failed_search_explains_saved_material_found(
    monkeypatch, tmp_path,
):
    db = Database(tmp_path / "auto-citation-search-error.sqlite3")
    db.initialize()
    repo = KnowledgeRepository(db)
    queue = JobQueue(db)
    owner = db.ensure_user(101)
    job_id = queue.enqueue(owner, "dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "quick")
    repo.save_temporary_analysis(job_id, 101, [KnowledgeCandidate(
        "command", "Git worktree", "git worktree list shows the linked worktrees.",
        25, "transcript", "high", False,
    )])
    item_id = repo.save_candidate(job_id, repo.list_temporary_candidates(job_id, 101)[0].candidate_id, 101)

    class Provider:
        async def answer_rag(self, _prompt):
            return {
                "answerable": True, "complete": True, "answer": "Покажите список.",
                "source_ids": [item_id], "web_source_urls": ["https://fake.example/not-retrieved"],
            }
        async def search_web(self, _query):
            raise TimeoutError("provider timeout")

    _app, router = _dispatcher(monkeypatch, db, Provider())
    handler = next(item for item in router.message_handlers if item.__name__ == "topic_message")
    chats = ChatRepository(db)
    session_id = chats.create_session(101, "Git", 9935)

    class Bot:
        async def send_chat_action(self, **kwargs): pass
        async def send_message(self, **kwargs): pass

    class Message:
        message_id = 1237
        text = "Как использовать git worktree list?"
        message_thread_id = 9935
        chat = SimpleNamespace(id=101)
        from_user = SimpleNamespace(id=101)
        bot = Bot()

    asyncio.run(handler(Message()))
    [answer] = [item for item in chats.list_messages(session_id, 101) if item.role == "assistant"]
    assert "В библиотеке найдены материалы" in answer.content
    assert "нет подходящих материалов" not in answer.content
    assert "fake.example" not in answer.content
    assert db.connection.execute(
        "SELECT count(*) FROM chat_message_sources WHERE message_id=?", (answer.id,),
    ).fetchone()[0] == 0
    db.close()
