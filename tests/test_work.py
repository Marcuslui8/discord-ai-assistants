import asyncio
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from assistants.config import Settings
from assistants.db import DB
from assistants.tools import ToolContext
from assistants.tools.work import notification, office_command, office_status, store_event

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "office_bridge"))
import bridge  # noqa: E402

TZ = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=TZ)


@pytest.fixture
def ctx():
    sent = []

    async def office(cmd):
        sent.append(cmd)
        return True, "ok"

    c = ToolContext("work", DB(":memory:"), Settings(), lambda: NOW, None, None, office)
    c.sent = sent
    return c


def ev(kind, state=None, task_id="t1", text="", **data):
    return {"project": "app", "ts": NOW.timestamp(), "kind": kind, "state": state, "task_id": task_id,
            "text": text, "data": data}


def test_status_tracks_latest_state_per_task(ctx):
    ctx.db.set_kv("office_last_seen", (NOW - timedelta(minutes=1)).isoformat())
    store_event(ctx, ev("office_start", text="修 README"))
    store_event(ctx, ev("office_status", "awaiting_approval", text="工作包等你批准"))
    store_event(ctx, ev("office_start", task_id="t2", text="加測試"))
    store_event(ctx, ev("office_end", "done", task_id="t2", text="完成"))
    s = office_status(ctx)
    assert "🟢 在線" in s and "[t1] 🙋 等你批准" in s and "[t2] ✅ 完成" in s and "修 README" not in s


def test_command_refused_when_offline(ctx):
    ctx.db.set_kv("office_last_seen", (NOW - timedelta(hours=2)).isoformat())
    out = asyncio.run(office_command(ctx, "task_list"))
    assert "離線" in out and ctx.sent == []


def test_command_sent_when_online(ctx):
    ctx.db.set_kv("office_last_seen", NOW.isoformat())
    out = asyncio.run(office_command(ctx, "task_approve", task_id="t1"))
    assert out == "✅ ok" and ctx.sent[0]["action"] == "task_approve" and ctx.sent[0]["task_id"] == "t1"


def test_notifications():
    assert "批准 t1" in notification(ev("office_status", "awaiting_approval", text="x"), TZ)
    assert "✅ 完成" in notification(ev("office_end", "done", text="好了", remaining_work=["a"]), TZ)
    assert notification(ev("office_tier", text="simple"), TZ) is None


# ---------- 橋接程式 ----------

CFG = {"agentco": "agentco", "projects": [{"name": "app", "path": "C:\\code\\app"}, {"name": "web", "path": "D:\\web"}]}


def test_build_command_new_task_has_no_shell_injection():
    args = bridge.build_command(CFG, {"action": "task_new", "text": 'fix"; rm -rf / & echo', "tier": "normal"})
    assert args == ["agentco", "--repo", "C:\\code\\app", "task", "new", 'fix"; rm -rf / & echo', "--tier", "normal"]


def test_build_command_validation():
    assert bridge.build_command(CFG, {"action": "task_show", "task_id": "x", "project": "web"})[2] == "D:\\web"
    for bad in ({"action": "task_approve"}, {"action": "task_new", "text": ""}, {"action": "rm"},
                {"action": "task_list", "project": "nope"}, {"action": "task_new", "text": "a", "tier": "x"}):
        with pytest.raises(ValueError):
            bridge.build_command(CFG, bad)


def test_read_new_events_handles_partial_lines(tmp_path):
    p = tmp_path / "events.jsonl"
    p.write_bytes(b'{"kind": "office_start"}\n{"kind": "office_e')
    events, off = bridge.read_new_events(p, 0)
    assert [e["kind"] for e in events] == ["office_start"]
    with p.open("ab") as f:
        f.write(b'nd"}\n')
    events, off2 = bridge.read_new_events(p, off)
    assert [e["kind"] for e in events] == ["office_end"] and off2 == p.stat().st_size
    p.write_bytes(b'{"kind": "x"}\n')  # 檔案被清掉、變小 → 從頭讀
    events, _ = bridge.read_new_events(p, off2)
    assert events == [{"kind": "x"}]


def test_compact_event_fits_discord_limit():
    rec = {"ts": 1.0, "kind": "office_answer", "task_id": "t", "text": "長" * 5000,
           "data": {"usage": {"sessions": 3}, "huge": "x" * 9999}}
    msg = "EVT " + json.dumps(bridge.compact_event(rec, "專案"), ensure_ascii=False)
    assert len(msg) < 2000


def test_check_config_catches_placeholders(tmp_path):
    cfg = {"discord_token": "老王的 Bot Token", "relay_channel_id": "頻道 ID",
           "agentco": str(tmp_path / "nope.exe"), "projects": [{"name": "a", "path": str(tmp_path / "missing")}]}
    problems = bridge.check_config(cfg)
    assert len(problems) == 4
    ok = {"discord_token": "MTIz.abc.def", "relay_channel_id": "123456789", "agentco": "agentco",
          "projects": [{"name": "a", "path": str(tmp_path)}]}
    assert "不是 git repo" in bridge.check_config(ok)[0]
    (tmp_path / ".git").mkdir()
    assert bridge.check_config(ok) == []


def test_detached_command_reports_immediate_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "HERE", tmp_path)
    script = tmp_path / "fake_agentco.py"
    script.write_text("import sys; print('錯誤：不是 git repo'); sys.exit(2)", encoding="utf-8")
    monkeypatch.setattr(bridge, "build_command", lambda cfg, cmd: [sys.executable, str(script)])
    ok, out = bridge.run_command({}, {"action": "task_new"})
    assert not ok and "不是 git repo" in out and "代碼 2" in out


def test_detached_command_long_running_is_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "HERE", tmp_path)
    monkeypatch.setattr(bridge, "DETACH_GRACE_SECONDS", 0.5)
    monkeypatch.setattr(bridge, "build_command",
                        lambda cfg, cmd: [sys.executable, "-c", "import time; time.sleep(3)"])
    ok, out = bridge.run_command({}, {"action": "task_new"})
    assert ok and "已交給辦公室" in out


def test_tables_become_bullets():
    from assistants.tools.work import discordify
    text = "主要檔案：\n\n| 檔案 | 用途 |\n|---|---|\n| `README.md` | 說明 |\n| `.git` | 版本控制 |\n\n結束"
    out = discordify(text)
    assert "|" not in out
    assert "• `README.md` — 說明" in out and "• `.git` — 版本控制" in out
    assert out.startswith("主要檔案：") and out.endswith("結束")
