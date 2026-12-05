import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from assistants.config import Settings
from assistants.db import DB
from assistants.quotes import Quote, normalize, parse_twse, parse_yahoo
from assistants.scheduler import DailyJob
from assistants.tools import ToolContext
from assistants.tools.finance import (FINANCE_TOOLS, add_alert, add_ledger, check_alerts, ledger_summary,
                                      portfolio_text, record_trade, set_budget, set_holding)

TZ = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)


class FakeQuotes:
    def __init__(self, prices, fx=32.0):
        self.prices, self.fx = prices, fx

    async def get(self, symbols):
        out = {}
        for s in symbols:
            sym, market = normalize(s)
            p = self.prices.get(sym)
            out[sym] = Quote(sym, market, p[0], p[1], "TWD" if market == "TW" else "USD") if p else None
        return out

    async def usd_twd(self):
        return self.fx


@pytest.fixture
def ctx():
    q = FakeQuotes({"NVDA": (150.0, 140.0), "2330": (1100.0, 1080.0)})
    return ToolContext("finance", DB(":memory:"), Settings(), lambda: NOW, None, q)


def test_normalize():
    assert normalize("nvda") == ("NVDA", "US")
    assert normalize("2330") == ("2330", "TW")
    assert normalize("2330.TW") == ("2330", "TW")
    assert normalize("6488.TWO") == ("6488", "TW")
    assert normalize("00631L") == ("00631L", "TW")


def test_parse_yahoo():
    data = {"chart": {"result": [{"meta": {"currency": "USD", "regularMarketPrice": 150.5,
                                           "previousClose": 148.0, "shortName": "NVIDIA"}}], "error": None}}
    q = parse_yahoo(data, "NVDA", "US")
    assert q.price == 150.5 and q.prev_close == 148.0 and q.name == "NVIDIA"
    assert round(q.change_pct, 2) == 1.69
    assert parse_yahoo({"chart": {"result": None, "error": {"code": "Not Found"}}}, "X", "US") is None


def test_parse_twse():
    data = {"msgArray": [{"c": "2330", "n": "台積電", "z": "-", "b": "1095.0000_1094.0000_", "y": "1080.0000"}]}
    q = parse_twse(data, "2330")  # 還沒成交：用昨收，不用掛單價
    assert q.price == 1080.0 and q.prev_close == 1080.0 and not q.live and q.name == "台積電"
    assert "昨收" in q.line() and "%" not in q.line()
    traded = {"msgArray": [{"c": "2330", "n": "台積電", "z": "1100", "b": "1099_", "y": "1080"}]}
    noon = datetime(2026, 11, 30, 10, 0, tzinfo=TZ)
    q = parse_twse(traded, "2330", noon)
    assert q.price == 1100.0 and q.live and round(q.change_pct, 2) == 1.85
    # 8:30 試撮時段：就算有 z 也不採用
    q = parse_twse(traded, "2330", datetime(2026, 11, 30, 8, 30, tzinfo=TZ))
    assert q.price == 1080.0 and not q.live


def test_trades_update_average_cost(ctx):
    record_trade(ctx, "NVDA", "buy", 10, 100)
    msg = record_trade(ctx, "NVDA", "buy", 10, 120)
    assert "20 股，均價 110.00" in msg
    msg = record_trade(ctx, "NVDA", "sell", 5, 130)
    assert "已實現損益 +100.00" in msg and "剩 15 股" in msg
    assert "持倉不足" in record_trade(ctx, "NVDA", "sell", 100, 130)


def test_portfolio_totals_in_twd(ctx):
    set_holding(ctx, "NVDA", 10, 100)    # 市值 1500 USD，成本 1000 USD
    set_holding(ctx, "2330", 1000, 1000)  # 市值 1,100,000，成本 1,000,000
    text = asyncio.run(portfolio_text(ctx))
    # 台幣：市值 1500*32 + 1,100,000 = 1,148,000；成本 32,000 + 1,000,000
    # 台股扣預估賣出費用：手續費 1,568 + 證交稅 3,300 = 4,868 → 未實現 116,000 − 4,868
    assert "市值 1,148,000" in text and "未實現 +111,132" in text


def test_alerts_trigger_once(ctx):
    add_alert(ctx, "NVDA", "above", 145)
    add_alert(ctx, "2330", "below", 1000)
    msgs = asyncio.run(check_alerts(ctx))
    assert len(msgs) == 1 and "NVDA" in msgs[0]
    assert asyncio.run(check_alerts(ctx)) == []


def test_ledger_and_budget(ctx):
    set_budget(ctx, "餐飲", 1000)
    add_ledger(ctx, 600, "餐飲", note="午餐")
    msg = add_ledger(ctx, 500, "餐飲")
    assert "已超支" in msg
    add_ledger(ctx, 50000, "薪資", kind="income")
    s = ledger_summary(ctx, "2026-12")
    assert "收入 NT$50,000" in s and "支出 NT$1,100" in s and "超支" in s


