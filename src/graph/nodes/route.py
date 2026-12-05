"""主图入口：incident 规则前置，其余由 LLM 分类；只写 intent，不调工具。"""

from __future__ import annotations

from src.graph.router import detect_vehicles, is_comparison_query, is_incident, resolve_vehicle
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

    # 检测隐含对比场景：包含对比词 + 只显式提了一个车型 + 有历史记忆
    # 这种情况不更新 memory，避免"和宝马X3怎么比"污染原有记忆
    old_memory = state.get("vehicle_memory")
    detected = detect_vehicles(text)
    is_implicit_comparison = (
        is_comparison_query(text)
        and len(detected) == 1
        and old_memory is not None
    )
    
    if is_implicit_comparison:
        # 隐含对比：保持原记忆，本轮使用检测到的车型
        memory = old_memory
        effective = detected[0] if detected else None
        explicit = detected[0] if detected else None
    else:
        # 正常流程
        memory, effective, explicit = resolve_vehicle(
            text, mention, old_memory
        )
    
    return {
        "intent": intent,
        "vehicle_memory": memory,
        "effective_vehicle": effective, # 有效车辆
        "explicit_vehicle": explicit, # 明确的车辆
        "await_clarify": False,
        "clarify_options": [],
    }
