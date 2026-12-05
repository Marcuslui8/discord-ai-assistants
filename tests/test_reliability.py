"""警報漏送、行程起訖、中繼訊息長度的回歸測試（全部離線，不呼叫 API）。"""
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from assistants.app import RELAY_LIMIT, App
from assistants.config import Settings
from assistants.db import DB
from assistants.quotes import Quote, normalize
from assistants.tools import ToolContext
from assistants.tools.butler import add_event, update_event
from assistants.tools.finance import add_alert

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "office_bridge"))
import bridge  # noqa: E402

TZ = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)


class FakeQuotes:
    def __init__(self, prices):
        self.prices = prices

    async def get(self, symbols):
        out = {}
        for s in symbols:
            sym, market = normalize(s)
            p = self.prices.get(sym)
            out[sym] = Quote(sym, market, p, p, "TWD" if market == "TW" else "USD") if p else None
        return out


def make_app():
    s = Settings()
    object.__setattr__(s, "db_path", ":memory:")
    object.__setattr__(s, "news_daily_limit", 0)
    app = App(s)
    app.now = lambda: NOW
    app.quotes = FakeQuotes({"NVDA": 200.0})
    return app


def active_alerts(app):
    return [r["id"] for r in app.db.query("SELECT id FROM alerts WHERE active=1")]


# ---------- 1. 價格警報不漏送 ----------

def test_alert_not_consumed_when_channel_missing():
    app = make_app()
    add_alert(app.assistants["finance"].ctx(), "NVDA", "above", 180)
    app.assistants["finance"].home = None
    asyncio.run(app.finance_alerts())
    assert len(active_alerts(app)) == 1  # 沒頻道就不檢查，警報保留到下一輪


def test_alert_reactivated_when_post_fails():
    app = make_app()
    fin = app.assistants["finance"]
    add_alert(fin.ctx(), "NVDA", "above", 180)
    fin.home = SimpleNamespace(id=1)

    async def broken_post(text, mention=True, remember=True):
        raise RuntimeError("Discord 掛了")

    fin.post_home = broken_post
    with pytest.raises(RuntimeError):
        asyncio.run(app.finance_alerts())
    assert len(active_alerts(app)) == 1

    posts = []

    async def ok_post(text, mention=True, remember=True):
        posts.append(text)

    fin.post_home = ok_post
    asyncio.run(app.finance_alerts())  # 下一輪重新觸發、成功送出後才停用
    assert len(posts) == 1 and "NVDA" in posts[0]
    assert active_alerts(app) == []


def test_alert_restored_when_tracker_check_fails(monkeypatch):
    app = make_app()
    fin = app.assistants["finance"]
    add_alert(fin.ctx(), "NVDA", "above", 180)
    fin.home = SimpleNamespace(id=1)

    async def broken(ctx):
        raise RuntimeError("追蹤壞了")

    monkeypatch.setattr("assistants.app.check_trackers", broken)
    with pytest.raises(RuntimeError):
        asyncio.run(app.finance_alerts())
    assert len(active_alerts(app)) == 1
    assert not app.db.get_kv(app._today_key("triggered"))  # 沒送到就不算今天有觸發


def test_tracker_state_restored_when_post_fails():
    app = make_app()
    fin = app.assistants["finance"]
    fin.home = SimpleNamespace(id=1)
    app.db.execute("INSERT INTO trackers(symbol, levels, peak, peak_at, trough, trough_at, dd_hit, ru_hit, created_at) "
                   "VALUES ('NVDA', '[5]', 250, '2026-11-01', 250, '2026-11-01', '[]', '[]', '2026-11-01')")
    before = app.db.query("SELECT * FROM trackers")

    async def broken_post(text, mention=True, remember=True):
        raise RuntimeError("Discord 掛了")

    fin.post_home = broken_post
    with pytest.raises(RuntimeError):
        asyncio.run(app.finance_alerts())  # 200 比高點 250 回落 20%，會命中 5% 門檻
    assert app.db.query("SELECT * FROM trackers") == before


# ---------- 2. 編輯行程檢查起訖 ----------

@pytest.fixture
def ctx():
    return ToolContext("butler", DB(":memory:"), Settings(), lambda: NOW)


def test_update_event_rejects_start_after_end(ctx):
    add_event(ctx, "會議", "2026-12-02T15:00", "2026-12-02T16:00")
    out = update_event(ctx, 1, start="2026-12-02T17:00")
    assert "結束時間必須晚於開始時間" in out
    row = ctx.db.query("SELECT start_at FROM events WHERE id=1")[0]
    assert row["start_at"].startswith("2026-12-02T15:00")  # 沒有存進錯誤資料


