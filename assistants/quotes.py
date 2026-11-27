"""股價與匯率。美股、台股都先用 Yahoo Finance 的 chart API，台股失敗時改用證交所即時資訊 API。

兩個都是免費、非官方保證的公開介面，改版時只需要改這個檔案。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass

import aiohttp

log = logging.getLogger(__name__)

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"}
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1d&interval=5m"
TWSE = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={channels}"
CACHE_SECONDS = 60
TW_SYMBOL = re.compile(r"^\d{4,6}[A-Z]?$")


@dataclass
class Quote:
    symbol: str          # 使用者看到的代號：NVDA、2330
    market: str          # US / TW
    price: float
    prev_close: float | None
    currency: str
    name: str = ""

    @property
    def change_pct(self) -> float | None:
        if not self.prev_close:
            return None
        return (self.price - self.prev_close) / self.prev_close * 100

    def line(self) -> str:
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
                 meta.get("shortName") or meta.get("longName") or "")


def parse_twse(data: dict, symbol: str) -> Quote | None:
    for row in data.get("msgArray") or []:
        if row.get("c") != symbol:
            continue
        prev = _num(row.get("y"))
        # z = 最新成交價；盤中沒成交時是 "-"，改用最佳買價，再不行用昨收
        price = _num(row.get("z")) or _num((row.get("b") or "").split("_")[0]) or prev
        if price is None:
            return None
        return Quote(symbol, "TW", price, prev, "TWD", row.get("n") or "")
    return None


def _num(v) -> float | None:
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


class QuoteService:
    def __init__(self, session_factory=None):
        self._cache: dict[str, tuple[float, Quote]] = {}
        self._session_factory = session_factory or (lambda: aiohttp.ClientSession(
            headers=UA, timeout=aiohttp.ClientTimeout(total=15)))

    async def _get_json(self, session, url: str) -> dict | None:
        try:
            async with session.get(url) as r:
                if r.status != 200:
                    log.warning("報價 %s → HTTP %s", url, r.status)
                    return None
                return await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.warning("報價 %s 失敗：%s", url, e)
            return None

    async def _fetch(self, session, symbol: str, market: str) -> Quote | None:
        if market == "US":
            data = await self._get_json(session, YAHOO.format(symbol=symbol))
            return parse_yahoo(data, symbol, "US") if data else None
        for suffix in (".TW", ".TWO"):  # 上市、上櫃
            data = await self._get_json(session, YAHOO.format(symbol=symbol + suffix))
            q = parse_yahoo(data, symbol, "TW") if data else None
            if q:
                return q
        data = await self._get_json(session, TWSE.format(channels=f"tse_{symbol.lower()}.tw|otc_{symbol.lower()}.tw"))
        return parse_twse(data, symbol) if data else None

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
            else:
                todo.append((sym, market))
        if todo:
            async with self._session_factory() as session:
                results = await asyncio.gather(*(self._fetch(session, s, m) for s, m in todo))
            for (sym, _), q in zip(todo, results):
                out[sym] = q
                if q:
                    self._cache[sym] = (time.monotonic(), q)
        return out

    async def usd_twd(self) -> float | None:
        q = (await self.get(["TWD=X"])).get("TWD=X")
        return q.price if q else None
