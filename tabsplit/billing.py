"""Детерминированный расчёт по журналу операций."""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
import re


class BillingError(ValueError):
    pass


def cents(value: str) -> int:
    try:
        amount = Decimal(value.strip().replace(",", "."))
        if not amount.is_finite() or not 0 < amount <= 1_000_000:
            raise ValueError
        result = amount * 100
        if result != result.to_integral_value():
            raise ValueError
        return int(result)
    except (ValueError, InvalidOperation):
        raise BillingError("Укажите положительную сумму BYN с точностью до двух знаков.") from None


def money(value: int) -> str:
    return f"{Decimal(value) / 100:.2f} BYN".replace(".", ",")


def valid_period(period: str) -> str:
    if not isinstance(period, str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        raise BillingError("Месяц должен быть в формате ГГГГ-ММ.")
    try:
        date.fromisoformat(period + "-01")
    except ValueError:
        raise BillingError("Некорректный месяц.") from None
    return period


def positive(value: int, limit: int = 100_000_000) -> int:
    if type(value) is not int or not 0 < value <= limit:
        raise BillingError("Некорректное положительное число.")
    return value


@dataclass
class Member:
    id: int
    name: str
    username: str | None
    telegram_id: int | None
    aliases: list[str]
    is_admin: bool
    active: bool = True


@dataclass
class Charge:
    member_id: int
    period: str
    amount: int
    remaining: int
    method: str = "unpaid"
    closed_at: str | None = None


@dataclass
class Bill:
    period: str
    total: int
    date: str | None
    operation_id: int


@dataclass
class Entry:
    operation_id: int
    kind: str
    member_id: int | None
    period: str | None = None
    amount: int | None = None
    actual_transfer: int | None = None
    months: int | None = None


@dataclass
class State:
    members: dict[int, Member]
    bills: dict[str, Bill] = field(default_factory=dict)
    charges: dict[tuple[str, int], Charge] = field(default_factory=dict)
    advance: dict[int, int] = field(default_factory=dict)
    credit: dict[int, int] = field(default_factory=dict)
    entries: list[Entry] = field(default_factory=list)

    def __post_init__(self):
        self.advance = dict.fromkeys(self.members, 0)
        self.credit = dict.fromkeys(self.members, 0)

    def debts(self, member_id: int) -> list[Charge]:
        return sorted(
            (charge for charge in self.charges.values()
             if charge.member_id == member_id and charge.remaining > 0),
            key=lambda charge: charge.period,
        )

    def balance(self, member_id: int) -> int:
        return sum(charge.remaining for charge in self.debts(member_id))

    def close(self, charge: Charge, amount: int, method: str, event: dict):
        if amount <= 0 or amount > charge.remaining:
            raise BillingError("Некорректное погашение.")
        charge.remaining -= amount
        charge.method = method if charge.method in ("unpaid", method) else "mixed"
        if charge.remaining == 0:
            charge.closed_at = event["created_at"]
        self.entries.append(Entry(event["id"], method, charge.member_id, charge.period, amount))

    def check_member(self, member_id: int):
        if type(member_id) is not int or member_id not in self.members:
            raise BillingError("Неизвестный участник.")
        if self.members[member_id].is_admin:
            raise BillingError("Доля администратора закрывается при начислении.")

    def new_bill(self, event: dict, payload: dict):
        period = valid_period(payload["period"])
        total = positive(payload["total"])
        if period in self.bills:
            raise BillingError(f"Счёт за {period} уже создан. Используйте /correct.")
        ids = payload["member_ids"]
        admin = payload["admin_id"]
        if len(ids) != 6 or len(set(ids)) != 6 or admin not in ids or any(i not in self.members for i in ids):
            raise BillingError("Необходимо настроить шесть участников.")
        actual_date = payload.get("date")
        if actual_date:
            try:
                date.fromisoformat(actual_date)
            except ValueError:
                raise BillingError("Некорректная дата списания.") from None
        self.bills[period] = Bill(period, total, actual_date, event["id"])
        share, remainder = divmod(total, 6)
        for index, member_id in enumerate(sorted(ids)):
            amount = share + (index < remainder)
            charge = Charge(member_id, period, amount, amount)
            self.charges[period, member_id] = charge
            self.entries.append(Entry(event["id"], "bill", member_id, period, amount))
            if member_id == admin:
                if amount:
                    self.close(charge, amount, "admin", event)
            elif self.advance[member_id]:
                self.advance[member_id] -= 1
                self.entries.append(Entry(event["id"], "advance_used", member_id, period, months=-1))
                if amount:
                    self.close(charge, amount, "advance", event)
            elif amount and self.credit[member_id]:
                used = min(amount, self.credit[member_id])
                self.credit[member_id] -= used
                self.close(charge, used, "credit", event)
            if charge.remaining == 0 and charge.closed_at is None:
                charge.closed_at = event["created_at"]

    def payment(self, event: dict, payment: dict):
        member_id = payment["member_id"]
        self.check_member(member_id)
        amount = payment.get("amount")
        months = payment.get("months")
        period = payment.get("period")
        if amount is not None:
            positive(amount)
        if months is not None:
            positive(months, 120)
        debts = self.debts(member_id)
        if period:
            valid_period(period)
            if months and months > 1:
                raise BillingError("Для аванса на несколько месяцев укажите количество без отдельного периода.")
            debts = [charge for charge in debts if charge.period == period]
            if not debts:
                raise BillingError(f"Нет открытого долга за {period}.")
        self.entries.append(Entry(event["id"], "payment", member_id, period, actual_transfer=amount))
        if months is not None:
            covered = debts[:months]
            for charge in covered:
                self.close(charge, charge.remaining, "paid_month", event)
            extra = months - len(covered)
            self.advance[member_id] += extra
            if extra:
                self.entries.append(Entry(event["id"], "advance_added", member_id, months=extra))
        elif amount is None:
            if not debts:
                raise BillingError(f"{self.members[member_id].name}: открытых долгов нет. Уточните предоплату.")
            self.close(debts[0], debts[0].remaining, "paid", event)
        else:
            remaining = amount
            for charge in debts:
                if remaining == 0:
                    break
                allocated = min(remaining, charge.remaining)
                self.close(charge, allocated, "cash", event)
                remaining -= allocated
            if remaining:
                self.credit[member_id] += remaining
                self.entries.append(Entry(event["id"], "credit_added", member_id, amount=remaining))


def active_events(events: list[dict]) -> tuple[list[dict], set[int]]:
    """Отмена сохраняется в журнале и исключает соответствующее действие из расчёта."""
    inactive = set()
    for event in reversed(events):
        if event["id"] not in inactive and event["kind"] == "undo":
            inactive.add(event["payload"]["target"])
    return [event for event in events if event["id"] not in inactive], inactive


def replay(members: dict[int, Member], events: list[dict]) -> State:
    state = State(members)
    active, _ = active_events(events)
    corrections = {
        event["payload"]["target"]: event["payload"]
        for event in active if event["kind"] == "correct"
    }
    active_bill_ids = {event["id"] for event in active if event["kind"] == "bill"}
    if set(corrections) - active_bill_ids:
        raise BillingError("Сначала отмените зависимые корректировки счёта.")
    for event in active:
        kind, payload = event["kind"], event["payload"]
        if kind == "bill":
            adjusted = payload | corrections.get(event["id"], {})
            state.new_bill(event, adjusted)
        elif kind == "payment":
            for payment in payload["payments"]:
                state.payment(event, payment)
    return state


def prepare_payload(kind: str, payload: dict, state: State, events: list[dict]) -> dict:
    payload = dict(payload)
    if kind == "bill":
        members = [member for member in state.members.values() if member.active]
        admins = [member.id for member in members if member.is_admin]
        if len(members) != 6 or len(admins) != 1:
            raise BillingError("Сначала настройте шесть участников и одного администратора.")
        payload["member_ids"] = [member.id for member in members]
        payload["admin_id"] = admins[0]
    elif kind == "payment":
        payments = payload.get("payments", [])
        if not payments or len(payments) > 6:
            raise BillingError("Укажите от одного до шести платежей.")
        ids = [payment["member_id"] for payment in payments]
        if len(set(ids)) != len(ids):
            raise BillingError("Участник указан несколько раз. Уточните платежи.")
        for member_id in ids:
            if member_id not in state.members or not state.members[member_id].active:
                raise BillingError("Неизвестный или неактивный участник.")
    elif kind == "correct":
        period = valid_period(payload["period"])
        if period not in state.bills:
            raise BillingError("Счёт за этот период не найден.")
        payload["target"] = state.bills[period].operation_id
        positive(payload["total"])
    elif kind == "undo":
        active, _ = active_events(events)
        if not any(event["id"] == payload["target"] and event["kind"] != "undo" for event in active):
            raise BillingError("Активная операция с таким ID не найдена.")
    else:
        raise BillingError("Неизвестная операция.")
    return payload
