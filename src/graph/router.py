"""意图与车型路由：incident 规则前置，车型记忆和本轮范围分开计算。"""

from __future__ import annotations

import re

from src.graph.contracts import Intent, Vehicle
from src.graph.symptoms import CAN_DRIVE_TERMS, SYMPTOM_TERMS

INTENTS: frozenset[str] = frozenset(
    {"session", "chat", "manual", "search", "incident"}
)

# 明确安全症状优先进入 incident；其余输入再由 LLM 分类
_INCIDENT_TERMS: tuple[str, ...] = SYMPTOM_TERMS + CAN_DRIVE_TERMS

# 与 car-rag 语料集合一致；别名统一写成小写、无空格形式。
VEHICLE_CATALOG = (
    {
        "brand": "领克",
        "brand_aliases": ("领克", "lynk&co", "lynkco"),
        "models": {
            "03Plus": ("03plus", "03+"),
            "03": ("03",),
        },
    },
    {
        "brand": "BMW",
        "brand_aliases": ("宝马", "bmw"),
        "models": {
            "X3": ("x3",),
            "M240i": ("m240i", "m240"),
            "2系": ("2系",),
        },
    },
)

# 长别名优先，避免 03Plus 被 03 抢先命中。
_MODEL_ALIASES = sorted(
    (
        (spec["brand"], model, alias)
        for spec in VEHICLE_CATALOG
        for model, aliases in spec["models"].items()
        for alias in aliases
    ),
    key=lambda item: len(item[2]),
    reverse=True,
)
_BRAND_ALIASES = tuple(
    alias for spec in VEHICLE_CATALOG for alias in spec["brand_aliases"]
)
_YEAR_PATTERN = re.compile(r"(20\d{2})\s*款?")


def _normalize(text: str) -> str:
    """统一别名匹配的大小写和空白。"""
    return "".join(text.lower().split())


def _find_alias(text: str, alias: str) -> int:
    """数字别名两侧不能仍连数字，避免把 103 识别成 03。"""
    start = 0
    while (index := text.find(alias, start)) >= 0:
        end = index + len(alias)
        before = text[index - 1:index]
        after = text[end:end + 1]
        numeric_overlap = (
            alias[0].isdigit() and before.isdigit()
        ) or (
            alias[-1].isdigit() and after.isdigit()
        )
        if not numeric_overlap:
            return index
        start = index + 1
    return -1


def detect_vehicles(text: str) -> list[Vehicle]:
    """按车型目录提取显式车型，不读取会话记忆。"""
    found: list[Vehicle] = []
    found_keys: set[tuple[str, str]] = set()
    remaining = _normalize(text)
    for brand, model, alias in _MODEL_ALIASES:
        if (brand, model) in found_keys:
            continue
        index = _find_alias(remaining, alias)
        if index < 0:
            continue
        found.append({"brand": brand, "model": model})
        found_keys.add((brand, model))
        remaining = remaining[:index] + " " * len(alias) + remaining[index + len(alias):]
    return found


def catalog_line(spec: dict) -> str:
    """把一个品牌规格格式化为提示词行，别名用于归一化。"""
    brands = "/".join(spec["brand_aliases"])
    models = "、".join(
        f"{model}（{'/'.join(aliases)}）" for model, aliases in spec["models"].items()
    )
    return f"- {spec['brand']}（{brands}）：{models}"


def resolve_vehicle(
    text: str,
    mention: Vehicle | None,
    memory: Vehicle | None,
) -> tuple[Vehicle | None, Vehicle | None, Vehicle | None]:
    """返回（跨轮记忆，本轮车型，本轮显式车辆主体）。

    库内车型由目录精确匹配；mention 提供库外车辆，只影响本轮，不改记忆。
    """
    explicit = detect_vehicles(text)
    if len(explicit) > 1:
        # 对比题不套用单一车型
        return memory, None, None
    if explicit:
        vehicle = explicit[0]
        same_model = memory is not None and (memory.get("brand"), memory.get("model")) == (
            vehicle.get("brand"), vehicle.get("model")
        )
        year = _YEAR_PATTERN.search(text)
        if year:
            vehicle["year"] = year.group(1)
        elif same_model and memory.get("year"):
            # 同车型追问继承年份；本轮显式年份已在上面覆盖旧值。
            vehicle["year"] = memory["year"]
        return dict(vehicle), vehicle, vehicle

    if mention:
        # 只提品牌：本轮不带车型过滤，也不沿用旧记忆
        if not mention.get("model"):
            return memory, None, mention
        # 库外具体车型：本轮切换，记忆保持用户自己的车
        return memory, dict(mention), mention
    return memory, memory, None


def vehicle_label(vehicle: Vehicle | dict) -> str:
    """统一的车型展示与检索词。"""
    year = vehicle.get("year")
    prefix = f"{year}款 " if year else ""
    return f"{prefix}{vehicle.get('brand', '')} {vehicle.get('model', '')}".strip()


def strip_vehicle_terms(text: str) -> str:
    """用同一份车型目录去掉主体词，供缺失主体重新组联网查询。"""
    remaining = _normalize(text)
    for _, _, alias in _MODEL_ALIASES:
        while (index := _find_alias(remaining, alias)) >= 0:
            remaining = remaining[:index] + " " + remaining[index + len(alias):]
    for alias in _BRAND_ALIASES:
        remaining = remaining.replace(alias, " ")
    return " ".join(remaining.split())


# 对比查询关键词：用于识别隐含对比场景
_COMPARISON_TERMS: tuple[str, ...] = (
    "对比", "比较", "相比", "怎么比", "哪个好", "区别", "差别",
    "和", "跟", "与", "vs", "VS",
)


def is_comparison_query(text: str) -> bool:
    """检测是否为对比查询：包含对比词且可能涉及多车型。"""
    # 只检查是否包含对比关键词
    return any(term in text for term in _COMPARISON_TERMS)


def is_incident(text: str) -> bool:
    """明确安全症状前置命中，未命中时由主路由交给 LLM 判断。"""
    return any(term in text for term in _INCIDENT_TERMS)


def assert_intent(intent: str) -> Intent:
    if intent not in INTENTS:
        raise RuntimeError(f"非法 intent: {intent}")
    return intent  # type: ignore[return-value]
