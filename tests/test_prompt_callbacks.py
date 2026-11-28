import asyncio
import importlib
import sys
from types import ModuleType

import pytest

from ai_knowledge_bot.exports import ExportArtifact
from ai_knowledge_bot.knowledge import KnowledgeItem
from ai_knowledge_bot.pending import PendingExports


def _telegram_app(monkeypatch):
    class FakeButton:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeMarkup:
        def __init__(self, *, inline_keyboard):
            self.inline_keyboard = inline_keyboard

    aiogram = ModuleType("aiogram")
    aiogram.Dispatcher = object
    aiogram.F = object()
    aiogram.Router = object
    filters = ModuleType("aiogram.filters")
    filters.Command = object
    filters.CommandStart = object
    types = ModuleType("aiogram.types")
    exceptions = ModuleType("aiogram.exceptions")
    exceptions.TelegramAPIError = type("TelegramAPIError", (Exception,), {})
    for name in ("BufferedInputFile", "CallbackQuery", "Message"):
        setattr(types, name, object)
    types.InlineKeyboardButton = FakeButton
    types.InlineKeyboardMarkup = FakeMarkup
    types.ReplyKeyboardRemove = lambda: "remove-reply-keyboard"
    monkeypatch.setitem(sys.modules, "aiogram", aiogram)
    monkeypatch.setitem(sys.modules, "aiogram.filters", filters)
    monkeypatch.setitem(sys.modules, "aiogram.exceptions", exceptions)
    monkeypatch.setitem(sys.modules, "aiogram.types", types)
    monkeypatch.setitem(sys.modules, "yt_dlp", ModuleType("yt_dlp"))
    render = ModuleType("ai_knowledge_bot.render")
    render.split_text = lambda text, limit: [text]
    monkeypatch.setitem(sys.modules, "ai_knowledge_bot.render", render)
    sys.modules.pop("ai_knowledge_bot.telegram_app", None)
    app = importlib.import_module("ai_knowledge_bot.telegram_app")
    monkeypatch.setitem(sys.modules, "ai_knowledge_bot.telegram_app", app)
    return app


def _item():
    return KnowledgeItem(
        id="12345678-1234-1234-1234-123456789012", title="Запустить оба сервиса в фоне",
        kind="command", body="Запустить сервисы Docker Compose в фоне.", category="docker-kubernetes",
        tags=(), video_id="abcdefghijk", video_title="Демо", video_url="https://youtu.be/abcdefghijk",
        video_start_sec=42, video_end_sec=None, source_basis="speech", confidence="high",
        needs_verification=False, created_at="2026-11-24", updated_at="2026-11-24", favourite=False,
    )


def test_create_prompt_action_immediately_generates_codex_preview_and_download(monkeypatch):
    app = _telegram_app(monkeypatch)
    button_rows = app._knowledge_item_keyboard(_item()).inline_keyboard
    prompt_button = next(button for row in button_rows for button in row if button.text == "Создать промпт")
    assert prompt_button.callback_data == f"exp:prompt:lib:{_item().id}"
    options_button = next(button for row in button_rows for button in row if button.text == "Другой формат промпта")
    assert options_button.callback_data == f"exp:prompt_options:lib:{_item().id}"
    sent_messages = []
    callback_answers = []

    class FakeMessage:
        async def answer(self, text, **kwargs):
            sent_messages.append((text, kwargs))

    class FakeCallback:
        message = FakeMessage()

        async def answer(self, text="", **kwargs):
            callback_answers.append(text)

    class Provider:
        calls = 0

        async def generate_export(self, kind, prompt):
            self.calls += 1
            assert kind == "prompt"
            assert "Запустить оба сервиса в фоне" in prompt
            return {
                "title": "Запуск сервисов Docker Compose",
                "content": (
                    "## Цель\nЗапуск.\n## Контекст\nDocker Compose.\n## Что сделать\nЗапустить.\n"
                    "## Порядок действий\nПроверить.\n## Ограничения\nНе менять секреты.\n"
                    "## Ожидаемый результат\nСервисы работают.\n## Критерии успеха\nОба healthy."
                ),
            }

    provider = Provider()
    pending = PendingExports()
    active = set()
    asyncio.run(app._generate_prompt_for_callback(
        FakeCallback(), 123, _item(), provider, pending, active,
    ))

    assert provider.calls == 1
    assert callback_answers == ["Генерирую промпт…"]
    assert sent_messages[0][0] == "Генерирую промпт для Codex…"
    preview, options = sent_messages[1]
    assert preview.startswith("Подготовлен файл ")
    assert "## Критерии успеха" in preview
    buttons = [button for row in options["reply_markup"].inline_keyboard for button in row]
    download = next(button for button in buttons if button.text == "Скачать файл")
    artifact = pending.take(download.callback_data.rsplit(":", 1)[1], 123)
    assert isinstance(artifact, ExportArtifact)
    assert artifact.filename.endswith(".md")
    assert "## Критерии успеха".encode() in artifact.data
    assert not active


def test_ai_chat_callbacks_reject_stale_or_oversized_identifiers(monkeypatch):
    app = _telegram_app(monkeypatch)
    assert app._parse_chat_callback("chat:list:2") == ("list", 2)
    assert app._parse_chat_callback("chat:new") == ("new", None)
    assert app._parse_chat_callback("chat:card:12345678-1234-1234-1234-123456789012") == (
        "card", "12345678-1234-1234-1234-123456789012",
    )
    with pytest.raises(ValueError):
        app._parse_chat_callback("chat:open:not-a-uuid")
    with pytest.raises(ValueError):
        app._parse_chat_callback("chat:list:-1")
    with pytest.raises(ValueError):
        app._parse_chat_callback("chat:unknown")