def test_update_event_rejects_end_equal_to_start(ctx):
    add_event(ctx, "會議", "2026-12-02T15:00", "2026-12-02T16:00")
    assert "結束時間必須晚於開始時間" in update_event(ctx, 1, end="2026-12-02T15:00")
    assert ctx.db.query("SELECT end_at FROM events WHERE id=1")[0]["end_at"].startswith("2026-12-02T16:00")


def test_update_event_moves_both_ends(ctx):
    add_event(ctx, "會議", "2026-12-02T15:00", "2026-12-02T16:00")
    assert update_event(ctx, 1, start="2026-12-02T17:00", end="2026-12-02T18:00").startswith("已更新")


def test_update_event_without_end_is_ok(ctx):
    add_event(ctx, "午餐", "2026-12-02T12:00")
    assert update_event(ctx, 1, start="2026-12-02T13:00").startswith("已更新")


# ---------- 3. 中繼訊息不截斷 JSON ----------

def test_office_send_rejects_oversized_command():
    app = make_app()
    sent = []
    app.assistants["work"].relay = SimpleNamespace(send=lambda t: sent.append(t))
    ok, msg = asyncio.run(app.office_send({"action": "task_new", "text": "很長" * 1500}))
    assert not ok and "太長" in msg
    assert sent == [] and app.pending == {}


def test_office_send_cleans_pending_when_send_fails():
    app = make_app()

    async def broken_send(text):
        raise RuntimeError("Discord 掛了")

    app.assistants["work"].relay = SimpleNamespace(send=broken_send)
    with pytest.raises(RuntimeError):
        asyncio.run(app.office_send({"action": "task_list"}))
    assert app.pending == {}


def test_office_send_cleans_pending_on_timeout():
    app = make_app()
    sent = []

    async def send(text):
        sent.append(text)

    app.assistants["work"].relay = SimpleNamespace(send=send)
    ok, _ = asyncio.run(app.office_send({"action": "task_list"}, timeout=0.01))
    assert not ok and app.pending == {}
    assert len(sent[0]) <= RELAY_LIMIT and json.loads(sent[0][4:])["action"] == "task_list"


@pytest.mark.parametrize("output", ["短", "行\n\"引號\"\\" * 800, "x" * 5000])
def test_bridge_ack_always_valid_json(output):
    msg = bridge.fit_message("ACK", {"id": "abc", "ok": True, "output": output}, "output")
    assert len(msg) <= bridge.MESSAGE_LIMIT and msg.startswith("ACK ")
    data = json.loads(msg[4:])
    assert data["id"] == "abc" and data["ok"] is True
    if len(output) < 100:
        assert data["output"] == output


def test_bridge_evt_with_oversized_data_still_fits():
    evt = {"kind": "office_end", "task_id": "t1", "text": "完成", "data": {"remaining_work": ["很長的工作" * 500]}}
    msg = bridge.fit_message("EVT", evt, "text")
    assert len(msg) <= bridge.MESSAGE_LIMIT
    data = json.loads(msg[4:])
    assert data["task_id"] == "t1" and data["data"] == {}


def test_office_send_accepts_command_exactly_at_limit():
    app = make_app()
    sent = []

    async def send(text):
        sent.append(text)

    app.assistants["work"].relay = SimpleNamespace(send=send)
    base = len("CMD " + json.dumps({"action": "task_new", "text": "", "id": "x" * 12}, ensure_ascii=False))
    cmd = {"action": "task_new", "text": "a" * (RELAY_LIMIT - base)}
    ok, msg = asyncio.run(app.office_send(cmd, timeout=0.01))
    assert "太長" not in msg  # 剛好等於上限要送出，只是等不到回應
    assert len(sent) == 1 and len(sent[0]) == RELAY_LIMIT
    assert json.loads(sent[0][4:])["text"] == cmd["text"]


def test_bridge_oversized_other_fields_fall_back_to_valid_json():
    evt = {"kind": "office_end", "task_id": "t" * 3000, "text": "完成"}
    msg = bridge.fit_message("EVT", evt, "text")
    assert len(msg) <= bridge.MESSAGE_LIMIT
    assert json.loads(msg[4:]) == {"kind": "oversized"}


def test_bridge_missing_field_is_ok():
    msg = bridge.fit_message("ACK", {"id": "abc", "ok": True, "output": None}, "output")
    assert json.loads(msg[4:]) == {"id": "abc", "ok": True, "output": None}


# ---------- 4. 警報還原只動原本啟用的 ----------

