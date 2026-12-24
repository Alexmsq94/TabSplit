from datetime import datetime
from html import escape, unescape
from zoneinfo import ZoneInfo
import re
from .billing import State, active_events, money


def chunks(text, max_length=3500):
    """Split into independently valid HTML messages."""
    current = ""
    for line in text.splitlines():
        if current and len(current) + len(line) + 1 > max_length:
            yield current
            current = ""
        if len(line) > max_length:
            if current:
                yield current
                current = ""
            plain = unescape(re.sub(r"<[^>]+>", "", line))
            for i in range(0, len(plain), 550):
                yield escape(plain[i:i + 550])
        else:
            current += ("\n" if current else "") + line
    if current:
        yield current


def member_label(member, tag=False):
    name = escape(member.name)
    if tag:
        if member.username:
            return "@" + escape(member.username.lstrip("@"))
        if member.telegram_id:
            return f'<a href="tg://user?id={member.telegram_id}">{name}</a>'
    return name


def status(state: State, tag=False) -> str:
    lines = ["<b>TabSplit · состояние расчётов</b>"]
    for member in state.members.values():
        debt = state.balance(member.id)
        if not member.active and not debt:
            continue
        name = member_label(member, tag and debt > 0)
        line = f"{'⏳' if debt else '✅'} {name} — {money(debt) if debt else 'долга нет'}"
        if state.advance[member.id]:
            line += f" · аванс: {state.advance[member.id]} мес."
        if state.credit[member.id]:
            line += f" · остаток: {money(state.credit[member.id])}"
        if debt:
            line += " (" + ", ".join(f"{c.period}: {money(c.remaining)}" for c in state.debts(member.id)) + ")"
        lines.append(line)
    lines.append(f"\n<b>Осталось собрать: {money(sum(state.balance(i) for i in state.members))}</b>")
    return "\n".join(lines)


def summary(state: State, period: str | None = None) -> str:
    if period is None:
        period = max(state.bills, default=None)
    if not period or period not in state.bills:
        return status(state, tag=True)
    bill = state.bills[period]
    lines = [f"<b>🎵 TabSplit · Spotify за {period}</b>",
             f"Списано: {money(bill.total)}"]
    shares = {c.amount for c in state.charges.values() if c.period == period}
    if len(shares) == 1:
        lines.append(f"С человека: {money(next(iter(shares)))}")
    else:
        lines.append("Доли: " + ", ".join(
            f"{member_label(state.members[c.member_id])} — {money(c.amount)}"
            for c in state.charges.values() if c.period == period))
    lines.append(status(state, tag=True))
    return "\n".join(lines)


def reminder(state: State) -> str | None:
    debts = [(member, state.balance(member.id)) for member in state.members.values()
             if not member.is_admin and state.balance(member.id)]
    if not debts:
        return None
    lines = ["<b>🔔 TabSplit · напоминание об оплате Spotify</b>"]
    for member, amount in debts:
        lines.append(f"{member_label(member, True)} — {money(amount)} (" +
                     ", ".join(c.period for c in state.debts(member.id)) + ")")
    lines.append(f"Всего: {money(sum(amount for _, amount in debts))}")
    return "\n".join(lines)


def preview(before: State, after: State, event: dict, duplicate=False) -> str:
    kind, data = event["kind"], event["payload"]
    lines = ["<b>Проверь операцию</b>"]
    if kind in ("bill", "correct"):
        lines.append(f"{'Новый счёт' if kind == 'bill' else 'Исправление счёта'} за {data['period']}: {money(data['total'])}")
        for charge in after.charges.values():
            if charge.period == data["period"]:
                lines.append(f"• {member_label(after.members[charge.member_id])}: {money(charge.amount)}")
    elif kind == "payment":
        for payment in data["payments"]:
            member = after.members[payment["member_id"]]
            amount = payment.get("amount")
            months = payment.get("months")
            line = f"• {member_label(member)}: {money(amount) if amount is not None else 'сумма перевода не указана'}"
            if months:
                line += f", оплачено месяцев: {months}. Месяц покрывается полностью."
                if amount is not None:
                    line += " Проверь согласованную сумму за эти месяцы."
            if payment.get("period"):
                line += f" · {payment['period']}"
            lines.append(line)
    else:
        lines.append(f"Отмена операции №{data['target']}. Зависимые расчёты будут пересчитаны.")
    if duplicate:
        lines.append("⚠️ Похожую операцию уже подтверждали. Проверь, что это новый перевод.")
    for member_id, member in after.members.items():
        old_debts = {c.period: c.remaining for c in before.debts(member_id)}
        new_debts = {c.period: c.remaining for c in after.debts(member_id)}
        changes = []
        for period in sorted(old_debts.keys() | new_debts.keys()):
            old, new = old_debts.get(period, 0), new_debts.get(period, 0)
            if old != new:
                changes.append(f"{period}: {money(old)} → {money(new)}")
        if before.advance[member_id] != after.advance[member_id]:
            changes.append(f"аванс {before.advance[member_id]} → {after.advance[member_id]} мес.")
        if before.credit[member_id] != after.credit[member_id]:
            changes.append(f"денежный остаток {money(before.credit[member_id])} → {money(after.credit[member_id])}")
        if changes:
            lines.append(f"{member_label(member)} — " + "; ".join(changes))
    if kind in ("undo", "correct"):
        lines.append("Проверь изменённые долги и остатки всех участников.")
    lines.append(f"\nОсталось собрать после операции: {money(sum(after.balance(i) for i in after.members))}")
    return "\n".join(lines)


def history(events: list[dict], state: State, period: str | None, zone=ZoneInfo("Europe/Minsk")) -> str:
    _, inactive = active_events(events)
    lines = ["<b>TabSplit · история</b>"]
    for event in reversed(events):
        payload = event["payload"]
        if period and payload.get("period") != period and not any(
            entry.period == period and entry.operation_id == event["id"] for entry in state.entries
        ):
            continue
        label = {"bill": "счёт", "payment": "оплата", "correct": "корректировка", "undo": "отмена"}[event["kind"]]
        created = datetime.fromisoformat(event["created_at"]).astimezone(zone).strftime("%Y-%m-%d %H:%M")
        line = f"№{event['id']} · {created} · {label}"
        if event["id"] in inactive:
            line += " (отменена)"
        if event["kind"] in ("bill", "correct"):
            line += f" {payload['period']}, {money(payload['total'])}"
        elif event["kind"] == "undo":
            line += f" №{payload['target']}"
        else:
            for item in payload["payments"]:
                member = state.members[item["member_id"]]
                line += f"\n  {member_label(member)}: "
                line += money(item["amount"]) if item.get("amount") is not None else "сумма не указана"
                if item.get("months"):
                    line += f", {item['months']} мес."
        lines.append(line)
        if not period and len(lines) >= 16:
            break
    return "\n".join(lines) if len(lines) > 1 else "Операций пока нет."
