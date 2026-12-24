"""SQLite, журнал подтверждений и восстановимые представления расчётов."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import uuid

import aiosqlite

from .billing import Member, BillingError, prepare_payload, replay
from .presentation import preview, summary

SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT,
    telegram_id INTEGER UNIQUE, aliases TEXT NOT NULL,
    is_admin INTEGER NOT NULL, active INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
    created_at TEXT NOT NULL, source TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS bills (
    period TEXT PRIMARY KEY, total INTEGER NOT NULL, date TEXT,
    operation_id INTEGER NOT NULL REFERENCES operations(id)
);
CREATE TABLE IF NOT EXISTS member_bills (
    period TEXT REFERENCES bills(period), member_id INTEGER REFERENCES members(id),
    amount INTEGER NOT NULL, remaining INTEGER NOT NULL CHECK(remaining >= 0),
    method TEXT NOT NULL, closed_at TEXT, PRIMARY KEY(period, member_id)
);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY, operation_id INTEGER NOT NULL REFERENCES operations(id),
    kind TEXT NOT NULL, member_id INTEGER REFERENCES members(id), period TEXT,
    amount INTEGER, actual_transfer INTEGER, months INTEGER
);
CREATE TABLE IF NOT EXISTS balances (
    member_id INTEGER PRIMARY KEY REFERENCES members(id),
    advance INTEGER NOT NULL CHECK(advance >= 0), credit INTEGER NOT NULL CHECK(credit >= 0)
);
CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY, source TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
    payload TEXT NOT NULL, revision INTEGER NOT NULL, preview TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', operation_id INTEGER REFERENCES operations(id)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, dedupe TEXT UNIQUE NOT NULL, chat TEXT NOT NULL,
    kind TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL,
    sent_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, next_attempt TEXT NOT NULL,
    discarded INTEGER NOT NULL DEFAULT 0
);
"""


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class Database:
    def __init__(self, path: str):
        self.path = path
        self.lock = asyncio.Lock()
        self.conn = None

    async def open(self):
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path, isolation_level=None)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA foreign_keys=ON")
        await self.conn.execute("PRAGMA busy_timeout=5000")
        await self.conn.execute("PRAGMA journal_mode=WAL")
        version = (await self.fetchone("PRAGMA user_version"))[0]
        if version > 1:
            raise RuntimeError("База создана более новой версией TabSplit.")
        await self.conn.executescript("BEGIN IMMEDIATE;" + SCHEMA + "PRAGMA user_version=1; COMMIT;")

    async def close(self):
        if self.conn:
            await self.conn.close()

    async def fetchall(self, sql, args=()):
        async with self.conn.execute(sql, args) as cursor:
            return await cursor.fetchall()

    async def fetchone(self, sql, args=()):
        async with self.conn.execute(sql, args) as cursor:
            return await cursor.fetchone()

    @asynccontextmanager
    async def atomic(self):
        async with self.lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def _meta(self, key, default=None):
        row = await self.fetchone("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    async def _set_meta(self, key, value):
        await self.conn.execute(
            "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    async def get_meta(self, key, default=None):
        async with self.lock:
            return await self._meta(key, default)

    async def set_meta(self, key, value):
        async with self.atomic():
            await self._set_meta(key, value)

    async def _read(self):
        members = {}
        for row in await self.fetchall("SELECT * FROM members ORDER BY id"):
            data = dict(row)
            data["aliases"] = json.loads(data["aliases"])
            data["active"] = bool(data["active"])
            data["is_admin"] = bool(data["is_admin"])
            members[data["id"]] = Member(**data)
        events = []
        for row in await self.fetchall("SELECT * FROM operations ORDER BY id"):
            event = dict(row)
            event["payload"] = json.loads(event["payload"])
            events.append(event)
        return members, events, replay(members, events)

    async def snapshot(self):
        async with self.lock:
            _, events, state = await self._read()
            return state, events

    async def _revision(self):
        return int(await self._meta("revision", "0"))

    async def _project(self, state):
        for table in ("transactions", "member_bills", "bills", "balances"):
            await self.conn.execute(f"DELETE FROM {table}")
        await self.conn.executemany("INSERT INTO bills VALUES (?,?,?,?)", [
            (b.period, b.total, b.date, b.operation_id) for b in state.bills.values()
        ])
        await self.conn.executemany("INSERT INTO member_bills VALUES (?,?,?,?,?,?)", [
            (c.period, c.member_id, c.amount, c.remaining, c.method, c.closed_at)
            for c in state.charges.values()
        ])
        await self.conn.executemany("""INSERT INTO transactions
            (operation_id, kind, member_id, period, amount, actual_transfer, months)
            VALUES (?,?,?,?,?,?,?)""", [
            (e.operation_id, e.kind, e.member_id, e.period, e.amount, e.actual_transfer, e.months)
            for e in state.entries
        ])
        await self.conn.executemany("INSERT INTO balances VALUES (?,?,?)", [
            (i, state.advance[i], state.credit[i]) for i in state.members
        ])

    async def import_members(self, records: list[dict], admin_id: int):
        if not isinstance(records, list) or len(records) != 6 or any(not isinstance(r, dict) for r in records):
            raise BillingError("В members.json должно быть шесть участников.")
        ids = [record.get("id") for record in records]
        if any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != 6:
            raise BillingError("ID участников должны быть уникальными положительными числами.")
        if sum(record.get("is_admin") is True for record in records) != 1:
            raise BillingError("Требуется один администратор.")
        async with self.atomic():
            existing, events, _ = await self._read()
            if events and set(ids) != set(existing):
                raise BillingError("После начала учёта нельзя менять внутренние ID участников.")
            for record in records:
                name = record.get("name")
                aliases = record.get("aliases", [])
                username = record.get("username") or None
                telegram_id = record.get("telegram_id")
                if not isinstance(name, str) or not name.strip() or len(name) > 80:
                    raise BillingError("Укажите имена всех участников (до 80 символов).")
                if not isinstance(aliases, list) or any(not isinstance(a, str) or not a.strip() for a in aliases):
                    raise BillingError("Псевдонимы должны быть списком строк.")
                if username and (not isinstance(username, str) or not re.fullmatch(r"@?[A-Za-z0-9_]{1,32}", username)):
                    raise BillingError("Некорректный username.")
                if record.get("is_admin"):
                    telegram_id = admin_id
                if telegram_id is not None and (type(telegram_id) is not int or telegram_id <= 0):
                    raise BillingError("Некорректный Telegram ID.")
                mid = record["id"]
                if events and mid in existing and existing[mid].is_admin != bool(record.get("is_admin")):
                    raise BillingError("Нельзя менять администратора в существующей истории.")
                await self.conn.execute("""INSERT INTO members VALUES (?,?,?,?,?,?,1)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name, username=excluded.username,
                    telegram_id=excluded.telegram_id, aliases=excluded.aliases, is_admin=excluded.is_admin, active=1""",
                    (mid, name.strip(), username, telegram_id, encode(aliases), int(bool(record.get("is_admin")))))
            if not events:
                await self.conn.execute("DELETE FROM balances")
                await self.conn.execute("DELETE FROM members WHERE id NOT IN (?,?,?,?,?,?)", ids)
            _, _, state = await self._read()
            await self._project(state)
            await self._set_meta("revision", await self._revision() + 1)

    async def create_draft(self, kind, payload, source):
        async with self.atomic():
            existing = await self.fetchone("SELECT * FROM drafts WHERE source=?", (source,))
            if existing:
                return dict(existing)
            members, events, before = await self._read()
            payload = prepare_payload(kind, payload, before, events)
            candidate = self._candidate(kind, payload, events, source)
            after = replay(members, events + [candidate])
            duplicate = kind == "payment" and any(
                event["kind"] == kind and event["payload"] == payload for event in events[-15:]
            )
            draft_id = uuid.uuid4().hex
            content = preview(before, after, candidate, duplicate)
            await self.conn.execute("INSERT INTO drafts (id,source,kind,payload,revision,preview) VALUES (?,?,?,?,?,?)",
                                    (draft_id, source, kind, encode(payload), await self._revision(), content))
            return dict(await self.fetchone("SELECT * FROM drafts WHERE id=?", (draft_id,)))

    @staticmethod
    def _candidate(kind, payload, events, source):
        return {"id": events[-1]["id"] + 1 if events else 1, "kind": kind,
                "payload": payload, "created_at": utcnow(), "source": source}

    async def confirm(self, draft_id):
        async with self.atomic():
            row = await self.fetchone("SELECT * FROM drafts WHERE id=?", (draft_id,))
            if not row:
                raise BillingError("Подтверждение не найдено.")
            if row["status"] != "pending":
                return ("already_applied" if row["status"] == "applied" else row["status"]), row["operation_id"], row["preview"]
            members, events, before = await self._read()
            payload = prepare_payload(row["kind"], json.loads(row["payload"]), before, events)
            candidate = self._candidate(row["kind"], payload, events, row["source"])
            after = replay(members, events + [candidate])
            revision = await self._revision()
            if revision != row["revision"]:
                content = preview(before, after, candidate, duplicate=row["kind"] == "payment" and
                                  any(e["kind"] == "payment" and e["payload"] == payload for e in events[-15:]))
                await self.conn.execute("UPDATE drafts SET revision=?,payload=?,preview=? WHERE id=?",
                                        (revision, encode(payload), content, draft_id))
                return "refreshed", None, content
            op_id = candidate["id"]
            await self.conn.execute("INSERT INTO operations VALUES (?,?,?,?,?)",
                                    (op_id, candidate["kind"], encode(payload), candidate["created_at"], candidate["source"]))
            await self._project(after)
            await self._set_meta("revision", revision + 1)
            await self.conn.execute("UPDATE drafts SET status='applied',operation_id=? WHERE id=?", (op_id, draft_id))
            if candidate["kind"] in ("bill", "correct", "undo"):
                period = payload.get("period")
                await self._enqueue(f"operation:{op_id}", "group", "summary", summary(after, period))
            if candidate["kind"] == "bill":
                await self._set_meta("last_billing_context", "")
                await self._set_meta("first_period", await self._meta("first_period", payload["period"]))
            return "applied", op_id, row["preview"]

    async def cancel(self, draft_id):
        async with self.atomic():
            cursor = await self.conn.execute("UPDATE drafts SET status='cancelled' WHERE id=? AND status='pending'", (draft_id,))
            return cursor.rowcount == 1

    async def _enqueue(self, key, chat, kind, body):
        now = utcnow()
        await self.conn.execute("""INSERT OR IGNORE INTO outbox
            (dedupe,chat,kind,body,created_at,next_attempt) VALUES (?,?,?,?,?,?)""",
            (key, chat, kind, body, now, now))

    async def enqueue(self, key, chat, kind, body):
        async with self.atomic():
            await self._enqueue(key, chat, kind, body)

    async def pending_notifications(self):
        async with self.lock:
            return [dict(row) for row in await self.fetchall(
                "SELECT * FROM outbox WHERE sent_at IS NULL AND discarded=0 AND next_attempt<=? ORDER BY id", (utcnow(),))]

    async def notification_pending(self, kind):
        async with self.lock:
            return bool(await self.fetchone("SELECT 1 FROM outbox WHERE kind=? AND sent_at IS NULL AND discarded=0", (kind,)))

    async def sent(self, key, kind):
        async with self.atomic():
            await self.conn.execute("UPDATE outbox SET sent_at=? WHERE id=?", (utcnow(), key))
            if kind in ("reminder", "summary"):
                await self._set_meta("last_group_notice", utcnow())

    async def retry(self, key, next_attempt):
        async with self.atomic():
            await self.conn.execute("UPDATE outbox SET attempts=attempts+1,next_attempt=? WHERE id=?", (next_attempt, key))

    async def discard(self, key):
        async with self.atomic():
            await self.conn.execute("UPDATE outbox SET discarded=1 WHERE id=?", (key,))
