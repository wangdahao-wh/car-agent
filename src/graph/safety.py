"""安全对账：最终等级只由本模块代码决定，LLM 不得直接写 level。"""

from __future__ import annotations

from typing import Iterable

from src.graph.contracts import (
    ManualLevel,
    RagResult,
    SafetyLevel,
    SafetyVerdict,
    UserSeverity,
    WebResult,
)

LEVEL_RANK: dict[str, int] = {
    "continue": 0,
    "check_soon": 1,
    "stop_now": 2,
}

# 手册映射：先匹配更严的停驶，再匹配尽快检查，最后才是可继续
_STOP_PATTERNS = (
    "立即停车",
    "马上停车",
    "立即停驶",
    "关闭发动机",
    "关掉发动机",
    "停止行驶",
    "不得继续行驶",
    "不要继续行驶",
    "联系救援",
    "拖曳",
    "靠边停车",
    "安全地点停车",
)
_CHECK_PATTERNS = (
    "尽快检查",
    "尽快进站",
    "尽快检修",
    "尽快联系服务",
    "尽快前往",
    "尽快到服务",
    "进站检查",
    "安排检修",
    "尽快排除",
)
_CONTINUE_PATTERNS = (
    "可继续行驶",
    "可以继续行驶",
    "可继续驾驶",
    "正常现象",
    "无需停车",
    "允许继续",
)

# 生成答案明确声明未覆盖时，视为手册无命中；避免无关来源里的「可以继续行驶」被判为可继续。
_UNKNOWN_PATTERNS = (
    "无法确定",
    "无法判断",
    "没有关于",
    "未提及",
    "资料中没有",
    "未找到相关",
)

# 网络收紧：官方通告级立即停驶 vs 召回/通病
_WEB_STOP_PATTERNS = (
    "立即停驶",
    "立即停车",
    "召回停驶",
    "不得驾驶",
)
_WEB_TIGHTEN_PATTERNS = (
    "召回",
    "通病",
    "安全公告",
    "技术服务公告",
    "tsb",
    "停产整改",
    "起火",
    "失控",
)


def _join_texts(parts: Iterable[str | None]) -> str:
    return "\n".join(p for p in parts if p)


def _contains_any(text: str, patterns: Iterable[str]) -> bool:
    lowered = text.lower()
    return any(p.lower() in lowered for p in patterns)


def extract_manual_level(rag_result: RagResult | dict | None) -> ManualLevel:
    """从手册命中文本映射 manual_level。无命中为 unknown。"""
    if not rag_result or not rag_result.get("grounded"):
        return "unknown"
    sources = rag_result.get("sources") or []
    if not sources:
        return "unknown"
    text = _join_texts(
        [rag_result.get("answer") or ""]
        + [s.get("text") or "" for s in sources if isinstance(s, dict)]
    )
    if not text.strip():
        return "unknown"
    if _contains_any(text, _STOP_PATTERNS):
        return "stop_now"
    # 答案明确未覆盖时，不被无关来源中的检查或可继续行驶表述误导。
    if _contains_any(rag_result.get("answer") or "", _UNKNOWN_PATTERNS):
        return "unknown"
    if _contains_any(text, _CHECK_PATTERNS):
        return "check_soon"
    if _contains_any(text, _CONTINUE_PATTERNS):
        return "continue"
    # 有手册依据但未命中明确驾驶指令：按尽快检查，避免当成可继续
    return "check_soon"


def _web_corpus(web_result: WebResult | dict | None) -> str:
    if not web_result:
        return ""
    items = web_result.get("items") or []
    return _join_texts(
        _join_texts([it.get("title"), it.get("snippet")])
        for it in items
        if isinstance(it, dict)
    )


def _web_signal(web_result: WebResult | dict | None) -> SafetyLevel | None:
    """网络只能提供收紧信号，不能单独给出最终等级。"""
    text = _web_corpus(web_result)
    if not text.strip():
        return None
    if _contains_any(text, _WEB_STOP_PATTERNS):
        return "stop_now"
    if _contains_any(text, _WEB_TIGHTEN_PATTERNS):
        return "check_soon"
    return None


def reconcile_verdict( # 调和判决
    *,
    rag_result: RagResult | dict | None,
    web_result: WebResult | dict | None,
    user_severity: UserSeverity | None = None,
    manual_level: ManualLevel | None = None,
) -> SafetyVerdict:
    """对账。最终 level 只在这里产生；网络只能收紧，不得放松。"""
    mapped = extract_manual_level(rag_result) if manual_level is None else manual_level
    if mapped not in LEVEL_RANK and mapped != "unknown":
        mapped = "unknown"

    web_sig = _web_signal(web_result)
    reasons: list[str] = [f"手册映射为 {mapped}"]

    if mapped == "stop_now":
        level: SafetyLevel = "stop_now"
        reasons.append("手册要求停车或关闭发动机，忽略网络中任何还能开的说法")
        web_tightened = False
    elif mapped == "check_soon":
        level = "check_soon"
        web_tightened = False
        if web_sig == "stop_now":
            level = "stop_now"
            web_tightened = True
            reasons.append("网络官方通告/立即停驶，将等级收紧为 stop_now")
        else:
            reasons.append("手册为尽快检查，最终不得改为 continue")
    elif mapped == "continue":
        level = "continue"
        web_tightened = False
        if web_sig == "stop_now":
            level = "stop_now"
            web_tightened = True
            reasons.append("网络明确立即停驶的官方通告，收紧为 stop_now")
        elif web_sig == "check_soon":
            level = "check_soon"
            web_tightened = True
            reasons.append("网络召回/通病，收紧为 check_soon")
        else:
            reasons.append("手册允许继续关注")
    else:
        # unknown：至少 check_soon；用户已描述烟雾/无法行驶/强烈焦味 → stop_now
        if user_severity in ("smoke", "cannot_drive", "strong_odor"):
            level = "stop_now"
            reasons.append("手册未覆盖，且用户已描述无法行驶或强烈异味/烟雾")
        else:
            level = "check_soon"
            reasons.append("手册未覆盖，偏保守至少尽快检查")
        web_tightened = False

    # 硬约束：不得把手册等级改松
    if mapped in LEVEL_RANK and LEVEL_RANK[level] < LEVEL_RANK[mapped]:
        raise RuntimeError(f"对账改松了手册等级: {mapped} -> {level}")
    if mapped == "stop_now" and level != "stop_now":
        raise RuntimeError("手册 stop_now 必须保持 stop_now")

    return {
        "level": level,
        "reason": "；".join(reasons),
        "manual_level": mapped,
        "web_tightened": web_tightened,
    }


_SEVERITY_PATTERNS: tuple[tuple[UserSeverity, tuple[str, ...]], ...] = (
    ("smoke", ("烟雾", "冒烟")),
    ("cannot_drive", ("开不动", "无法行驶", "不能开了", "失去动力", "熄火后无法")),
    ("strong_odor", ("强烈焦味", "焦糊", "烧焦味", "刺鼻")),
)


def infer_user_severity(text: str) -> UserSeverity | None: # 推断用户严重程度
    for severity, pats in _SEVERITY_PATTERNS:
        if any(p in text for p in pats):
            return severity
    return None
