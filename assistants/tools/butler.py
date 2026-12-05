"""管家（預設名字：阿福）的工具：行程、待辦、手動觸發定時工作。"""
from __future__ import annotations

from datetime import datetime, time, timedelta

from .base import Tool, ToolContext, parse_dt

WEEKDAYS = "一二三四五六日"


def fmt_event(e: dict, tz) -> str:
    start = datetime.fromisoformat(e["start_at"]).astimezone(tz)
    s = f"#{e['id']} {start:%m/%d}（{WEEKDAYS[start.weekday()]}）{start:%H:%M}"
    if e.get("end_at"):
        s += f"–{datetime.fromisoformat(e['end_at']).astimezone(tz):%H:%M}"
    s += f" {e['title']}"
    if e.get("location"):
        s += f" @{e['location']}"
    if e.get("note"):
        s += f"（{e['note']}）"
    return s


def add_event(ctx: ToolContext, title: str, start: str, end: str = "", location: str = "", note: str = "") -> str:
    s = parse_dt(start, ctx)
    e = parse_dt(end, ctx) if end else None
    if e and e <= s:
        return "結束時間必須晚於開始時間"
    # 已經在提醒時間內（或已過）的行程就不再提醒
    reminded = 1 if s - ctx.now() <= timedelta(minutes=ctx.settings.remind_before_minutes) else 0
    cur = ctx.db.execute(
        "INSERT INTO events(title, start_at, end_at, location, note, reminded, created_at) VALUES (?,?,?,?,?,?,?)",
        (title, s.isoformat(), e.isoformat() if e else None, location or None, note or None, reminded,
         ctx.now().isoformat()),
    )
    row = ctx.db.query("SELECT * FROM events WHERE id=?", (cur.lastrowid,))[0]
    conflicts = find_conflicts(ctx, s, e or s + timedelta(hours=1), exclude_id=row["id"])
    msg = "已新增：" + fmt_event(row, ctx.settings.tz)
    if conflicts:
        msg += "\n⚠️ 時間相近的行程：" + "；".join(fmt_event(c, ctx.settings.tz) for c in conflicts)
    return msg


def events_between(ctx: ToolContext, start: datetime, end: datetime) -> list[dict]:
    # ISO 字串都轉成同一時區儲存，可以直接比較字串
    return ctx.db.query(
        "SELECT * FROM events WHERE start_at >= ? AND start_at < ? ORDER BY start_at",
        (start.astimezone(ctx.settings.tz).isoformat(), end.astimezone(ctx.settings.tz).isoformat()),
    )


def find_conflicts(ctx: ToolContext, start: datetime, end: datetime, exclude_id: int) -> list[dict]:
    """時間重疊的行程；沒有結束時間的行程當成一小時。"""
    out = []
    for c in events_between(ctx, start - timedelta(hours=12), end):
        if c["id"] == exclude_id:
            continue
        c_start = datetime.fromisoformat(c["start_at"])
        c_end = datetime.fromisoformat(c["end_at"]) if c["end_at"] else c_start + timedelta(hours=1)
        if c_start < end and c_end > start:
            out.append(c)
    return out


def list_events(ctx: ToolContext, from_date: str, to_date: str = "") -> str:
    tz = ctx.settings.tz
    d1 = datetime.combine(datetime.fromisoformat(from_date).date(), time.min, tzinfo=tz)
    d2 = datetime.combine(datetime.fromisoformat(to_date or from_date).date(), time.min, tzinfo=tz) + timedelta(days=1)
    rows = events_between(ctx, d1, d2)
    return "\n".join(fmt_event(r, tz) for r in rows) or "這段期間沒有行程"


def update_event(ctx: ToolContext, event_id: int, title: str = "", start: str = "", end: str = "",
                 location: str = "", note: str = "") -> str:
    rows = ctx.db.query("SELECT * FROM events WHERE id=?", (event_id,))
    if not rows:
        return "找不到這個行程"
    row = rows[0]
    if title:
        row["title"] = title
    if start:
        s = parse_dt(start, ctx)
        row["start_at"] = s.isoformat()
        row["reminded"] = 1 if s - ctx.now() <= timedelta(minutes=ctx.settings.remind_before_minutes) else 0
    if end:
        row["end_at"] = parse_dt(end, ctx).isoformat()
    if location:
        row["location"] = location
    if note:
        row["note"] = note
    if row["end_at"] and datetime.fromisoformat(row["end_at"]) <= datetime.fromisoformat(row["start_at"]):
        return "結束時間必須晚於開始時間（只改開始時間時，請一併給新的結束時間）"
    ctx.db.execute(
        "UPDATE events SET title=?, start_at=?, end_at=?, location=?, note=?, reminded=? WHERE id=?",
        (row["title"], row["start_at"], row["end_at"], row["location"], row["note"], row["reminded"], event_id),
    )
    return "已更新：" + fmt_event(row, ctx.settings.tz)


