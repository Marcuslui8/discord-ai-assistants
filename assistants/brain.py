"""助手的大腦：呼叫 Claude，處理工具呼叫迴圈。"""
from __future__ import annotations

import json
import logging
from datetime import datetime

import anthropic

from .config import Settings
from .db import DB
from .personas import system_prompt
from . import usage as usage_log
from .tools import Tool, ToolContext
from .tools.common import load_memories

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 8
WEEKDAYS = "一二三四五六日"
CACHE = {"type": "ephemeral"}
DUPLICATE_CALL = "已執行過相同操作，請直接回覆"
NEWS_SYSTEM = """找出該股票在指定交易日異動的可能原因。
只根據網路搜尋結果回答，並引用支持說法的來源。
使用台灣繁體中文，最多三句。
無法確認原因時，以「不確定」開頭，說明哪些資訊無法確認。
不要提供投資建議。"""


class ThinkFailed(Exception):
    """think() 途中 API 失敗，但已經有工具執行成功：告訴主人哪些動作已完成，避免重送造成重複。"""

    def __init__(self, cause: Exception, done: list[str]):
        self.cause, self.done = cause, done
        super().__init__(f"{type(cause).__name__}: {cause}；{self.done_text}")

    @property
    def done_text(self) -> str:
        return f"已執行：{'、'.join(self.done)}。請勿重送"


