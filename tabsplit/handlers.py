"""Telegram handlers for the single authorised administrator."""
import asyncio
from datetime import datetime
from html import escape
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .billing import BillingError, cents, positive, valid_period
from .presentation import chunks, history, reminder, status, summary

HELP = """<b>TabSplit — учёт Spotify</b>

Напиши или надиктуй «Spotify списал 36 рублей», «Петя и Дима оплатили» или «Андрей оплатил за 6 месяцев». Перед записью я покажу расчёт.

<b>Команды</b>
/status — долги и авансы
/history [ГГГГ-ММ] — история, ID операций
/bill 36 [ГГГГ-ММ] — счёт
/pay Петя 3 — перевод в BYN
/paid Петя [ГГГГ-ММ] — подтвердить погашение
/prepay Петя 6 — оплатил 6 месяцев
/correct ГГГГ-ММ 36 — исправить счёт
/undo ID — отменить операцию
/remind — напомнить должникам
/summary — отправить сводку в группу
/cancel — сбросить контекст уточнения
/help — подсказки

Для имён из нескольких слов можно использовать кавычки."""


def keyboard(draft_id):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"ok:{draft_id}"),
        InlineKeyboardButton(text="❌ Отменить", callback_data=f"no:{draft_id}"),
    ]])


def authorised(message, admin_id):
    return (message.chat.type == "private" and message.from_user is not None
            and message.from_user.id == admin_id)


def source(message):
    return f"message:{message.chat.id}:{message.message_id}"


def resolve_member(members, name):
    key = name.strip().lstrip("@").casefold()
    matches = [m for m in members.values() if m.active and not m.is_admin and key in
               [str(m.id), m.name.casefold(), (m.username or "").lstrip("@").casefold(),
                *(alias.casefold() for alias in m.aliases)]]
    if len(matches) != 1:
        raise BillingError("Участник не найден или имя неоднозначно. Используйте точное имя или внутренний ID.")
    return matches[0].id


async def reply(message, text, markup=None):
    parts = list(chunks(text))
    for i, part in enumerate(parts):
        await message.answer(part, parse_mode="HTML", reply_markup=markup if i == len(parts) - 1 else None)


