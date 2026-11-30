"""incident 子图：手册与网络并行取证，代码裁决安全等级并生成四段回复。"""

from __future__ import annotations

import logging
import re
from typing import Any

from src.graph.contracts import (
    IncidentBrief,
    empty_rag_result,
    empty_web_result,
)
from src.graph.safety import infer_user_severity, reconcile_verdict
from src.graph.router import detect_vehicles, strip_vehicle_terms, vehicle_label
from src.graph.state import AgentState
from src.graph.symptoms import CAN_DRIVE_TERMS, can_drive_asked, detect_symptom
from src.graph.nodes.manual import clarify_interrupt

logger = logging.getLogger(__name__)

_LAMP_COLOR = (
    ("red", ("红灯", "红色")),
    ("yellow", ("黄灯", "黄色", "橙灯", "琥珀色")),
)


def _text(state: AgentState) -> str:
    return (state.get("raw_input") or state.get("rewrite_query") or "").strip()


def _lamp_color(text: str):
    for color, keys in _LAMP_COLOR:
        if any(k in text for k in keys):
            return color
    return None


def _flashing(text: str) -> bool | None:
    if any(k in text for k in ("闪烁", "在闪", "闪着")):
        return True
    if any(k in text for k in ("常亮", "一直亮")):
        return False
    return None


def _location(text: str) -> str | None:
    m = re.search(r"(发动机|变速箱|底盘|刹车|轮胎|仪表)(?:处|附近|位置)?", text)
    return m.group(1) if m else None


async def clarify_incident(state: AgentState) -> dict:
    """异常处置无车型时先确认车型；不按检索分数自动选车。"""
    if state.get("effective_vehicle") or detect_vehicles(_text(state)):
        return {"await_clarify": False, "clarify_options": []}

    from src.tools import rag_client

    probe = await rag_client.retrieve(_text(state), state["run_id"])
    return {
        "await_clarify": True,
        "clarify_options": probe.get("vehicle_options") or [],
    }


def _route_after_vehicle(state: AgentState) -> str:
    return "interrupt" if state.get("await_clarify") else "rewrite"


def rewrite_incident(state: AgentState) -> dict:
    """主控拆任务：只写 brief 与 rewrite_query。"""
    text = _text(state)
    symptom = detect_symptom(text)
    brief: IncidentBrief = {
        "symptom": symptom,
        "lamp_color": _lamp_color(text),
        "flashing": _flashing(text),
        "location": _location(text),
        "can_drive_asked": can_drive_asked(text),
        "user_severity": infer_user_severity(text),
    }
    parts = [
        symptom,
        brief["lamp_color"] or "",
        "闪烁" if brief["flashing"] else "",
        brief["location"] or "",
        text,
    ]
    query = " ".join(p for p in parts if p)
    return {
        "incident_brief": brief,
        "rewrite_query": query,
        "await_web_confirm": False,
    }


async def rag_expert(state: AgentState) -> dict:
    """只信知识库，只写 rag_result。"""
    question = (state.get("rewrite_query") or _text(state))[:200]
    from src.tools import rag_client

    result = await rag_client.ask(
        question,
        state["run_id"],
        state.get("effective_vehicle"),
        ["用户手册"],
    )
    return {"rag_result": result}


def _scout_query(state: AgentState) -> str:
    """网络与手册使用同一本轮车型，查询压缩为车型、核心症状和召回/通病。"""
    brief = state.get("incident_brief") or {}
    vehicle = state.get("effective_vehicle")

    # 只保留第一句核心症状，去掉“还能开吗”等后续分句和灯态描述。
    symptom_text = re.split(r"[，,。？?！!；;]", _text(state), maxsplit=1)[0]
    symptom_text = strip_vehicle_terms(symptom_text)
    symptom_text = re.sub(r"^我的(?:车)?", "", symptom_text)
    for term in CAN_DRIVE_TERMS + (
        "亮起来了", "亮起来", "亮了", "亮起", "常亮", "一直亮",
        "一闪一闪", "闪个不停", "在闪", "闪着", "闪烁",
    ):
        symptom_text = symptom_text.replace(term, "")
    symptom_text = re.sub(r"[吗呢吧]+$", "", symptom_text)
    symptom_text = re.sub(r"\s+", " ", symptom_text).strip()
    if not symptom_text and brief.get("symptom") != "other":
        symptom_text = _SYMPTOM_CN.get(brief.get("symptom"), "")

    bits = [
        vehicle_label(vehicle) if vehicle else "",
        symptom_text,
        "召回 通病",
    ]
    return " ".join(str(b) for b in bits if b)[:200]


async def web_scout(state: AgentState) -> dict:
    """只搜当前车型和症状，只写 web_result。"""
    query = _scout_query(state)
    try:
        from src.tools import web_search

        result = await web_search.search(query)
    except Exception as exc:
        result = empty_web_result(query=query, error=str(exc))
    if "query" not in result:
        result["query"] = query
    return {"web_result": result}


def safety_judge(state: AgentState) -> dict:
    """只写 safety_verdict。最终 level 必须走 reconcile_verdict。"""
    brief = state.get("incident_brief") or {}
    rag = state.get("rag_result") or empty_rag_result()
    web = state.get("web_result") or empty_web_result()
    verdict = reconcile_verdict(
        rag_result=rag,
        web_result=web,
        user_severity=brief.get("user_severity"),
    )
    return {"safety_verdict": verdict}


