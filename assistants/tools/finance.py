"""財務助手（預設名字：錢董）的工具：報價、持倉、交易、價格警報、記帳、預算。金額單位：台股/記帳為 TWD，美股為 USD。"""
from __future__ import annotations

from datetime import date

from ..quotes import normalize
from .base import Tool, ToolContext

# ---------- 報價 ----------


async def get_quotes(ctx: ToolContext, symbols: list[str]) -> str:
    if not symbols:
        return "請提供代號"
    quotes = await ctx.quotes.get(symbols[:20])
    return "\n".join(q.line() if q else f"{s}：查不到報價" for s, q in quotes.items())


# ---------- 持倉 ----------


def _holding(ctx: ToolContext, symbol: str) -> dict | None:
    rows = ctx.db.query("SELECT * FROM holdings WHERE symbol=?", (symbol,))
    return rows[0] if rows else None


def set_holding(ctx: ToolContext, symbol: str, shares: float, avg_cost: float) -> str:
    sym, market = normalize(symbol)
    if shares <= 0:
        ctx.db.execute("DELETE FROM holdings WHERE symbol=?", (sym,))
        return f"已移除 {sym} 的持倉"
    cur = "TWD" if market == "TW" else "USD"
    ctx.db.execute(
        "INSERT INTO holdings(symbol, market, shares, avg_cost, currency, updated_at) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(symbol) DO UPDATE SET shares=excluded.shares, avg_cost=excluded.avg_cost, updated_at=excluded.updated_at",
        (sym, market, shares, avg_cost, cur, ctx.now().isoformat()))
    return f"已設定持倉：{sym} {shares:g} 股，均價 {avg_cost:,.2f} {cur}"


def record_trade(ctx: ToolContext, symbol: str, side: str, shares: float, price: float,
                 fee: float = 0, trade_date: str = "", note: str = "") -> str:
    sym, market = normalize(symbol)
    if shares <= 0 or price <= 0:
        return "股數與價格必須大於 0"
    cur = "TWD" if market == "TW" else "USD"
    h = _holding(ctx, sym)
    realized = None
    if side == "buy":
        old_sh, old_cost = (h["shares"], h["avg_cost"]) if h else (0.0, 0.0)
        new_sh = old_sh + shares
        new_cost = (old_sh * old_cost + shares * price + fee) / new_sh
        set_holding(ctx, sym, new_sh, new_cost)
        msg = f"已記錄買進 {sym} {shares:g} 股 @ {price:,.2f}；目前 {new_sh:g} 股，均價 {new_cost:,.2f} {cur}"
    elif side == "sell":
        if not h or h["shares"] + 1e-9 < shares:
            return f"持倉不足：目前 {h['shares'] if h else 0:g} 股"
        realized = (price - h["avg_cost"]) * shares - fee
        set_holding(ctx, sym, h["shares"] - shares, h["avg_cost"])
        msg = (f"已記錄賣出 {sym} {shares:g} 股 @ {price:,.2f}；已實現損益 {realized:+,.2f} {cur}；"
               f"剩 {h['shares'] - shares:g} 股")
    else:
        return "side 必須是 buy 或 sell"
    ctx.db.execute(
        "INSERT INTO trades(symbol, side, shares, price, fee, realized, trade_date, note, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (sym, side, shares, price, fee, realized, trade_date or ctx.now().date().isoformat(), note or None,
         ctx.now().isoformat()))
    return msg


async def portfolio_text(ctx: ToolContext) -> str:
    rows = ctx.db.query("SELECT * FROM holdings ORDER BY market, symbol")
    if not rows:
        return "目前沒有持倉紀錄"
    quotes = await ctx.quotes.get([r["symbol"] for r in rows])
    fx = await ctx.quotes.usd_twd()
    lines, total_val, total_cost, total_day = [], 0.0, 0.0, 0.0
    for r in rows:
        q = quotes.get(r["symbol"])
        rate = 1.0 if r["currency"] == "TWD" else (fx or 0)
        cost = r["shares"] * r["avg_cost"]
        if q is None:
            lines.append(f"{r['symbol']} {r['shares']:g} 股，均價 {r['avg_cost']:,.2f}（查不到報價）")
            continue
        val = r["shares"] * q.price
        pnl = val - cost
        pct = pnl / cost * 100 if cost else 0
        day = (q.price - q.prev_close) * r["shares"] if q.prev_close else 0
        lines.append(f"{q.line()}｜{r['shares']:g} 股，均價 {r['avg_cost']:,.2f}，"
                     f"市值 {val:,.0f}，未實現 {pnl:+,.0f}（{pct:+.1f}%），今日 {day:+,.0f} {r['currency']}")
        if rate:
            total_val += val * rate
            total_cost += cost * rate
            total_day += day * rate
    if total_cost:
        lines.append(f"\n合計（台幣）：市值 {total_val:,.0f}，未實現 {total_val - total_cost:+,.0f}"
                     f"（{(total_val - total_cost) / total_cost * 100:+.1f}%），今日 {total_day:+,.0f}")
    lines.append(f"美元匯率：{fx:.2f}" if fx else "美元匯率：查不到（美股未換算成台幣）")
    return "\n".join(lines)


