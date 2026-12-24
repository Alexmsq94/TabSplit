"""Восстановление расписания и очередь исходящих сообщений."""
import asyncio
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
import logging

from aiogram.exceptions import TelegramRetryAfter
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .presentation import chunks, reminder


def billing_due(period: str, config) -> datetime:
    year, month = map(int, period.split("-"))
    day = min(config.billing_day, monthrange(year, month)[1])
    return datetime.combine(date(year, month, day), config.billing_time, config.timezone)


def periods_between(first: str, last: str):
    year, month = map(int, first.split("-"))
    while (period := f"{year:04d}-{month:02d}") <= last:
        yield period
        month += 1
        if month > 12:
            month = 1
            year += 1


class Notifications:
    def __init__(self, db, bot, config):
        self.db, self.bot, self.config = db, bot, config
        self.lock = asyncio.Lock()
        self.log = logging.getLogger(__name__)

    async def schedule(self, now=None):
        now = now or datetime.now(self.config.timezone)
        period = now.strftime("%Y-%m")
        first = await self.db.get_meta("first_period")
        if first is None:
            first = period
            await self.db.set_meta("first_period", period)
        state, _ = await self.db.snapshot()
        missing = [p for p in periods_between(first, period)
                   if p not in state.bills and billing_due(p, self.config) <= now]
        if period in missing:
            await self.db.set_meta("last_billing_context", period)
            if not await self.db.notification_pending("billing"):
                await self.db.enqueue(f"billing:{now.date()}:{period}", "admin", "billing",
                    f"🎵 Сегодня пора проверить списание Spotify за {period}. "
                    "Надиктуй голосовым или напиши сумму в BYN.")
        old = [p for p in missing if p < period]
        if old and not await self.db.notification_pending("missed"):
            await self.db.enqueue("missed:" + ",".join(old), "admin", "missed",
                "Пропущены счета за " + ", ".join(old) + ". Добавь их командой /bill сумма ГГГГ-ММ.")
        if not reminder(state):
            return
        last = await self.db.get_meta("last_group_notice")
        outstanding_summary = await self.db.notification_pending("summary")
        if outstanding_summary or await self.db.notification_pending("reminder"):
            return
        # Начинаем отсчёт с публикации сводки. При восстановлении старой базы
        # без даты отправки используем время последнего начисления.
        if last is None:
            return
        due = datetime.fromisoformat(last) + timedelta(hours=self.config.reminder_hours)
        if now.astimezone(timezone.utc) >= due:
            await self.db.enqueue(f"reminder:{last}", "group", "reminder", "")

    async def deliver(self):
        async with self.lock:
            for notice in await self.db.pending_notifications():
                body = notice["body"]
                if notice["kind"] == "reminder":
                    state, _ = await self.db.snapshot()
                    body = reminder(state)
                    if body is None:
                        await self.db.discard(notice["id"])
                        continue
                if notice["kind"] == "billing":
                    state, _ = await self.db.snapshot()
                    period = notice["dedupe"].split(":")[-1]
                    if period in state.bills:
                        await self.db.discard(notice["id"])
                        continue
                if notice["kind"] == "missed":
                    state, _ = await self.db.snapshot()
                    missing = [period for period in notice["dedupe"].removeprefix("missed:").split(",") if period not in state.bills]
                    if not missing:
                        await self.db.discard(notice["id"])
                        continue
                    body = "Пропущены счета за " + ", ".join(missing) + ". Добавь их командой /bill сумма ГГГГ-ММ."
                chat = self.config.admin_id if notice["chat"] == "admin" else self.config.group_chat_id
                try:
                    for part in chunks(body):
                        await self.bot.send_message(chat, part, parse_mode="HTML")
                    await self.db.sent(notice["id"], notice["kind"])
                except Exception as exc:
                    delay = exc.retry_after if isinstance(exc, TelegramRetryAfter) else min(3600, 30 * 2 ** min(notice["attempts"], 7))
                    await self.db.retry(notice["id"], (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat())
                    self.log.warning("Не отправлено уведомление %s (%s), повтор через %s с.", notice["id"], type(exc).__name__, delay)
                    # Сообщаем администратору об ошибке доступа к группе через очередь.
                    if notice["chat"] == "group":
                        await self.db.enqueue(f"delivery-error:{notice['id']}", "admin", "error",
                            "⚠️ TabSplit не смог отправить сообщение в группу. Проверь GROUP_CHAT_ID и права бота. "
                            "Финансовые данные сохранены. Бот повторит отправку.")

    async def tick(self):
        await self.schedule()
        await self.deliver()

    def start(self):
        scheduler = AsyncIOScheduler(timezone=self.config.timezone)
        scheduler.add_job(self.tick, "interval", seconds=30, max_instances=1, coalesce=True)
        scheduler.start()
        return scheduler