def build_router(config, db, parser, notifications):
    router = Router()
    handling = asyncio.Lock()

    async def default_period():
        current = datetime.now(config.timezone).strftime("%Y-%m")
        return (await db.get_meta("last_billing_context")) or current

    async def show_draft(message, kind, payload):
        draft = await db.create_draft(kind, payload, source(message))
        if draft["status"] != "pending":
            await reply(message, f"Это действие уже обработано (операция №{draft['operation_id']}).")
            return
        await reply(message, draft["preview"], keyboard(draft["id"]))

    async def command(message, text):
        head, _, rest = text.partition(" ")
        cmd = head.split("@")[0].lower()
        args = shlex.split(rest)
        state, events = await db.snapshot()
        if cmd in ("/start", "/help"):
            missing = [m.name for m in state.members.values() if not m.telegram_id and not m.username]
            if cmd == "/start":
                info = f"Привет! Твой ADMIN_ID: <code>{config.admin_id}</code>. Участников: {len(state.members)}/6.\n\n"
                if missing:
                    info += "Нет данных для упоминаний: " + escape(", ".join(missing)) + "\n\n"
                await reply(message, info + HELP)
            else:
                await reply(message, HELP)
        elif cmd == "/cancel":
            await db.set_meta("clarification", "")
            await reply(message, "Контекст уточнения сброшен.")
        elif cmd == "/status":
            await reply(message, status(state))
        elif cmd == "/history":
            if len(args) > 1:
                raise BillingError("Формат: /history [ГГГГ-ММ]")
            period = valid_period(args[0]) if args else None
            await reply(message, history(events, state, period, config.timezone))
        elif cmd == "/bill":
            if len(args) not in (1, 2):
                raise BillingError("Формат: /bill 36 [ГГГГ-ММ]")
            await show_draft(message, "bill", {"total": cents(args[0]),
                "period": valid_period(args[1]) if len(args) == 2 else await default_period(), "date": None})
        elif cmd in ("/pay", "/prepay"):
            if len(args) < 2:
                raise BillingError("Формат: /pay Петя 3 или /prepay Петя 6")
            member = resolve_member(state.members, " ".join(args[:-1]))
            amount, months = None, None
            if cmd == "/pay":
                amount = cents(args[-1])
            else:
                try:
                    months = positive(int(args[-1]), 120)
                except ValueError:
                    raise BillingError("Укажите целое количество месяцев от 1 до 120.") from None
            await show_draft(message, "payment", {"payments": [
                {"member_id": member, "amount": amount, "months": months, "period": None}]})
        elif cmd == "/paid":
            if not args:
                raise BillingError("Формат: /paid Петя [ГГГГ-ММ]")
            period = None
            if len(args) > 1 and len(args[-1]) == 7 and args[-1][4] == "-":
                period = valid_period(args.pop())
            member = resolve_member(state.members, " ".join(args))
            await show_draft(message, "payment", {"payments": [
                {"member_id": member, "amount": None, "months": None, "period": period}]})
        elif cmd == "/correct":
            if len(args) != 2:
                raise BillingError("Формат: /correct ГГГГ-ММ 36")
            await show_draft(message, "correct", {"period": valid_period(args[0]), "total": cents(args[1])})
        elif cmd == "/undo":
            if len(args) != 1 or not args[0].isdigit():
                raise BillingError("Формат: /undo ID операции")
            await show_draft(message, "undo", {"target": int(args[0])})
        elif cmd in ("/remind", "/summary"):
            if cmd == "/remind" and reminder(state) is None:
                await reply(message, "Все расчёты закрыты.")
                return
            await db.enqueue(source(message) + ":group", "group",
                             "reminder" if cmd == "/remind" else "summary",
                             "" if cmd == "/remind" else summary(state))
            await reply(message, "Сообщение поставлено в очередь отправки в группу.")
            await notifications.deliver()
        else:
            await reply(message, "Неизвестная команда. Используй /help.")

    async def natural(message, text):
        state, _ = await db.snapshot()
        context = await db.get_meta("clarification", "")
        try:
            kind, payload = await parser.parse(text, state.members, await default_period(), context)
            await show_draft(message, kind, payload)
            await db.set_meta("clarification", "")
        except BillingError:
            await db.set_meta("clarification", text[:1800])
            raise

    @router.message()
    async def on_message(message: Message):
        if not authorised(message, config.admin_id):
            if (message.chat.type in ("group", "supergroup") and message.from_user
                and message.from_user.id == config.admin_id and (message.text or "").split("@")[0] == "/chatid"):
                await reply(message, f"GROUP_CHAT_ID: <code>{message.chat.id}</code>")
            return
        async with handling:
            try:
                if message.voice:
                    voice = message.voice
                    if (voice.file_size or 0) > 19_000_000 or voice.duration > 180:
                        raise BillingError("Голосовое должно быть не длиннее 3 минут и не больше 19 МБ.")
                    if voice.mime_type and voice.mime_type not in ("audio/ogg", "audio/opus", "audio/mpeg", "audio/mp4", "audio/webm"):
                        raise BillingError("Неподдерживаемый аудиоформат.")
                    suffix = {"audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/webm": ".webm"}.get(voice.mime_type, ".ogg")
                    with TemporaryDirectory(prefix="tabsplit-") as directory:
                        path = Path(directory) / ("voice" + suffix)
                        await message.bot.download(voice, destination=path, timeout=40)
                        text = await parser.transcribe(path)
                    await reply(message, "🎙 Распознал: " + escape(text[:1000]))
                    await natural(message, text)
                elif message.text:
                    if message.text.startswith("/"):
                        await command(message, message.text)
                    else:
                        await natural(message, message.text)
                else:
                    await reply(message, "Отправь текст или голосовое сообщение.")
            except (BillingError, ValueError) as exc:
                await reply(message, escape(str(exc)))
            except Exception:
                # Не помещаем содержимое сообщений, токены и детали API в ответ.
                import logging
                logging.getLogger(__name__).error("Не удалось обработать сообщение.")
                await reply(message, "Возникла техническая ошибка. Проверь /status и повтори действие при необходимости.")

    @router.callback_query(F.data.startswith("ok:") | F.data.startswith("no:"))
    async def confirm_callback(query: CallbackQuery):
        if (query.from_user.id != config.admin_id or not isinstance(query.message, Message)
                or query.message.chat.type != "private" or query.message.chat.id != config.admin_id):
            await query.answer("Действие недоступно", show_alert=True)
            return
        await query.answer()
        async with handling:
            action, draft_id = query.data.split(":", 1)
            try:
                if action == "no":
                    cancelled = await db.cancel(draft_id)
                    await reply(query.message, "Операция отменена." if cancelled else "Действие уже обработано.")
                else:
                    result, operation, content = await db.confirm(draft_id)
                    if result == "refreshed":
                        await query.message.edit_reply_markup(reply_markup=None)
                        await reply(query.message, "Данные изменились. Проверь новый расчёт.\n\n" + content, keyboard(draft_id))
                        return
                    if result == "already_applied":
                        await reply(query.message, f"Операция №{operation} уже сохранена.")
                    elif result == "applied":
                        state, _ = await db.snapshot()
                        await reply(query.message, f"✅ Операция №{operation} сохранена.\n\n" + status(state))
                        await notifications.deliver()
                    else:
                        await reply(query.message, "Действие уже отменено.")
                try:
                    await query.message.edit_reply_markup(reply_markup=None)
                except TelegramBadRequest:
                    pass
            except BillingError as exc:
                await reply(query.message, escape(str(exc)) + "\nСоздай новый запрос после уточнения.")
            except Exception:
                await reply(query.message, "Техническая ошибка. Проверь /status перед повторным действием.")
    return router
