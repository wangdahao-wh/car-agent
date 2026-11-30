"""incident 前置路由与子图共用的症状、能否继续行驶词表。"""

from __future__ import annotations

from src.graph.contracts import Symptom

# 症状类型 → 命中关键词（子串匹配，顺序即检测优先级）
SYMPTOM_KEYWORDS: dict[Symptom, tuple[str, ...]] = {
    "burn_smell": ("焦味", "焦糊", "烧焦", "糊味"),
    "leak": ("漏液", "漏油", "漏水"),
    "noise": ("异响",),
    # 只认仪表警示灯异常；裸「灯/警示/指示」会把转向灯位置、警示牌等误判为 incident。
    "lamp": (
        "故障灯",
        "报警灯",
        "警示灯",
        "警告灯",
        "发动机灯",
        "机油灯",
        "水温灯",
        "电瓶灯",
        "胎压灯",
        "灯闪",
        "灯在闪",
        "灯常亮",
        "闪烁",
        "一闪一闪",
        "闪个不停",
        "亮红灯",
        "亮黄灯",
        "红灯亮",
        "黄灯亮",
        "红色灯",
        "黄色灯",
        "红色警示",
        "黄色警示",
    ),
}

# 症状词并集：is_incident 判断「是否异常」用
SYMPTOM_TERMS: tuple[str, ...] = tuple(
    term for terms in SYMPTOM_KEYWORDS.values() for term in terms
)

# 「能否继续行驶」的询问词：is_incident 与 incident 查询改写共用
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
