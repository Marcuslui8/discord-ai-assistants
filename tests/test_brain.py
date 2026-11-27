"""用假的 Claude client 測試工具呼叫迴圈（不呼叫真的 API）。"""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from assistants.brain import Brain
from assistants.config import Settings
from assistants.db import DB
from assistants.tools import ToolContext
from assistants.tools.butler import BUTLER_TOOLS
from assistants.tools.common import COMMON_TOOLS


def block(**kw):
    return SimpleNamespace(**kw)


def resp(content, stop):
    return SimpleNamespace(content=content, stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0))


class FakeMessages:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    async def create(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})
        return self.replies.pop(0)


def test_tool_loop_adds_event():
    fake = FakeMessages([
        resp([block(type="tool_use", id="t1", name="add_event",
                    input={"title": "看牙醫", "start": "2026-12-02T10:00"})], "tool_use"),
        resp([block(type="text", text="已幫少爺記下明天看牙醫。")], "end_turn"),
    ])
    brain = Brain("butler", COMMON_TOOLS + BUTLER_TOOLS, SimpleNamespace(messages=fake))
    db = DB(":memory:")
    now = datetime(2026, 12, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    ctx = ToolContext("butler", db, Settings(), lambda: now)
    out = asyncio.run(brain.think(ctx, [], "明天早上十點看牙醫"))
    assert out == "已幫少爺記下明天看牙醫。"
    assert db.query("SELECT title FROM events")[0]["title"] == "看牙醫"
    first, second = fake.calls
    assert first["model"] == "claude-haiku-5-5"
    assert "[現在時間] 2026-12-01 09:00" in first["messages"][-1]["content"]
    # ask_agent 在沒有轉問能力時不提供
    assert "ask_agent" not in [t["name"] for t in first["tools"]]
    assert second["messages"][-1]["content"][0]["tool_use_id"] == "t1"


def test_unknown_tool_reports_error():
    fake = FakeMessages([
        resp([block(type="tool_use", id="t1", name="nope", input={})], "tool_use"),
        resp([block(type="text", text="抱歉")], "end_turn"),
    ])
    brain = Brain("butler", BUTLER_TOOLS, SimpleNamespace(messages=fake))
    ctx = ToolContext("butler", DB(":memory:"), Settings(), lambda: datetime.now(ZoneInfo("Asia/Taipei")))
    assert asyncio.run(brain.think(ctx, [], "hi")) == "抱歉"
    assert fake.calls[1]["messages"][-1]["content"][0]["is_error"] is True


def test_ask_agent_never_lists_self():
    from assistants.tools.common import common_tools
    for agent in ("butler", "finance", "work"):
        ask = next(t for t in common_tools(agent) if t.name == "ask_agent").schema()
        assert agent not in ask["input_schema"]["properties"]["target"]["enum"]
        assert len(ask["input_schema"]["properties"]["target"]["enum"]) == 2


def test_names_and_title_configurable(monkeypatch):
    from assistants.personas import system_prompt
    from assistants.scheduler import reminder_text
    monkeypatch.setenv("BUTLER_NAME", "Alfred")
    monkeypatch.setenv("WORK_NAME", "小明")
    monkeypatch.setenv("OWNER_TITLE", "老闆")
    s = Settings()
    p = system_prompt("butler", s)
    assert "你是「Alfred」" in p and "「老闆」" in p and "小明" in p and "阿福" not in p
    assert s.display("work") == "工作小明"
    ev = {"id": 1, "title": "會議", "start_at": "2026-12-01T10:00:00+08:00"}
    now = datetime(2026, 12, 1, 9, 30, tzinfo=ZoneInfo("Asia/Taipei"))
    assert reminder_text(ev, now, s.owner_title).startswith("🔔 老闆，30 分鐘後")


def test_office_can_be_disabled(monkeypatch):
    from assistants.app import agent_tools
    from assistants.personas import system_prompt
    monkeypatch.setenv("OFFICE_ENABLED", "false")
    s = Settings()
    names = [t.name for t in agent_tools("work", s)]
    assert "office_command" not in names and "AI office" not in system_prompt("work", s)
    monkeypatch.setenv("OFFICE_ENABLED", "true")
    assert "office_command" in [t.name for t in agent_tools("work", Settings())]
