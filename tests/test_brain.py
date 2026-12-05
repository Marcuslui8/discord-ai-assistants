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
    # 主人原文在前並設快取點，[現在時間]/[記憶] 放在快取點之後
    user_text, ctx_block = first["messages"][-1]["content"]
    assert user_text == {"type": "text", "text": "明天早上十點看牙醫", "cache_control": {"type": "ephemeral"}}
    assert ctx_block["text"].startswith("[現在時間] 2026-12-01 09:00") and "cache_control" not in ctx_block
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert first["cache_control"] == {"type": "ephemeral"}
    assert "tool_choice" not in first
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


def make_ctx(db=None):
    now = datetime(2026, 12, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    return ToolContext("butler", db or DB(":memory:"), Settings(), lambda: now)


def tool_call(i, name="nope", **inp):
    return block(type="tool_use", id=f"t{i}", name=name, input=inp)


def test_last_round_forces_text_reply():
    from assistants.brain import MAX_TOOL_ROUNDS
    replies = [resp([tool_call(i, n=i)], "tool_use") for i in range(MAX_TOOL_ROUNDS - 1)]
    replies.append(resp([block(type="text", text="好的")], "end_turn"))
    fake = FakeMessages(replies)
    brain = Brain("butler", BUTLER_TOOLS, SimpleNamespace(messages=fake))
    assert asyncio.run(brain.think(make_ctx(), [], "hi")) == "好的"
    assert len(fake.calls) == MAX_TOOL_ROUNDS
    assert all("tool_choice" not in c for c in fake.calls[:-1])
    assert fake.calls[-1]["tool_choice"] == {"type": "none"} and fake.calls[-1]["tools"]


def test_duplicate_tool_call_not_run_again():
    ev = {"title": "看牙醫", "start": "2026-12-02T10:00"}
    fake = FakeMessages([
        resp([tool_call(1, "add_event", **ev)], "tool_use"),
        resp([tool_call(2, "add_event", **ev)], "tool_use"),
        resp([block(type="text", text="好了")], "end_turn"),
    ])
    db = DB(":memory:")
    brain = Brain("butler", BUTLER_TOOLS, SimpleNamespace(messages=fake))
    assert asyncio.run(brain.think(make_ctx(db), [], "看牙醫")) == "好了"
    assert len(db.query("SELECT id FROM events")) == 1
    dup = fake.calls[2]["messages"][-1]["content"][0]
    assert dup["is_error"] is True and dup["content"] == "已執行過相同操作，請直接回覆"


def test_api_failure_after_tool_reports_done_actions():
    from assistants.app import failure_reply
    from assistants.brain import ThinkFailed

    class Failing(FakeMessages):
        async def create(self, **kw):
            if not self.replies:
                raise RuntimeError("連線中斷")
            return await super().create(**kw)

    fake = Failing([resp([tool_call(1, "add_event", title="看牙醫", start="2026-12-02T10:00")], "tool_use")])
    brain = Brain("butler", BUTLER_TOOLS, SimpleNamespace(messages=fake))
    try:
        asyncio.run(brain.think(make_ctx(), [], "看牙醫"))
        raise AssertionError("應該要拋出 ThinkFailed")
    except ThinkFailed as e:
        assert e.done == ["add_event"]
        reply = failure_reply(e)
    assert "RuntimeError" in reply and reply.endswith("已執行：add_event。請勿重送")


def test_api_failure_without_tools_is_plain_error():
    class Failing(FakeMessages):
        async def create(self, **kw):
            raise RuntimeError("x")

    brain = Brain("butler", BUTLER_TOOLS, SimpleNamespace(messages=Failing([])))
    try:
        asyncio.run(brain.think(make_ctx(), [], "hi"))
        raise AssertionError("應該要拋出 RuntimeError")
    except RuntimeError:
        pass


def test_max_tokens_marks_truncation():
    fake = FakeMessages([resp([block(type="text", text="很長的回覆")], "max_tokens")])
    brain = Brain("butler", BUTLER_TOOLS, SimpleNamespace(messages=fake))
    assert asyncio.run(brain.think(make_ctx(), [], "hi")) == "很長的回覆\n（回覆過長，已截斷）"


def test_history_window_moves_in_steps():
    db = DB(":memory:")
    now = datetime(2026, 12, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    starts = []
    for i in range(30):  # 15 輪對話
        db.add_message("butler", 1, "user", f"u{i}", now)
        db.add_message("butler", 1, "assistant", f"a{i}", now)
        h = db.recent_messages("butler", 1, 20)
        assert h[0]["role"] == "user" and (len(h) <= 20) and (len(h) > 10 or len(h) == 2 * (i + 1))
        starts.append(h[0]["content"])
    # 起點只在每 10 則（5 輪）時跳一次，中間保持不變 → 前綴相同、可以命中快取
    assert starts[:10] == ["u0"] * 10 and starts[10:15] == ["u5"] * 5 and starts[15:20] == ["u10"] * 5


def test_history_window_starts_with_user():
    db = DB(":memory:")
    now = datetime(2026, 12, 1, 9, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    db.add_message("finance", 1, "assistant", "晨報", now)  # 定時匯報只有助手訊息
    for i in range(6):
        db.add_message("finance", 1, "user", f"u{i}", now)
        db.add_message("finance", 1, "assistant", f"a{i}", now)
    h = db.recent_messages("finance", 1, 10)
    assert h[0]["role"] == "user" and 5 <= len(h) <= 10


def test_strip_mentions_and_failure_reply():
    import anthropic
    from assistants.app import failure_reply, strip_mentions
    assert strip_mentions("<@123> 你好 <@!123>", 123) == "你好"
    assert strip_mentions("<@999> 你好", 123) == "<@999> 你好"
    assert strip_mentions("  hi ", None) == "hi"
    err = anthropic.APIConnectionError.__new__(anthropic.APIConnectionError)  # 不需要真的連線
    assert failure_reply(err).startswith("（暫時無法思考：APIConnectionError")
    assert failure_reply(ValueError("x")).startswith("（處理時出了問題：ValueError")