def test_restore_keeps_previously_inactive_alerts_off():
    app = make_app()
    fin = app.assistants["finance"]
    add_alert(fin.ctx(), "NVDA", "above", 180)
    add_alert(fin.ctx(), "NVDA", "above", 100)
    app.db.execute("UPDATE alerts SET active=0, triggered_at='2026-11-30' WHERE id=2")  # 早就觸發過
    fin.home = SimpleNamespace(id=1)

    async def broken_post(text, mention=True, remember=True):
        raise RuntimeError("Discord 掛了")

    fin.post_home = broken_post
    with pytest.raises(RuntimeError):
        asyncio.run(app.finance_alerts())
    assert active_alerts(app) == [1]
    assert app.db.query("SELECT triggered_at FROM alerts WHERE id=2")[0]["triggered_at"] == "2026-11-30"


def test_alert_success_marks_triggered_today():
    app = make_app()
    fin = app.assistants["finance"]
    add_alert(fin.ctx(), "NVDA", "above", 180)
    fin.home = SimpleNamespace(id=1)

    async def ok_post(text, mention=True, remember=True):
        pass

    fin.post_home = ok_post
    asyncio.run(app.finance_alerts())
    assert app.db.get_kv(app._today_key("triggered")) == "1"


# ---------- 5. 收到訊息一定有回覆 ----------

class FakeChannel:
    def __init__(self, cid=1):
        self.id, self.sent = cid, []

    def typing(self):
        class _T:
            async def __aenter__(self_):
                return None

            async def __aexit__(self_, *a):
                return False
        return _T()

    async def send(self, text):
        self.sent.append(text)


def make_msg(app, content, attachments=()):
    replies = []

    async def reply(text):
        replies.append(text)

    msg = SimpleNamespace(content=content, attachments=list(attachments), mentions=[], reply=reply,
                          author=SimpleNamespace(bot=False, id=app.settings.owner_id), channel=FakeChannel())
    return msg, replies


def chat_assistant(app, think):
    a = app.assistants["finance"]
    a.home = SimpleNamespace(id=1)
    a.brain.think = think
    return a


def test_any_think_error_still_replies_and_stores_nothing():
    app = make_app()

    async def think(*a, **k):
        raise KeyError("壞了")

    a = chat_assistant(app, think)
    msg, replies = make_msg(app, "我的持倉？")
    asyncio.run(a.on_message(msg))
    assert len(replies) == 1 and replies[0].startswith("（處理時出了問題：KeyError")
    assert app.db.query("SELECT * FROM messages") == []  # 失敗的對話不寫進歷史


def test_think_failed_reply_warns_not_to_resend():
    from assistants.brain import ThinkFailed
    app = make_app()

    async def think(*a, **k):
        raise ThinkFailed(RuntimeError("timeout"), ["record_trade"])

    a = chat_assistant(app, think)
    msg, replies = make_msg(app, "買了 NVDA")
    asyncio.run(a.on_message(msg))
    assert "已執行：record_trade" in replies[0] and "請勿重送" in replies[0]


def test_attachment_only_message_gets_reply_without_ai():
    from assistants.app import ATTACHMENT_REPLY
    app = make_app()
    called = []

    async def think(*a, **k):
        called.append(1)
        return "x"

    a = chat_assistant(app, think)
    msg, replies = make_msg(app, "", attachments=[object()])
    asyncio.run(a.on_message(msg))
    assert replies == [ATTACHMENT_REPLY] and called == []


def test_empty_message_without_attachment_is_ignored():
    app = make_app()
    a = chat_assistant(app, None)
    msg, replies = make_msg(app, "   ")
    asyncio.run(a.on_message(msg))
    assert replies == []


def test_successful_reply_is_stored():
    app = make_app()

    async def think(ctx, history, text, **k):
        return "持倉一切正常"

    a = chat_assistant(app, think)
    msg, replies = make_msg(app, "我的持倉？")
    asyncio.run(a.on_message(msg))
    assert replies == ["持倉一切正常"]
    rows = app.db.query("SELECT role, content FROM messages ORDER BY id")
    assert [(r["role"], r["content"]) for r in rows] == [("user", "我的持倉？"), ("assistant", "持倉一切正常")]


def test_scheduled_report_sends_no_history():
    app = make_app()
    seen = {}

    async def think(ctx, history, text, **k):
        seen.update(history=history, kwargs=k)
        return "匯報"

    a = chat_assistant(app, think)
    app.db.add_message("finance", 1, "user", "舊對話", NOW)

    async def post(text, mention=True, remember=True):
        seen["posted"] = text

    a.post_home = post
    asyncio.run(a.report("寫匯報", "資料"))
    assert seen["history"] == [] and seen["posted"] == "匯報"
    assert seen["kwargs"]["allow_tools"] is False
