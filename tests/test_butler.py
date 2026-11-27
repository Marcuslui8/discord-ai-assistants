import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from assistants.config import Settings
from assistants.db import DB
from assistants.scheduler import DailyJob, Scheduler, due_reminders, reminder_text
from assistants.tools import ToolContext
from assistants.tools.butler import BUTLER_TOOLS, add_event, add_todo, complete_todo, list_events, list_todos
from assistants.tools.common import COMMON_TOOLS, load_memories, remember

TZ = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)


@pytest.fixture
def ctx():
    clock = SimpleNamespace(now=NOW)
    c = ToolContext("butler", DB(":memory:"), Settings(), lambda: clock.now)
    c.clock = clock
    return c


def test_event_crud_and_listing(ctx):
    out = add_event(ctx, "客戶會議", "2026-12-01T15:00", "2026-12-01T16:00", "信義區")
    assert "客戶會議" in out and "15:00–16:00" in out
    assert "客戶會議" in list_events(ctx, "2026-12-01")
    assert list_events(ctx, "2026-12-02") == "這段期間沒有行程"


def test_conflict_warning(ctx):
    add_event(ctx, "A", "2026-12-01T15:00", "2026-12-01T16:00")
    assert "時間相近" in add_event(ctx, "B", "2026-12-01T15:30")


def test_end_before_start_rejected(ctx):
    assert "必須晚於" in add_event(ctx, "X", "2026-12-01T15:00", "2026-12-01T14:00")


def test_utc_input_is_converted(ctx):
    add_event(ctx, "UTC", "2026-12-01T07:00Z")
    assert "15:00" in list_events(ctx, "2026-12-01")


def test_reminders_fire_once_in_window(ctx):
    add_event(ctx, "健身", "2026-12-01T10:00")
    assert due_reminders(ctx.db, NOW, 30) == []
    later = NOW + timedelta(minutes=35)  # 09:35，開始前 25 分鐘
    sent = []

    async def remind(ev):
        sent.append(reminder_text(ev, later))

    sched = Scheduler(ctx.db, lambda: later, [], remind, 30)
    asyncio.run(sched.tick())
    asyncio.run(sched.tick())
    assert len(sent) == 1 and "25 分鐘後" in sent[0]


def test_event_added_inside_window_not_reminded(ctx):
    add_event(ctx, "馬上開始", "2026-12-01T09:10")
    assert due_reminders(ctx.db, NOW, 30) == []


def test_daily_job_runs_once_and_catches_up(ctx):
    runs = []

    async def job():
        runs.append(1)

    clock = {"now": datetime(2026, 12, 1, 7, 29, tzinfo=TZ)}
    sched = Scheduler(ctx.db, lambda: clock["now"], [DailyJob("m", "07:30", job)], lambda e: None, 30)
    asyncio.run(sched.tick())
    assert runs == []
    clock["now"] = datetime(2026, 12, 1, 7, 45, tzinfo=TZ)  # 晚了 15 分鐘仍補發
    asyncio.run(sched.tick())
    asyncio.run(sched.tick())
    assert runs == [1]
    clock["now"] = datetime(2026, 12, 2, 9, 0, tzinfo=TZ)  # 隔天錯過太久就不補
    asyncio.run(sched.tick())
    assert runs == [1]


def test_todos(ctx):
    add_todo(ctx, "繳電話費", "2026-12-05")
    add_todo(ctx, "買牛奶")
    assert "繳電話費" in list_todos(ctx)
    assert "已完成" in complete_todo(ctx, 1)
    assert "繳電話費" not in list_todos(ctx)
    assert "✅ #1" in list_todos(ctx, include_done=True)


def test_memories_scoped_by_agent(ctx):
    remember(ctx, "少爺不吃香菜")
    remember(ctx, "少爺的目標是存到 100 萬", shared=True)
    other = ToolContext("finance", ctx.db, ctx.settings, ctx.now)
    remember(other, "持有 NVDA")
    assert [m["content"] for m in load_memories(ctx)] == ["少爺不吃香菜", "少爺的目標是存到 100 萬"]
    assert len(load_memories(other)) == 2


def test_tool_schemas_valid():
    names = set()
    for t in COMMON_TOOLS + BUTLER_TOOLS:
        s = t.schema()
        assert s["name"] not in names
        names.add(s["name"])
        assert set(s["input_schema"]["required"]) <= set(s["input_schema"]["properties"])