def test_weekday_and_monthday_jobs():
    async def noop():
        pass
    sat = datetime(2026, 12, 5, 8, 31, tzinfo=TZ)
    assert not DailyJob("x", "08:30", noop, frozenset(range(5))).due(sat, None)
    assert DailyJob("x", "08:30", noop).due(sat, None)
    first = datetime(2026, 12, 1, 9, 5, tzinfo=TZ)
    assert DailyJob("m", "09:00", noop, monthday=1).due(first, None)
    assert not DailyJob("m", "09:00", noop, monthday=1).due(sat, None)


def test_finance_tool_schemas():
    for t in FINANCE_TOOLS:
        s = t.schema()["input_schema"]
        assert set(s["required"]) <= set(s["properties"])


def run_prices(ctx, symbol, prices):
    from assistants.tools.finance import check_trackers
    out = []
    for p in prices:
        ctx.quotes.prices[symbol] = (p, None)
        out.append(asyncio.run(check_trackers(ctx)))
    return out


def test_swing_tracking_drawdown_and_rebound(ctx):
    from assistants.tools.finance import track_swing
    ctx.quotes.prices["2330"] = (100.0, None)
    assert "起始價 100.00" in asyncio.run(track_swing(ctx, ["2330"]))
    res = run_prices(ctx, "2330", [110, 104, 104, 98, 93, 90])
    # 110：從起始價反彈 10% → 通知（5%、10% 合併成一則）；104 回落 5.5%；再 104 不重複；
    # 98 回落 10.9%；93 回落 15.5%；90 不再通知
    assert len(res[0]) == 1 and "反彈 **10.0%**" in res[0][0]
    assert "回落 **5.5%**" in res[1][0] and res[2] == []
    assert "跨過 10%" in res[3][0] and "跨過 15%" in res[4][0] and res[5] == []
    # 反彈從這段低點 90 起算
    res = run_prices(ctx, "2330", [94, 94.6, 99.1])
    assert res[0] == [] and "從低點 90.00" in res[1][0] and "跨過 5%" in res[1][0]
    assert "跨過 10%" in res[2][0]
    # 反彈後，回落改從這段高點 99.1 起算
    res = run_prices(ctx, "2330", [94.0])
    assert "從高點 99.10" in res[0][0]


def test_swing_tracking_custom_levels_and_untrack(ctx):
    from assistants.tools.finance import check_trackers, list_tracking, track_swing, untrack_swing
    ctx.quotes.prices["NVDA"] = (100.0, None)
    asyncio.run(track_swing(ctx, ["nvda"], [3]))
    assert "跨過 3%" in run_prices(ctx, "NVDA", [96.5])[0][0]
    assert "高點 100.00" in asyncio.run(list_tracking(ctx))
    assert "1 檔" in untrack_swing(ctx, ["NVDA"])
    assert asyncio.run(check_trackers(ctx)) == []


def test_clear_alerts(ctx):
    from assistants.tools.finance import clear_alerts
    add_alert(ctx, "NVDA", "above", 200)
    add_alert(ctx, "NVDA", "below", 50)
    assert "2 筆" in clear_alerts(ctx)


def test_portfolio_tw_only_has_no_fx_line():
    from assistants.tools.finance import portfolio_text
    q = FakeQuotes({"0050": (92.4, 92.4)})
    c = ToolContext("finance", DB(":memory:"), Settings(), lambda: NOW, None, q)
    set_holding(c, "0050", 132, 91.47)
    text = asyncio.run(portfolio_text(c))
    assert "美元匯率" not in text and "今日 +0" in text


def test_sell_cost_matches_broker_app():
    """用券商 App 截圖（2026-11-30，不含息）驗證：未實現 = 市值 − 總成本 − 預估賣出費用，誤差 ±2 元。"""
    from assistants.fees import sell_cost, tw_tax_rate
    s = Settings()
    assert tw_tax_rate("2330") == 0.003 and tw_tax_rate("0056") == 0.001 and tw_tax_rate("00679B") == 0
    app = {  # 代號: (股數, 昨收, 總成本, App 總損益)
        "0050": (132, 92.4, 12046, 123), "0056": (48, 46.97, 2043, 205), "00646": (57, 75.9, 4000, 317),
        "00662": (189, 22.64, 4195, 72), "00757": (7, 128.3, 986, -89), "00878": (67, 29.26, 1705, 250),
        "2330": (2, 2180, 4596, -254)}
    for sym, (sh, px, cost, expected) in app.items():
        value = sh * px
        pnl = value - cost - sell_cost(sym, "TW", value, s)
        assert abs(pnl - expected) <= 2, (sym, pnl, expected)
    assert sell_cost("NVDA", "US", 10000, s) == 0


def test_portfolio_deducts_sell_cost(ctx):
    from assistants.tools.finance import portfolio_text
    ctx.quotes.prices["2330"] = (2180.0, 2180.0)
    set_holding(ctx, "2330", 2, 2298)
    text = asyncio.run(portfolio_text(ctx))
    assert "總成本 4,596" in text and "未實現 -255" in text and "預估賣出費用" in text
