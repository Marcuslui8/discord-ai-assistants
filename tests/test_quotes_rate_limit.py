import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import assistants.quotes as quotes_mod
from assistants.market import MarketData
from assistants.quotes import QuoteService

TZ = ZoneInfo("Asia/Taipei")


class FakeResp:
    def __init__(self, status, data):
        self.status, self.data = status, data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        return self.data


class FakeSession:
    def __init__(self, handler, log):
        self.handler, self.log = handler, log

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, url):
        self.log.append(url)
        return FakeResp(*self.handler(url))


def service(handler, now=None):
    log = []
    clock = (lambda: now) if now else (lambda: datetime(2026, 11, 30, 10, 0, tzinfo=TZ))
    qs = QuoteService(session_factory=lambda: FakeSession(handler, log), clock=clock)
    return qs, log


YAHOO_OK = {"chart": {"result": [{"meta": {"currency": "USD", "regularMarketPrice": 100.0, "previousClose": 98.0}}]}}


def test_tw_quotes_use_one_twse_request(monkeypatch):
    monkeypatch.setattr(quotes_mod, "YAHOO_GAP_SECONDS", 0)

    def handler(url):
        if "mis.twse" in url:
            return 200, {"msgArray": [
                {"c": "0050", "n": "元大台灣50", "z": "190.5", "y": "189", "ex": "tse", "tlong": "1795000000000"},
                {"c": "6488", "n": "環球晶", "z": "500", "y": "490", "ex": "otc", "tlong": "1795000000000"}]}
        return 200, YAHOO_OK

    qs, log = service(handler)
    out = asyncio.run(qs.get(["0050", "6488", "NVDA"]))
    assert out["0050"].price == 190.5 and out["0050"].market_time == 1795000000
    assert out["6488"].prev_close == 490 and out["NVDA"].price == 100.0
    assert sum("mis.twse" in u for u in log) == 1  # 台股一次查完
    assert not any("0050" in u for u in log if "yahoo" in u)  # 台股不用打 Yahoo
    assert qs.suffix == {"0050": ".TW", "6488": ".TWO"}


def test_yahoo_429_triggers_cooldown(monkeypatch):
    monkeypatch.setattr(quotes_mod, "YAHOO_GAP_SECONDS", 0)
    qs, log = service(lambda url: (429, None))
    out = asyncio.run(qs.get(["NVDA", "AAPL"]))
    assert out == {"NVDA": None, "AAPL": None}
    assert qs.yahoo_cooling
    n = len(log)
    assert n == 2  # NVDA 試 query1、query2 都 429 → 暫停；AAPL 不再送出請求
    asyncio.run(qs.get(["MSFT"]))
    assert len(log) == n


def test_history_uses_known_suffix_and_retries_later(monkeypatch):
    monkeypatch.setattr(quotes_mod, "YAHOO_GAP_SECONDS", 0)
    calls = {"n": 0}

    def handler(url):
        calls["n"] += 1
        return 404, None

    qs, log = service(handler)
    qs.suffix["0056"] = ".TW"
    md = MarketData(qs, TZ)
    assert asyncio.run(md.history(["0056"])) == {"0056": None}
    assert all("0056.TWO" not in u for u in log)  # 已知是上市，不會再試上櫃
    before = len(log)
    asyncio.run(md.history(["0056"]))
    assert len(log) == before  # 1 小時內不重試


def test_pre_open_yahoo_fallback_has_no_change(monkeypatch):
    monkeypatch.setattr(quotes_mod, "YAHOO_GAP_SECONDS", 0)

    def handler(url):
        if "mis.twse" in url:
            return 200, {"msgArray": []}
        return 200, {"chart": {"result": [{"meta": {"currency": "TWD", "regularMarketPrice": 2180.0,
                                                    "previousClose": 2100.0}}]}}

    qs, _ = service(handler, datetime(2026, 11, 30, 8, 30, tzinfo=TZ))
    q = asyncio.run(qs.get(["2330"]))["2330"]
    assert q.price == 2180.0 and q.prev_close == 2180.0 and not q.live
