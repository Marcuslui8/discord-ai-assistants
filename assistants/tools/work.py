"""工作助手（預設名字：老王）的 AI office 工具（OFFICE_ENABLED=true 時啟用）：透過 Discord 中繼頻道和你電腦上的 AI office 橋接程式溝通。

協定（都在 #office-relay 頻道，由同一個 Bot 帳號發送）：
  CMD {json}  工作助手 → 橋接程式：要執行的指令
  ACK {json}  橋接程式 → 工作助手：指令結果
  EVT {json}  橋接程式 → 工作助手：AI office 事件
  HB  {json}  橋接程式 → 工作助手：心跳（每 2 分鐘）
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from .base import Tool, ToolContext

ONLINE_WINDOW = timedelta(minutes=5)

STATUS_WORDS = {
    "done": "✅ 完成", "done_unverified": "⚠️ 完成（驗證不完整）", "answered": "💬 已回答", "blocked": "⛔ 受阻",
    "budget_exhausted": "🪫 預算用完", "failed": "❌ 失敗", "cancelled": "🚫 已取消",
    "awaiting_approval": "🙋 等你批准", "interrupted": "⏸️ 被中斷",
}


def office_online(ctx: ToolContext) -> tuple[bool, str]:
    last = ctx.db.get_kv("office_last_seen")
    if not last:
        return False, "從未連線"
    seen = datetime.fromisoformat(last)
    ago = ctx.now() - seen
    return ago <= ONLINE_WINDOW, f"{seen.astimezone(ctx.settings.tz):%m/%d %H:%M}"


def store_event(ctx: ToolContext, ev: dict) -> None:
    ts = datetime.fromtimestamp(float(ev.get("ts") or 0) or ctx.now().timestamp(), ctx.settings.tz)
    ctx.db.execute(
        "INSERT INTO office_events(ts, project, kind, state, task_id, text, data) VALUES (?,?,?,?,?,?,?)",
        (ts.isoformat(), ev.get("project") or "", ev.get("kind") or "", ev.get("state"), ev.get("task_id"),
         ev.get("text") or "", json.dumps(ev.get("data") or {}, ensure_ascii=False)))


def event_line(ev: dict, tz) -> str:
    ts = datetime.fromisoformat(ev["ts"]).astimezone(tz) if isinstance(ev.get("ts"), str) else None
    when = f"{ts:%m/%d %H:%M} " if ts else ""
    kind, state = ev.get("kind"), ev.get("state")
    tid = f"[{ev.get('task_id')}] " if ev.get("task_id") else ""
    proj = f"〈{ev['project']}〉" if ev.get("project") else ""
    text = (ev.get("text") or "").strip().replace("\n", " ")
    if kind == "office_start":
        return f"{when}{proj}{tid}▶️ 開始：{text[:150]}"
    if kind == "office_tier":
        return f"{when}{proj}{tid}📐 等級判定：{text[:150]}"
    if kind == "office_approved":
        return f"{when}{proj}{tid}👍 已批准"
    if kind in ("office_status", "office_end"):
        return f"{when}{proj}{tid}{STATUS_WORDS.get(state, state)}：{text[:200]}"
    if kind == "office_answer":
        return f"{when}{proj}{tid}💬 回答：{text[:300]}"
    if kind == "job_end":
        return f"{when}{proj}{tid}背景工作結束：{state}"
    return f"{when}{proj}{tid}{kind} {state or ''} {text[:150]}"


def discordify(text: str) -> str:
    """Discord 不支援 Markdown 表格：把表格列改成條列（表頭與分隔列省略）。"""
    out, header_skipped = [], False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue  # 分隔列 |---|---|
            if not header_skipped:
                header_skipped = True
                continue  # 表頭
            out.append("• " + " — ".join(c for c in cells if c))
        else:
            header_skipped = False if not stripped.startswith("|") else header_skipped
            out.append(line)
    return "\n".join(out)


def notification(ev: dict, tz) -> str | None:
    """需要立刻通知主人的事件；其他事件只記錄，留給匯報。"""
    kind, state = ev.get("kind"), ev.get("state")
    tid = ev.get("task_id") or "?"
    proj = f"〈{ev['project']}〉" if ev.get("project") else ""
    text = discordify((ev.get("text") or "").strip())
    if kind == "office_start":
        return f"▶️ {proj}辦公室開工 `{tid}`：{text[:300]}"
    if kind == "office_status" and state == "awaiting_approval":
        return (f"🙋 {proj}任務 `{tid}` 等你批准：{text[:500]}\n"
                f"回我「批准 {tid}」我就幫你按下去！")
    if kind == "office_status" and state == "interrupted":
        return f"⏸️ {proj}任務 `{tid}` 被中斷：{text[:300]}（可以叫我「繼續 {tid}」）"
    if kind == "office_end":
        msg = f"{STATUS_WORDS.get(state, state)}｜{proj}任務 `{tid}`\n{text[:600]}"
        rw = (ev.get("data") or {}).get("remaining_work")
        if rw:
            msg += "\n尚未完成：" + "；".join(rw)
        return msg
    if kind == "office_answer":
        return f"💬 {proj}`{tid}` 的回答：\n{text[:1500]}"
    if kind == "job_end" and state == "crashed":
        return f"❌ {proj}背景工作當掉了，請到電腦上看 AI office 介面。"
    return None


def recent_events(ctx: ToolContext, hours: float = 24) -> list[dict]:
    since = (ctx.now() - timedelta(hours=hours)).isoformat()
    return ctx.db.query("SELECT * FROM office_events WHERE ts >= ? ORDER BY ts", (since,))


def office_status(ctx: ToolContext) -> str:
    online, seen = office_online(ctx)
    lines = [f"辦公室：{'🟢 在線' if online else '🔴 離線'}（最後連線 {seen}）"]
    # 每個任務最後的狀態
    rows = ctx.db.query(
        "SELECT * FROM office_events WHERE id IN (SELECT MAX(id) FROM office_events WHERE task_id IS NOT NULL "
        "AND kind IN ('office_start','office_status','office_end','office_approved') GROUP BY task_id) "
        "ORDER BY ts DESC LIMIT 15")
    if rows:
        lines.append("最近的任務（最新狀態）：")
        lines += [f"- {event_line(r, ctx.settings.tz)}" for r in rows]
    else:
        lines.append("還沒有收到任何任務事件")
    return "\n".join(lines)


def office_events(ctx: ToolContext, hours: float = 24) -> str:
    rows = recent_events(ctx, hours)
    return "\n".join(event_line(r, ctx.settings.tz) for r in rows[-60:]) or f"最近 {hours:g} 小時沒有事件"


async def office_command(ctx: ToolContext, action: str, text: str = "", task_id: str = "", tier: str = "auto",
                         project: str = "", ask: str = "", add_sessions: int = 0) -> str:
    if ctx.office is None:
        return "中繼頻道還沒設定好，請主人建立 office-relay 頻道"
    online, seen = office_online(ctx)
    if not online and action != "ping":
        return f"辦公室目前離線（最後連線 {seen}），主人的電腦可能關機或睡眠中。"
    cmd = {"action": action, "text": text, "task_id": task_id, "tier": tier, "project": project,
           "ask": ask or None, "add_sessions": add_sessions}
    ok, output = await ctx.office(cmd)
    return ("✅ " if ok else "❌ ") + output


WORK_TOOLS = [
    Tool("office_status", "查看 AI office 是否在線，以及最近每個任務的最新狀態。", {}, [], office_status),
    Tool("office_events", "列出最近一段時間 AI office 的事件（開始、等級、批准、結束、回答）。",
         {"hours": {"type": "number", "description": "往回看幾小時，預設 24"}}, [], office_events),
    Tool("office_command",
         "對主人電腦上的 AI office 下指令。你自己看不到專案的檔案，凡是要讀專案、回答關於專案的問題、改程式、"
         "做研究，都要用 task_new 派給辦公室（text 寫清楚要做什麼）；結果會由系統自動通知主人，不用等。"
         "task_new 預設 tier=auto，問題類（只問不改）辦公室會自動判斷成「問題」等級；"
         "需要上網查外部資料時才加 ask=research。"
         "其他：task_approve=批准複雜任務；task_resume=接續（可加 add_sessions）；task_cancel=取消；"
         "task_show=看任務詳情；task_list=列出任務；usage=各家 CLI 用量；ping=只測試連線，不會做任何工作。",
         {"action": {"type": "string", "enum": ["task_new", "task_approve", "task_resume", "task_cancel", "task_show",
                                                "task_list", "usage", "ping"]},
          "text": {"type": "string", "description": "task_new 的任務內容，寫清楚需求與驗收條件"},
          "task_id": {"type": "string"},
          "tier": {"type": "string", "enum": ["auto", "simple", "normal", "complex"]},
          "project": {"type": "string", "description": "專案名稱（不填用第一個專案）"},
          "ask": {"type": "string", "enum": ["research", "design"], "description": "直接問研究或設計顧問"},
          "add_sessions": {"type": "integer"}},
         ["action"], office_command),
]
