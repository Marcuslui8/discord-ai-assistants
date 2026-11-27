"""助手的大腦：呼叫 Claude，處理工具呼叫迴圈。"""
from __future__ import annotations

import logging
from datetime import datetime

import anthropic

from .config import Settings
from .personas import system_prompt
from . import usage as usage_log
from .tools import Tool, ToolContext
from .tools.common import load_memories

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 8
WEEKDAYS = "一二三四五六日"


class Brain:
    def __init__(self, agent: str, tools: list[Tool], client: anthropic.AsyncAnthropic,
                 settings: Settings | None = None):
        self.agent = agent
        self.system = system_prompt(agent, settings or Settings())
        self.tools = {t.name: t for t in tools}
        # 工具順序固定，系統提示詞固定 → 提示詞快取才會命中
        self.tool_schemas = [t.schema() for t in tools]
        self.client = client

    def _record(self, ctx: ToolContext, model: str, usage) -> None:
        try:
            usage_log.record(ctx.db, ctx.now(), self.agent, model, usage)
        except Exception:  # 記錄失敗不影響對話
            log.exception("用量記錄失敗")

    async def research(self, ctx: ToolContext, question: str, max_searches: int = 2) -> str:
        """用網路搜尋回答一個問題（大漲大跌找原因用）。用深度模型，最多搜尋 max_searches 次。"""
        model = ctx.settings.model_deep
        messages: list[dict] = [{"role": "user", "content": question}]
        tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches}]
        resp = None
        for _ in range(3):
            resp = await self.client.messages.create(
                model=model, max_tokens=4000, system=self.system, messages=messages, tools=tools,
                output_config={"effort": "low"})
            self._record(ctx, model, resp.usage)
            if resp.stop_reason != "pause_turn":
                break
            messages.append({"role": "assistant", "content": resp.content})
        if resp is None or resp.stop_reason == "refusal":
            return ""
        return "\n".join(b.text for b in resp.content if b.type == "text" and b.text.strip()).strip()

    def context_block(self, ctx: ToolContext) -> str:
        now = ctx.now()
        lines = [f"[現在時間] {now:%Y-%m-%d %H:%M}（星期{WEEKDAYS[now.weekday()]}，{ctx.settings.timezone}）"]
        mems = load_memories(ctx)
        if mems:
            lines.append("[記憶]")
            lines += [f"- #{m['id']} {m['content']}" + ("（共享）" if m["agent"] == "shared" else "") for m in mems]
        return "\n".join(lines)

    async def think(self, ctx: ToolContext, history: list[dict], user_text: str, *,
                    deep: bool = False, allow_tools: bool = True, effort: str = "medium") -> str:
        """history：之前的對話（只有文字）。回傳助手最後的文字回覆。"""
        messages: list[dict] = list(history)
        messages.append({"role": "user", "content": f"{self.context_block(ctx)}\n\n{user_text}"})
        tools = [s for s in self.tool_schemas if ctx.ask_agent is not None or s["name"] != "ask_agent"]
        settings = ctx.settings
        model = settings.model_deep if deep else settings.model_default

        texts: list[str] = []
        for _ in range(MAX_TOOL_ROUNDS):
            kwargs = dict(
                model=model,
                max_tokens=16000,
                system=self.system,
                messages=messages,
                cache_control={"type": "ephemeral"},
                output_config={"effort": effort},
            )
            if allow_tools and tools:
                kwargs["tools"] = tools
            resp = await self.client.messages.create(**kwargs)
            self._record(ctx, model, resp.usage)
            u = resp.usage
            log.info("[%s] %s in=%s cache_read=%s out=%s stop=%s", self.agent, model, u.input_tokens,
                     getattr(u, "cache_read_input_tokens", 0), u.output_tokens, resp.stop_reason)

            if resp.stop_reason == "refusal":
                return "（這個請求我沒辦法處理，換個說法試試？）"
            texts = [b.text for b in resp.content if b.type == "text" and b.text.strip()]
            if resp.stop_reason != "tool_use":
                break

            messages.append({"role": "assistant", "content": resp.content})
            results = []
            for block in resp.content:
                if block.type != "tool_use":
                    continue
                tool = self.tools.get(block.name)
                try:
                    if tool is None:
                        raise ValueError(f"未知的工具 {block.name}")
                    out = await tool.run(ctx, dict(block.input))
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": out})
                except Exception as e:  # 工具錯誤回報給模型，讓它自己修正
                    log.warning("[%s] tool %s failed: %s", self.agent, block.name, e)
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": f"錯誤：{e}", "is_error": True})
            messages.append({"role": "user", "content": results})
        else:
            texts.append("（處理步驟太多，先停在這裡。）")
        return "\n".join(texts).strip() or "（已處理）"