class Brain:
    def __init__(self, agent: str, tools: list[Tool], client: anthropic.AsyncAnthropic,
                 settings: Settings | None = None, db: DB | None = None):
        self.agent = agent
        self.client = client
        self.configure(tools, settings or Settings(), db)

    def configure(self, tools: list[Tool], settings: Settings, db: DB | None = None) -> None:
        self.system = system_prompt(self.agent, settings, db)
        self.tools = {t.name: t for t in tools}
        self.tool_schemas = [t.schema() for t in tools]

    def _record(self, ctx: ToolContext, model: str, usage, *, source: str = "general") -> None:
        try:
            usage_log.record(ctx.db, ctx.now(), self.agent, model, usage, source=source)
        except Exception:  # 記錄失敗不影響對話
            log.exception("用量記錄失敗")

    async def research(self, ctx: ToolContext, question: str, max_searches: int = 2, *,
                       news: bool = False) -> str | dict:
        model = (ctx.settings.model_news if news else "") or ctx.settings.model_deep
        if news:
            max_searches = ctx.settings.news_max_searches
        messages: list[dict] = [{"role": "user", "content": question}]
        tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches}]
        try:
            for _ in range(4 if news else 3):
                resp = await self.client.messages.create(
                    model=model, max_tokens=4000, system=NEWS_SYSTEM if news else self.system,
                    messages=messages, tools=tools, output_config={"effort": "low"})
                self._record(ctx, model, resp.usage, source="news" if news else "general")
                if resp.stop_reason != "pause_turn":
                    break
                messages.append({"role": "assistant", "content": resp.content})
        except Exception:
            if not news:
                raise
            log.exception("News research request failed")
            return {"status": "failed", "summary": "", "sources": []}

        blocks = [b for b in resp.content if b.type == "text"] if resp.stop_reason != "refusal" else []
        summary = "\n".join(b.text for b in blocks if b.text.strip()).strip()
        if not news:
            return summary
        if not summary or resp.stop_reason == "pause_turn":
            return {"status": "failed", "summary": "", "sources": []}

        sources = {}
        for block in blocks:
            for citation in getattr(block, "citations", None) or []:
                url = getattr(citation, "url", None)
                if url:
                    sources.setdefault(url, {"title": getattr(citation, "title", None) or url, "url": url})
        status = "found" if sources and not summary.startswith("不確定") else "uncertain"
        return {"status": status, "summary": summary, "sources": list(sources.values())[:2]}

    def context_block(self, ctx: ToolContext) -> str:
        now = ctx.now()
        lines = [f"[現在時間] {now:%Y-%m-%d %H:%M}（星期{WEEKDAYS[now.weekday()]}，{ctx.settings.timezone}）"]
        mems = load_memories(ctx)
        if mems:
            lines.append("[記憶]")
            lines += [f"- #{m['id']} {m['content']}" + ("（共享）" if m["agent"] == "shared" else "") for m in mems]
        if self.agent == "finance" and not ctx.db.query(
            "SELECT 1 FROM holdings UNION ALL SELECT 1 FROM trackers UNION ALL SELECT 1 FROM alerts "
            "UNION ALL SELECT 1 FROM ledger UNION ALL SELECT 1 FROM budgets LIMIT 1"
        ):
            lines.append("[財務狀態] 尚無財務資料，請主動問主人持有哪些股票。")
        return "\n".join(lines)

    async def think(self, ctx: ToolContext, history: list[dict], user_text: str, *,
                    deep: bool = False, allow_tools: bool = True, effort: str = "medium",
                    source: str = "general") -> str:
        """history：之前的對話（只有文字）。回傳助手最後的文字回覆。

        快取斷點（最多 4 個，這裡用 3 個）：系統提示詞（連同前面的工具）、這次主人的原文、
        頂層自動快取（工具迴圈的每一輪）。[現在時間]/[記憶] 放在主人原文「之後」，
        因為資料庫只存原文，下一輪的前綴才會和這一輪一致、命中快取。
        """
        messages: list[dict] = list(history)
        messages.append({"role": "user", "content": [
            {"type": "text", "text": user_text, "cache_control": CACHE},
            {"type": "text", "text": self.context_block(ctx)},
        ]})
        settings = ctx.settings
        model = settings.model_deep if deep else settings.model_default

        texts: list[str] = []
        seen: set[tuple[str, str]] = set()  # 這次 think() 已呼叫過的 (工具, 輸入)
        done: list[str] = []  # 已成功執行的工具（API 中途失敗時要告訴主人）
        for round_no in range(MAX_TOOL_ROUNDS):
            last = round_no == MAX_TOOL_ROUNDS - 1
            tools = [s for s in self.tool_schemas if ctx.ask_agent is not None or s["name"] != "ask_agent"]
            kwargs = dict(
                model=model,
                max_tokens=16000,
                system=[{"type": "text", "text": self.system, "cache_control": CACHE}],
                messages=messages,
                cache_control=CACHE,
                output_config={"effort": effort},
            )
            if allow_tools and tools:
                kwargs["tools"] = tools  # 最後一輪也要帶，因為對話裡有 tool_use 區塊
                if last:
                    kwargs["tool_choice"] = {"type": "none"}  # 強制用文字回覆
            try:
                resp = await self.client.messages.create(**kwargs)
            except Exception as e:
                if done:
                    raise ThinkFailed(e, done) from e
                raise
            self._record(ctx, model, resp.usage, source=source)
            u = resp.usage
            log.info("[%s] %s in=%s cache_read=%s cache_write=%s out=%s stop=%s", self.agent, model,
                     u.input_tokens, getattr(u, "cache_read_input_tokens", 0) or 0,
                     getattr(u, "cache_creation_input_tokens", 0) or 0, u.output_tokens, resp.stop_reason)

            if resp.stop_reason == "refusal":
                return "（這個請求我沒辦法處理，換個說法試試？）"
            texts = [b.text for b in resp.content if b.type == "text" and b.text.strip()]
            if resp.stop_reason == "max_tokens":
                texts.append("（回覆過長，已截斷）")
                break
            if resp.stop_reason != "tool_use":
                break
            if last:  # 理論上 tool_choice=none 不會走到這裡；保險起見不再執行工具
                texts.append("（處理步驟太多，先停在這裡。）")
                break

            messages.append({"role": "assistant", "content": resp.content})
            results = []
            for block in resp.content:
                if block.type != "tool_use":
                    continue
                args = dict(block.input)
                key = (block.name, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str))
                if key in seen:
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": DUPLICATE_CALL, "is_error": True})
                    continue
                seen.add(key)
                tool = self.tools.get(block.name)
                try:
                    if tool is None:
                        raise ValueError(f"未知的工具 {block.name}")
                    out = await tool.run(ctx, args)
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": out})
                    if block.name not in done:
                        done.append(block.name)
                except Exception as e:  # 工具錯誤回報給模型，讓它自己修正
                    log.warning("[%s] tool %s failed: %s", self.agent, block.name, e)
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": f"錯誤：{e}", "is_error": True})
            messages.append({"role": "user", "content": results})
        return "\n".join(texts).strip() or "（已處理）"
