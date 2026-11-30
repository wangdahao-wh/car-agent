"""AgentState：主图与 incident 子图共用同一信封。"""

from __future__ import annotations

from typing import Any, TypedDict


class AgentState(TypedDict, total=False):
    session_id: str
    run_id: str
    user_id: str
    messages: list
    raw_input: str
    intent: str
    rewrite_query: str
    vehicle_memory: dict[str, Any] | None  # 跨轮保存的已确认车型
    effective_vehicle: dict[str, Any] | None  # 仅本轮生效的车型
    explicit_vehicle: dict[str, Any] | None  # 本轮明确提到的车辆主体，含库外车型
    pending_web: list[dict[str, Any]]
    await_clarify: bool
    clarify_options: list[dict[str, Any]]
    agree_web: bool # 用户已同意联网检索
    incident_brief: dict[str, Any] | None # 事件 简报
    rag_result: dict[str, Any] | None
    web_result: dict[str, Any] | None
    safety_verdict: dict[str, Any] | None
    answer: str
    sources: list
    await_web_confirm: bool