async def portfolio(ctx: ToolContext) -> str:
    return await portfolio_text(ctx)


# ---------- 價格警報 ----------


def add_alert(ctx: ToolContext, symbol: str, op: str, price: float, note: str = "") -> str:
    sym, _ = normalize(symbol)
    if op not in ("above", "below"):
        return "op 必須是 above 或 below"
    cur = ctx.db.execute("INSERT INTO alerts(symbol, op, price, note, created_at) VALUES (?,?,?,?,?)",
                         (sym, op, price, note or None, ctx.now().isoformat()))
    return f"已設定警報 #{cur.lastrowid}：{sym} {'突破' if op == 'above' else '跌破'} {price:,.2f}"


def list_alerts(ctx: ToolContext) -> str:
    rows = ctx.db.query("SELECT * FROM alerts WHERE active=1 ORDER BY symbol")
    return "\n".join(f"#{r['id']} {r['symbol']} {'突破' if r['op'] == 'above' else '跌破'} {r['price']:,.2f}"
                     + (f"（{r['note']}）" if r["note"] else "") for r in rows) or "目前沒有價格警報"


def delete_alert(ctx: ToolContext, alert_id: int) -> str:
    cur = ctx.db.execute("DELETE FROM alerts WHERE id=?", (alert_id,))
    return "已刪除" if cur.rowcount else "找不到這個警報"


async def check_alerts(ctx: ToolContext) -> list[str]:
    """回傳觸發的警報訊息；觸發後自動停用。"""
    rows = ctx.db.query("SELECT * FROM alerts WHERE active=1")
    if not rows:
        return []
    quotes = await ctx.quotes.get(sorted({r["symbol"] for r in rows}))
    out = []
    for r in rows:
        q = quotes.get(r["symbol"])
        if not q:
            continue
        hit = q.price >= r["price"] if r["op"] == "above" else q.price <= r["price"]
        if hit:
            ctx.db.execute("UPDATE alerts SET active=0, triggered_at=? WHERE id=?", (ctx.now().isoformat(), r["id"]))
            word = "突破" if r["op"] == "above" else "跌破"
            out.append(f"🚨 {r['symbol']} 已{word} {r['price']:,.2f}！現價 {q.line()}"
                       + (f"\n備註：{r['note']}" if r["note"] else ""))
    return out


# ---------- 記帳與預算（新台幣） ----------


def add_ledger(ctx: ToolContext, amount: float, category: str, kind: str = "expense",
               note: str = "", entry_date: str = "") -> str:
    if kind not in ("expense", "income"):
        return "kind 必須是 expense 或 income"
    if amount <= 0:
        return "金額必須大於 0"
    d = date.fromisoformat(entry_date) if entry_date else ctx.now().date()
    cur = ctx.db.execute(
        "INSERT INTO ledger(entry_date, kind, amount, category, note, created_at) VALUES (?,?,?,?,?,?)",
        (d.isoformat(), kind, amount, category.strip(), note or None, ctx.now().isoformat()))
    msg = f"已記帳 #{cur.lastrowid}：{d:%m/%d} {'支出' if kind == 'expense' else '收入'} {category} NT${amount:,.0f}"
    if kind == "expense":
        b = ctx.db.query("SELECT monthly FROM budgets WHERE category=?", (category.strip(),))
        if b:
            spent = _spent(ctx, d.strftime("%Y-%m"), category.strip())
            msg += f"\n本月{category}已花 NT${spent:,.0f} / 預算 NT${b[0]['monthly']:,.0f}"
            if spent > b[0]["monthly"]:
                msg += " ⚠️ 已超支"
    return msg


def _spent(ctx: ToolContext, month: str, category: str) -> float:
    rows = ctx.db.query("SELECT COALESCE(SUM(amount),0) s FROM ledger WHERE kind='expense' AND category=? "
                        "AND substr(entry_date,1,7)=?", (category, month))
    return rows[0]["s"]


def delete_ledger(ctx: ToolContext, entry_id: int) -> str:
    cur = ctx.db.execute("DELETE FROM ledger WHERE id=?", (entry_id,))
    return "已刪除" if cur.rowcount else "找不到這筆帳"


def set_budget(ctx: ToolContext, category: str, monthly: float) -> str:
    if monthly <= 0:
        ctx.db.execute("DELETE FROM budgets WHERE category=?", (category,))
        return f"已取消 {category} 的預算"
    ctx.db.execute("INSERT INTO budgets(category, monthly) VALUES (?,?) "
                   "ON CONFLICT(category) DO UPDATE SET monthly=excluded.monthly", (category, monthly))
    return f"已設定 {category} 每月預算 NT${monthly:,.0f}"


