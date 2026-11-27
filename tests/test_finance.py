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
    q = parse_twse(data, "2330")
    assert q.price == 1095.0 and q.prev_close == 1080.0 and q.name == "台積電"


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
    assert "市值 1,148,000" in text and "未實現 +116,000" in text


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
