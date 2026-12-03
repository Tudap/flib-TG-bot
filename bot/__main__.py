"""Точка входа Telegram-бота.

Запуск: ``python -m bot`` или ``python -m bot.main``.

Обязательная переменная окружения — ``BOT_TOKEN``; всё остальное имеет
разумные значения по умолчанию (см. :mod:`bot.config`).
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from bot.config import get_settings
from bot.flibusta.flibusta_api import FlibustaAPI
from bot.logging_setup import setup_logging
from bot.search.engine import SearchEngine
from bot.ui.downloader import Downloader
from bot.ui.handlers import BotContext, build_router
from bot.ui.store import SelectionStore

log = logging.getLogger(__name__)


async def main() -> int:
    settings = get_settings()
    setup_logging(settings.log_level, json_logs=settings.log_json)

    if not settings.bot_token.get_secret_value():
        log.error("Не задан BOT_TOKEN — добавьте его в .env или окружение.")
        return 1

    api = FlibustaAPI(settings)
    await api.connect()

    bot = Bot(
        token=settings.bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())

    engine = SearchEngine(api)
    context = BotContext(
        api=api,
        engine=engine,
        store=SelectionStore(),
        downloader=Downloader(api, settings),
        settings=settings,
    )
    dp.include_router(build_router(context))

    try:
        log.info("бот запущен")
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        await api.close()
        log.info("бот остановлен")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(main()))