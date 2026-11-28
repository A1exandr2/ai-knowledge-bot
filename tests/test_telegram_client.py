import asyncio
import sys
from types import ModuleType, SimpleNamespace

from ai_knowledge_bot.telegram_client import (
    configure_bot_menu,
    create_telegram_bot,
    make_report_keyboard,
    send_pdf_report,
)


def test_telegram_bot_uses_configured_proxy(monkeypatch):
    captured = {}

    class FakeSession:
        def __init__(self, *, proxy):
            captured["proxy"] = proxy

    class FakeBot:
        def __init__(self, *, token, session):
            captured["token"] = token
            captured["session"] = session
            self.session = session

    aiogram = ModuleType("aiogram")
    aiogram.Bot = FakeBot
    client = ModuleType("aiogram.client")
    session = ModuleType("aiogram.client.session")
    aiohttp_session = ModuleType("aiogram.client.session.aiohttp")
    aiohttp_session.AiohttpSession = FakeSession
    monkeypatch.setitem(sys.modules, "aiogram", aiogram)
    monkeypatch.setitem(sys.modules, "aiogram.client", client)
    monkeypatch.setitem(sys.modules, "aiogram.client.session", session)
    monkeypatch.setitem(sys.modules, "aiogram.client.session.aiohttp", aiohttp_session)

    bot = create_telegram_bot("dummy-token", "http://host.docker.internal:10809")

    assert captured["token"] == "dummy-token"
    assert captured["proxy"] == "http://host.docker.internal:10809"
    assert captured["session"] is bot.session


def test_pdf_report_is_sent_as_a_telegram_document(monkeypatch):
    captured = {}

    class FakeBufferedInputFile:
        def __init__(self, file, filename):
            self.data = file
            self.filename = filename

    class FakeBot:
        async def send_document(self, chat_id, *, document, caption, **kwargs):
            captured.update(chat_id=chat_id, document=document, caption=caption, **kwargs)

    types = ModuleType("aiogram.types")
    types.BufferedInputFile = FakeBufferedInputFile
    monkeypatch.setitem(sys.modules, "aiogram.types", types)

    asyncio.run(send_pdf_report(FakeBot(), 123, b"%PDF-content", "Разбор-11.pdf", "Быстрый разбор"))

    assert captured["chat_id"] == 123
    assert captured["document"].data == b"%PDF-content"
    assert captured["document"].filename == "Разбор-11.pdf"
    assert captured["caption"] == "Быстрый разбор"
    assert captured["reply_markup"] is None


def test_telegram_menu_uses_small_private_command_list(monkeypatch):
    calls = []

    class FakeBot:
        async def set_my_commands(self, commands, *, scope):
            calls.append(("commands", commands, scope))

        async def set_chat_menu_button(self, *, menu_button):
            calls.append(("menu", menu_button))

    types = ModuleType("aiogram.types")
    types.BotCommand = lambda **kwargs: SimpleNamespace(**kwargs)
    types.BotCommandScopeAllPrivateChats = lambda: "private-scope"
    types.MenuButtonCommands = lambda: "commands-button"
    exceptions = ModuleType("aiogram.exceptions")
    exceptions.TelegramAPIError = type("TelegramAPIError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "aiogram.types", types)
    monkeypatch.setitem(sys.modules, "aiogram.exceptions", exceptions)

    asyncio.run(configure_bot_menu(FakeBot()))

    assert [command.command for command in calls[0][1]] == ["start", "menu", "chats", "newchat", "help"]
    assert calls[0][2] == "private-scope"
    assert calls[1] == ("menu", "commands-button")


def test_report_keyboard_opens_temporary_findings(monkeypatch):
    from types import ModuleType, SimpleNamespace

    class FakeMarkup:
        def __init__(self, *, inline_keyboard):
            self.inline_keyboard = inline_keyboard

    types = ModuleType("aiogram.types")
    types.InlineKeyboardButton = SimpleNamespace
    types.InlineKeyboardMarkup = FakeMarkup
    monkeypatch.setitem(sys.modules, "aiogram.types", types)
    keyboard = make_report_keyboard(19)
    assert keyboard.inline_keyboard[0][0].text == "Посмотреть находки"
    assert keyboard.inline_keyboard[0][0].callback_data == "kn:open:19"
    assert keyboard.inline_keyboard[1][0].text == "Выбрать знания для сохранения"
    assert keyboard.inline_keyboard[1][0].callback_data == "kn:open:19"


def test_category_list_keyboard_returns_to_category_menu_from_empty_or_nonempty_list(monkeypatch):
    import importlib
    import sys
    from types import ModuleType, SimpleNamespace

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
    telegram_app = importlib.import_module("ai_knowledge_bot.telegram_app")
    monkeypatch.setitem(sys.modules, "ai_knowledge_bot.telegram_app", telegram_app)

    cases = [(), (SimpleNamespace(id="item-id", title="Dockerfile"),)]
    for items in cases:
        keyboard = telegram_app._item_list_keyboard(
            items, 0, "category", category_index=4, has_more=False,
        )
        category_button, library_button = keyboard.inline_keyboard[-2:]
        assert category_button[0].text == "К категориям"
        assert category_button[0].callback_data == "lib:categories"
        assert library_button[0].text == "В библиотеку"
        assert library_button[0].callback_data == "lib:home"
