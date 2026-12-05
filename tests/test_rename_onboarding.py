import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from assistants.app import App
from assistants.config import Settings
from tests.test_brain import FakeMessages, block, resp


@pytest.fixture
def make_app(monkeypatch, tmp_path):
    monkeypatch.setattr("assistants.app.anthropic.AsyncAnthropic", lambda **_: object())
    settings = Settings(db_path=str(tmp_path / "assistants.db"),
                        names={"butler": "管家甲", "finance": "財務乙", "work": "工作丙"})
    apps = []

    def create():
        app = App(settings)
        apps.append(app)
        return app

    yield create
    for app in apps:
        app.db.conn.close()


def attach_guild(app, agent, *, name="測試伺服器", send_error=None, edit_error=None):
    channel = SimpleNamespace(name=app.settings.channels[agent], send=AsyncMock(side_effect=send_error))
    member = SimpleNamespace(edit=AsyncMock(side_effect=edit_error))
    guild = SimpleNamespace(name=name, me=member, text_channels=[channel])
    assistant = app.assistants[agent]
    assistant.client = SimpleNamespace(guilds=[*assistant.client.guilds, guild], user=None)
    return channel, member


async def rename(app, agent, name):
    assistant = app.assistants[agent]
    return await assistant.brain.tools["rename_self"].run(assistant.ctx(), {"name": name})


@pytest.mark.parametrize(("name", "message"), [
    ("   ", "1～32"),
    ("長" * 33, "1～32"),
    (" 工作丙 ", "其他助手"),
    ("新\n名字", "控制字元"),
    ("新名字\r", "控制字元"),
    ("\t新名字", "控制字元"),
    ("新\x00名字", "控制字元"),
    ("新\u2028名字", "控制字元"),
])
def test_rename_rejects_invalid_names(make_app, name, message):
    app = make_app()
    _, member = attach_guild(app, "finance")
    assert message in asyncio.run(rename(app, "finance", name))
    assert app.db.get_kv("name:finance") is None
    member.edit.assert_not_awaited()


@pytest.mark.parametrize("agent", ["butler", "finance", "work"])
def test_rename_refreshes_all_prompts_and_persists(make_app, agent):
    app = make_app()
    _, member = attach_guild(app, agent)
    name = "新" * 32
    assert "已改名" in asyncio.run(rename(app, agent, f" {name} "))
    member.edit.assert_awaited_once_with(nick=name)
    assert app.db.get_kv(f"name:{agent}") == name
    assert "其他助手" in asyncio.run(rename(app, "work" if agent != "work" else "butler", name))

    restarted = make_app()
    for instance in (app, restarted):
        for role, assistant in instance.assistants.items():
            assert name in assistant.brain.system
            assert instance.settings.names[agent] not in assistant.brain.system
            ask = next(s for s in assistant.brain.tool_schemas if s["name"] == "ask_agent")
            if role != agent:
                assert instance.settings.display(agent, instance.db) in ask["description"]
            else:
                assert name not in ask["description"]


def test_rename_survives_discord_nickname_failure(make_app):
    app = make_app()
    _, working = attach_guild(app, "finance", name="可更改的伺服器")
    _, member = attach_guild(app, "finance", name="權限不足的伺服器", edit_error=RuntimeError("fake edit failure"))
    reply = asyncio.run(rename(app, "finance", "新名字"))
    working.edit.assert_awaited_once_with(nick="新名字")
    member.edit.assert_awaited_once_with(nick="新名字")
    assert "已改名" in reply
    assert "暱稱沒改成功" in reply and "手動改" in reply and "更改暱稱" in reply
    assert "權限不足的伺服器" in reply and "可更改的伺服器" not in reply
    assert app.db.get_kv("name:finance") == "新名字"


def test_rename_updates_system_in_the_next_think_round(make_app):
    app = make_app()
    assistant = app.assistants["finance"]
    _, member = attach_guild(app, "finance")
    messages = FakeMessages([
        resp([block(type="tool_use", id="rename", name="rename_self", input={"name": "新名字"})], "tool_use"),
        resp([block(type="text", text="已改名。")], "end_turn"),
    ])
    assistant.brain.client = SimpleNamespace(messages=messages)

    assert asyncio.run(assistant.brain.think(assistant.ctx(), [], "以後你叫新名字")) == "已改名。"
    first, second = messages.calls
    assert "財務乙" in first["system"][0]["text"]
    assert "新名字" in second["system"][0]["text"]
    assert "財務乙" not in second["system"][0]["text"]
    assert "已改名" in second["messages"][-1]["content"][0]["content"]
    member.edit.assert_awaited_once_with(nick="新名字")


