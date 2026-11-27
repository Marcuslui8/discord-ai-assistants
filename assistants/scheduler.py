"""定時工作：每天固定時間的匯報，以及行程前的提醒。

提醒不經過 AI（固定格式、免費）；匯報才請助手寫。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Awaitable, Callable

from .db import DB
from .tools.butler import fmt_event

log = logging.getLogger(__name__)

CATCH_UP = timedelta(minutes=60)  # 重新啟動時，錯過 60 分鐘內的匯報仍補發


@dataclass
class DailyJob:
    name: str
    at: str  # "HH:MM"
    run: Callable[[], Awaitable[None]]
    weekdays: frozenset[int] | None = None  # 0=週一 … 6=週日；None=每天
    monthday: int | None = None             # 每月幾號；None=不限

    def due(self, now: datetime, last_run: str | None) -> bool:
        if self.weekdays is not None and now.weekday() not in self.weekdays:
            return False
        if self.monthday is not None and now.day != self.monthday:
            return False
        hh, mm = (int(x) for x in self.at.split(":"))
        scheduled = datetime.combine(now.date(), time(hh, mm), tzinfo=now.tzinfo)
        return last_run != now.date().isoformat() and scheduled <= now < scheduled + CATCH_UP


def due_reminders(db: DB, now: datetime, before_minutes: int) -> list[dict]:
    """開始前 N 分鐘內、還沒提醒過的行程（已開始超過 5 分鐘的就跳過）。"""
    return db.query(
        "SELECT * FROM events WHERE reminded=0 AND start_at <= ? AND start_at > ? ORDER BY start_at",
        ((now + timedelta(minutes=before_minutes)).isoformat(), (now - timedelta(minutes=5)).isoformat()),
    )


def reminder_text(event: dict, now: datetime, title: str = "少爺") -> str:
    start = datetime.fromisoformat(event["start_at"]).astimezone(now.tzinfo)
    mins = max(0, round((start - now).total_seconds() / 60))
    head = f"🔔 {title}，{mins} 分鐘後" if mins else f"🔔 {title}，現在"
    return f"{head}：**{event['title']}**\n{fmt_event(event, now.tzinfo)}"


@dataclass
class IntervalJob:
    name: str
    every: timedelta
    run: Callable[[], Awaitable[None]]
    last: datetime | None = None


class Scheduler:
    def __init__(self, db: DB, now: Callable[[], datetime], jobs: list[DailyJob],
                 remind: Callable[[dict], Awaitable[None]], before_minutes: int,
                 interval_jobs: list[IntervalJob] | None = None):
        self.db, self.now, self.jobs = db, now, jobs
        self.remind, self.before_minutes = remind, before_minutes
        self.interval_jobs = interval_jobs or []

    async def tick(self) -> None:
        now = self.now()
        for ev in due_reminders(self.db, now, self.before_minutes):
            try:
                await self.remind(ev)
            except Exception:
                log.exception("提醒失敗 #%s", ev["id"])
                continue
            self.db.execute("UPDATE events SET reminded=1 WHERE id=?", (ev["id"],))
        for job in self.jobs:
            key = f"last_run:{job.name}"
            if job.due(now, self.db.get_kv(key)):
                self.db.set_kv(key, now.date().isoformat())  # 先記錄，失敗也不會每 30 秒重試灌爆
                try:
                    await job.run()
                except Exception:
                    log.exception("排程工作失敗：%s", job.name)
        for ij in self.interval_jobs:
            if ij.last is None or now - ij.last >= ij.every:
                ij.last = now
                try:
                    await ij.run()
                except Exception:
                    log.exception("排程工作失敗：%s", ij.name)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("排程 tick 失敗")
            await asyncio.sleep(30)
