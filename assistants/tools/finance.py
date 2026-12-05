"""財務助手（預設名字：錢董）的工具：報價、持倉、交易、價格警報、記帳、預算。金額單位：台股/記帳為 TWD，美股為 USD。"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from ..fees import sell_cost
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
    fx = await ctx.quotes.usd_twd() if any(r["currency"] == "USD" for r in rows) else None
    lines, total_val, total_cost, total_day, total_fees = [], 0.0, 0.0, 0.0, 0.0
    for r in rows:
        q = quotes.get(r["symbol"])
        rate = 1.0 if r["currency"] == "TWD" else (fx or 0)
        cost = r["shares"] * r["avg_cost"]
        if q is None:
            lines.append(f"{r['symbol']} {r['shares']:g} 股，均價 {r['avg_cost']:,.2f}（查不到報價）")
            continue
        val = r["shares"] * q.price
        fees = sell_cost(r["symbol"], r["market"], val, ctx.settings)
        pnl = val - cost - fees
        pct = pnl / cost * 100 if cost else 0
        day = (q.price - q.prev_close) * r["shares"] if q.prev_close else 0
        lines.append(f"{q.line()}｜{r['shares']:g} 股，均價 {r['avg_cost']:,.4g}，總成本 {cost:,.0f}，"
                     f"市值 {val:,.0f}，未實現 {pnl:+,.0f}（{pct:+.2f}%），今日 {day:+,.0f} {r['currency']}")
        if rate:
            total_val += val * rate
            total_cost += cost * rate
            total_fees += fees * rate
            total_day += day * rate
    if total_cost:
        net = total_val - total_cost - total_fees
        lines.append(f"\n合計（台幣）：市值 {total_val:,.0f}，總成本 {total_cost:,.0f}，未實現 {net:+,.0f}"
                     f"（{net / total_cost * 100:+.2f}%），今日 {total_day:+,.0f}")
    if total_fees:
        lines.append(f"註：台股未實現損益已扣除預估賣出費用（手續費＋證交稅）共約 {total_fees:,.0f} 元，和券商 App 的算法相同")
    if any(r["currency"] == "USD" for r in rows):
        lines.append(f"美元匯率：{fx:.2f}" if fx else "美元匯率：查不到（美股未換算成台幣）")
    if any(q and not q.live for q in quotes.values()):
        lines.append("註：標示「昨收」的股票今天尚未開盤或尚無成交，今日損益以 0 計")
    return "\n".join(lines)


async def portfolio(ctx: ToolContext) -> str:
    return await portfolio_text(ctx)


async def portfolio_day(ctx: ToolContext, market: str | None = None) -> dict:
    """持倉今日變動（台幣）。market=TW/US 只算該市場。"""
    rows = ctx.db.query("SELECT * FROM holdings" + (" WHERE market=?" if market else ""), (market,) if market else ())
    out = {"value": 0.0, "day": 0.0, "count": len(rows), "movers": []}
    if not rows:
        return out
    quotes = await ctx.quotes.get([r["symbol"] for r in rows])
    fx = await ctx.quotes.usd_twd() if any(r["currency"] == "USD" for r in rows) else 1.0
    for r in rows:
        q = quotes.get(r["symbol"])
        if not q:
            continue
        rate = 1.0 if r["currency"] == "TWD" else (fx or 0)
        out["value"] += r["shares"] * q.price * rate
        if q.prev_close:
            out["day"] += r["shares"] * (q.price - q.prev_close) * rate
        if q.change_pct is not None and abs(q.change_pct) >= ctx.settings.notable_move_pct:
            out["movers"].append(q.line())
    return out


# ---------- 配息與現金流 ----------


async def dividend_calendar(ctx: ToolContext, days: int = 90) -> str:
    rows = ctx.db.query("SELECT * FROM holdings ORDER BY symbol")
    if not rows:
        return "目前沒有持倉紀錄"
    held = {r["symbol"]: r for r in rows}
    today = ctx.now().date()
    upcoming = await ctx.market.upcoming_dividends(list(held), days)
    lines = [f"未來 {days} 天的除息："]
    total = {"TWD": 0.0, "USD": 0.0}
    for d in upcoming:
        h = held[d.symbol]
        tag = "已公告" if d.confirmed else "預估"
        if d.amount:
            income = d.amount * h["shares"]
            total[h["currency"]] += income
            lines.append(f"- {d.ex_date:%m/%d}（{tag}）{d.symbol} 每股 {d.amount:g} × {h['shares']:g} 股 ≈ "
                         f"{h['currency']} {income:,.0f}")
        else:
            lines.append(f"- {d.ex_date:%m/%d}（{tag}）{d.symbol} 金額未定")
    if len(lines) == 1:
        lines.append("- （沒有）")
    lines.append("合計：" + "、".join(f"{c} {v:,.0f}" for c, v in total.items() if v) if any(total.values())
                 else "合計：—")
    # 近一年配息與殖利率
    bars = await ctx.market.history(list(held))
    quotes = await ctx.quotes.get(list(held))
    lines.append("近一年配息（每股）／現金殖利率／你的年股息：")
    from ..market import trailing_dividends
    for s, h in held.items():
        b, q = bars.get(s), quotes.get(s)
        if not b or not b.dividends:
            continue
        per = trailing_dividends(b, today)
        if not per:
            continue
        yld = f"{per / q.price * 100:.2f}%" if q else "?"
        lines.append(f"- {s}：{per:g}／{yld}／{h['currency']} {per * h['shares']:,.0f}")
    lines.append("（預估依過去一年的配息頻率與金額推算，實際以公告為準；台股股息約在除息後 1 個月內入帳）")
    return "\n".join(lines)


async def cashflow_forecast(ctx: ToolContext) -> str:
    now = ctx.now()
    month = now.strftime("%Y-%m")
    cur = {r["kind"]: r["s"] for r in ctx.db.query(
        "SELECT kind, SUM(amount) s FROM ledger WHERE substr(entry_date,1,7)=? GROUP BY kind", (month,))}
    first = now.date().replace(day=1)
    prev_months = []
    d = first
    for _ in range(3):
        d = (d - timedelta(days=1)).replace(day=1)
        prev_months.append(d.strftime("%Y-%m"))
    hist = ctx.db.query(
        "SELECT substr(entry_date,1,7) m, kind, SUM(amount) s FROM ledger WHERE substr(entry_date,1,7) IN (?,?,?) "
        "GROUP BY m, kind", tuple(prev_months))
    months_with_data = {r["m"] for r in hist}
    n = len(months_with_data) or 1
    avg_exp = sum(r["s"] for r in hist if r["kind"] == "expense") / n
    avg_inc = sum(r["s"] for r in hist if r["kind"] == "income") / n
    lines = [f"{month} 至今：收入 NT${cur.get('income', 0):,.0f}，支出 NT${cur.get('expense', 0):,.0f}"]
    if months_with_data:
        lines.append(f"前 {len(months_with_data)} 個月平均：收入 NT${avg_inc:,.0f}，支出 NT${avg_exp:,.0f}，"
                     f"結餘 NT${avg_inc - avg_exp:+,.0f}")
        remaining = max(avg_exp - cur.get("expense", 0), 0)
        lines.append(f"依平均，本月剩下可能還會花 NT${remaining:,.0f}")
    else:
        lines.append("前幾個月還沒有記帳資料，無法估平均")
    if ctx.market and ctx.db.query("SELECT 1 FROM holdings LIMIT 1"):
        held = {r["symbol"]: r for r in ctx.db.query("SELECT * FROM holdings")}
        divs = await ctx.market.upcoming_dividends(list(held), 60)
        twd = sum((x.amount or 0) * held[x.symbol]["shares"] for x in divs if held[x.symbol]["currency"] == "TWD")
        if twd:
            lines.append(f"未來 60 天預估除息的台股股息：NT${twd:,.0f}（入帳約晚 1 個月）")
    return "\n".join(lines)


async def technical_check(ctx: ToolContext, symbols: list[str]) -> str:
    from ..market import technical_signals
    bars = await ctx.market.history(symbols[:20])
    lines = []
    for s, b in bars.items():
        if not b:
            lines.append(f"{s}：查不到日線資料")
            continue
        sig = technical_signals(b)
        from ..market import sma
        ma20, ma60 = sma(b.closes, 20), sma(b.closes, 60)
        hi, lo = max(b.closes), min(b.closes)
        lines.append(f"{s} 收盤 {b.closes[-1]:,.2f}（{b.dates[-1]:%m/%d}）｜月線 {ma20 or 0:,.2f}｜季線 {ma60 or 0:,.2f}｜"
                     f"一年高低 {hi:,.2f}／{lo:,.2f}" + (f"\n  訊號：{'、'.join(sig)}" if sig else ""))
    return "\n".join(lines) or "沒有資料"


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


# ---------- 波段追蹤（從高點回落／從低點反彈） ----------
# 純程式檢查，不經過 AI：每次檢查價格時更新高低點，跨過門檻就通知一次。
# 創新高 → 回落的門檻重新計算；創新低 → 反彈的門檻重新計算。
# 波段轉折：回落觸發通知時，反彈改從這段的低點（現價）起算；反彈觸發時，回落改從這段的高點起算。


async def track_swing(ctx: ToolContext, symbols: list[str], levels: list[float] | None = None) -> str:
    levels = sorted({round(float(x), 2) for x in (levels or [5, 10, 15]) if 0 < float(x) < 100})
    if not levels:
        return "門檻必須介於 0 到 100（%）"
    syms = [normalize(x)[0] for x in symbols][:30]
    quotes = await ctx.quotes.get(syms)
    now = ctx.now().isoformat()
    out = []
    for sym in syms:
        q = quotes.get(sym)
        price = q.price if q else None
        ctx.db.execute(
            "INSERT INTO trackers(symbol, levels, peak, peak_at, trough, trough_at, dd_hit, ru_hit, created_at) "
            "VALUES (?,?,?,?,?,?,'[]','[]',?) ON CONFLICT(symbol) DO UPDATE SET levels=excluded.levels, "
            "peak=excluded.peak, peak_at=excluded.peak_at, trough=excluded.trough, trough_at=excluded.trough_at, "
            "dd_hit='[]', ru_hit='[]'",
            (sym, json.dumps(levels), price, now if price else None, price, now if price else None, now))
        out.append(f"{sym}（起始價 {price:,.2f}）" if price else f"{sym}（暫時查不到報價，下次檢查時開始）")
    lv = "／".join(f"{x:g}%" for x in levels)
    return f"開始波段追蹤：{'、'.join(out)}\n從高點回落或從低點反彈 {lv} 時通知（每 {ctx.settings.alert_check_minutes} 分鐘檢查，不耗 token）"


def untrack_swing(ctx: ToolContext, symbols: list[str]) -> str:
    if symbols == ["all"]:
        n = ctx.db.execute("DELETE FROM trackers").rowcount
        return f"已停止全部波段追蹤（{n} 檔）"
    n = sum(ctx.db.execute("DELETE FROM trackers WHERE symbol=?", (normalize(x)[0],)).rowcount for x in symbols)
    return f"已停止 {n} 檔的波段追蹤"


async def list_tracking(ctx: ToolContext) -> str:
    rows = ctx.db.query("SELECT * FROM trackers ORDER BY symbol")
    if not rows:
        return "目前沒有波段追蹤"
    quotes = await ctx.quotes.get([r["symbol"] for r in rows])
    lines = []
    for r in rows:
        q = quotes.get(r["symbol"])
        lv = "／".join(f"{x:g}%" for x in json.loads(r["levels"]))
        if not q or not r["peak"]:
            lines.append(f"{r['symbol']}（{lv}）：等待報價")
            continue
        dd = (r["peak"] - q.price) / r["peak"] * 100
        ru = (q.price - r["trough"]) / r["trough"] * 100
        lines.append(f"{r['symbol']} 現價 {q.price:,.2f}｜高點 {r['peak']:,.2f}（回落 {dd:.1f}%）｜"
                     f"低點 {r['trough']:,.2f}（反彈 {ru:.1f}%）｜門檻 {lv}")
    return "\n".join(lines)


def _day(iso: str | None, tz) -> str:
    return f"{datetime.fromisoformat(iso).astimezone(tz):%m/%d}" if iso else "?"


async def check_trackers(ctx: ToolContext) -> list[str]:
    rows = ctx.db.query("SELECT * FROM trackers")
    if not rows:
        return []
    quotes = await ctx.quotes.get([r["symbol"] for r in rows])
    now, tz, out = ctx.now().isoformat(), ctx.settings.tz, []
    for r in rows:
        q = quotes.get(r["symbol"])
        if not q:
            continue
        p = q.price
        levels = json.loads(r["levels"])
        peak, peak_at, trough, trough_at = r["peak"], r["peak_at"], r["trough"], r["trough_at"]
        dd_hit, ru_hit = set(json.loads(r["dd_hit"])), set(json.loads(r["ru_hit"]))
        if peak is None or p > peak:
            peak, peak_at, dd_hit = p, now, set()
        if trough is None or p < trough:
            trough, trough_at, ru_hit = p, now, set()
        dd = (peak - p) / peak * 100
        ru = (p - trough) / trough * 100
        new_dd = [x for x in levels if dd >= x and x not in dd_hit]
        new_ru = [x for x in levels if ru >= x and x not in ru_hit]
        name = f" {q.name}" if q.name else ""
        if new_dd:
            dd_hit.update(new_dd)
            out.append(f"📉 {r['symbol']}{name} 從高點 {peak:,.2f}（{_day(peak_at, tz)}）回落 **{dd:.1f}%**"
                       f"（跨過 {max(new_dd):g}%），現價 {p:,.2f}")
            trough, trough_at, ru_hit = p, now, set()  # 反彈從這段低點起算
        elif new_ru:
            ru_hit.update(new_ru)
            out.append(f"📈 {r['symbol']}{name} 從低點 {trough:,.2f}（{_day(trough_at, tz)}）反彈 **{ru:.1f}%**"
                       f"（跨過 {max(new_ru):g}%），現價 {p:,.2f}")
            peak, peak_at, dd_hit = p, now, set()  # 回落從這段高點起算
        ctx.db.execute("UPDATE trackers SET peak=?, peak_at=?, trough=?, trough_at=?, dd_hit=?, ru_hit=? WHERE symbol=?",
                       (peak, peak_at, trough, trough_at, json.dumps(sorted(dd_hit)), json.dumps(sorted(ru_hit)),
                        r["symbol"]))
    return out


def clear_alerts(ctx: ToolContext) -> str:
    n = ctx.db.execute("DELETE FROM alerts WHERE active=1").rowcount
    return f"已刪除 {n} 筆固定價位警報"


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
    Tool("set_holding", "直接設定某檔股票的持倉（主人告訴你目前持有多少、均價多少時用）。shares=0 代表移除。"
         "均價要用含買進手續費的成本（總成本 ÷ 股數）；主人給的均價請原封不動照用，不要四捨五入或自己重算。",
         {"symbol": _SYM, "shares": {"type": "number"},
          "avg_cost": {"type": "number", "description": "每股平均成本，含買進手續費，保留主人給的所有小數位"}},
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
    Tool("clear_alerts", "一次刪除全部啟用中的固定價位警報。", {}, [], clear_alerts),
    Tool("track_swing",
         "波段追蹤：持續記錄股價的最高點與最低點，從高點回落或從低點反彈達到門檻（%）時通知主人；"
         "創新高／新低後重新計算，每段漲跌都會再通知。主人要「從高點／低點波動 X% 通知」時用這個，不要用固定價位警報。"
         "對已追蹤的股票再呼叫一次會以現價重新開始。",
         {"symbols": {"type": "array", "items": {"type": "string"}, "description": "代號列表"},
          "levels": {"type": "array", "items": {"type": "number"}, "description": "門檻百分比，預設 [5, 10, 15]"}},
         ["symbols"], track_swing),
    Tool("untrack_swing", "停止波段追蹤。symbols=[\"all\"] 代表全部停止。",
         {"symbols": {"type": "array", "items": {"type": "string"}}}, ["symbols"], untrack_swing),
    Tool("dividend_calendar", "持股的配息行事曆：未來除息日（已公告或依歷史預估）、每股金額、預估可領股息、近一年殖利率。",
         {"days": {"type": "integer", "description": "往後看幾天，預設 90"}}, [], dividend_calendar),
    Tool("cashflow_forecast", "現金流預估：本月收支、前幾個月平均、本月剩餘預估支出、未來 60 天預估股息。", {}, [],
         cashflow_forecast),
    Tool("technical_check", "查詢股票的技術面：月線、季線、一年高低點，以及最新的技術訊號（新高新低、站上/跌破季線、爆量）。",
         {"symbols": {"type": "array", "items": {"type": "string"}}}, ["symbols"], technical_check),
    Tool("list_tracking", "列出波段追蹤中的股票：目前的高點、低點、回落與反彈幅度。", {}, [], list_tracking),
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
