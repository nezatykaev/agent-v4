"""Проверяет доступность Telegram Bot API через настроенный proxy."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramUnauthorizedError
from dotenv import load_dotenv


async def verify_telegram() -> int:
    """Выполняет только getMe; не отправляет сообщения и не печатает секреты."""
    load_dotenv(Path(__file__).resolve().with_name(".env"))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    proxy = os.getenv("TELEGRAM_PROXY", "").strip()
    if not token:
        print("TELEGRAM_BOT_TOKEN пуст: задайте токен в корневом .env")
        return 2
    if not proxy:
        print("TELEGRAM_PROXY пуст: задайте URL proxy в корневом .env")
        return 2
    if "://" not in proxy:
        proxy = f"http://{proxy}"

    bot: Bot | None = None
    try:
        session = AiohttpSession(proxy=proxy)
        bot = Bot(token=token, session=session)
        identity = await bot.get_me()
        username = f"@{identity.username}" if identity.username else "(username не задан)"
        print(f"Telegram API доступен через proxy; токен действителен: {username}, id={identity.id}")
        return 0
    except TelegramUnauthorizedError:
        print("Telegram API ответил Unauthorized: токен неверен, отозван или скопирован с ошибкой")
        return 1
    except Exception as exc:
        # Исключения proxy могут содержать URL с credentials, поэтому печатаем только тип.
        print(f"Проверка Telegram API не прошла: {type(exc).__name__}")
        return 1
    finally:
        if bot is not None:
            await bot.session.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(verify_telegram()))
