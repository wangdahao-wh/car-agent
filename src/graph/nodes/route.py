"""主图入口：incident 规则前置，其余由 LLM 分类；只写 intent，不调工具。"""

from __future__ import annotations

from src.graph.router import is_incident, resolve_vehicle
from src.graph.state import AgentState
from src.llm import classify_turn, extract_vehicle


async def route(state: AgentState) -> dict:
    text = (state.get("raw_input") or "").strip()
    # baseline 已追加本轮用户消息，分类历史只取它之前的最近几条。
    history = (state.get("messages") or [])[:-1]
    if is_incident(text):
        # 安全路径意图由规则确定，只单独提取车辆主体，避免错误沿用旧车型
        intent = "incident"
        mention = await extract_vehicle(text)
    else:
        intent, mention = await classify_turn(text, history)
    memory, effective, explicit = resolve_vehicle(
        text, mention, state.get("vehicle_memory")
    )
    return {
        "intent": intent,
        "vehicle_memory": memory,
        "effective_vehicle": effective, # 有效车辆
        "explicit_vehicle": explicit, # 明确的车辆
        "await_clarify": False,
        "clarify_options": [],
    }
