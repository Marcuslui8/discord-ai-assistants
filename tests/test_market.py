import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from assistants.app import App
from assistants.config import Settings
from assistants.db import DB
from assistants.market import (Bars, Dividend, estimate_next_dividend, parse_history, parse_roc_date,
                               parse_twse_exright, technical_signals, trailing_dividends)
from assistants.quotes import Quote, normalize
from assistants.tools import ToolContext
from assistants.tools.finance import cashflow_forecast, dividend_calendar, add_ledger, set_holding
from assistants.usage import cost_of, record, summary

TZ = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 1, 14, 10, tzinfo=TZ)


def bars(closes, volumes=None, divs=None, symbol="0056"):
    start = date(2025, 12, 1)
    return Bars(symbol, [start + timedelta(days=i) for i in range(len(closes))], list(map(float, closes)),
                list(map(float, volumes or [1000] * len(closes))), divs or [])


def test_parse_history():
    ts = [int(datetime(2026, 11, d, 13, 30, tzinfo=TZ).timestamp()) for d in (26, 27)]
    data = {"chart": {"result": [{"meta": {"currency": "TWD"}, "timestamp": ts,
                                  "indicators": {"quote": [{"close": [38.0, None], "volume": [100, 0]}]},
                                  "events": {"dividends": {str(ts[0]): {"amount": 0.8, "date": ts[0]}}}}]}}
    b = parse_history(data, "0056", TZ)
    assert b.closes == [38.0] and b.dividends == [(date(2026, 11, 26), 0.8)] and b.currency == "TWD"


def test_parse_twse_exright_and_roc_date():
    assert parse_roc_date("115年12月15日") == date(2026, 12, 15)
    assert parse_roc_date("115/01/05") == date(2026, 1, 5)
    data = {"stat": "OK", "fields": ["除權除息日期", "股票代號", "名稱", "除權息", "無償配股率", "現金股利"],
            "data": [["115年12月15日", "0056", "元大高股息", "息", "0", "1.07"],
                     ["115年12月16日", "00878", "國泰永續高股息", "息", "0", ""]]}
    divs = parse_twse_exright(data)
    assert divs[0] == Dividend("0056", date(2026, 12, 15), 1.07, True)
    assert divs[1].amount is None
    assert parse_twse_exright({"fields": ["x"], "data": [[1]]}) == []


def test_signals_new_high_ma_cross_and_volume():
    closes = [100.0] * 200 + [90.0] * 59 + [101.0]
    vols = [1000] * 259 + [3000]
    sig = technical_signals(bars(closes, vols))
    assert any("52 週新高" in s for s in sig)
    assert any("站上季線" in s for s in sig)
    assert any("爆量" in s for s in sig)
    assert technical_signals(bars([100.0] * 260)) == []


def test_dividend_estimates_quarterly():
    divs = [(date(2026, 1, 20), 1.0), (date(2026, 4, 20), 1.0), (date(2026, 7, 20), 0.9), (date(2026, 10, 20), 0.86)]
    b = bars([38.0] * 30, divs=divs)
    est = estimate_next_dividend(b, date(2026, 12, 1))
    assert est.ex_date == date(2027, 1, 20) and est.amount == 0.86 and not est.confirmed
    assert round(trailing_dividends(b, date(2026, 12, 1)), 2) == 3.76


class FakeMarket:
    def __init__(self, upcoming, history=None):
        self.upcoming, self.hist = upcoming, history or {}

    async def upcoming_dividends(self, symbols, days=90):
        return [d for d in self.upcoming if d.symbol in symbols]

    async def history(self, symbols):
        return {normalize(s)[0]: self.hist.get(normalize(s)[0]) for s in symbols}


class FakeQuotes:
    def __init__(self, prices):
        self.prices = prices

    async def get(self, symbols):
        out = {}
        for s in symbols:
            sym, m = normalize(s)
            p = self.prices.get(sym)
            out[sym] = Quote(sym, m, p[0], p[1], "TWD" if m == "TW" else "USD", "", 1795000000) if p else None
        return out

    async def usd_twd(self):
        return 32.0


def fin_ctx(upcoming=(), history=None, prices=None):
    q = FakeQuotes(prices or {"0056": (38.0, 37.5)})
    return ToolContext("finance", DB(":memory:"), Settings(), lambda: NOW, None, q,
                       market=FakeMarket(list(upcoming), history))


