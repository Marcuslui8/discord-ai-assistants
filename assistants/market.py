"""日線歷史、技術訊號、配息資料。全部是程式計算，不經過 AI。

資料來源（免費、非官方保證）：
- Yahoo Finance chart API：一年日線（收盤價、成交量）與歷史配息。
- 證交所「除權除息預告表」（TWT48U）：台股上市股票／ETF 已公告的除息日與現金股利。
"""
from __future__ import annotations

import logging
import re
import statistics
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .quotes import YAHOO_BASE, QuoteService, normalize

log = logging.getLogger(__name__)

HISTORY_URL = YAHOO_BASE + "?range=1y&interval=1d&events=div"
TWSE_EXRIGHT = "https://www.twse.com.tw/rwd/zh/exRight/TWT48U?response=json"


@dataclass
class Bars:
    symbol: str
    dates: list[date]
    closes: list[float]
    volumes: list[float]
    dividends: list[tuple[date, float]] = field(default_factory=list)  # （除息日, 每股現金）
    currency: str = ""


@dataclass
class Dividend:
    symbol: str
    ex_date: date
    amount: float | None   # 每股現金股利
    confirmed: bool        # True=交易所已公告；False=依歷史推估


# ---------------- 解析 ----------------

def parse_history(data: dict, symbol: str, tz) -> Bars | None:
    result = (data.get("chart") or {}).get("result") or []
    if not result:
        return None
    r = result[0]
    ts = r.get("timestamp") or []
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    closes, volumes = q.get("close") or [], q.get("volume") or []
    rows = [(datetime.fromtimestamp(t, tz).date(), c, v or 0)
            for t, c, v in zip(ts, closes, volumes) if c is not None]
    divs = sorted((datetime.fromtimestamp(int(d.get("date") or k), tz).date(), float(d["amount"]))
                  for k, d in ((r.get("events") or {}).get("dividends") or {}).items() if d.get("amount"))
    if not rows:
        return None
    return Bars(symbol, [x[0] for x in rows], [float(x[1]) for x in rows], [float(x[2]) for x in rows], divs,
                (r.get("meta") or {}).get("currency") or "")


def parse_roc_date(text: str) -> date | None:
    """民國日期：115年12月15日、115/12/15。"""
    nums = re.findall(r"\d+", str(text))
    if len(nums) < 3:
        return None
    y, m, d = (int(x) for x in nums[:3])
    try:
        return date(y + 1911 if y < 1911 else y, m, d)
    except ValueError:
        return None


def parse_twse_exright(data: dict) -> list[Dividend]:
    fields = data.get("fields") or []

    def idx(*keys):
        for i, f in enumerate(fields):
            if any(k in str(f) for k in keys):
                return i
        return None

    i_date, i_code, i_cash = idx("除權除息日期", "日期"), idx("代號"), idx("現金股利")
    if i_date is None or i_code is None:
        return []
    out = []
    for row in data.get("data") or []:
        try:
            d = parse_roc_date(row[i_date])
            code = str(row[i_code]).strip()
            cash = float(str(row[i_cash]).replace(",", "")) if i_cash is not None and row[i_cash] not in ("", None) else None
        except (IndexError, ValueError):
            continue
        if d and code:
            out.append(Dividend(code, d, cash if cash else None, True))
    return out


# ---------------- 計算 ----------------

def sma(values: list[float], n: int, end: int | None = None) -> float | None:
    end = len(values) if end is None else end
    if end < n:
        return None
    return sum(values[end - n:end]) / n


def technical_signals(b: Bars) -> list[str]:
    """最後一根日線的訊號：52 週新高／新低、站上／跌破季線（60 日均線）、爆量。"""
    c, v, n = b.closes, b.volumes, len(b.closes)
    if n < 21:
        return []
    out = []
    last, prev = c[-1], c[-2]
    window = c[-253:-1]
    if len(window) >= 120:  # 至少半年資料才判斷
        if last > max(window):
            out.append(f"創 52 週新高（{last:,.2f}）")
        elif last < min(window):
            out.append(f"跌破 52 週新低（{last:,.2f}）")
    ma, ma_prev = sma(c, 60), sma(c, 60, n - 1)
    if ma and ma_prev:
        if prev < ma_prev and last >= ma:
            out.append(f"站上季線（60 日均線 {ma:,.2f}）")
        elif prev > ma_prev and last <= ma:
            out.append(f"跌破季線（60 日均線 {ma:,.2f}）")
    avg_vol = sma(v, 20, n - 1)
    if avg_vol and v[-1] >= 2 * avg_vol:
        chg = (last - prev) / prev * 100 if prev else 0
        out.append(f"爆量（{v[-1] / avg_vol:.1f} 倍於 20 日均量，當日 {chg:+.1f}%）")
    return out


