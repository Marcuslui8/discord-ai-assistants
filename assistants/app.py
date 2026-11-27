"""把三個 Discord Bot、大腦與排程串在一起。"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, time, timedelta

import anthropic
import discord

from .brain import Brain
from .config import Settings
from .db import DB
from .notion import NotionSync
from .quotes import QuoteService
from .scheduler import DailyJob, IntervalJob, Scheduler, reminder_text
from .tools import ToolContext
from .tools.butler import BUTLER_TOOLS, events_between, fmt_event, open_todos
from .tools.common import common_tools
from .tools.work import WORK_TOOLS, event_line, notification, recent_events, store_event
from .tools.finance import FINANCE_TOOLS, check_alerts, ledger_summary, list_alerts, portfolio_text

log = logging.getLogger(__name__)

def agent_tools(agent: str, settings: Settings) -> list:
    extra = {"butler": BUTLER_TOOLS, "finance": FINANCE_TOOLS,
             "work": WORK_TOOLS if settings.office_enabled else []}[agent]
    return common_tools(agent, settings) + extra
HISTORY_LIMIT = 20
WEEKDAYS = frozenset(range(5))  # 週一到週五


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
        self.brain = Brain(agent, agent_tools(agent, app.settings), app.claude, app.settings)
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
                           self.app.actions if allow_ask else None)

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
        log.info("%s 上線：%s（頻道：%s）", self.app.settings.display(self.agent), self.client.user,
                 self.home.name if self.home else "找不到")
        if self.relay:
            await self.catch_up_relay()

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
        text = msg.content
        if self.client.user:
            text = text.replace(f"<@{self.client.user.id}>", "").strip()
        if not text:
            return
        async with self.lock, msg.channel.typing():
            history = self.app.db.recent_messages(self.agent, msg.channel.id, HISTORY_LIMIT)
            try:
                reply = await self.brain.think(self.ctx(), history, text)
            except anthropic.APIError as e:
                log.exception("Claude API 錯誤")
                await msg.reply(f"（暫時無法思考：{type(e).__name__}，請稍後再試）")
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
        history = self.app.db.recent_messages(self.agent, self.home.id, 6) if self.home else []
        text = await self.brain.think(self.ctx(allow_ask=False), history,
                                      f"{instruction}\n\n[資料]\n{data}", allow_tools=False, deep=deep,
                                      effort="medium" if deep else "low")
        await self.post_home(text)


class App:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = DB(settings.db_path)
        self.claude = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
        self.quotes = QuoteService()
        self.pending: dict[str, asyncio.Future] = {}
        self.notion = NotionSync(self.db, settings.notion_token, settings.notion_parent_page, self.quotes, self.now)
        self.actions = {"weekly_report": self.weekly_report, "notion_sync": self.notion_sync_now,
                        "butler_morning": self.butler_morning, "butler_evening": self.butler_evening}
        self.assistants = {a: Assistant(self, a) for a in ("butler", "finance", "work")}

    def now(self) -> datetime:
        return datetime.now(self.settings.tz)

    async def ask_agent(self, target: str, question: str, asker: str) -> str:
        """助手之間溝通：對話公開在助手會議室，被問的助手不能再轉問（避免無限迴圈）。"""
        src, dst = self.assistants[asker], self.assistants[target]
        if src.council:
            await src.council.send(f"**{self.settings.display(asker)} → {self.settings.display(target)}**：{question}"[:1990])
        answer = await dst.brain.think(dst.ctx(allow_ask=False), [],
                                       f"（{self.settings.display(asker)}在助手會議室問你）{question}")
        if dst.council:
            for part in chunks(f"**{self.settings.display(target)}**：{answer}"):
                await dst.council.send(part)
        return answer

    async def office_send(self, cmd: dict, timeout: float = 150) -> tuple[bool, str]:
        """把指令送到中繼頻道，等橋接程式回 ACK。"""
        relay = self.assistants["work"].relay
        if relay is None:
            return False, "找不到中繼頻道"
        cmd = {**cmd, "id": uuid.uuid4().hex[:12]}
        fut = asyncio.get_running_loop().create_future()
        self.pending[cmd["id"]] = fut
        await relay.send("CMD " + json.dumps(cmd, ensure_ascii=False)[:1990])
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self.pending.pop(cmd["id"], None)
            return False, "辦公室沒有回應（電腦可能剛睡眠或橋接程式停了）"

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
    def _has_holdings(self) -> bool:
        return bool(self.db.query("SELECT 1 FROM holdings LIMIT 1"))

    async def _finance_data(self, *, ledger_month: str | None = None, trades: bool = False) -> str:
        ctx = self.assistants["finance"].ctx(allow_ask=False)
        parts = ["持倉：", await portfolio_text(ctx), "", "價格警報：", list_alerts(ctx)]
        if ledger_month:
            parts += ["", "收支：", ledger_summary(ctx, ledger_month)]
        if trades:
            rows = self.db.query("SELECT * FROM trades WHERE trade_date >= ? ORDER BY trade_date",
                                 ((self.now().date() - timedelta(days=7)).isoformat(),))
            parts += ["", "本週交易："] + ([f"- {r['trade_date']} {'買' if r['side'] == 'buy' else '賣'} {r['symbol']} "
                                          f"{r['shares']:g} 股 @ {r['price']:,.2f}" for r in rows] or ["- （沒有）"])
        return "\n".join(parts)

    async def finance_tw_pre(self) -> None:
        if self._has_holdings():
            await self.assistants["finance"].report(
                "現在是早上，台股即將開盤。請寫晨間財經快報：昨夜美股持股表現、今天台股持股要注意什麼、接近警報價位的股票。精簡有重點。",
                await self._finance_data())

    async def finance_tw_close(self) -> None:
        if self._has_holdings():
            await self.assistants["finance"].report(
                "台股剛收盤。請寫台股收盤報告：台股持股今日漲跌與損益、表現最好與最差的持股、需要留意的地方。",
                await self._finance_data())

    async def finance_us_pre(self) -> None:
        if self._has_holdings():
            await self.assistants["finance"].report(
                "美股今晚即將開盤。請寫美股盤前提醒：美股持股前一交易日表現、今晚要留意的持股與警報價位。",
                await self._finance_data())

    async def finance_monthly(self) -> None:
        last = (self.now().date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        ctx = self.assistants["finance"].ctx(allow_ask=False)
        await self.assistants["finance"].report(
            f"今天是月初，請寫 {last} 的月度收支報告：收支結餘、各類別花費與預算對照、異常或超支的類別、下個月的改善建議。",
            ledger_summary(ctx, last), deep=True)

    async def finance_alerts(self) -> None:
        for msg in await check_alerts(self.assistants["finance"].ctx(allow_ask=False)):
            await self.assistants["finance"].post_home(msg)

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
        return "\n".join(lines)

    async def weekly_report(self) -> None:
        """三位助手各寫自己的部分，管家主持並寫跨領域建議；發到助手會議室並存到 Notion。"""
        work_ctx = self.assistants["work"].ctx(allow_ask=False)
        office = recent_events(work_ctx, 24 * 7)
        data = {
            "butler": self._butler_week_data(),
            "finance": await self._finance_data(ledger_month=self.now().strftime("%Y-%m"), trades=True),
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
                                       allow_tools=False, effort="low")

        sections = dict(zip(asks, await asyncio.gather(*(section(a) for a in asks))))
        host = self.assistants["butler"]
        n = self.settings.names
        summary = await host.brain.think(
            host.ctx(allow_ask=False), [],
            f"今天是週日，你是三人聯合週報的主持人。以下是你、{n['finance']}、{n['work']}各自寫的部分。請寫開場：一句話總結本週，"
            "再列出 2–4 條「跨領域」的具體建議（例如工作截止日與行程的衝突、支出與財務目標的關係、作息與工作量），"
            "最後一句鼓勵。200 字內。\n\n"
            + "\n\n".join(f"[{self.settings.display(a)}]\n{t}" for a, t in sections.items()),
            allow_tools=False, deep=True, effort="medium")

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
             DailyJob("work_evening", s.work_evening, self.work_evening)],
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
