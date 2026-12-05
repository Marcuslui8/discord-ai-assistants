"""把三個 Discord Bot、大腦與排程串在一起。"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, time, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import anthropic
import discord

from .brain import Brain, ThinkFailed
from .config import Settings
from .db import DB
from .market import MarketData, technical_signals
from .notion import NotionSync
from .quotes import QuoteService
from .scheduler import DailyJob, IntervalJob, Scheduler, reminder_text
from .tools import ToolContext
from .tools.butler import BUTLER_TOOLS, events_between, fmt_event, open_todos
from .tools.common import common_tools
from .tools.work import WORK_TOOLS, event_line, notification, recent_events, store_event
from .tools.finance import (FINANCE_TOOLS, check_alerts, check_trackers, dividend_calendar, ledger_summary,
                            list_alerts, portfolio_day, portfolio_text)
from .usage import summary as usage_summary

log = logging.getLogger(__name__)


def news_source_links(sources: list[dict]) -> str:
    links = []
    for source in sources:
        title = re.sub(r"([\\\[\]])", r"\\\1", source["title"])
        url = quote(source["url"], safe=":/?#[]@!$&'*+,;=%")
        links.append(f"[{title}]({url})")
    return "、".join(links)


def agent_tools(agent: str, settings: Settings, db: DB | None = None) -> list:
    extra = {"butler": BUTLER_TOOLS, "finance": FINANCE_TOOLS,
             "work": WORK_TOOLS if settings.office_enabled else []}[agent]
    return common_tools(agent, settings, db) + extra
HISTORY_LIMIT = {"butler": 20, "finance": 10, "work": 20}  # 財務每次都即時查資料，不需要長歷史
WEEKDAYS = frozenset(range(5))  # 週一到週五
RELAY_LIMIT = 2000  # Discord 單則訊息上限；中繼訊息是 JSON，不能截斷


ATTACHMENT_REPLY = "（目前還讀不了檔案或圖片，請用文字告訴我。）"
FINANCE_WELCOME = """👋 我是{name}，你的財務助手。你可以直接跟我說：
- 持股：「我持有〔美股或台股名稱／代號〕〔股數〕股，平均成本〔均價〕。」
- 價格警報：「〔股票〕漲到／跌破〔價位〕時通知我。」
- 波段追蹤：「〔股票〕從高點回落或從低點反彈〔百分比〕時通知我。」
- 記帳與預算：「幫我記一筆〔類別〕支出〔金額〕元」或「〔類別〕每月預算〔金額〕元」。
你也可以說「以後你叫〔新名字〕」幫我改名。"""


def strip_mentions(text: str, bot_id: int | None) -> str:
    """去掉對這個 Bot 的提及；Discord 有 <@ID> 與 <@!ID>（暱稱）兩種寫法。"""
    if bot_id is not None:
        text = re.sub(rf"<@!?{bot_id}>", "", text)
    return text.strip()


def failure_reply(e: Exception) -> str:
    """think() 失敗時給主人的簡短說明；若已有動作執行過，提醒不要重送。"""
    cause = e.cause if isinstance(e, ThinkFailed) else e
    if isinstance(cause, anthropic.APIError):
        text = f"（暫時無法思考：{type(cause).__name__}，請稍後再試）"
    else:
        text = f"（處理時出了問題：{type(cause).__name__}，請稍後再試）"
    if isinstance(e, ThinkFailed):
        text += e.done_text
    return text


def chunks(text: str, size: int = 1900) -> list[str]:
    out = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return out + ([text] if text else [])


class Assistant:
    def __init__(self, app: "App", agent: str):
        self.app, self.agent = app, agent
        intents = discord.Intents.default()
        intents.message_content = True
        self.client = discord.Client(intents=intents)
        self.brain = Brain(agent, agent_tools(agent, app.settings, app.db), app.claude, app.settings, app.db)
        self.home: discord.TextChannel | None = None
        self.council: discord.TextChannel | None = None
        self.relay: discord.TextChannel | None = None
        self.lock = asyncio.Lock()  # 同一位助手一次處理一則，避免對話紀錄交錯
        self.client.event(self.on_ready)
        self.client.event(self.on_message)

    def ctx(self, allow_ask: bool = True) -> ToolContext:
        return ToolContext(self.agent, self.app.db, self.app.settings, self.app.now,
                           self.app.ask_agent if allow_ask else None, self.app.quotes,
                           self.app.office_send if self.relay else None,
                           self.app.actions if allow_ask else None, self.app.market,
                           self.rename_self if allow_ask else None)

    async def rename_self(self, name: str) -> list[str] | None:
        """Save the name and return failed guild names, or None when no guild is available."""
        self.app.db.set_kv(f"name:{self.agent}", name)
        for assistant in self.app.assistants.values():
            tools = agent_tools(assistant.agent, self.app.settings, self.app.db)
            assistant.brain.configure(tools, self.app.settings, self.app.db)

        guilds = self.client.guilds
        failed_guilds = []
        for guild in guilds:
            try:
                await guild.me.edit(nick=name)
            except Exception:
                log.exception("Could not update the %s Discord nickname", self.agent)
                failed_guilds.append(guild.name)
        return failed_guilds if guilds else None

    async def on_ready(self) -> None:
        names = self.app.settings.channels
        for guild in self.client.guilds:
            for ch in guild.text_channels:
                if ch.name == names[self.agent]:
                    self.home = ch
                elif ch.name == names["council"]:
                    self.council = ch
                elif ch.name == names["relay"] and self.agent == "work" and self.app.settings.office_enabled:
                    self.relay = ch
        log.info("%s 上線：%s（頻道：%s）", self.app.settings.display(self.agent, self.app.db), self.client.user,
                 self.home.name if self.home else "找不到")
        if self.relay:
            await self.catch_up_relay()
        if self.agent == "finance":
            await self.welcome_finance()

    async def welcome_finance(self) -> None:
        async with self.lock:
            db = self.app.db
            if self.home is None or db.get_kv("onboarded:finance") is not None:
                return
            if db.query("SELECT 1 FROM holdings UNION ALL SELECT 1 FROM trackers UNION ALL SELECT 1 FROM alerts LIMIT 1"):
                return
            name = self.app.settings.name(self.agent, db)
            try:
                await self.home.send(FINANCE_WELCOME.format(name=name))
            except Exception:
                log.exception("Could not send the finance welcome message")
                return
            db.set_kv("onboarded:finance", "1")

    # ---- AI office 中繼頻道（只有工作助手用，OFFICE_ENABLED=true 時）----
    async def catch_up_relay(self) -> None:
        """補處理 Bot 離線期間橋接程式發的訊息。"""
        last = self.app.db.get_kv("relay_last_id")
        after = discord.Object(id=int(last)) if last else None
        try:
            async for m in self.relay.history(limit=200, after=after, oldest_first=True):
                if m.author == self.client.user:
                    await self.handle_relay(m, catch_up=last is None)
        except discord.DiscordException:
            log.exception("讀取中繼頻道失敗")

    async def handle_relay(self, msg: discord.Message, catch_up: bool = False) -> None:
        kind, _, body = msg.content.partition(" ")
        if kind not in ("EVT", "ACK", "HB"):
            return
        self.app.db.set_kv("relay_last_id", str(msg.id))
        self.app.db.set_kv("office_last_seen", msg.created_at.astimezone(self.app.settings.tz).isoformat())
        try:
            data = json.loads(body)
        except ValueError:
            return
        if kind == "ACK":
            fut = self.app.pending.pop(str(data.get("id")), None)
            if fut and not fut.done():
                fut.set_result((bool(data.get("ok")), str(data.get("output") or "")))
        elif kind == "EVT":
            ctx = self.ctx(allow_ask=False)
            store_event(ctx, data)
            note = None if catch_up else notification(data, self.app.settings.tz)
            if note:
                await self.post_home(note)

    def should_reply(self, msg: discord.Message) -> bool:
        if msg.author.bot or msg.author.id != self.app.settings.owner_id:
            return False
        if isinstance(msg.channel, discord.DMChannel):
            return True
        if self.client.user in msg.mentions:
            return True
        return (self.home is not None and msg.channel.id == self.home.id
                and not any(m.bot for m in msg.mentions))

    async def on_message(self, msg: discord.Message) -> None:
        if self.relay is not None and msg.channel.id == self.relay.id:
            if msg.author == self.client.user:
                await self.handle_relay(msg)
            return
        if not self.should_reply(msg):
            return
        text = strip_mentions(msg.content, self.client.user.id if self.client.user else None)
        if not text:
            if msg.attachments:
                await msg.reply(ATTACHMENT_REPLY)
            return
        async with self.lock, msg.channel.typing():
            history = self.app.db.recent_messages(self.agent, msg.channel.id, HISTORY_LIMIT[self.agent])
            try:
                reply = await self.brain.think(self.ctx(), history, text, source="chat")
            except Exception as e:  # 任何錯誤都要回覆主人，不能默默沒反應
                log.exception("%s 回覆失敗", self.agent)
                await msg.reply(failure_reply(e))
                return
            now = self.app.now()
            self.app.db.add_message(self.agent, msg.channel.id, "user", text, now)
            self.app.db.add_message(self.agent, msg.channel.id, "assistant", reply, now)
        for i, part in enumerate(chunks(reply)):
            await (msg.reply(part) if i == 0 else msg.channel.send(part))

    async def post_home(self, text: str, mention: bool = True, remember: bool = True) -> None:
        if self.home is None:
            log.warning("%s 找不到頻道，無法發送", self.agent)
            return
        prefix = f"<@{self.app.settings.owner_id}> " if mention else ""
        for i, part in enumerate(chunks(text)):
            await self.home.send((prefix if i == 0 else "") + part)
        if remember:
            self.app.db.add_message(self.agent, self.home.id, "assistant", text, self.app.now())

    async def report(self, instruction: str, data: str, deep: bool = False) -> None:
        """請助手依資料寫一份匯報並發到自己的頻道。deep=True 時用較強的模型。"""
        # 定時匯報不帶聊天紀錄：資料都在 [資料] 裡，帶歷史只會多花 token、又破壞快取前綴
        text = await self.brain.think(self.ctx(allow_ask=False), [],
                                      f"{instruction}\n\n[資料]\n{data}", allow_tools=False, deep=deep,
                                      effort="medium" if deep else "low", source="report")
        await self.post_home(text)


class App:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = DB(settings.db_path)
        self.claude = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
        self.quotes = QuoteService()
        self.market = MarketData(self.quotes, settings.tz)
        self.pending: dict[str, asyncio.Future] = {}
        self.notion = NotionSync(self.db, settings.notion_token, settings.notion_parent_page, self.quotes, self.now,
                                 settings)
        self.actions = {"weekly_report": self.weekly_report, "notion_sync": self.notion_sync_now,
                        "butler_morning": self.butler_morning, "butler_evening": self.butler_evening}
        self.assistants = {a: Assistant(self, a) for a in ("butler", "finance", "work")}

    def now(self) -> datetime:
        return datetime.now(self.settings.tz)

    async def ask_agent(self, target: str, question: str, asker: str) -> str:
        """助手之間溝通：對話公開在助手會議室，被問的助手不能再轉問（避免無限迴圈）。"""
        src, dst = self.assistants[asker], self.assistants[target]
        if src.council:
            await src.council.send(f"**{self.settings.display(asker, self.db)} → {self.settings.display(target, self.db)}**：{question}"[:1990])
        answer = await dst.brain.think(dst.ctx(allow_ask=False), [],
                                       f"（{self.settings.display(asker, self.db)}在助手會議室問你）{question}")
        if dst.council:
            for part in chunks(f"**{self.settings.display(target, self.db)}**：{answer}"):
                await dst.council.send(part)
        return answer

    async def office_send(self, cmd: dict, timeout: float = 150) -> tuple[bool, str]:
        """把指令送到中繼頻道，等橋接程式回 ACK。"""
        relay = self.assistants["work"].relay
        if relay is None:
            return False, "找不到中繼頻道"
        cmd = {**cmd, "id": uuid.uuid4().hex[:12]}
        text = "CMD " + json.dumps(cmd, ensure_ascii=False)
        if len(text) > RELAY_LIMIT:  # 截斷會變成無效 JSON，橋接程式解析不了，只會等到逾時
            return False, f"指令太長（{len(text)} 字，上限 {RELAY_LIMIT}），請精簡任務內容後再送"
        fut = asyncio.get_running_loop().create_future()
        self.pending[cmd["id"]] = fut
        try:
            await relay.send(text)
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return False, "辦公室沒有回應（電腦可能剛睡眠或橋接程式停了）"
        finally:
            self.pending.pop(cmd["id"], None)

    async def work_evening(self) -> None:
        ctx = self.assistants["work"].ctx(allow_ask=False)
        rows = recent_events(ctx, 24)
        if not rows:
            return
        await self.assistants["work"].report(
            "傍晚了，請寫今天 AI office 的工作總結：完成了什麼、卡住或等主人決定的任務（附任務 ID）、明天建議的優先順序。",
            "\n".join(event_line(r, self.settings.tz) for r in rows[-80:]))

    # ---- 管家的定時匯報 ----
    def _day_data(self, day) -> str:
        tz = self.settings.tz
        start = datetime.combine(day, time.min, tzinfo=tz)
        ctx = self.assistants["butler"].ctx(allow_ask=False)
        events = events_between(ctx, start, start + timedelta(days=1))
        todos = open_todos(ctx)
        lines = [f"日期：{day.isoformat()}", "行程："]
        lines += [f"- {fmt_event(e, tz)}" for e in events] or ["- （沒有行程）"]
        lines.append("未完成待辦：")
        lines += [f"- #{t['id']} {t['title']}" + (f"（期限 {t['due_date']}）" if t["due_date"] else "")
                  for t in todos] or ["- （沒有待辦）"]
        return "\n".join(lines)

    async def butler_morning(self) -> None:
        await self.assistants["butler"].report(
            "現在是早上，請寫今天的晨報：問候、今日行程（依時間）、該注意的準備事項、今天到期或逾期的待辦，最後一句貼心叮嚀。",
            self._day_data(self.now().date()))

    async def butler_evening(self) -> None:
        await self.assistants["butler"].report(
            "現在是晚上，請寫明日預告：明天的行程、需要今晚先準備的東西、建議幾點就寢，並列出還沒完成的待辦。",
            self._day_data(self.now().date() + timedelta(days=1)))

    # ---- 財務的定時匯報 ----
    def _has_holdings(self, market: str | None = None) -> bool:
        sql = "SELECT 1 FROM holdings" + (" WHERE market=?" if market else "") + " LIMIT 1"
        return bool(self.db.query(sql, (market,) if market else ()))

    def _today_key(self, name: str) -> str:
        return f"{name}:{self.now().date().isoformat()}"

    async def _finance_data(self, *, ledger_month: str | None = None, trades: bool = False,
                            dividends: bool = False) -> str:
        ctx = self.assistants["finance"].ctx(allow_ask=False)
        parts = ["持倉：", await portfolio_text(ctx), "", "價格警報：", list_alerts(ctx)]
        signals = self.db.get_kv(self._today_key("signals"))
        if signals:
            parts += ["", "今日技術訊號：", signals]
        today = self.now().date()
        news = self.db.query("SELECT key, value FROM kv WHERE key GLOB 'news:*' ORDER BY key")
        headlines = []
        for row in news:
            try:
                result = json.loads(row["value"])
                if not isinstance(result, dict) or datetime.fromisoformat(result["checked_at"]).date() != today:
                    continue
            except (ValueError, TypeError, KeyError):
                continue
            if result.get("status") in {"found", "uncertain"} and result.get("summary"):
                symbol = row["key"].split(":")[1]
                summary = " ".join(result["summary"].split())
                links = news_source_links(result["sources"])
                headlines.append(f"- {symbol}（{result['quote_day']}）{summary}" + (f" 來源：{links}" if links else ""))
        if headlines:
            parts += ["", "今日查詢新聞：", *headlines]
        if dividends:
            try:
                parts += ["", "配息：", await dividend_calendar(ctx, 30)]
            except Exception:
                log.exception("配息資料取得失敗")
        if ledger_month:
            parts += ["", "收支：", ledger_summary(ctx, ledger_month)]
        if trades:
            rows = self.db.query("SELECT * FROM trades WHERE trade_date >= ? ORDER BY trade_date",
                                 ((self.now().date() - timedelta(days=7)).isoformat(),))
            parts += ["", "本週交易："] + ([f"- {r['trade_date']} {'買' if r['side'] == 'buy' else '賣'} {r['symbol']} "
                                          f"{r['shares']:g} 股 @ {r['price']:,.2f}" for r in rows] or ["- （沒有）"])
        return "\n".join(parts)

    async def _finance_report(self, market: str, title: str, instruction: str) -> None:
        """有事才請 AI 寫；沒事就發一行程式產生的摘要（不耗 token）。"""
        ctx = self.assistants["finance"].ctx(allow_ask=False)
        day = await portfolio_day(ctx, market)
        reasons = []
        if day["movers"]:
            reasons.append("漲跌超過門檻：" + "；".join(day["movers"]))
        if self.db.get_kv(self._today_key("triggered")):
            reasons.append("今天有警報或波段通知")
        if self.db.get_kv(self._today_key("signals")):
            reasons.append("今天有技術訊號")
        if self.db.get_kv(self._today_key("exdiv_soon")):
            reasons.append("近期有持股除息")
        fin = self.assistants["finance"]
        if reasons:
            await fin.report(f"{instruction}\n需要特別說明的原因：{'；'.join(reasons)}", await self._finance_data())
            return
        pct = day["day"] / (day["value"] - day["day"]) * 100 if day["value"] - day["day"] else 0
        await fin.post_home(f"📊 {title}：持倉今日 {day['day']:+,.0f} 元（{pct:+.2f}%），市值 {day['value']:,.0f} 元，"
                            f"無異常。", mention=False)

    async def finance_tw_pre(self) -> None:
        if self._has_holdings():
            await self._finance_report(None, "晨間快報",
                                       "現在是早上，台股還沒開盤（9:00 開盤），資料裡標示「昨收」的價格是上個交易日的收盤價，"
                                       "不要把它說成今天的漲跌。請寫晨間財經快報：昨夜美股持股表現、今天台股持股要注意什麼、"
                                       "接近警報價位或除息的股票。精簡有重點。")

    async def finance_tw_close(self) -> None:
        if self._has_holdings("TW"):
            await self._finance_report("TW", "台股收盤",
                                       "台股剛收盤。請寫台股收盤報告：台股持股今日漲跌與損益、表現最好與最差的持股、需要留意的地方。")

    async def finance_us_pre(self) -> None:
        if self._has_holdings("US"):
            await self._finance_report("US", "美股盤前",
                                       "美股今晚即將開盤。請寫美股盤前提醒：美股持股前一交易日表現、今晚要留意的持股與警報價位。")

    def _watchlist(self, market: str | None = None) -> list[str]:
        rows = self.db.query("SELECT symbol, market FROM holdings")
        syms = {r["symbol"]: r["market"] for r in rows}
        from .quotes import normalize
        for r in self.db.query("SELECT symbol FROM trackers"):
            syms.setdefault(r["symbol"], normalize(r["symbol"])[1])
        return sorted(s for s, m in syms.items() if market is None or m == market)

    async def tech_signals(self, market: str) -> None:
        """收盤後檢查技術訊號（純程式），有訊號才通知。"""
        syms = self._watchlist(market)
        if not syms:
            return
        bars = await self.market.history(syms)
        lines = []
        for s_, b in bars.items():
            if not b:
                continue
            for sig in technical_signals(b):
                lines.append(f"• {s_} {sig}")
        if lines:
            key = self._today_key("signals")
            prev = self.db.get_kv(key)
            self.db.set_kv(key, "\n".join(filter(None, [prev, *lines])))
            await self.assistants["finance"].post_home("📐 技術訊號（" + ("台股" if market == "TW" else "美股") + "）\n"
                                                       + "\n".join(lines))

    async def tech_signals_tw(self) -> None:
        await self.tech_signals("TW")

    async def tech_signals_us(self) -> None:
        await self.tech_signals("US")

    async def dividend_remind(self) -> None:
        """已公告的除息日：前一天提醒（純程式）。"""
        held = {r["symbol"]: r for r in self.db.query("SELECT * FROM holdings")}
        if not held:
            return
        upcoming = await self.market.upcoming_dividends(list(held), 7)
        today = self.now().date()
        soon = [d for d in upcoming if d.confirmed and 0 < (d.ex_date - today).days <= 3]
        if soon:
            self.db.set_kv(f"exdiv_soon:{(today + timedelta(days=1)).isoformat()}", "1")
        lines = []
        for d in upcoming:
            if not d.confirmed or (d.ex_date - today).days != 1:
                continue
            h = held[d.symbol]
            amt = f"每股 {d.amount:g}，你持有 {h['shares']:g} 股，預估股息 {h['currency']} {d.amount * h['shares']:,.0f}" \
                if d.amount else "金額未定"
            lines.append(f"💰 明天（{d.ex_date:%m/%d}）{d.symbol} 除息：{amt}。今天收盤前持有才領得到。")
        if lines:
            await self.assistants["finance"].post_home("\n".join(lines))

    async def news_check(self, ctx) -> None:
        """持股或追蹤中的股票大漲大跌時，上網找原因（每檔每個交易日一次，每天最多 N 次）。"""
        now = self.now()
        count_key = f"news_count:{now.date().isoformat()}"
        limit = self.settings.news_daily_limit
        if int(self.db.get_kv(count_key) or 0) >= limit:
            return
        syms = self._watchlist()
        if not syms:
            return
        quotes = await self.quotes.get(syms)
        holdings = {r["symbol"]: r["shares"] for r in self.db.query("SELECT symbol, shares FROM holdings")}
        candidates = []
        for sym, q in quotes.items():
            change = q.change_pct if q else None
            if change is None or abs(change) < self.settings.news_move_pct:
                continue
            tz = ZoneInfo("America/New_York" if q.market == "US" else "Asia/Taipei")
            quote_time = datetime.fromtimestamp(q.market_time, tz) if q.market_time else now.astimezone(tz)
            day = quote_time.date().isoformat()
            key = f"news:{sym}:{day}"
            legacy_key = f"news:{sym}:{quote_time.astimezone(self.settings.tz).date().isoformat()}"
            if self.db.get_kv(key) or (legacy_key != key and self.db.get_kv(legacy_key) == "1"):
                continue
            candidates.append((sym, q, change, day, key))

        usd = await self.quotes.usd_twd() if any(holdings.get(sym) and q.currency == "USD"
                                                 for sym, q, *_ in candidates) else None
        rates = {"TWD": 1, "USD": usd}

        def rank(candidate):
            sym, q, change, *_ = candidate
            shares, rate = holdings.get(sym), rates.get(q.currency)
            if shares and rate:
                return 0, -abs(shares * (q.price - q.prev_close)) * rate, sym
            return (1 if shares else 2), -abs(change), sym

        fin = self.assistants["finance"]
        for sym, q, change, day, key in sorted(candidates, key=rank):
            if int(self.db.get_kv(count_key) or 0) >= limit:
                break
            record = {"status": "failed", "market": q.market, "quote_day": day,
                      "checked_at": now.isoformat(), "change_pct": change, "summary": "", "sources": []}
            if not self._reserve_news(key, count_key, limit, record):
                continue
            word = "大漲" if change > 0 else "大跌"
            try:
                result = await fin.brain.research(
                    ctx, f"{sym} {q.name}，{day}（{q.market}）{word} {change:+.1f}%。", news=True)
                if result and result["summary"].strip():
                    record.update(result)
            except Exception:
                log.exception("News research failed for %s", sym)
            self.db.set_kv(key, json.dumps(record, ensure_ascii=False))
            if record["summary"]:
                links = news_source_links(record["sources"])
                await fin.post_home(f"🔎 {sym} {word} {change:+.1f}%\n{record['summary']}"
                                    + (f"\n來源：{links}" if links else ""))

    def _reserve_news(self, key: str, count_key: str, limit: int, record: dict) -> bool:
        with self.db.lock, self.db.conn as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM kv WHERE key=?", (count_key,)).fetchone()
            used = int(row["value"]) if row else 0
            if used >= limit:
                return False
            inserted = conn.execute("INSERT INTO kv(key, value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
                                    (key, json.dumps(record, ensure_ascii=False)))
            if not inserted.rowcount:
                return False
            conn.execute("INSERT INTO kv(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (count_key, str(used + 1)))
            return True

    async def finance_monthly(self) -> None:
        last = (self.now().date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        ctx = self.assistants["finance"].ctx(allow_ask=False)
        await self.assistants["finance"].report(
            f"今天是月初，請寫 {last} 的月度收支報告：收支結餘、各類別花費與預算對照、異常或超支的類別、下個月的改善建議。",
            ledger_summary(ctx, last), deep=True)

    def _restore_alert_state(self, active: list[int], trackers: list[dict]) -> None:
        if active:
            marks = ",".join("?" * len(active))
            self.db.execute(f"UPDATE alerts SET active=1, triggered_at=NULL WHERE active=0 AND id IN ({marks})",
                            tuple(active))
        for t in trackers:
            self.db.execute("UPDATE trackers SET peak=?, peak_at=?, trough=?, trough_at=?, dd_hit=?, ru_hit=? "
                            "WHERE symbol=?", (t["peak"], t["peak_at"], t["trough"], t["trough_at"],
                                               t["dd_hit"], t["ru_hit"], t["symbol"]))

    async def finance_alerts(self) -> None:
        """固定價位警報＋波段追蹤（純程式）；大漲大跌時才上網找原因。"""
        fin = self.assistants["finance"]
        if fin.home is None:  # 發不出去就先別檢查：檢查會停用已觸發的警報，通知就永遠漏掉了
            log.warning("finance 找不到頻道，略過警報檢查")
            return
        ctx = fin.ctx(allow_ask=False)
        # 檢查會改狀態（停用警報、記下波段命中），通知沒送到就要還原，下一輪才會重新觸發
        active = [r["id"] for r in self.db.query("SELECT id FROM alerts WHERE active=1")]
        trackers = self.db.query("SELECT * FROM trackers")
        try:
            msgs = await check_alerts(ctx) + await check_trackers(ctx)
            if msgs:
                await fin.post_home("\n".join(msgs))
        except Exception:
            self._restore_alert_state(active, trackers)
            raise
        if msgs:
            self.db.set_kv(self._today_key("triggered"), "1")
        if self.settings.news_daily_limit > 0:
            try:
                await self.news_check(ctx)
            except Exception:
                log.exception("新聞搜尋失敗")

    # ---- Notion 同步 ----
    async def notion_sync(self) -> None:
        if self.notion.enabled:
            log.info("Notion 同步：%s", await self.notion.sync())

    async def notion_sync_now(self) -> str:
        if not self.notion.enabled:
            raise RuntimeError("還沒設定 NOTION_TOKEN 與 NOTION_PARENT_PAGE（記得改完 .env 要執行 update.sh）")
        return await self.notion.sync()

    # ---- 三人聯合週報 ----
    def _butler_week_data(self) -> str:
        tz = self.settings.tz
        ctx = self.assistants["butler"].ctx(allow_ask=False)
        today = datetime.combine(self.now().date(), time.min, tzinfo=tz)
        past = events_between(ctx, today - timedelta(days=6), today + timedelta(days=1))
        upcoming = events_between(ctx, today + timedelta(days=1), today + timedelta(days=8))
        done = self.db.query("SELECT title FROM todos WHERE done=1 AND done_at >= ?",
                             ((today - timedelta(days=6)).isoformat(),))
        lines = ["本週行程："] + ([f"- {fmt_event(e, tz)}" for e in past] or ["- （沒有）"])
        lines += ["下週行程："] + ([f"- {fmt_event(e, tz)}" for e in upcoming] or ["- （沒有）"])
        lines += ["本週完成的待辦："] + ([f"- {t['title']}" for t in done] or ["- （沒有）"])
        lines += ["未完成待辦："] + ([f"- #{t['id']} {t['title']}" + (f"（期限 {t['due_date']}）" if t["due_date"] else "")
                                for t in open_todos(ctx)] or ["- （沒有）"])
        lines += ["助手本週的 AI 花費（請用一句話帶過）：",
                  usage_summary(self.db, self.now(), 7, {a: self.settings.display(a, self.db) for a in self.assistants})]
        return "\n".join(lines)

    async def weekly_report(self) -> None:
        """三位助手各寫自己的部分，管家主持並寫跨領域建議；發到助手會議室並存到 Notion。"""
        work_ctx = self.assistants["work"].ctx(allow_ask=False)
        office = recent_events(work_ctx, 24 * 7)
        data = {
            "butler": self._butler_week_data(),
            "finance": await self._finance_data(ledger_month=self.now().strftime("%Y-%m"), trades=True,
                                                dividends=True),
            "work": ("\n".join(event_line(r, self.settings.tz) for r in office[-120:]) or "本週 AI office 沒有事件")
            if self.settings.office_enabled else "（沒有連接 AI office；請依記憶中的專案與進度撰寫）",
        }
        asks = {
            "butler": "請寫三人聯合週報中「生活與行程」的部分：本週回顧、下週重點行程、待辦提醒。150 字內，條列。",
            "finance": "請寫三人聯合週報中「財務」的部分：投資組合表現、本週交易、本月收支與預算進度。150 字內，條列。",
            "work": "請寫三人聯合週報中「工作」的部分：本週完成了什麼、卡住或等主人決定的事、下週優先順序。150 字內，條列。",
        }

        async def section(agent: str) -> str:
            a = self.assistants[agent]
            return await a.brain.think(a.ctx(allow_ask=False), [], f"{asks[agent]}\n\n[資料]\n{data[agent]}",
                                       allow_tools=False, effort="low", source="report")

        sections = dict(zip(asks, await asyncio.gather(*(section(a) for a in asks))))
        host = self.assistants["butler"]
        n = {a: self.settings.name(a, self.db) for a in sections}
        summary = await host.brain.think(
            host.ctx(allow_ask=False), [],
            f"今天是週日，你是三人聯合週報的主持人。以下是你、{n['finance']}、{n['work']}各自寫的部分。請寫開場：一句話總結本週，"
            "再列出 2–4 條「跨領域」的具體建議（例如工作截止日與行程的衝突、支出與財務目標的關係、作息與工作量），"
            "最後一句鼓勵。200 字內。\n\n"
            + "\n\n".join(f"[{self.settings.display(a, self.db)}]\n{t}" for a, t in sections.items()),
            allow_tools=False, deep=True, effort="medium", source="report")

        week_start = (self.now().date() - timedelta(days=6)).isoformat()
        title_text = f"週報 {week_start} ～ {self.now().date().isoformat()}"
        full = (f"# 🧭 本週總結（{n['butler']}主持）\n{summary}\n\n# 🤵 生活與行程（{n['butler']}）\n{sections['butler']}\n\n"
                f"# 💰 財務（{n['finance']}）\n{sections['finance']}\n\n# 💼 工作（{n['work']}）\n{sections['work']}")
        url = None
        try:
            url = await self.notion.add_weekly(title_text, week_start, full)
        except Exception:
            log.exception("週報存到 Notion 失敗")

        owner = f"<@{self.settings.owner_id}>"
        posts = [("butler", f"{owner} 📰 **{title_text}**\n\n{summary}"),
                 ("butler", f"🤵 **生活與行程**\n{sections['butler']}"),
                 ("finance", f"💰 **財務**\n{sections['finance']}"),
                 ("work", f"💼 **工作**\n{sections['work']}")]
        if url:
            posts.append(("butler", f"📝 完整週報已存到 Notion：{url}"))
        for agent, text in posts:
            ch = self.assistants[agent].council
            if ch is None:
                log.warning("%s 找不到助手會議室", agent)
                continue
            for part in chunks(text):
                await ch.send(part)

    async def remind(self, event: dict) -> None:
        await self.assistants["butler"].post_home(reminder_text(event, self.now(), self.settings.owner_title))

    async def run(self) -> None:
        s = self.settings
        scheduler = Scheduler(
            self.db, self.now,
            [DailyJob("butler_morning", s.butler_morning, self.butler_morning),
             DailyJob("butler_evening", s.butler_evening, self.butler_evening),
             DailyJob("finance_tw_pre", s.finance_tw_pre, self.finance_tw_pre, WEEKDAYS),
             DailyJob("finance_tw_close", s.finance_tw_close, self.finance_tw_close, WEEKDAYS),
             DailyJob("finance_us_pre", s.finance_us_pre, self.finance_us_pre, WEEKDAYS),
             DailyJob("weekly_report", s.weekly_report, self.weekly_report, frozenset({6})),
             DailyJob("finance_monthly", "09:00", self.finance_monthly, monthday=1),
             DailyJob("work_evening", s.work_evening, self.work_evening),
             DailyJob("tech_tw", s.tech_tw, self.tech_signals_tw, WEEKDAYS),
             DailyJob("tech_us", s.tech_us, self.tech_signals_us, frozenset(range(1, 6))),  # 台灣週二到週六清晨
             DailyJob("dividend_remind", s.dividend_remind, self.dividend_remind)],
            self.remind, s.remind_before_minutes,
            [IntervalJob("finance_alerts", timedelta(minutes=s.alert_check_minutes), self.finance_alerts),
             IntervalJob("notion_sync", timedelta(minutes=s.notion_sync_minutes), self.notion_sync)])

        async def start_scheduler():
            await asyncio.gather(*(a.client.wait_until_ready() for a in self.assistants.values()))
            await scheduler.run_forever()

        await asyncio.gather(
            *(a.client.start(s.tokens[k]) for k, a in self.assistants.items()),
            start_scheduler(),
        )
