"""Claude API 用量記錄與費用估算。

價格（美元／百萬 tokens）為估算值，以 Anthropic 官網為準；有變動時改這裡。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .db import DB

# 模型: (輸入, 輸出, 快取讀取, 快取寫入)
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
}
WEB_SEARCH_PER_REQUEST = 0.01  # 每次網路搜尋

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    agent TEXT NOT NULL,
    model TEXT NOT NULL,
    input INTEGER NOT NULL,
    output INTEGER NOT NULL,
    cache_read INTEGER NOT NULL,
    cache_write INTEGER NOT NULL,
    searches INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'unknown'
);
CREATE INDEX IF NOT EXISTS idx_api_usage_ts ON api_usage(ts);
"""


def cost_of(model: str, inp: int, out: int, cread: int, cwrite: int, searches: int = 0) -> float:
    pi, po, pr, pw = PRICES.get(model, PRICES["claude-sonnet-5-5"])
    return (inp * pi + out * po + cread * pr + cwrite * pw) / 1_000_000 + searches * WEB_SEARCH_PER_REQUEST


def record(db: DB, now: datetime, agent: str, model: str, usage, *, source: str = "general") -> float:
    inp = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    cread = getattr(usage, "cache_read_input_tokens", 0) or 0
    cwrite = getattr(usage, "cache_creation_input_tokens", 0) or 0
    stu = getattr(usage, "server_tool_use", None)
    searches = (getattr(stu, "web_search_requests", 0) or 0) if stu else 0
    c = cost_of(model, inp, out, cread, cwrite, searches)
    db.execute("INSERT INTO api_usage(ts, agent, model, input, output, cache_read, cache_write, searches, cost, source) "
               "VALUES (?,?,?,?,?,?,?,?,?,?)",
               (now.isoformat(), agent, model, inp, out, cread, cwrite, searches, c, source))
    return c


def summary(db: DB, now: datetime, days: int = 7, names: dict | None = None) -> str:
    since = (now - timedelta(days=days)).isoformat()
    rows = db.query("SELECT agent, COUNT(*) n, SUM(cost) c, SUM(searches) s FROM api_usage WHERE ts >= ? "
                    "GROUP BY agent ORDER BY c DESC", (since,))
    month = db.query("SELECT COALESCE(SUM(cost),0) c FROM api_usage WHERE substr(ts,1,7)=?",
                     (now.strftime("%Y-%m"),))[0]["c"]
    total = sum(r["c"] or 0 for r in rows)
    names = names or {}
    lines = [f"最近 {days} 天 Claude API 約 US${total:.3f}"]
    lines += [f"- {names.get(r['agent'], r['agent'])}：{r['n']} 次呼叫，US${(r['c'] or 0):.3f}"
              + (f"（含 {r['s']} 次搜尋）" if r["s"] else "") for r in rows]
    day_of_month = now.day
    projected = month / day_of_month * 30 if day_of_month else month
    lines.append(f"本月至今 US${month:.3f}，以目前速度估計整月約 US${projected:.2f}")
    return "\n".join(lines)
