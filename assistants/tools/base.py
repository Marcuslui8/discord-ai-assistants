"""工具的共用定義：每個工具 = 名稱 + 說明 + JSON schema + 處理函式。"""
from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable

from ..config import Settings
from ..db import DB


@dataclass
class ToolContext:
    agent: str
    db: DB
    settings: Settings
    now: Callable[[], datetime]
    # ask_agent(目標助手, 問題, 發問者) -> 回答；只有第一層對話才會給，避免互相無限詢問
    ask_agent: Callable[[str, str, str], Awaitable[str]] | None = None
    quotes: Any = None  # QuoteService（財務工具用）
    office: Callable[[dict], Awaitable[tuple[bool, str]]] | None = None  # 送指令給 AI office 橋接程式
    actions: dict[str, Callable[[], Awaitable[Any]]] | None = None  # 可以手動觸發的定時工作
    market: Any = None  # MarketData（日線、技術訊號、配息）
    rename_self: Callable[[str], Awaitable[list[str] | None]] | None = None


@dataclass
class Tool:
    name: str
    description: str
    properties: dict
    required: list[str]
    handler: Callable[..., Any]

    def schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": {
                "type": "object",
                "properties": self.properties,
                "required": self.required,
                "additionalProperties": False,
            },
        }

    async def run(self, ctx: ToolContext, args: dict) -> str:
        result = self.handler(ctx, **args)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, default=str)


def parse_dt(value: str, ctx: ToolContext) -> datetime:
    """解析 ISO 時間；沒帶時區的當成設定的時區。"""
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ctx.settings.tz)
    return dt.astimezone(ctx.settings.tz)
