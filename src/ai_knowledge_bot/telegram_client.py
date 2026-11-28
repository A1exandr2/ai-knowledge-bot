"""Creation of Telegram API client with optional outbound proxy."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiogram import Bot

MENU_ANALYZE = "Разобрать видео"
MENU_QUEUE = "Очередь"
MENU_CANCEL = "Отменить ожидающее"
MENU_LIBRARY = "Библиотека"
MENU_CHATS = "AI-чаты"
MENU_HELP = "Справка"
MENU_MORE = "Ещё"


async def configure_bot_menu(bot: Bot) -> None:
    """Expose short slash commands from Telegram's native Menu button."""
    from aiogram.exceptions import TelegramAPIError
    from aiogram.types import (
        BotCommand,
        BotCommandScopeAllPrivateChats,
        MenuButtonCommands,
    )

    commands = [
        BotCommand(command="start", description="Открыть управление ботом"),
        BotCommand(command="menu", description="Главное меню"),
        BotCommand(command="chats", description="Мои AI-чаты"),
        BotCommand(command="newchat", description="Создать AI-чат"),
        BotCommand(command="help", description="Краткая справка"),
    ]
    try:
        await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except TelegramAPIError as exc:
        # The slash commands remain available even if this client/API version
        # doesn't support configuring the native Menu button.
        import logging

        logging.getLogger(__name__).warning("Telegram command menu setup failed type=%s", type(exc).__name__)


def create_telegram_bot(token: str, outbound_proxy_url: str | None = None) -> Bot:
    from aiogram import Bot

    if outbound_proxy_url:
        from aiogram.client.session.aiohttp import AiohttpSession

        session = AiohttpSession(proxy=outbound_proxy_url)
    else:
        session = None
    return Bot(token=token, session=session)


async def send_pdf_report(
    bot: Bot, chat_id: int, report: bytes, filename: str, caption: str, *, reply_markup=None,
) -> object:
    from aiogram.types import BufferedInputFile

    return await bot.send_document(
        chat_id,
        document=BufferedInputFile(report, filename=filename),
        caption=caption,
        reply_markup=reply_markup,
    )


def make_report_keyboard(job_id: int):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Посмотреть находки", callback_data=f"kn:open:{job_id}")],
        [InlineKeyboardButton(text="Выбрать знания для сохранения", callback_data=f"kn:open:{job_id}")],
    ])
