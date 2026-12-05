"""闲聊节点：不调工具（不查库、不联网），仅 LLM 生成回复。"""

from __future__ import annotations

from src.graph.state import AgentState
from src.llm import chat_completion
from src.prompts import CHAT_SYSTEM


async def chat(state: AgentState) -> dict:
    # state.messages 由 api 层注入：历史 + 本轮用户消息，末尾即当前问题
    history = [
        {"role": m.get("role", "user"), "content": m.get("content", "")}
        for m in (state.get("messages") or [])
        if isinstance(m, dict) and m.get("content")
    ]
    answer = await chat_completion(
        [{"role": "system", "content": CHAT_SYSTEM}] + history,
        temperature=0.7,
    )
    return {"answer": answer, "sources": [], "await_web_confirm": False}
