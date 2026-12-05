"""從環境變數讀設定。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .db import DB


ROLES = {"butler": "管家", "finance": "財務", "work": "工作"}


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass(frozen=True)
class Settings:
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    tokens: dict = field(default_factory=lambda: {
        "butler": _env("BUTLER_TOKEN"),
        "finance": _env("FINANCE_TOKEN"),
        "work": _env("WORK_TOKEN"),
    })
    owner_id: int = field(default_factory=lambda: int(_env("OWNER_ID", "0") or 0))
    channels: dict = field(default_factory=lambda: {
        "butler": _env("CHANNEL_BUTLER", "管家"),
        "finance": _env("CHANNEL_FINANCE", "財務"),
        "work": _env("CHANNEL_WORK", "工作"),
        "council": _env("CHANNEL_COUNCIL", "助手會議室"),
        "relay": _env("CHANNEL_RELAY", "office-relay"),
    })
    names: dict = field(default_factory=lambda: {
        "butler": _env("BUTLER_NAME", "阿福"),
        "finance": _env("FINANCE_NAME", "錢董"),
        "work": _env("WORK_NAME", "老王"),
    })
    owner_title: str = field(default_factory=lambda: _env("OWNER_TITLE", "少爺"))
    office_enabled: bool = field(default_factory=lambda: _env("OFFICE_ENABLED", "true").lower() in ("1", "true", "yes"))
    model_default: str = field(default_factory=lambda: _env("MODEL_DEFAULT", "claude-haiku-5-5"))
    model_deep: str = field(default_factory=lambda: _env("MODEL_DEEP", "claude-sonnet-5-5"))
    timezone: str = field(default_factory=lambda: _env("TIMEZONE", "Asia/Taipei"))
    butler_evening: str = field(default_factory=lambda: _env("BUTLER_EVENING", "21:30"))
    butler_morning: str = field(default_factory=lambda: _env("BUTLER_MORNING", "07:30"))
    finance_tw_pre: str = field(default_factory=lambda: _env("FINANCE_TW_PRE", "08:30"))
    finance_tw_close: str = field(default_factory=lambda: _env("FINANCE_TW_CLOSE", "14:00"))
    finance_us_pre: str = field(default_factory=lambda: _env("FINANCE_US_PRE", "21:00"))
    work_evening: str = field(default_factory=lambda: _env("WORK_EVENING", "18:30"))
    weekly_report: str = field(default_factory=lambda: _env("WEEKLY_REPORT", "20:00"))
    notion_token: str = field(default_factory=lambda: _env("NOTION_TOKEN"))
    notion_parent_page: str = field(default_factory=lambda: _env("NOTION_PARENT_PAGE"))
    notion_sync_minutes: int = field(default_factory=lambda: int(_env("NOTION_SYNC_MINUTES", "15")))
    notable_move_pct: float = field(default_factory=lambda: float(_env("NOTABLE_MOVE_PCT", "3")))
    news_move_pct: float = field(default_factory=lambda: float(_env("NEWS_MOVE_PCT", "5")))
    news_daily_limit: int = field(default_factory=lambda: int(_env("NEWS_DAILY_LIMIT", "3")))
    news_max_searches: int = field(default_factory=lambda: int(_env("NEWS_MAX_SEARCHES", "1")))
    model_news: str = field(default_factory=lambda: _env("MODEL_NEWS"))
    dividend_remind: str = field(default_factory=lambda: _env("DIVIDEND_REMIND", "19:30"))
    tech_tw: str = field(default_factory=lambda: _env("TECH_TW", "14:10"))
    tech_us: str = field(default_factory=lambda: _env("TECH_US", "05:30"))
    tw_fee_rate: float = field(default_factory=lambda: float(_env("TW_FEE_RATE", "0.001425")))
    tw_fee_discount: float = field(default_factory=lambda: float(_env("TW_FEE_DISCOUNT", "1")))
    tw_min_fee: float = field(default_factory=lambda: float(_env("TW_MIN_FEE", "1")))
    alert_check_minutes: int = field(default_factory=lambda: int(_env("ALERT_CHECK_MINUTES", "5")))
    remind_before_minutes: int = field(default_factory=lambda: int(_env("REMIND_BEFORE_MINUTES", "30")))
    db_path: str = field(default_factory=lambda: _env("DB_PATH", "data/assistants.db"))

    def name(self, agent: str, db: DB | None = None) -> str:
        override = db.get_kv(f"name:{agent}") if db is not None else None
        return override if override is not None else self.names[agent]

    def display(self, agent: str, db: DB | None = None) -> str:
        """例如「管家阿福」。"""
        return ROLES[agent] + self.name(agent, db)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def missing(self) -> list[str]:
        out = []
        if not self.anthropic_api_key:
            out.append("ANTHROPIC_API_KEY")
        for k, v in self.tokens.items():
            if not v:
                out.append(f"{k.upper()}_TOKEN")
        if not self.owner_id:
            out.append("OWNER_ID")
        return out