def ledger_summary(ctx: ToolContext, month: str = "") -> str:
    month = month or ctx.now().strftime("%Y-%m")
    rows = ctx.db.query("SELECT kind, category, SUM(amount) s, COUNT(*) n FROM ledger "
                        "WHERE substr(entry_date,1,7)=? GROUP BY kind, category ORDER BY s DESC", (month,))
    budgets = {b["category"]: b["monthly"] for b in ctx.db.query("SELECT * FROM budgets")}
    income = sum(r["s"] for r in rows if r["kind"] == "income")
    expense = sum(r["s"] for r in rows if r["kind"] == "expense")
    lines = [f"{month} 收入 NT${income:,.0f}，支出 NT${expense:,.0f}，結餘 NT${income - expense:+,.0f}"]
    for r in rows:
        if r["kind"] != "expense":
            continue
        b = budgets.get(r["category"])
        lines.append(f"- {r['category']} NT${r['s']:,.0f}（{r['n']} 筆）"
                     + (f" / 預算 {b:,.0f}{' ⚠️超支' if r['s'] > b else ''}" if b else ""))
    for cat, b in budgets.items():
        if not any(r["category"] == cat and r["kind"] == "expense" for r in rows):
            lines.append(f"- {cat} NT$0 / 預算 {b:,.0f}")
    return "\n".join(lines)


def list_ledger(ctx: ToolContext, month: str = "", category: str = "") -> str:
    month = month or ctx.now().strftime("%Y-%m")
    sql = "SELECT * FROM ledger WHERE substr(entry_date,1,7)=?"
    params: tuple = (month,)
    if category:
        sql += " AND category=?"
        params += (category,)
    rows = ctx.db.query(sql + " ORDER BY entry_date DESC, id DESC LIMIT 50", params)
    return "\n".join(f"#{r['id']} {r['entry_date'][5:]} {'＋' if r['kind'] == 'income' else '－'}"
                     f"NT${r['amount']:,.0f} {r['category']}" + (f" {r['note']}" if r["note"] else "")
                     for r in rows) or "這段期間沒有記帳"


_SYM = {"type": "string", "description": "美股代號如 NVDA，台股代號如 2330"}

FINANCE_TOOLS = [
    Tool("get_quotes", "查詢最新股價（美股、台股，約 1 分鐘內的報價）。",
         {"symbols": {"type": "array", "items": {"type": "string"}, "description": "代號列表"}},
         ["symbols"], get_quotes),
    Tool("portfolio", "列出持倉、市值、未實現損益、今日損益與台幣合計。", {}, [], portfolio),
    Tool("set_holding", "直接設定某檔股票的持倉（主人告訴你目前持有多少、均價多少時用）。shares=0 代表移除。",
         {"symbol": _SYM, "shares": {"type": "number"}, "avg_cost": {"type": "number", "description": "平均成本（每股）"}},
         ["symbol", "shares", "avg_cost"], set_holding),
    Tool("record_trade", "記錄一筆買進或賣出，自動更新持倉與均價，賣出時計算已實現損益。",
         {"symbol": _SYM, "side": {"type": "string", "enum": ["buy", "sell"]},
          "shares": {"type": "number"}, "price": {"type": "number"},
          "fee": {"type": "number", "description": "手續費與稅（選填）"},
          "trade_date": {"type": "string", "description": "YYYY-MM-DD（選填，預設今天）"},
          "note": {"type": "string"}},
         ["symbol", "side", "shares", "price"], record_trade),
    Tool("add_alert", "設定價格警報，觸發時會立刻通知主人（之後自動停用）。",
         {"symbol": _SYM, "op": {"type": "string", "enum": ["above", "below"], "description": "above=突破，below=跌破"},
          "price": {"type": "number"}, "note": {"type": "string"}},
         ["symbol", "op", "price"], add_alert),
    Tool("list_alerts", "列出啟用中的價格警報。", {}, [], list_alerts),
    Tool("delete_alert", "刪除價格警報。", {"alert_id": {"type": "integer"}}, ["alert_id"], delete_alert),
    Tool("add_ledger", "記一筆帳（新台幣）。",
         {"amount": {"type": "number"},
          "category": {"type": "string", "description": "類別，盡量沿用既有類別，如 餐飲、交通、購物、娛樂、居住、薪資"},
          "kind": {"type": "string", "enum": ["expense", "income"]},
          "note": {"type": "string"}, "entry_date": {"type": "string", "description": "YYYY-MM-DD（選填）"}},
         ["amount", "category"], add_ledger),
    Tool("list_ledger", "列出某月的記帳明細（最多 50 筆）。",
         {"month": {"type": "string", "description": "YYYY-MM，預設本月"}, "category": {"type": "string"}},
         [], list_ledger),
    Tool("ledger_summary", "某月收支總覽，依類別加總並對照預算。",
         {"month": {"type": "string", "description": "YYYY-MM，預設本月"}}, [], ledger_summary),
    Tool("delete_ledger", "刪除一筆帳。", {"entry_id": {"type": "integer"}}, ["entry_id"], delete_ledger),
    Tool("set_budget", "設定某類別的每月預算（新台幣），0 代表取消。",
         {"category": {"type": "string"}, "monthly": {"type": "number"}}, ["category", "monthly"], set_budget),
]