def test_ai_chat_keyboard_callbacks_fit_telegram_limit_and_empty_list_has_create(monkeypatch):
    app = _telegram_app(monkeypatch)
    empty = app._chat_list_keyboard(())
    assert any(button.callback_data == "chat:new" for row in empty.inline_keyboard for button in row)
    for row in empty.inline_keyboard:
        for button in row:
            assert len(button.callback_data.encode("utf-8")) <= 64


def test_chat_list_has_one_button_per_chat_and_card_uses_private_topic_link(monkeypatch):
    app = _telegram_app(monkeypatch)
    from types import SimpleNamespace

    sessions = tuple(SimpleNamespace(
        id=f"12345678-1234-1234-1234-{index:012d}", title=f"Чат {index}",
        thread_id=700 + index, telegram_chat_id=123, updated_at=f"2026-01-0{index + 1}",
    ) for index in range(2))
    listing = app._chat_list_keyboard(sessions)
    assert [row[0].callback_data for row in listing.inline_keyboard[:2]] == [
        f"chat:card:{sessions[0].id}", f"chat:card:{sessions[1].id}",
    ]
    assert all(len(row) == 1 for row in listing.inline_keyboard[:2])

    card = app._chat_detail_keyboard(sessions[0], "knowledge_bot")
    buttons = [button for row in card.inline_keyboard for button in row]
    open_button = next(button for button in buttons if button.text == "📂 Открыть чат")
    assert open_button.url == "https://t.me/knowledge_bot/700"
    assert {button.callback_data for button in buttons if hasattr(button, "callback_data")} >= {
        f"chat:rename:{sessions[0].id}", f"chat:delete:{sessions[0].id}", "chat:list",
    }


def test_chat_list_paginates_eight_chats_without_inline_actions_per_row(monkeypatch):
    app = _telegram_app(monkeypatch)
    from types import SimpleNamespace

    sessions = tuple(SimpleNamespace(
        id=f"12345678-1234-1234-1234-{index:012d}", title=f"Чат {index}",
    ) for index in range(17))
    page = app._chat_list_keyboard(sessions, page=1)
    chat_rows = [row for row in page.inline_keyboard if row[0].callback_data.startswith("chat:card:")]
    assert len(chat_rows) == 8
    assert all(len(row) == 1 for row in chat_rows)
    paging = [button.callback_data for row in page.inline_keyboard for button in row
              if button.callback_data and button.callback_data.startswith("chat:list:")]
    assert paging == ["chat:list:0", "chat:list:2"]


def test_compact_main_menu_is_four_inline_actions_in_two_columns(monkeypatch):
    app = _telegram_app(monkeypatch)
    rows = app._main_menu_keyboard().inline_keyboard
    assert [[button.callback_data for button in row] for row in rows] == [
        ["menu:analyze", "menu:chats"], ["menu:library", "menu:more"],
    ]
def test_repeated_prompt_callback_does_not_start_a_second_codex_request(monkeypatch):
    app = _telegram_app(monkeypatch)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    sent_messages = []

    class FakeMessage:
        async def answer(self, text, **kwargs):
            sent_messages.append(text)

    class FakeCallback:
        message = FakeMessage()

        def __init__(self):
            self.answers = []

        async def answer(self, text="", **kwargs):
            self.answers.append(text)

    class Provider:
        async def generate_export(self, kind, prompt):
            calls.append(kind)
            started.set()
            await release.wait()
            return {
                "title": "Prompt",
                "content": (
                    "## Цель\n...\n## Контекст\n...\n## Что сделать\n...\n"
                    "## Порядок действий\n...\n## Ограничения\n...\n"
                    "## Ожидаемый результат\n...\n## Критерии успеха\n..."
                ),
            }

    async def scenario():
        provider = Provider()
        pending = PendingExports()
        active = set()
        first, second = FakeCallback(), FakeCallback()
        task = asyncio.create_task(app._generate_prompt_for_callback(
            first, 123, _item(), provider, pending, active,
        ))
        await started.wait()
        await app._generate_prompt_for_callback(second, 123, _item(), provider, pending, active)
        release.set()
        await task
        assert calls == ["prompt"]
        assert second.answers == ["Промпт для этого знания уже готовится."]
        assert not active

    asyncio.run(scenario())


def test_prompt_generation_error_returns_safe_message_without_provider_details(monkeypatch):
    app = _telegram_app(monkeypatch)
    sent_messages = []

    class FakeMessage:
        async def answer(self, text, **kwargs):
            sent_messages.append(text)

    class FakeCallback:
        message = FakeMessage()

        async def answer(self, text="", **kwargs):
            pass

    class FailingProvider:
        async def generate_export(self, kind, prompt):
            raise RuntimeError("private-auth-token-value")

    asyncio.run(app._generate_prompt_for_callback(
        FakeCallback(), 123, _item(), FailingProvider(), PendingExports(), set(),
    ))

    assert sent_messages[0] == "Генерирую промпт для Codex…"
    assert sent_messages[1] == "Не удалось выполнить запрос к Codex. Проверьте его доступность и авторизацию."
    assert all("private-auth-token-value" not in message for message in sent_messages)
