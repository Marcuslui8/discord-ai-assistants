"""三位助手共用的工具：長期記憶、詢問其他助手。"""
from __future__ import annotations

from unicodedata import category

from ..config import Settings
from ..db import DB
from .base import Tool, ToolContext

AGENTS = ("butler", "finance", "work")
SPECIALTY = {"butler": "行程、待辦、作息", "finance": "財務、股票、記帳", "work": "工作與專案進度"}


def remember(ctx: ToolContext, content: str, shared: bool = False) -> str:
    agent = "shared" if shared else ctx.agent
    cur = ctx.db.execute("INSERT INTO memories(agent, content, created_at) VALUES (?,?,?)",
                         (agent, content.strip(), ctx.now().isoformat()))
    return f"已記住（#{cur.lastrowid}{'，三位助手共享' if shared else ''}）"


def forget(ctx: ToolContext, memory_id: int) -> str:
    cur = ctx.db.execute("DELETE FROM memories WHERE id=? AND agent IN (?, 'shared')", (memory_id, ctx.agent))
    return "已刪除" if cur.rowcount else "找不到這筆記憶"


def api_usage(ctx: ToolContext, days: int = 7) -> str:
    from ..usage import summary
    return summary(ctx.db, ctx.now(), days, {a: ctx.settings.display(a, ctx.db) for a in AGENTS})


def load_memories(ctx: ToolContext, limit: int = 60) -> list[dict]:
    return ctx.db.query(
        "SELECT id, agent, content FROM memories WHERE agent IN (?, 'shared') ORDER BY id DESC LIMIT ?",
        (ctx.agent, limit),
    )[::-1]


async def ask_agent(ctx: ToolContext, target: str, question: str) -> str:
    if ctx.ask_agent is None:
        return "目前無法再轉問其他助手（避免互相無限詢問），請自己判斷。"
    if target == ctx.agent:
        return "不能問自己。"
    if target not in AGENTS:
        return f"沒有這位助手：{target}"
    return await ctx.ask_agent(target, question, ctx.agent)


async def rename_self(ctx: ToolContext, name: str) -> str:
    if any(category(char) in {"Cc", "Zl", "Zp"} for char in name):
        return "名字不能包含換行、定位字元（Tab）或其他控制字元。"
    name = name.strip()
    if not 1 <= len(name) <= 32:
        return "名字去掉前後空白後須為 1～32 字。"
    if any(name == ctx.settings.name(a, ctx.db) for a in AGENTS if a != ctx.agent):
        return "這個名字已由其他助手使用。"
    if ctx.rename_self is None:
        return "請主人直接在 Discord 對我提出改名要求。"
    failed_guilds = await ctx.rename_self(name)
    reply = f"已改名為「{name}」。"
    if failed_guilds or failed_guilds is None:
        guilds = f"（{'、'.join(failed_guilds)}）" if failed_guilds else ""
        reply += f"Discord 暱稱沒改成功{guilds}，可以到伺服器設定手動改，或給 Bot「更改暱稱」權限。"
    return reply


def common_tools(agent: str, settings: Settings | None = None, db: DB | None = None) -> list[Tool]:
    """每位助手的共用工具；ask_agent 只列出「其他」助手，避免問自己。"""
    settings = settings or Settings()
    others = [a for a in AGENTS if a != agent]
    ask = Tool(
        "ask_agent",
        "詢問或通知另一位助手（不是 AI office）。"
        + "，".join(f"{a}={settings.display(a, db)}（{SPECIALTY[a]}）" for a in others) + "。對話會公開在助手會議室。",
        {"target": {"type": "string", "enum": others},
         "question": {"type": "string", "description": "要問或要交代的事，寫清楚背景"}},
        ["target", "question"],
        ask_agent,
    )
    return COMMON_TOOLS + [ask]


COMMON_TOOLS = [
    Tool("rename_self", "主人要求改名時，設定自己的新名字。",
         {"name": {"type": "string", "description": "自己的新名字，去掉前後空白後須為 1～32 字"}},
         ["name"], rename_self),
    Tool("api_usage", "查詢 Claude API 的用量與估計花費（每位助手、本月至今、整月預估）。",
         {"days": {"type": "integer", "description": "最近幾天，預設 7"}}, [], api_usage),
    Tool(
        "remember",
        "把關於主人的長期資訊記下來（偏好、習慣、重要的人、目標等）。日常行程與待辦請用專門的工具，不要用這個。",
        {
            "content": {"type": "string", "description": "要記住的內容，一句完整的話"},
            "shared": {"type": "boolean", "description": "其他助手也需要知道時設為 true"},
        },
        ["content"],
        remember,
    ),
    Tool(
        "forget",
        "刪除一筆過時或錯誤的長期記憶。",
        {"memory_id": {"type": "integer", "description": "記憶編號"}},
        ["memory_id"],
        forget,
    ),
]