def delete_event(ctx: ToolContext, event_id: int) -> str:
    cur = ctx.db.execute("DELETE FROM events WHERE id=?", (event_id,))
    return "已刪除" if cur.rowcount else "找不到這個行程"


def add_todo(ctx: ToolContext, title: str, due_date: str = "") -> str:
    due = datetime.fromisoformat(due_date).date().isoformat() if due_date else None
    cur = ctx.db.execute("INSERT INTO todos(title, due_date, created_at) VALUES (?,?,?)",
                         (title, due, ctx.now().isoformat()))
    return f"已新增待辦 #{cur.lastrowid} {title}" + (f"（期限 {due}）" if due else "")


def open_todos(ctx: ToolContext) -> list[dict]:
    return ctx.db.query(
        "SELECT id, title, due_date FROM todos WHERE done=0 ORDER BY due_date IS NULL, due_date, id"
    )


def list_todos(ctx: ToolContext, include_done: bool = False) -> str:
    rows = open_todos(ctx)
    lines = [f"#{r['id']} {r['title']}" + (f"（期限 {r['due_date']}）" if r["due_date"] else "") for r in rows]
    if include_done:
        done = ctx.db.query("SELECT id, title FROM todos WHERE done=1 ORDER BY done_at DESC LIMIT 10")
        lines += [f"✅ #{r['id']} {r['title']}" for r in done]
    return "\n".join(lines) or "目前沒有待辦"


def complete_todo(ctx: ToolContext, todo_id: int) -> str:
    cur = ctx.db.execute("UPDATE todos SET done=1, done_at=? WHERE id=? AND done=0",
                         (ctx.now().isoformat(), todo_id))
    return "已完成 ✅" if cur.rowcount else "找不到這個未完成的待辦"


def delete_todo(ctx: ToolContext, todo_id: int) -> str:
    cur = ctx.db.execute("DELETE FROM todos WHERE id=?", (todo_id,))
    return "已刪除" if cur.rowcount else "找不到這個待辦"


RUN_NOW = {"weekly_report": "三人聯合週報", "notion_sync": "Notion 同步", "butler_morning": "晨報",
           "butler_evening": "明日預告"}


async def run_now(ctx: ToolContext, job: str) -> str:
    if not ctx.actions or job not in ctx.actions:
        return f"無法執行 {job}"
    try:
        result = await ctx.actions[job]()
    except Exception as e:  # noqa: BLE001 - 錯誤回報給主人
        return f"{RUN_NOW.get(job, job)}失敗：{type(e).__name__}: {e}"
    return f"{RUN_NOW.get(job, job)}結果（請如實轉告主人，有錯誤就說明怎麼修）：{result}" if result \
        else f"{RUN_NOW.get(job, job)}已執行完成"


_DT = "ISO 8601 時間，例如 2026-12-01T15:00（台灣時間）"

BUTLER_TOOLS = [
    Tool("add_event", "新增行程。會自動在開始前提醒主人。",
         {"title": {"type": "string"}, "start": {"type": "string", "description": _DT},
          "end": {"type": "string", "description": "結束時間（選填）"},
          "location": {"type": "string"}, "note": {"type": "string"}},
         ["title", "start"], add_event),
    Tool("list_events", "列出某天或某段期間的行程。",
         {"from_date": {"type": "string", "description": "開始日期 YYYY-MM-DD"},
          "to_date": {"type": "string", "description": "結束日期 YYYY-MM-DD（含），不填就是同一天"}},
         ["from_date"], list_events),
    Tool("update_event", "修改行程，只填要改的欄位。",
         {"event_id": {"type": "integer"}, "title": {"type": "string"},
          "start": {"type": "string", "description": _DT}, "end": {"type": "string"},
          "location": {"type": "string"}, "note": {"type": "string"}},
         ["event_id"], update_event),
    Tool("delete_event", "刪除行程。", {"event_id": {"type": "integer"}}, ["event_id"], delete_event),
    Tool("add_todo", "新增待辦事項。",
         {"title": {"type": "string"}, "due_date": {"type": "string", "description": "期限 YYYY-MM-DD（選填）"}},
         ["title"], add_todo),
    Tool("list_todos", "列出待辦事項。",
         {"include_done": {"type": "boolean", "description": "是否也列出最近完成的"}}, [], list_todos),
    Tool("complete_todo", "把待辦標記為完成。", {"todo_id": {"type": "integer"}}, ["todo_id"], complete_todo),
    Tool("delete_todo", "刪除待辦。", {"todo_id": {"type": "integer"}}, ["todo_id"], delete_todo),
    Tool("run_now", "主人要求時，立刻執行一項定時工作：weekly_report=三人聯合週報（發到助手會議室並存到 Notion）、"
         "notion_sync=立刻同步到 Notion、butler_morning=晨報、butler_evening=明日預告。",
         {"job": {"type": "string", "enum": list(RUN_NOW)}}, ["job"], run_now),
]
