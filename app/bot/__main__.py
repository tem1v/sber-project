"""Запуск Telegram-бота: `python -m app.bot`.

Без TELEGRAM_BOT_TOKEN бот не стартует, но и не падает (чтобы docker compose
поднимался у всей команды без токена).
"""

import asyncio
import logging

from app.bot import texts
from app.bot.backend import BackendClient
from app.bot.service import CitizenBot, FloodGuard
from app.bot.telegram import TelegramClient
from app.core.config import get_settings

log = logging.getLogger("civicflow.bot")


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx логирует URL запросов, а в URL Bot API — токен.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if not settings.telegram_bot_token:
        log.warning("TELEGRAM_BOT_TOKEN не задан — бот выключен. Добавьте токен в .env и перезапустите сервис.")
        await asyncio.Event().wait()  # спим, не перезапускаясь в цикле

    telegram = TelegramClient(settings.telegram_bot_token.get_secret_value(), api_url=settings.telegram_api_url)
    backend = BackendClient(settings.bot_backend_url)
    bot = CitizenBot(telegram, backend, flood=FloodGuard(limit=settings.bot_max_messages_per_minute))
    try:
        await telegram.set_commands(texts.COMMANDS)
    except Exception as exc:  # noqa: BLE001
        log.warning("Не удалось установить команды бота: %s", exc)
    log.info("Бот запущен, backend: %s", settings.bot_backend_url)
    try:
        await asyncio.gather(bot.poll_updates(telegram), bot.notify_forever(settings.bot_notify_interval_s))
    finally:
        await telegram.aclose()
        await backend.aclose()


if __name__ == "__main__":
    asyncio.run(main())
