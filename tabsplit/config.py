from dataclasses import dataclass
from datetime import time
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    bot_token: str
    openai_key: str
    admin_id: int
    group_chat_id: int
    billing_day: int
    billing_time: time
    timezone: ZoneInfo
    reminder_hours: int
    db_path: str
    transcription_model: str
    parser_model: str

    @classmethod
    def load(cls, *, require_bot=True):
        load_dotenv()
        try:
            token = os.getenv("BOT_TOKEN", "").strip()
            admin = int(os.getenv("ADMIN_ID", "0"))
            group = int(os.getenv("GROUP_CHAT_ID", "0"))
            day = int(os.getenv("BILLING_DAY", "15"))
            interval = int(os.getenv("REMINDER_INTERVAL_HOURS", "48"))
            billing_time = time.fromisoformat(os.getenv("BILLING_TIME", "12:00"))
            zone = ZoneInfo(os.getenv("TIMEZONE", "Europe/Minsk"))
            if billing_time.tzinfo is not None or not 1 <= day <= 31 or not 1 <= interval <= 720:
                raise ValueError
            if admin <= 0:
                raise ValueError("ADMIN_ID должен быть положительным числом")
            if require_bot and (not token or ":" not in token or group >= 0):
                raise ValueError("укажите BOT_TOKEN и отрицательный GROUP_CHAT_ID")
            db_path = os.getenv("DB_PATH", "data/tabsplit.db")
            if not db_path.strip():
                raise ValueError("укажите DB_PATH")
        except (ValueError, KeyError) as exc:
            raise ValueError(f"Проверьте настройки .env: {exc}") from None
        return cls(token, os.getenv("OPENAI_API_KEY", "").strip(), admin, group,
                   day, billing_time, zone, interval, str(Path(db_path)),
                   os.getenv("TRANSCRIPTION_MODEL", "gpt-transcribe"),
                   os.getenv("PARSER_MODEL", "gpt-4o-mini"))