def _kb_block(rag: dict[str, Any]) -> str:
    if not rag.get("grounded"):
        return "手册未覆盖该异常，以下不作为手册规定。"
    lines = [rag.get("answer") or ""]
    for src in rag.get("sources") or []:
        loc = " / ".join(
            str(x)
            for x in (src.get("chapter"), src.get("section"), src.get("page"))
            if x not in (None, "")
        )
        if loc:
            lines.append(f"出处：{loc}")
    return "\n".join(p for p in lines if p).strip()


def _web_block(web: dict[str, Any]) -> str:
    items = web.get("items") or []
    if not items:
        # 搜索引擎原始异常只进日志，不展示给用户。
        if web.get("error"):
            logger.info("网络补充为空 error=%s", web["error"])
        return "未检索到公开补充。"
    lines = ["以下来自网络检索"]
    for it in items:
        title = it.get("title") or "未标题"
        url = it.get("url") or ""
        lines.append(f"- {title} {url}".strip())
        if it.get("snippet"):
            lines.append(f"  {it['snippet']}")
    return "\n".join(lines)


_SYMPTOM_CN = {
    "lamp": "警示灯/指示灯",
    "noise": "异响",
    "burn_smell": "焦味",
    "leak": "漏液",
    "other": "其他异常",
}
_NOW_ADVICE = {
    "stop_now": "立即在安全地点靠边停车，关闭发动机，并联系道路救援。不要继续行驶。",
    "check_soon": "尽快联系专业维修并安排检查，避免高速和长途行驶；若症状加重，立即停车。",
    "continue": "可继续谨慎行驶并观察仪表；若症状加重或出现其他警示，立即停车检查。",
}


def _followups(brief: dict[str, Any]) -> str:
    """按缺失线索生成固定追问，不让模型补写安全指令。"""
    questions = []
    if brief.get("symptom") == "lamp":
        if not brief.get("lamp_color"):
            questions.append("指示灯是什么颜色")
        if brief.get("flashing") is None:
            questions.append("是常亮还是闪烁")
    if not brief.get("location") and brief.get("symptom") in {"noise", "burn_smell", "leak"}:
        questions.append("异常来自车辆哪个部位")
    questions.append("是否伴随异响、焦味、漏液、冒烟或动力异常")
    return "；".join(questions[:2]) + "？"


def compose_incident(state: AgentState) -> dict:
    """对用户唯一出口：四段顺序固定，操作指令由安全等级直接映射。"""
    brief = state.get("incident_brief") or {}
    rag = state.get("rag_result") or empty_rag_result()
    web = state.get("web_result") or empty_web_result()
    verdict = state.get("safety_verdict")
    if not verdict:
        raise RuntimeError("compose_incident 缺少 safety_verdict")
    answer = "\n\n".join(
        [
            f"【现在怎么做】\n{_NOW_ADVICE[verdict['level']]}",
            f"【手册依据】\n{_kb_block(rag)}",
            f"【网络补充】\n{_web_block(web)}",
            f"【建议追问】\n{_followups(brief)}",
        ]
    )
    sources = []
    for src in rag.get("sources") or []:
        sources.append(
            {
                "origin": "kb",
                "title": src.get("section") or src.get("chapter") or "手册",
                "url": None,
                "page": src.get("page"),
                "chapter": src.get("chapter"),
                "section": src.get("section"),
                "brand": src.get("brand") or "",
                "model": src.get("model") or "",
                "doc_type": src.get("doc_type") or "",
            }
        )
    for it in web.get("items") or []:
        sources.append(
            {
                "origin": "web",
                "title": it.get("title") or "",
                "url": it.get("url"),
                "page": None,
                "chapter": None,
                "section": None,
            }
        )
    return {
        "answer": answer,
        "sources": sources,
        "await_web_confirm": False,
    }


def build_incident_subgraph():
    """并行取证 → 安全对账 → 确定性四段出口。"""
    from langgraph.graph import END, START, StateGraph

    g = StateGraph(AgentState)
    g.add_node("clarify_incident", clarify_incident)
    g.add_node("clarify_interrupt", clarify_interrupt)
    g.add_node("rewrite_incident", rewrite_incident)
    g.add_node("rag_expert", rag_expert)
    g.add_node("web_scout", web_scout)
    g.add_node("safety_judge", safety_judge)
    g.add_node("compose_incident", compose_incident)
    g.add_edge(START, "clarify_incident")
    g.add_conditional_edges(
        "clarify_incident",
        _route_after_vehicle,
        {"interrupt": "clarify_interrupt", "rewrite": "rewrite_incident"},
    )
    g.add_edge("clarify_interrupt", "rewrite_incident")
    g.add_edge("rewrite_incident", "rag_expert")
    g.add_edge("rewrite_incident", "web_scout")
    g.add_edge("rag_expert", "safety_judge")
    g.add_edge("web_scout", "safety_judge")
    g.add_edge("safety_judge", "compose_incident")
    g.add_edge("compose_incident", END)
    return g.compile()
