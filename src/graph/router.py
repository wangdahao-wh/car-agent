"""意图路由：incident 用规则前置，其余交给 LLM 分类。枚举外的值视为实现错误。"""

from __future__ import annotations

from src.graph.contracts import Intent
from src.graph.symptoms import CAN_DRIVE_TERMS, SYMPTOM_TERMS

INTENTS: frozenset[str] = frozenset(
    {"session", "chat", "manual", "search", "incident"}
)

# incident 触发词：症状词 + 能否继续行驶的询问词
_INCIDENT_TERMS: tuple[str, ...] = SYMPTOM_TERMS + CAN_DRIVE_TERMS


def is_incident(text: str) -> bool:
    """incident 症状规则：安全关键，前置判断，零延迟零漏判。"""
    return any(term in text for term in _INCIDENT_TERMS)


def assert_intent(intent: str) -> Intent:
    if intent not in INTENTS:
        raise RuntimeError(f"非法 intent: {intent}")
    return intent  # type: ignore[return-value]