def test_rename_requires_direct_chat(make_app):
    app = make_app()
    assistant = app.assistants["finance"]
    _, member = attach_guild(app, "finance")
    ctx = assistant.ctx(allow_ask=False)

    assert ctx.rename_self is None
    reply = asyncio.run(assistant.brain.tools["rename_self"].run(ctx, {"name": "新名字"}))
    assert "請主人直接在 Discord" in reply
    assert app.db.get_kv("name:finance") is None
    member.edit.assert_not_awaited()


def test_finance_welcome_sends_once_even_on_reconnect_and_restart(make_app):
    app = make_app()
    app.db.set_kv("name:finance", "新名字")
    channel, _ = attach_guild(app, "finance")

    async def reconnect():
        ready = app.assistants["finance"].on_ready
        await asyncio.gather(ready(), ready())

    asyncio.run(reconnect())
    channel.send.assert_awaited_once()
    message = channel.send.await_args.args[0]
    assert all(word in message for word in ("新名字", "股數", "均價", "價格警報", "波段追蹤", "記帳", "預算", "改名"))
    assert app.db.get_kv("onboarded:finance") == "1"

    restarted = make_app()
    channel, _ = attach_guild(restarted, "finance")
    asyncio.run(restarted.assistants["finance"].on_ready())
    channel.send.assert_not_awaited()


@pytest.mark.parametrize("sql", [
    "INSERT INTO alerts(symbol, op, price, created_at) VALUES ('EXAMPLE', '>', 1, '')",
    "INSERT INTO trackers(symbol, levels, created_at) VALUES ('EXAMPLE', '[5]', '')",
    "INSERT INTO holdings VALUES ('EXAMPLE', 'US', 1, 1, 'USD', '')",
])
def test_finance_welcome_skips_existing_data(make_app, sql):
    app = make_app()
    app.db.execute(sql)
    channel, _ = attach_guild(app, "finance")
    asyncio.run(app.assistants["finance"].on_ready())
    channel.send.assert_not_awaited()
    assert app.db.get_kv("onboarded:finance") is None


def test_finance_welcome_retries_after_send_failure(make_app):
    app = make_app()
    channel, _ = attach_guild(app, "finance", send_error=RuntimeError("fake send failure"))
    ready = app.assistants["finance"].on_ready
    asyncio.run(ready())
    assert app.db.get_kv("onboarded:finance") is None
    channel.send.side_effect = None
    asyncio.run(ready())
    assert channel.send.await_count == 2
    assert app.db.get_kv("onboarded:finance") == "1"


def test_finance_welcome_without_home_does_not_mark_onboarded(make_app):
    app = make_app()
    asyncio.run(app.assistants["finance"].on_ready())
    assert app.db.get_kv("onboarded:finance") is None


def test_finance_welcome_still_sends_with_ledger_and_budget(make_app):
    app = make_app()
    app.db.execute("INSERT INTO ledger(entry_date, kind, amount, category, created_at) VALUES ('', 'expense', 1, '餐飲', '')")
    app.db.execute("INSERT INTO budgets VALUES ('餐飲', 100)")
    channel, _ = attach_guild(app, "finance")
    asyncio.run(app.assistants["finance"].on_ready())
    channel.send.assert_awaited_once()
    assert app.db.get_kv("onboarded:finance") == "1"


@pytest.mark.parametrize("sql", [
    "INSERT INTO holdings VALUES ('EXAMPLE', 'US', 1, 1, 'USD', '')",
    "INSERT INTO trackers(symbol, levels, created_at) VALUES ('EXAMPLE', '[5]', '')",
    "INSERT INTO alerts(symbol, op, price, created_at) VALUES ('EXAMPLE', '>', 1, '')",
    "INSERT INTO ledger(entry_date, kind, amount, category, created_at) VALUES ('', 'expense', 1, '餐飲', '')",
    "INSERT INTO budgets VALUES ('餐飲', 100)",
])
def test_finance_context_prompts_for_holdings_only_when_empty(make_app, sql):
    app = make_app()
    finance = app.assistants["finance"]
    ctx = finance.ctx()
    assert "[財務狀態]" in finance.brain.context_block(ctx)
    app.db.execute(sql)
    assert "[財務狀態]" not in finance.brain.context_block(ctx)
