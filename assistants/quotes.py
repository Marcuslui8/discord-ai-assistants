"""股價與匯率。美股、台股都先用 Yahoo Finance 的 chart API，台股失敗時改用證交所即時資訊 API。

兩個都是免費、非官方保證的公開介面，改版時只需要改這個檔案。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

import aiohttp

log = logging.getLogger(__name__)

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"}
YAHOO_BASE = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YAHOO = YAHOO_BASE + "?range=1d&interval=5m"
TWSE = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={channels}"
CACHE_SECONDS = 60
TW_TZ = ZoneInfo("Asia/Taipei")
TW_SYMBOL = re.compile(r"^\d{4,6}[A-Z]?$")


@dataclass
class Quote:
    symbol: str          # 使用者看到的代號：NVDA、2330
    market: str          # US / TW
    price: float
    prev_close: float | None
    currency: str
    name: str = ""
    market_time: int | None = None  # 報價時間（epoch 秒）；用來判斷是哪個交易日
    live: bool = True               # False = 尚未開盤或今天還沒有成交，price 是昨收

    @property
    def change_pct(self) -> float | None:
        if not self.prev_close:
            return None
        return (self.price - self.prev_close) / self.prev_close * 100

    def line(self) -> str:
        if not self.live:
            name = f" {self.name}" if self.name else ""
            return f"{self.symbol}{name} {self.price:,.2f} {self.currency}（昨收，今天尚未開盤或尚無成交）"
        pct = self.change_pct
        arrow = "" if pct is None else ("🔺" if pct > 0 else "🔻" if pct < 0 else "➖")
        chg = "" if pct is None else f" {arrow}{pct:+.2f}%"
        name = f" {self.name}" if self.name else ""
        return f"{self.symbol}{name} {self.price:,.2f} {self.currency}{chg}"


def normalize(symbol: str) -> tuple[str, str]:
    """回傳（代號, 市場）。純數字（可帶一個字母，如 00631L）視為台股。"""
    s = symbol.strip().upper()
    for suffix in (".TWO", ".TW"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
            return s, "TW"
    if TW_SYMBOL.match(s):
        return s, "TW"
    return s, "US"


def parse_yahoo(data: dict, symbol: str, market: str) -> Quote | None:
    result = (data.get("chart") or {}).get("result") or []
    if not result:
        return None
    meta = result[0].get("meta") or {}
    price = meta.get("regularMarketPrice")
    if price is None:
        return None
    prev = meta.get("previousClose") or meta.get("chartPreviousClose")
    return Quote(symbol, market, float(price), float(prev) if prev else None,
                 meta.get("currency") or ("TWD" if market == "TW" else "USD"),
                 meta.get("shortName") or meta.get("longName") or "", meta.get("regularMarketTime"))


TW_OPEN = time_of_day(9, 0)


def tw_pre_open(now: datetime | None) -> bool:
    """台股 9:00 開盤前（含 8:30–9:00 試撮）：這時的掛單與試撮價都不是成交價。"""
    return now is not None and now.astimezone(TW_TZ).time() < TW_OPEN


def parse_twse(data: dict, symbol: str, now: datetime | None = None) -> Quote | None:
    for row in data.get("msgArray") or []:
        if row.get("c") != symbol:
            continue
        prev = _num(row.get("y"))
        # z = 最新成交價；"-" 表示今天還沒成交。開盤前或沒成交時一律用昨收，不用掛單價（試撮掛單會嚴重失真）
        last = None if tw_pre_open(now) else _num(row.get("z"))
        price = last or prev
        if price is None:
            return None
        return Quote(symbol, "TW", price, prev if last else price, "TWD", row.get("n") or "", live=last is not None)
    return None


def _num(v) -> float | None:
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def parse_twse_all(data: dict, now: datetime | None = None) -> dict[str, tuple[Quote, str]]:
    """證交所即時資訊（可一次查多檔）→ {代號: (Quote, 'tse' 或 'otc')}。"""
    out = {}
    for row in data.get("msgArray") or []:
        code = row.get("c")
        q = parse_twse({"msgArray": [row]}, code, now) if code else None
        if q:
            try:
                q.market_time = int(row.get("tlong")) // 1000
            except (TypeError, ValueError):
                pass
            out[code] = (q, row.get("ex") or "tse")
    return out


YAHOO_HOSTS = ("query1", "query2")
YAHOO_GAP_SECONDS = 0.6       # Yahoo 請求之間的間隔
YAHOO_COOLDOWN_SECONDS = 600  # 被限流（429）後暫停多久


class QuoteService:
    """報價服務。台股即時價優先用證交所（一次請求查全部），Yahoo 只當備援；
    Yahoo 請求一次只發一個、彼此間隔，被限流就暫停一段時間，避免被封鎖。"""

    def __init__(self, session_factory=None, clock=None):
        self.clock = clock or (lambda: datetime.now(TW_TZ))
        self._cache: dict[str, tuple[float, Quote]] = {}
        self._session_factory = session_factory or (lambda: aiohttp.ClientSession(
            headers=UA, timeout=aiohttp.ClientTimeout(total=15)))
        self._yahoo_lock = asyncio.Lock()
        self._yahoo_last = 0.0
        self._yahoo_cool_until = 0.0
        self.suffix: dict[str, str] = {}  # 台股代號 → ".TW"（上市）或 ".TWO"（上櫃）

    async def _get_json(self, session, url: str) -> dict | None:
        status, data = await self._request(session, url)
        return data

    async def _request(self, session, url: str) -> tuple[int, dict | None]:
        try:
            async with session.get(url) as r:
                if r.status != 200:
                    log.warning("報價 %s → HTTP %s", url, r.status)
                    return r.status, None
                return 200, await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.warning("報價 %s 失敗：%s", url, e)
            return 0, None

    @property
    def yahoo_cooling(self) -> bool:
        return time.monotonic() < self._yahoo_cool_until

    async def yahoo(self, session, path_url: str) -> tuple[int, dict | None]:
        """呼叫 Yahoo（path_url 是 query1 的網址）。回傳 (HTTP 狀態, JSON)；限流時回傳 429。"""
        if self.yahoo_cooling:
            return 429, None
        async with self._yahoo_lock:
            for host in YAHOO_HOSTS:
                wait = self._yahoo_last + YAHOO_GAP_SECONDS - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self._yahoo_last = time.monotonic()
                status, data = await self._request(session, path_url.replace("query1", host, 1))
                if status != 429:
                    return status, data
            self._yahoo_cool_until = time.monotonic() + YAHOO_COOLDOWN_SECONDS
            log.warning("Yahoo 限流，暫停 %d 分鐘", YAHOO_COOLDOWN_SECONDS // 60)
            return 429, None

    def tw_candidates(self, symbol: str) -> list[str]:
        known = self.suffix.get(symbol)
        return [symbol + known] if known else [symbol + ".TW", symbol + ".TWO"]

    async def _twse_batch(self, session, symbols: list[str]) -> dict[str, Quote]:
        if not symbols:
            return {}
        chans = []
        for sym in symbols:
            ex = {".TW": ["tse"], ".TWO": ["otc"]}.get(self.suffix.get(sym, ""), ["tse", "otc"])
            chans += [f"{e}_{sym.lower()}.tw" for e in ex]
        out = {}
        for i in range(0, len(chans), 40):  # 網址不要太長
            data = await self._get_json(session, TWSE.format(channels="|".join(chans[i:i + 40])))
            for code, (q, ex) in (parse_twse_all(data, self.clock()) if data else {}).items():
                out[code] = q
                self.suffix[code] = ".TWO" if ex == "otc" else ".TW"
        return out

    async def _yahoo_quote(self, session, symbol: str, market: str) -> Quote | None:
        candidates = [symbol] if market == "US" else self.tw_candidates(symbol)
        for ysym in candidates:
            status, data = await self.yahoo(session, YAHOO.format(symbol=ysym))
            if status == 429:
                return None
            q = parse_yahoo(data, symbol, market) if data else None
            if q:
                if market == "TW":
                    self.suffix[symbol] = ysym[len(symbol):]
                    if tw_pre_open(self.clock()):  # 開盤前：Yahoo 的價格是上個交易日收盤，不算今天的漲跌
                        q.prev_close, q.live = q.price, False
                return q
        return None

    async def get(self, symbols: list[str]) -> dict[str, Quote | None]:
        """回傳 {代號: Quote 或 None}，代號已正規化。"""
        out: dict[str, Quote | None] = {}
        todo = []
        now = time.monotonic()
        for raw in symbols:
            sym, market = normalize(raw)
            hit = self._cache.get(sym)
            if hit and now - hit[0] < CACHE_SECONDS:
                out[sym] = hit[1]
            elif (sym, market) not in todo:
                todo.append((sym, market))
        if todo:
            async with self._session_factory() as session:
                found = await self._twse_batch(session, [s for s, m in todo if m == "TW"])
                for sym, market in todo:
                    q = found.get(sym) or await self._yahoo_quote(session, sym, market)
                    out[sym] = q
                    if q:
                        self._cache[sym] = (time.monotonic(), q)
        return out

    async def usd_twd(self) -> float | None:
        q = (await self.get(["TWD=X"])).get("TWD=X")
        return q.price if q else None
