"""Запуск TabSplit и административные утилиты."""
import argparse
import asyncio
import json
import logging
import os
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from dotenv import load_dotenv

from .ai_parser import AIParser
from .billing import BillingError
from .config import Config
from .database import Database
from .handlers import build_router
from .scheduler import Notifications


async def run(config):
    db = Database(config.db_path)
    await db.open()
    bot = Bot(config.bot_token)
    parser = AIParser(config)
    notifications = Notifications(db, bot, config)
    dp = Dispatcher()
    dp.include_router(build_router(config, db, parser, notifications))
    scheduler = None
    try:
        me = await bot.get_me()
        logging.getLogger(__name__).info("TabSplit подключён: @%s", me.username)
        await bot.set_my_commands([BotCommand(command=name, description=description) for name, description in [
            ("start", "Начало"), ("status", "Долги и авансы"), ("bill", "Новый счёт"),
            ("pay", "Денежный перевод"), ("paid", "Долг погашен"), ("prepay", "Оплата за несколько месяцев"),
            ("history", "История"), ("correct", "Исправить счёт"), ("undo", "Отменить операцию"),
            ("remind", "Напомнить должникам"), ("summary", "Сводка в группу"), ("help", "Помощь")]])
        await notifications.schedule()
        scheduler = notifications.start()
        # Telegram API допускает либо webhook, либо polling. Если бот ранее был привязан
        # к webhook, владелец должен отключить его самостоятельно перед запуском.
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), close_bot_session=False)
    finally:
        if scheduler:
            scheduler.shutdown(wait=False)
            await asyncio.sleep(0)
            async with notifications.lock:
                pass
        await parser.close()
        await bot.session.close()
        await db.close()


async def discover():
    """Показывает ID только для сообщений /start и /chatid, не печатая их содержимое."""
    load_dotenv()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("Сначала укажите BOT_TOKEN в .env.")
    bot = Bot(token)
    try:
        me = await bot.get_me()
        print(f"Открыт @{me.username}. Отправьте /start в личку, /chatid в группу. Ctrl+C для завершения.")
        offset = None
        while True:
            updates = await bot.get_updates(offset=offset, timeout=20, allowed_updates=["message"])
            for update in updates:
                offset = update.update_id + 1
                msg = update.message
                if msg and msg.from_user and (msg.text or "").split("@")[0] in ("/start", "/chatid"):
                    print(f"ADMIN_ID={msg.from_user.id}  CHAT_ID={msg.chat.id}  тип={msg.chat.type}", flush=True)
    finally:
        await bot.session.close()


async def import_members(config, filename):
    db = Database(config.db_path)
    await db.open()
    try:
        data = json.loads(Path(filename).read_text(encoding="utf-8"))
        await db.import_members(data, config.admin_id)
        print("Шесть участников сохранены. Начальные авансы проводятся через /prepay.")
    finally:
        await db.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logger = logging.getLogger(__name__)
    parser = argparse.ArgumentParser(description="TabSplit")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("discover", help="Узнать ID Telegram")
    imp = sub.add_parser("import-members", help="Загрузить шесть участников")
    imp.add_argument("filename")
    args = parser.parse_args()
    try:
        if args.command == "discover":
            asyncio.run(discover())
        elif args.command == "import-members":
            asyncio.run(import_members(Config.load(require_bot=False), args.filename))
        else:
            asyncio.run(run(Config.load()))
    except KeyboardInterrupt:
        pass
    except (BillingError, ValueError, OSError) as exc:
        logger.error("%s", exc)
        raise SystemExit(1) from None
    except Exception as exc:
        logger.error("Ошибка запуска: %s. Проверьте конфигурацию и доступ к Telegram.", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
