"""SQLite 資料層。所有時間以 ISO 8601（含時區）字串儲存。"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT,
    location TEXT,
    note TEXT,
    reminded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_start ON events(start_at);
CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    due_date TEXT,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    done_at TEXT
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages ON messages(agent, channel_id, id);
CREATE TABLE IF NOT EXISTS holdings (
    symbol TEXT PRIMARY KEY,
    market TEXT NOT NULL,
    shares REAL NOT NULL,
    avg_cost REAL NOT NULL,
    currency TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    shares REAL NOT NULL,
    price REAL NOT NULL,
    fee REAL NOT NULL DEFAULT 0,
    realized REAL,
    trade_date TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    op TEXT NOT NULL,
    price REAL NOT NULL,
    note TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    triggered_at TEXT
);
CREATE TABLE IF NOT EXISTS trackers (
    symbol TEXT PRIMARY KEY,
    levels TEXT NOT NULL,
    peak REAL,
    peak_at TEXT,
    trough REAL,
    trough_at TEXT,
    dd_hit TEXT NOT NULL DEFAULT '[]',
    ru_hit TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_date TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount REAL NOT NULL,
    category TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_date ON ledger(entry_date);
CREATE TABLE IF NOT EXISTS budgets (
    category TEXT PRIMARY KEY,
    monthly REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS office_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    project TEXT,
    kind TEXT NOT NULL,
    state TEXT,
    task_id TEXT,
    text TEXT,
    data TEXT
);
CREATE INDEX IF NOT EXISTS idx_office_events_ts ON office_events(ts);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        from .usage import SCHEMA as USAGE_SCHEMA
        with self.lock, self.conn:
            self.conn.executescript(SCHEMA + USAGE_SCHEMA)
            self.conn.execute("BEGIN IMMEDIATE")
            if not any(row["name"] == "source" for row in self.conn.execute("PRAGMA table_info(api_usage)")):
                self.conn.execute("ALTER TABLE api_usage ADD COLUMN source TEXT NOT NULL DEFAULT 'unknown'")

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # ---- 對話紀錄 ----
    def add_message(self, agent: str, channel_id: int, role: str, content: str, now: datetime) -> None:
        self.execute(
            "INSERT INTO messages(agent, channel_id, role, content, ts) VALUES (?,?,?,?,?)",
            (agent, channel_id, role, content, now.isoformat()),
        )

    def recent_messages(self, agent: str, channel_id: int, limit: int = 20) -> list[dict]:
        """最近的對話，視窗起點每 limit/2 則才往前跳一次（保留 limit/2+1 到 limit 則）。

        起點固定，每一輪送出的歷史前綴才會相同，提示詞快取才命中；
        若一律取最後 limit 則，起點每輪都會移動，歷史永遠無法快取。
        視窗一定從 user 訊息開始。
        """
        step = max(limit // 2, 1)
        total = self.query("SELECT COUNT(*) AS n FROM messages WHERE agent=? AND channel_id=?",
                           (agent, channel_id))[0]["n"]
        start = max(0, (total - step - 1) // step * step)
        rows = self.query(
            "SELECT role, content FROM messages WHERE agent=? AND channel_id=? ORDER BY id LIMIT -1 OFFSET ?",
            (agent, channel_id, start),
        )
        while rows and rows[0]["role"] != "user":
            rows.pop(0)
        return rows

    # ---- 簡單鍵值 ----
    def get_kv(self, key: str) -> str | None:
        rows = self.query("SELECT value FROM kv WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def set_kv(self, key: str, value: str) -> None:
        self.execute("INSERT INTO kv(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, value))