def test_dividend_calendar_and_cashflow():
    divs = [(date(2026, 4, 20), 1.0), (date(2026, 7, 20), 1.0), (date(2026, 10, 20), 1.0)]
    ctx = fin_ctx([Dividend("0056", date(2026, 12, 15), 1.07, True)], {"0056": bars([38.0] * 30, divs=divs)})
    set_holding(ctx, "0056", 1000, 35)
    out = asyncio.run(dividend_calendar(ctx))
    assert "12/15（已公告）0056 每股 1.07 × 1000 股 ≈ TWD 1,070" in out
    assert "0056：3／7.89%／TWD 3,000" in out
    add_ledger(ctx, 30000, "薪資", kind="income", entry_date="2026-11-05")
    add_ledger(ctx, 20000, "居住", entry_date="2026-11-06")
    add_ledger(ctx, 5000, "餐飲", entry_date="2026-12-01")
    cf = asyncio.run(cashflow_forecast(ctx))
    assert "前 1 個月平均：收入 NT$30,000，支出 NT$20,000" in cf
    assert "可能還會花 NT$15,000" in cf and "NT$1,070" in cf


def test_usage_cost_and_summary():
    assert round(cost_of("claude-haiku-5-5", 1_000_000, 1_000_000, 0, 0), 2) == 0.60
    db = DB(":memory:")
    u = SimpleNamespace(input_tokens=1000, output_tokens=500, cache_read_input_tokens=5000,
                        cache_creation_input_tokens=0, server_tool_use=SimpleNamespace(web_search_requests=2))
    c = record(db, NOW, "finance", "claude-sonnet-5-5", u)
    assert round(c, 4) == round((1000 * 2 + 500 * 10 + 5000 * 0.1) / 1e6 + 0.02, 4)
    s = summary(db, NOW, 7, {"finance": "財務錢董"})
    assert "財務錢董：1 次呼叫" in s and "含 2 次搜尋" in s


# ---------- App 層：有事才寫匯報、配息提醒、新聞 ----------

def make_app(prices):
    s = Settings()
    object.__setattr__(s, "db_path", ":memory:")
    app = App(s)
    app.now = lambda: NOW
    app.quotes = FakeQuotes(prices)
    posts, reports, research = [], [], []
    fin = app.assistants["finance"]

    async def post_home(text, mention=True, remember=True):
        posts.append(text)

    async def report(instruction, data, deep=False):
        reports.append(instruction)

    async def do_research(ctx, q, max_searches=2):
        research.append(q)
        return "因為法說會。"

    fin.post_home, fin.report, fin.brain.research = post_home, report, do_research
    return app, posts, reports, research


def test_quiet_day_sends_one_line_without_ai():
    app, posts, reports, _ = make_app({"0056": (38.1, 38.0)})
    set_holding(app.assistants["finance"].ctx(allow_ask=False), "0056", 1000, 35)
    asyncio.run(app.finance_tw_close())
    assert reports == [] and posts[0].startswith("📊 台股收盤：持倉今日 +100 元") and "無異常" in posts[0]


def test_big_move_day_uses_ai_report():
    app, posts, reports, _ = make_app({"0056": (40.0, 38.0)})  # +5.3%
    set_holding(app.assistants["finance"].ctx(allow_ask=False), "0056", 1000, 35)
    asyncio.run(app.finance_tw_close())
    assert posts == [] and "漲跌超過門檻" in reports[0]


def test_us_report_skipped_without_us_holdings():
    app, posts, reports, _ = make_app({"0056": (40.0, 38.0)})
    set_holding(app.assistants["finance"].ctx(allow_ask=False), "0056", 1000, 35)
    asyncio.run(app.finance_us_pre())
    assert posts == [] and reports == []


def test_news_check_once_per_day_and_limit():
    app, posts, _, research = make_app({"0056": (40.0, 38.0), "2330": (1000.0, 1100.0), "NVDA": (90.0, 100.0)})
    object.__setattr__(app.settings, "news_daily_limit", 2)
    ctx = app.assistants["finance"].ctx(allow_ask=False)
    for s_ in ("0056", "2330", "NVDA"):
        set_holding(ctx, s_, 1, 1)
    asyncio.run(app.news_check(ctx))
    asyncio.run(app.news_check(ctx))
    assert len(research) == 2 and len(posts) == 2 and posts[0].startswith("🔎")


def test_dividend_remind_day_before():
    app, posts, _, _ = make_app({"0056": (38.0, 38.0)})
    app.market = FakeMarket([Dividend("0056", date(2026, 12, 2), 1.07, True),
                             Dividend("0056", date(2026, 12, 20), 1.0, False)])
    set_holding(app.assistants["finance"].ctx(allow_ask=False), "0056", 1000, 35)
    asyncio.run(app.dividend_remind())
    assert len(posts) == 1 and "明天（12/02）0056 除息" in posts[0] and "1,070" in posts[0]
    assert app.db.get_kv("exdiv_soon:2026-12-02") == "1"


def test_tech_signals_job_posts_and_stores():
    app, posts, _, _ = make_app({})
    closes = [100.0] * 200 + [90.0] * 59 + [101.0]
    app.market = FakeMarket([], {"0056": bars(closes)})
    set_holding(app.assistants["finance"].ctx(allow_ask=False), "0056", 1000, 35)
    asyncio.run(app.tech_signals_tw())
    assert posts and "技術訊號（台股）" in posts[0] and app.db.get_kv("signals:2026-12-01")