def estimate_next_dividend(b: Bars, today: date) -> Dividend | None:
    """依過去一年的配息推估下一次除息日與金額（月配、季配、半年配、年配都適用）。"""
    divs = [d for d in b.dividends if d[0] > today - timedelta(days=400)]
    if not divs:
        return None
    # 優先用「去年同一次配息 + 1 年」：配息時程通常每年固定
    yearly = []
    for d, _ in divs:
        try:
            nd = d.replace(year=d.year + 1)
        except ValueError:  # 2/29
            nd = d + timedelta(days=365)
        if nd > today:
            yearly.append(nd)
    if yearly:
        return Dividend(b.symbol, min(yearly), divs[-1][1], False)
    if len(divs) >= 2:
        gaps = [(divs[i + 1][0] - divs[i][0]).days for i in range(len(divs) - 1)]
        interval = int(statistics.median(gaps))
    else:
        interval = 365
    nxt = divs[-1][0] + timedelta(days=interval)
    while nxt <= today:
        nxt += timedelta(days=interval)
    return Dividend(b.symbol, nxt, divs[-1][1], False)


def trailing_dividends(b: Bars, today: date) -> float:
    return sum(a for d, a in b.dividends if d > today - timedelta(days=365))


# ---------------- 服務 ----------------

class MarketData:
    """日線與配息資料；同一天內快取，避免重複下載。"""

    def __init__(self, quotes: QuoteService, tz):
        self.quotes, self.tz = quotes, tz
        self._bars: dict[str, tuple[date, Bars]] = {}
        self._failed: dict[str, float] = {}  # 代號 → 上次失敗時間（1 小時後才重試）
        self._exright: tuple[date, list[Dividend]] | None = None

    def _today(self) -> date:
        return datetime.now(self.tz).date()

    async def history(self, symbols: list[str]) -> dict[str, Bars | None]:
        """成功的資料當天快取；失敗的 1 小時後才重試。Yahoo 請求由 QuoteService 排隊、限速。"""
        today = self._today()
        now = time.monotonic()
        todo = []
        for s, m in (normalize(x) for x in symbols):
            if s in self._bars and self._bars[s][0] == today:
                continue
            if now - self._failed.get(s, -1e9) < 3600:
                continue
            if (s, m) not in todo:
                todo.append((s, m))
        if todo:
            async with self.quotes._session_factory() as session:
                for s, m in todo:
                    b = await self._fetch_history(session, s, m)
                    if b:
                        self._bars[s] = (today, b)
                        self._failed.pop(s, None)
                    else:
                        self._failed[s] = time.monotonic()
        out = {}
        for x in symbols:
            s = normalize(x)[0]
            hit = self._bars.get(s)
            out[s] = hit[1] if hit else None  # 今天抓不到時，沿用之前成功的資料
        return out

    async def _fetch_history(self, session, symbol: str, market: str) -> Bars | None:
        candidates = [symbol] if market == "US" else self.quotes.tw_candidates(symbol)
        for yahoo_symbol in candidates:
            status, data = await self.quotes.yahoo(session, HISTORY_URL.format(symbol=yahoo_symbol))
            if status == 429:
                return None
            b = parse_history(data, symbol, self.tz) if data else None
            if b:
                if market == "TW":
                    self.quotes.suffix[symbol] = yahoo_symbol[len(symbol):]
                return b
        return None

    async def twse_exright(self) -> list[Dividend]:
        today = self._today()
        if self._exright and self._exright[0] == today:
            return self._exright[1]
        async with self.quotes._session_factory() as session:
            data = await self.quotes._get_json(session, TWSE_EXRIGHT)
        divs = parse_twse_exright(data) if data else []
        self._exright = (today, divs)
        return divs

    async def upcoming_dividends(self, symbols: list[str], days: int = 90) -> list[Dividend]:
        """已公告的優先，沒有公告的用歷史推估。"""
        today = self._today()
        syms = [normalize(s)[0] for s in symbols]
        confirmed = {d.symbol: d for d in await self.twse_exright()
                     if d.symbol in syms and today <= d.ex_date <= today + timedelta(days=days)}
        bars = await self.history(syms)
        out = list(confirmed.values())
        for s in syms:
            if s in confirmed or not bars.get(s):
                continue
            est = estimate_next_dividend(bars[s], today)
            if est and est.ex_date <= today + timedelta(days=days):
                out.append(est)
        return sorted(out, key=lambda d: d.ex_date)
