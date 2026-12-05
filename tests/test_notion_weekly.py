import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from assistants.app import App
from assistants.config import Settings
from assistants.db import DB
from assistants.notion import NotionError, NotionSync, md_blocks, page_id_from
from assistants.tools import ToolContext
from assistants.tools.butler import add_event, add_todo, delete_event
from assistants.tools.finance import add_ledger

TZ = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 6, 20, 0, tzinfo=TZ)  # 週日


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def fake_notion(sync: NotionSync):
    calls, n = [], {"i": 0}

    async def call(session, method, path, body=None):
        calls.append((method, path, body))
        n["i"] += 1
        if path == "/databases":
            return {"id": f"db{n['i']}"}
        if path == "/pages":
            return {"id": f"page{n['i']}", "url": f"https://notion.so/page{n['i']}"}
        return {}

    sync.client.call = call
    sync.client._session_factory = FakeSession
    return calls


def test_page_id_from_url():
    assert page_id_from("https://app.notion.com/p/0123456789abcdef0123456789abcdef?pvs=204") == \
        "0123456789abcdef0123456789abcdef"
    assert page_id_from("01234567-89ab-cdef-0123-456789abcdef") == "0123456789abcdef0123456789abcdef"
    assert page_id_from("") == ""


def test_md_blocks():
    blocks = md_blocks("# 標題\n- **重點**\n\n一般段落")
    assert [b["type"] for b in blocks] == ["heading_1", "bulleted_list_item", "paragraph"]
    assert blocks[1]["bulleted_list_item"]["rich_text"][0]["text"]["content"] == "重點"


def test_sync_creates_updates_and_archives():
    db = DB(":memory:")
    ctx = ToolContext("butler", db, Settings(), lambda: NOW)
    add_event(ctx, "看牙醫", "2026-12-08T10:00")
    add_todo(ctx, "繳電話費")
    add_ledger(ctx, 150, "餐飲", note="午餐")
    sync = NotionSync(db, "secret", "0123456789abcdef0123456789abcdef", None, lambda: NOW)
    calls = fake_notion(sync)
    asyncio.run(sync.sync())
    created_dbs = [c for c in calls if c[1] == "/databases"]
    assert len(created_dbs) == 5  # 五個資料庫第一次就全部建好
    assert created_dbs[0][2]["parent"] == {"type": "page_id", "page_id": "0123456789abcdef0123456789abcdef"}
    assert len([c for c in calls if c[1] == "/pages"]) == 3

    calls.clear()
    asyncio.run(sync.sync())  # 沒變動 → 不呼叫 API
    assert calls == []

    delete_event(ctx, 1)
    add_ledger(ctx, 60, "交通")
    asyncio.run(sync.sync())
    assert any(c[0] == "PATCH" and c[2] == {"archived": True} for c in calls)  # 刪掉的行程被封存
    assert len([c for c in calls if c[1] == "/pages"]) == 1  # 新的一筆帳


def test_sync_recreates_deleted_page():
    db = DB(":memory:")
    ctx = ToolContext("butler", db, Settings(), lambda: NOW)
    add_todo(ctx, "A")
    sync = NotionSync(db, "secret", "0123456789abcdef0123456789abcdef", None, lambda: NOW)
    calls = fake_notion(sync)
    asyncio.run(sync.sync())
    db.execute("UPDATE todos SET title='B'")
    orig = sync.client.call

    async def call(session, method, path, body=None):
        if method == "PATCH":
            raise NotionError(404, "object_not_found", "Could not find page")
        return await orig(session, method, path, body)

    sync.client.call = call
    asyncio.run(sync.sync())
    assert calls[-1][1] == "/pages"


def test_disabled_without_token():
    sync = NotionSync(DB(":memory:"), "", "", None, lambda: NOW)
    assert not sync.enabled
    asyncio.run(sync.sync())


class FakeChannel:
    def __init__(self, sink, name):
        self.sink, self.name = sink, name

    async def send(self, text):
        self.sink.append((self.name, text))


def test_weekly_report_posts_sections_and_saves_to_notion():
    s = Settings()
    object.__setattr__(s, "db_path", ":memory:")
    object.__setattr__(s, "owner_id", 42)
    app = App(s)
    app.db.set_kv("name:finance", "新財務助手")
    app.now = lambda: NOW
    sent, prompts = [], []
    for name, a in app.assistants.items():
        a.council = FakeChannel(sent, name)

        async def think(ctx, history, text, _name=name, **kw):
            prompts.append((_name, kw.get("deep", False)))
            if kw.get("deep"):
                assert "新財務助手" in text
            return f"{_name} 的內容"
        a.brain.think = think
    saved = {}

    async def add_weekly(title, week_start, body):
        saved.update(title=title, body=body)
        return "https://notion.so/weekly"
    app.notion.add_weekly = add_weekly
    asyncio.run(app.weekly_report())
    assert [p for p in prompts if p[1]] == [("butler", True)]  # 只有主持總結用深度模型
    assert [n for n, _ in sent] == ["butler", "butler", "finance", "work", "butler"]
    assert sent[0][1].startswith("<@42> 📰 **週報 2026-11-30 ～ 2026-12-06**")
    assert "finance 的內容" in saved["body"] and "notion.so/weekly" in sent[-1][1]
    assert "財務（新財務助手）" in saved["body"]


def test_run_now_tool():
    from assistants.tools.butler import run_now
    ran = []

    async def job():
        ran.append(1)

    ctx = ToolContext("butler", DB(":memory:"), Settings(), lambda: NOW, actions={"weekly_report": job})
    assert "已執行完成" in asyncio.run(run_now(ctx, "weekly_report")) and ran == [1]
    assert "無法執行" in asyncio.run(run_now(ctx, "notion_sync"))


def test_sync_reports_permission_error():
    db = DB(":memory:")
    sync = NotionSync(db, "secret", "0123456789abcdef0123456789abcdef", None, lambda: NOW)
    fake_notion(sync)

    async def call(session, method, path, body=None):
        raise NotionError(404, "object_not_found", "Could not find page with ID")

    sync.client.call = call
    out = asyncio.run(sync.sync())
    assert "沒有權限" in out and "Connections" in out


def test_sync_summary_counts():
    db = DB(":memory:")
    ctx = ToolContext("butler", db, Settings(), lambda: NOW)
    add_todo(ctx, "A")
    sync = NotionSync(db, "secret", "0123456789abcdef0123456789abcdef", None, lambda: NOW)
    fake_notion(sync)
    out = asyncio.run(sync.sync())
    assert out.startswith("建立 5 個資料庫，新增 1 筆") and "錯誤" not in out
