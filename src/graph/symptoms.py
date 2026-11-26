"""incident 触发词表：单一数据源。

router 的 is_incident 与 incident 子图的症状/能否继续行驶检测共用，
避免两处关键词各自维护导致不同步。
"""

from __future__ import annotations

from src.graph.contracts import Symptom

# 症状类型 → 命中关键词（子串匹配，顺序即检测优先级）
SYMPTOM_KEYWORDS: dict[Symptom, tuple[str, ...]] = {
    "burn_smell": ("焦味", "焦糊", "烧焦", "糊味"),
    "leak": ("漏液", "漏油", "漏水"),
    "noise": ("异响",),
    "lamp": ("灯", "警示", "指示"),
}

# 症状词并集：is_incident 判断「是否异常」用
SYMPTOM_TERMS: tuple[str, ...] = tuple(
    term for terms in SYMPTOM_KEYWORDS.values() for term in terms
)

# 「能否继续行驶」的询问词：is_incident 与 can_drive_asked 共用
CAN_DRIVE_TERMS: tuple[str, ...] = (
    "还能开", "能不能开", "可以开吗",
    "要不要停车", "要不要靠边", "停车吗", "靠边吗",
)


def detect_symptom(text: str) -> Symptom:
    """按症状词表检测症状类型，无命中返回 other。"""
    for symptom, terms in SYMPTOM_KEYWORDS.items():
        if any(term in text for term in terms):
            return symptom
    return "other"


def can_drive_asked(text: str) -> bool:
    """是否在询问「能否继续行驶」。"""
    return any(term in text for term in CAN_DRIVE_TERMS)
