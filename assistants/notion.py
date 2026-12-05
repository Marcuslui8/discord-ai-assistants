"""單向同步：助手資料庫 → Notion。

第一次同步時，在 NOTION_PARENT_PAGE 底下自動建立五個資料庫（行程、待辦、記帳、持倉、週報），
資料庫 ID 與「本地資料 ↔ Notion 頁面」的對應存在 SQLite，之後只更新有變動的資料。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from .db import DB
from .fees import sell_cost

log = logging.getLogger(__name__)

API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
TEXT_LIMIT = 1900


def page_id_from(value: str) -> str:
    """接受頁面網址或 ID，回傳 32 碼 ID。"""
    hexes = re.findall(r"[0-9a-fA-F]{32}", value.replace("-", ""))
    return hexes[-1].lower() if hexes else ""


# ---------- 屬性值 ----------

def title(v) -> dict:
    return {"title": [{"text": {"content": str(v or "")[:TEXT_LIMIT]}}]}


def text(v) -> dict:
    return {"rich_text": [{"text": {"content": str(v)[:TEXT_LIMIT]}}] if v else []}


def number(v) -> dict:
    return {"number": None if v is None else round(float(v), 4)}


def select(v) -> dict:
    return {"select": {"name": str(v)[:100]} if v else None}


def date(start, end=None) -> dict:
    return {"date": {"start": start, "end": end} if start else None}


def checkbox(v) -> dict:
    return {"checkbox": bool(v)}


# ---------- 資料庫定義 ----------

SCHEMAS: dict[str, dict] = {
    "events": {"icon": "📅", "title": "行程", "properties": {
        "名稱": {"title": {}}, "時間": {"date": {}}, "地點": {"rich_text": {}}, "備註": {"rich_text": {}},
        "編號": {"number": {}}}},
    "todos": {"icon": "✅", "title": "待辦", "properties": {
        "名稱": {"title": {}}, "期限": {"date": {}}, "完成": {"checkbox": {}}, "完成時間": {"date": {}},
        "編號": {"number": {}}}},
    "ledger": {"icon": "💰", "title": "記帳", "properties": {
        "名稱": {"title": {}}, "日期": {"date": {}}, "收支": {"select": {"options": [
            {"name": "支出", "color": "red"}, {"name": "收入", "color": "green"}]}},
        "金額": {"number": {"format": "number_with_commas"}}, "類別": {"select": {"options": []}},
        "備註": {"rich_text": {}}, "編號": {"number": {}}}},
    "holdings": {"icon": "📈", "title": "持倉", "properties": {
        "代號": {"title": {}}, "名稱": {"rich_text": {}}, "市場": {"select": {"options": [
            {"name": "US", "color": "blue"}, {"name": "TW", "color": "red"}]}},
        "股數": {"number": {}}, "均價": {"number": {"format": "number_with_commas"}},
        "現價": {"number": {"format": "number_with_commas"}}, "市值": {"number": {"format": "number_with_commas"}},
        "未實現損益": {"number": {"format": "number_with_commas"}}, "報酬率": {"number": {"format": "percent"}},
        "幣別": {"select": {"options": []}}, "更新時間": {"date": {}}}},
    "weekly": {"icon": "📰", "title": "週報", "properties": {
        "標題": {"title": {}}, "週": {"date": {}}}},
}


def event_props(r: dict) -> dict:
    return {"名稱": title(r["title"]), "時間": date(r["start_at"], r.get("end_at")),
            "地點": text(r.get("location")), "備註": text(r.get("note")), "編號": number(r["id"])}


def todo_props(r: dict) -> dict:
    return {"名稱": title(r["title"]), "期限": date(r.get("due_date")), "完成": checkbox(r["done"]),
            "完成時間": date(r.get("done_at")), "編號": number(r["id"])}


def ledger_props(r: dict) -> dict:
    kind = "收入" if r["kind"] == "income" else "支出"
    return {"名稱": title(r.get("note") or r["category"]), "日期": date(r["entry_date"]), "收支": select(kind),
            "金額": number(r["amount"]), "類別": select(r["category"]), "備註": text(r.get("note")),
            "編號": number(r["id"])}


def holding_props(r: dict, quote, now: datetime, settings=None) -> dict:
    p = {"代號": title(r["symbol"]), "市場": select(r["market"]), "股數": number(r["shares"]),
         "均價": number(r["avg_cost"]), "幣別": select(r["currency"])}
    if quote is not None:
        value = r["shares"] * quote.price
        cost = r["shares"] * r["avg_cost"]
        pnl = value - cost - (sell_cost(r["symbol"], r["market"], value, settings) if settings else 0)
        p.update({"名稱": text(quote.name), "現價": number(quote.price), "市值": number(value),
                  "未實現損益": number(pnl), "報酬率": number(pnl / cost if cost else None),
                  "更新時間": date(now.isoformat(timespec="minutes"))})
    return p


def md_blocks(md: str) -> list[dict]:
    """把簡單的 Markdown（標題、條列、段落）轉成 Notion 區塊。"""
    blocks = []
    for line in md.splitlines():
        s = line.strip()
        if not s:
            continue
        s = s.replace("**", "")
        if s.startswith("#"):
            level = min(len(s) - len(s.lstrip("#")), 3)
            kind, content = f"heading_{level}", s.lstrip("#").strip()
        elif s[:2] in ("- ", "* ", "• "):
            kind, content = "bulleted_list_item", s[2:]
        else:
            kind, content = "paragraph", s
        blocks.append({"object": "block", "type": kind,
                       kind: {"rich_text": [{"type": "text", "text": {"content": content[:TEXT_LIMIT]}}]}})
    return blocks[:100]


def explain(e: "NotionError") -> str:
    if e.status == 401:
        return "密鑰無效（請確認 NOTION_TOKEN 是 ntn_ 開頭、完整複製）"
    if e.status in (403, 404) or e.code == "object_not_found":
        return "整合沒有權限存取「助手中心」頁面（請在頁面右上角 ••• → Connections 加入你的整合），或 NOTION_PARENT_PAGE 不對"
    return str(e)


def summarize(stats: dict, errors: list[str]) -> str:
    parts = []
    if stats.get("databases"):
        parts.append(f"建立 {stats['databases']} 個資料庫")
    parts.append(f"新增 {stats.get('created', 0)} 筆、更新 {stats.get('updated', 0)} 筆、封存 {stats.get('archived', 0)} 筆")
    msg = "，".join(parts)
    if errors:
        msg += "\n⚠️ 錯誤：\n" + "\n".join(f"- {x}" for x in errors)
    return msg


class NotionError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code = status, code


class Notion:
    def __init__(self, token: str, session_factory=None):
        self.token = token
        self._session_factory = session_factory or (lambda: aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30)))

    async def call(self, session, method: str, path: str, body: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token}", "Notion-Version": NOTION_VERSION,
                   "Content-Type": "application/json"}
        for attempt in range(4):
            async with session.request(method, API + path, headers=headers, json=body) as r:
                data = await r.json(content_type=None)
                if r.status == 429 or r.status >= 500:
                    await asyncio.sleep(float(r.headers.get("Retry-After", 2 ** attempt)))
                    continue
                if r.status >= 400:
                    raise NotionError(r.status, data.get("code", ""), data.get("message", ""))
                await asyncio.sleep(0.35)  # Notion 限制約每秒 3 次
                return data
        raise NotionError(429, "rate_limited", "持續被限流")


class NotionSync:
    def __init__(self, db: DB, token: str, parent_page: str, quotes=None, now=None, settings=None):
        self.db, self.quotes, self.now, self.settings = db, quotes, now or datetime.now, settings
        self.client = Notion(token)
        self.parent = page_id_from(parent_page)
        self.lock = asyncio.Lock()
        self.stats: dict[str, int] = {}
        db.execute("""CREATE TABLE IF NOT EXISTS notion_map (
            kind TEXT NOT NULL, local_id TEXT NOT NULL, page_id TEXT NOT NULL, hash TEXT NOT NULL,
            PRIMARY KEY (kind, local_id))""")

    @property
    def enabled(self) -> bool:
        return bool(self.client.token and self.parent)

    async def database_id(self, session, kind: str) -> str:
        key = f"notion_db:{kind}"
        existing = self.db.get_kv(key)
        if existing:
            return existing
        sch = SCHEMAS[kind]
        res = await self.client.call(session, "POST", "/databases", {
            "parent": {"type": "page_id", "page_id": self.parent},
            "icon": {"type": "emoji", "emoji": sch["icon"]},
            "title": [{"type": "text", "text": {"content": sch["title"]}}],
            "properties": sch["properties"]})
        self.db.set_kv(key, res["id"])
        self.stats["databases"] = self.stats.get("databases", 0) + 1
        log.info("已在 Notion 建立資料庫：%s", sch["title"])
        return res["id"]

    async def upsert(self, session, kind: str, local_id, props: dict) -> None:
        h = hashlib.sha1(json.dumps(props, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        row = self.db.query("SELECT page_id, hash FROM notion_map WHERE kind=? AND local_id=?", (kind, str(local_id)))
        if row and row[0]["hash"] == h:
            return
        if row:
            try:
                await self.client.call(session, "PATCH", f"/pages/{row[0]['page_id']}", {"properties": props})
                self.db.execute("UPDATE notion_map SET hash=? WHERE kind=? AND local_id=?", (h, kind, str(local_id)))
                self.stats["updated"] = self.stats.get("updated", 0) + 1
                return
            except NotionError as e:
                if e.status != 404:
                    raise
                # 頁面在 Notion 被刪了：重新建立
        dbid = await self.database_id(session, kind)
        res = await self.client.call(session, "POST", "/pages", {"parent": {"database_id": dbid}, "properties": props})
        self.db.execute("INSERT OR REPLACE INTO notion_map(kind, local_id, page_id, hash) VALUES (?,?,?,?)",
                        (kind, str(local_id), res["id"], h))
        self.stats["created"] = self.stats.get("created", 0) + 1

    async def archive_missing(self, session, kind: str, keep: set[str]) -> None:
        for r in self.db.query("SELECT local_id, page_id FROM notion_map WHERE kind=?", (kind,)):
            if r["local_id"] not in keep:
                try:
                    await self.client.call(session, "PATCH", f"/pages/{r['page_id']}", {"archived": True})
                except NotionError as e:
                    if e.status != 404:
                        raise
                self.db.execute("DELETE FROM notion_map WHERE kind=? AND local_id=?", (kind, r["local_id"]))
                self.stats["archived"] = self.stats.get("archived", 0) + 1

    async def _sync_kind(self, session, kind: str, rows: list[tuple[Any, dict]], prune: bool) -> None:
        try:
            for local_id, props in rows:
                await self.upsert(session, kind, local_id, props)
            if prune:
                await self.archive_missing(session, kind, {str(i) for i, _ in rows})
        except NotionError as e:
            if e.code == "object_not_found" and "database" in str(e).lower():
                # 資料庫被刪了：清掉紀錄，下次重建
                self.db.execute("DELETE FROM kv WHERE key=?", (f"notion_db:{kind}",))
                self.db.execute("DELETE FROM notion_map WHERE kind=?", (kind,))
            raise

    async def sync(self) -> str:
        """同步並回傳結果摘要；錯誤會列在摘要裡（不會只寫在記錄檔）。"""
        if not self.enabled:
            return "Notion 未設定"
        self.stats = {}
        errors: list[str] = []
        async with self.lock, self.client._session_factory() as session:
            # 第一次就把五個資料庫都建好（週報除外的空資料庫也建，主人才看得到結構）
            for kind in SCHEMAS:
                try:
                    await self.database_id(session, kind)
                except NotionError as e:
                    errors.append(f"{SCHEMAS[kind]['title']}：{explain(e)}")
                    if e.status in (401, 403, 404):
                        return summarize(self.stats, errors)  # 權限問題，後面一定也會失敗
            now = self.now()
            since = (now - timedelta(days=60)).isoformat()
            events = self.db.query("SELECT * FROM events WHERE start_at >= ? ORDER BY start_at", (since,))
            todos = self.db.query("SELECT * FROM todos WHERE done=0 OR done_at >= ?", (since,))
            ledger = self.db.query("SELECT * FROM ledger ORDER BY id DESC LIMIT 500")
            holdings = self.db.query("SELECT * FROM holdings")
            quotes = await self.quotes.get([h["symbol"] for h in holdings]) if (holdings and self.quotes) else {}
            # 只封存「本地已刪除」的資料：用全部 ID 判斷，而不是只看時間範圍內的
            all_events = {str(r["id"]) for r in self.db.query("SELECT id FROM events")}
            all_todos = {str(r["id"]) for r in self.db.query("SELECT id FROM todos")}
            all_ledger = {str(r["id"]) for r in self.db.query("SELECT id FROM ledger")}
            jobs = [
                ("events", [(r["id"], event_props(r)) for r in events], all_events),
                ("todos", [(r["id"], todo_props(r)) for r in todos], all_todos),
                ("ledger", [(r["id"], ledger_props(r)) for r in ledger], all_ledger),
                ("holdings", [(h["symbol"], holding_props(h, quotes.get(h["symbol"]), now, self.settings)) for h in holdings], None),
            ]
            for kind, rows, existing in jobs:
                try:
                    if existing is None:
                        await self._sync_kind(session, kind, rows, prune=True)
                    else:
                        await self._sync_kind(session, kind, rows, prune=False)
                        await self.archive_missing(session, kind, existing)
                except NotionError as e:
                    log.warning("Notion 同步 %s 失敗：%s", kind, e)
                    errors.append(f"{SCHEMAS[kind]['title']}：{explain(e)}")
        return summarize(self.stats, errors)

    async def add_weekly(self, title_text: str, week_start: str, body_md: str) -> str | None:
        if not self.enabled:
            return None
        async with self.lock, self.client._session_factory() as session:
            dbid = await self.database_id(session, "weekly")
            res = await self.client.call(session, "POST", "/pages", {
                "parent": {"database_id": dbid},
                "properties": {"標題": title(title_text), "週": date(week_start)},
                "children": md_blocks(body_md)})
            return res.get("url")
