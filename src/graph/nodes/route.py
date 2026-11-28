"""主图入口：incident 规则前置，其余 LLM 分类；只写 intent，不调工具。"""

from __future__ import annotations

from src.graph.router import is_incident
from src.graph.state import AgentState
from src.llm import classify_intent


async def route(state: AgentState) -> dict:
    text = (state.get("raw_input") or "").strip()
    # incident 安全关键：规则前置，零延迟零漏判；其余交 LLM 分类
    intent = "incident" if is_incident(text) else await classify_intent(text)
    return {"intent": intent}
