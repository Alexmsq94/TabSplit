import asyncio
from datetime import datetime, timedelta, time, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from tabsplit.ai_parser import AIParser, Intent, Payment, validate_intent
from tabsplit.billing import BillingError, cents
from tabsplit.database import Database
from tabsplit.handlers import authorised, build_router, resolve_member
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage
from aiogram.types import Message, Update
from tabsplit.presentation import reminder
from tabsplit.scheduler import Notifications, billing_due


def roster():
    return [{"id": i, "name": name, "aliases": [], "username": f"member{i}",
             "telegram_id": i * 100, "is_admin": i == 1}
            for i, name in enumerate(["Админ", "Вася", "Петя", "Дима", "Саша", "Андрей"], 1)]


class BotStub:
    def __init__(self):
        self.send_message = AsyncMock()



class FakeTelegramSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendMessage):
            self.sent.append(method)
            return Message.model_validate({
                "message_id": 1000 + len(self.sent), "date": 1760000000,
                "chat": {"id": method.chat_id, "type": "private" if method.chat_id > 0 else "group"},
                "from": {"id": bot.id, "is_bot": True, "first_name": "TabSplit"},
                "text": method.text,
            })
        return True


class TabSplitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.path = str(Path(self.directory.name) / "test.db")
        self.db = Database(self.path)
        await self.db.open()
        await self.db.import_members(roster(), 100)
        self.counter = 0
        self.bot = BotStub()
        self.zone = ZoneInfo("Europe/Minsk")
        self.config = SimpleNamespace(admin_id=100, group_chat_id=-999, reminder_hours=48,
                                      billing_day=15, billing_time=time(12), timezone=self.zone)
        self.notices = Notifications(self.db, self.bot, self.config)

    async def asyncTearDown(self):
        await self.db.close()
        self.directory.cleanup()

    async def draft(self, kind, payload):
        self.counter += 1
        return await self.db.create_draft(kind, payload, f"message:{self.counter}")

    async def apply(self, kind, payload):
        draft = await self.draft(kind, payload)
        result, operation, _ = await self.db.confirm(draft["id"])
        self.assertEqual(result, "applied")
        return operation

    async def bill(self, period="2026-12", amount=3600):
        return await self.apply("bill", {"period": period, "total": amount, "date": None})

    async def pay(self, member, amount=None, months=None, period=None):
        return await self.apply("payment", {"payments": [
            {"member_id": member, "amount": amount, "months": months, "period": period}]})

    async def state(self):
        return (await self.db.snapshot())[0]

    async def test_monthly_share_and_advance(self):
        await self.pay(2, months=6)
        await self.bill()
        state = await self.state()
        self.assertEqual(state.advance[2], 5)
        self.assertEqual(state.balance(1), 0)
        self.assertEqual(state.balance(2), 0)
        self.assertEqual(sum(state.balance(i) for i in state.members), 2400)
        self.assertEqual({c.amount for c in state.charges.values()}, {600})
        self.assertNotIn("member2", reminder(state))

    async def test_rounding(self):
        await self.bill(amount=3599)
        state = await self.state()
        self.assertEqual(sum(c.amount for c in state.charges.values()), 3599)
        self.assertEqual({c.amount for c in state.charges.values()}, {599, 600})
        self.assertEqual(cents("35,99"), 3599)
        for invalid in ("0", "-1", "1.123", "nan", "Infinity"):
            with self.assertRaises(BillingError):
                cents(invalid)

    async def test_old_debt_and_partial(self):
        await self.bill("2026-11")
        await self.bill()
        self.assertEqual((await self.state()).balance(3), 1200)
        await self.pay(3, amount=300)
        state = await self.state()
        self.assertEqual(state.balance(3), 900)
        self.assertEqual(state.charges["2026-11", 3].remaining, 300)
        await self.pay(3, amount=300)
        self.assertEqual((await self.state()).balance(3), 600)

    async def test_six_month_payment(self):
        await self.bill()
        await self.pay(2, amount=3600, months=6)
        state = await self.state()
        self.assertEqual(state.balance(2), 0)
        self.assertEqual(state.advance[2], 5)
        await self.bill("2027-01", 4200)
        state = await self.state()
        self.assertEqual(state.balance(2), 0)
        self.assertEqual(state.advance[2], 4)
        self.assertEqual(sum(e.actual_transfer or 0 for e in state.entries if e.member_id == 2), 3600)

    async def test_six_month_payment_two_debts(self):
        await self.bill("2026-11")
        await self.bill()
        await self.pay(2, months=6)
        self.assertEqual((await self.state()).advance[2], 4)
        self.assertEqual((await self.state()).balance(2), 0)

    async def test_credit(self):
        await self.bill()
        await self.pay(3, amount=900)
        self.assertEqual((await self.state()).credit[3], 300)
        await self.bill("2027-01")
        state = await self.state()
        self.assertEqual(state.credit[3], 0)
        self.assertEqual(state.balance(3), 300)

    async def test_unknown_amount_does_not_invent_transfer(self):
        await self.bill()
        await self.pay(3)
        state = await self.state()
        self.assertEqual(state.balance(3), 0)
        self.assertIsNone(next(e for e in state.entries if e.member_id == 3 and e.kind == "payment").actual_transfer)
        with self.assertRaises(BillingError):
            await self.pay(3)

    async def test_no_double_bill_or_confirmation(self):
        await self.pay(2, months=6)
        draft = await self.draft("bill", {"period": "2026-12", "total": 3600, "date": None})
        one, two = await asyncio.gather(self.db.confirm(draft["id"]), self.db.confirm(draft["id"]))
        self.assertEqual(one[1], two[1])
        same = await self.db.create_draft("bill", {"period": "2026-12", "total": 3600}, draft["source"])
        self.assertEqual(same["id"], draft["id"])
        with self.assertRaises(BillingError):
            await self.bill()
        state, events = await self.db.snapshot()
        self.assertEqual(state.advance[2], 5)
        self.assertEqual(len(events), 2)

    async def test_correction_and_undo(self):
        await self.pay(2, months=6)
        await self.bill()
        payment = await self.pay(3, amount=600)
        correction = await self.apply("correct", {"period": "2026-12", "total": 4200})
        state = await self.state()
        self.assertEqual(state.balance(3), 100)
        self.assertEqual(state.advance[2], 5)
        await self.apply("undo", {"target": payment})
        self.assertEqual((await self.state()).balance(3), 700)
        await self.apply("undo", {"target": correction})
        self.assertEqual((await self.state()).balance(3), 600)
        self.assertEqual((await self.state()).advance[2], 5)

    async def test_undo_bill_restores_advance(self):
        await self.pay(2, months=6)
        bill = await self.bill()
        await self.apply("undo", {"target": bill})
        self.assertEqual((await self.state()).advance[2], 6)
        self.assertNotIn("2026-12", (await self.state()).bills)
        await self.bill()
        self.assertEqual((await self.state()).advance[2], 5)

    async def test_multiple_atomic_and_invalid(self):
        await self.bill()
        payload = {"payments": [{"member_id": 3}, {"member_id": 4}]}
        await self.apply("payment", payload)
        state = await self.state()
        self.assertEqual(state.balance(3), 0)
        self.assertEqual(state.balance(4), 0)
        with self.assertRaises(BillingError):
            await self.apply("payment", {"payments": [{"member_id": 2}, {"member_id": 999}]})
        self.assertEqual((await self.state()).balance(2), 600)

    async def test_refresh_stale_confirmation(self):
        await self.bill()
        draft = await self.draft("payment", {"payments": [{"member_id": 3, "amount": 300}]})
        await self.pay(3, amount=300)
        result, _, _ = await self.db.confirm(draft["id"])
        self.assertEqual(result, "refreshed")
        self.assertEqual((await self.state()).balance(3), 300)
        await self.db.confirm(draft["id"])
        self.assertEqual((await self.state()).balance(3), 0)

    async def test_restart_and_members_import(self):
        await self.pay(2, months=6)
        await self.bill()
        draft = await self.draft("payment", {"payments": [{"member_id": 3, "amount": 300}]})
        await self.db.set_meta("last_group_notice", "2026-12-20T10:00:00+00:00")
        await self.db.close()
        self.db = Database(self.path)
        await self.db.open()
        await self.db.import_members(roster(), 100)
        state = await self.state()
        self.assertEqual(state.advance[2], 5)
        self.assertEqual(state.balance(3), 600)
        self.assertEqual(await self.db.get_meta("last_group_notice"), "2026-12-20T10:00:00+00:00")
        self.assertEqual((await self.db.confirm(draft["id"]))[0], "refreshed")
        await self.db.confirm(draft["id"])
        self.assertEqual((await self.state()).balance(3), 300)

    async def test_scheduler_reminders(self):
        await self.pay(2, months=6)
        await self.bill()
        await self.notices.deliver()
        now = datetime.now(self.zone) + timedelta(hours=60)
        await self.notices.schedule(now)
        await self.notices.schedule(now)
        self.assertTrue(await self.db.notification_pending("reminder"))
        await self.notices.deliver()
        group_calls = [call for call in self.bot.send_message.call_args_list if call.args[0] == -999]
        self.assertEqual(len(group_calls), 2)
        self.assertNotIn("member2", group_calls[-1].args[1])
        for mid in range(3, 7):
            await self.pay(mid)
        self.assertIsNone(reminder(await self.state()))
        await self.notices.schedule(now + timedelta(days=10))
        self.assertFalse(await self.db.notification_pending("reminder"))

    async def test_group_error_does_not_rollback(self):
        await self.bill()
        self.bot.send_message.side_effect = RuntimeError("offline")
        await self.notices.deliver()
        self.assertIn("2026-12", (await self.state()).bills)
        self.assertTrue(await self.db.notification_pending("summary"))

    async def test_month_end_and_missed_billing(self):
        self.config.billing_day = 31
        self.assertEqual(billing_due("2027-02", self.config).day, 28)
        current = datetime(2027, 2, 28, 13, tzinfo=self.zone)
        await self.db.set_meta("first_period", "2027-01")
        await self.notices.schedule(current)
        await self.notices.schedule(current)
        await self.notices.deliver()
        messages = [call.args[1] for call in self.bot.send_message.call_args_list]
        self.assertEqual(len(messages), 2)
        self.assertTrue(any("2027-01" in message for message in messages))
        self.assertTrue(any("2027-02" in message for message in messages))

    async def test_full_telegram_confirmation_path(self):
        session = FakeTelegramSession()
        bot = Bot("123456:unit_test_token", session=session)
        dispatcher = Dispatcher()
        parser = SimpleNamespace(parse=AsyncMock(), transcribe=AsyncMock())
        notices = Notifications(self.db, bot, self.config)
        dispatcher.include_router(build_router(self.config, self.db, parser, notices))
        user = {"id": 100, "is_bot": False, "first_name": "Admin"}
        chat = {"id": 100, "type": "private"}
        unauthorized = {"id": 999, "is_bot": False, "first_name": "Outsider"}
        await dispatcher.feed_update(bot, Update.model_validate({
            "update_id": 1, "message": {"message_id": 1, "date": 1760000000,
                "chat": {"id": 999, "type": "private"}, "from": unauthorized, "text": "/bill 36 2026-12"}
        }))
        self.assertEqual(len(session.sent), 0)
        await dispatcher.feed_update(bot, Update.model_validate({
            "update_id": 2, "message": {"message_id": 2, "date": 1760000000,
                "chat": chat, "from": user, "text": "/bill 36 2026-12"}
        }))
        self.assertEqual(len((await self.db.snapshot())[1]), 0)
        sent = session.sent[-1]
        callback = sent.reply_markup.inline_keyboard[0][0].callback_data
        callback_message = {"message_id": 1001, "date": 1760000000, "chat": chat,
                            "from": {"id": 123456, "is_bot": True, "first_name": "TabSplit"},
                            "text": sent.text}
        for update_id, sender in ((3, unauthorized), (4, user), (5, user)):
            await dispatcher.feed_update(bot, Update.model_validate({
                "update_id": update_id, "callback_query": {
                    "id": str(update_id), "from": sender, "chat_instance": "test",
                    "message": callback_message, "data": callback}
            }))
            if update_id == 3:
                self.assertEqual(len((await self.db.snapshot())[1]), 0)
        self.assertEqual(len((await self.db.snapshot())[1]), 1)
        self.assertEqual(len([m for m in session.sent if m.chat_id == -999]), 1)
        self.assertEqual((await self.state()).balance(3), 600)
        await bot.session.close()

    async def test_billing_reminder_outage_does_not_queue_backlog(self):
        first = datetime(2027, 2, 15, 13, tzinfo=self.zone)
        await self.notices.schedule(first)
        await self.notices.schedule(first + timedelta(days=1))
        await self.notices.schedule(first + timedelta(days=2))
        queued = [row for row in await self.db.pending_notifications() if row["kind"] == "billing"]
        self.assertEqual(len(queued), 1)

    async def test_auth_and_ai_validation(self):
        private = SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=100))
        self.assertTrue(authorised(private, 100))
        private.from_user.id = 101
        self.assertFalse(authorised(private, 100))
        private.from_user.id = 100
        private.chat.type = "group"
        self.assertFalse(authorised(private, 100))
        state = await self.state()
        model = Intent(intent="payment_received", total_amount_cents=None, period=None, actual_date=None,
                       payments=[Payment(member_id=3, amount_cents=None, months_covered=None, period=None),
                                 Payment(member_id=4, amount_cents=None, months_covered=None, period=None)], reason=None)
        kind, payload = validate_intent(model, state.members, "2026-12")
        self.assertEqual(kind, "payment")
        self.assertEqual(len(payload["payments"]), 2)
        self.assertEqual(resolve_member(state.members, "@member3"), 3)
        with self.assertRaises(BillingError):
            validate_intent(model.model_copy(update={"payments": [model.payments[0].model_copy(update={"member_id": 99})]}),
                            state.members, "2026-12")
        ai = AIParser(SimpleNamespace(openai_key="", parser_model="mock", transcription_model="mock"))
        ai.client = SimpleNamespace(responses=SimpleNamespace(parse=AsyncMock(side_effect=RuntimeError("offline"))))
        with self.assertRaises(BillingError):
            await ai.parse("Петя оплатил", state.members, "2026-12")
        ai.client.responses.parse.side_effect = None
        ai.client.responses.parse.return_value = SimpleNamespace(output_parsed=model)
        self.assertEqual((await ai.parse("Петя и Дима оплатили", state.members, "2026-12"))[0], "payment")
        self.assertEqual(len((await self.db.snapshot())[1]), 0)


if __name__ == "__main__":
    unittest.main()
