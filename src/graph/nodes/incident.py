"""incident 子图：一期 passthrough；二期把同文件节点改连为并行取证 + 对账。

不得 import gate。
"""

from __future__ import annotations

import re
from typing import Any

from src.graph.contracts import (
    IncidentBrief,
    empty_rag_result,
    empty_web_result,
)
from src.graph.safety import infer_user_severity, reconcile_verdict
from src.graph.state import AgentState
from src.graph.symptoms import can_drive_asked, detect_symptom
from src.llm import chat_completion_json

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

    result = await rag_client.ask(question, state["run_id"])
    return {"rag_result": result}


def _scout_query(brief: dict[str, Any]) -> str:
    bits = [
        brief.get("symptom") or "",
        brief.get("lamp_color") or "",
        "闪烁" if brief.get("flashing") else "",
        "召回",
        "故障灯",
        "还能开吗",
    ]
    return " ".join(str(b) for b in bits if b)


async def web_scout(state: AgentState) -> dict:
    """只搜当前症状，只写 web_result。失败也交合法信封。"""
    brief = state.get("incident_brief") or {}
    query = _scout_query(brief)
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
        err = web.get("error")
        extra = f"（{err}）" if err else ""
        return f"未检索到公开补充{extra}。"
    lines = ["以下来自网络检索"]
    for it in items:
        title = it.get("title") or "未标题"
        url = it.get("url") or ""
        lines.append(f"- {title} {url}".strip())
    return "\n".join(lines)


_SYMPTOM_CN = {
    "lamp": "警示灯/指示灯",
    "noise": "异响",
    "burn_smell": "焦味",
    "leak": "漏液",
    "other": "其他异常",
}
_LAMP_COLOR_CN = {"red": "红灯", "yellow": "黄灯", "other": "其他颜色"}
_SEVERITY_CN = {"smoke": "冒烟", "cannot_drive": "无法行驶", "strong_odor": "强烈异味"}

# 安全等级 → 给 LLM 的措辞约束（level 已由 reconcile_verdict 确定性对账得出）
_LEVEL_GUIDE = {
    "stop_now": "必须立即靠边停车并关闭发动机、联系救援，任何情况下不得建议继续行驶",
    "check_soon": "可低速就近挪车检查，但应尽快进站检修，不得长途继续行驶",
    "continue": "可继续行驶并关注仪表，症状加重则立即停车",
}


def _describe_brief(brief: dict[str, Any]) -> str:
    """把 brief 的枚举线索转成中文描述，喂给 LLM。"""
    parts = [f"症状：{_SYMPTOM_CN.get(brief.get('symptom'), brief.get('symptom'))}"]
    if brief.get("lamp_color"):
        parts.append(f"灯色：{_LAMP_COLOR_CN.get(brief['lamp_color'], brief['lamp_color'])}")
    if brief.get("flashing") is True:
        parts.append("指示灯：闪烁")
    elif brief.get("flashing") is False:
        parts.append("指示灯：常亮")
    if brief.get("location"):
        parts.append(f"部位：{brief['location']}")
    if brief.get("user_severity"):
        parts.append(f"严重现象：{_SEVERITY_CN.get(brief['user_severity'], brief['user_severity'])}")
    return "；".join(parts)


async def _compose_advice_with_llm(
    brief: dict[str, Any], rag: dict[str, Any], web: dict[str, Any], level: str
) -> tuple[str, str]:
    """LLM 基于 rag/web 证据生成「现在怎么做」与「建议追问」。

    level 已由 reconcile_verdict 确定性对账得出，这里只把 level 的措辞约束
    写进 prompt，让 LLM 生成的操作建议不越级；不参与等级判定。
    """
    prompt = f"""你是 BMW 车主助手，正在处理一个车辆异常问题。

你必须严格遵循以下安全约束：{_LEVEL_GUIDE[level]}。
不得给出比该约束更宽松的建议，不得向用户提及安全等级名称，也不得编造手册或网络中没有的依据。

【症状线索】
{_describe_brief(brief)}

【手册依据】
{_kb_block(rag)}

【网络补充】
{_web_block(web)}

请基于上述证据输出 JSON：{{"now": "现在怎么做的操作建议", "followups": "建议追问"}}
"now" 要清晰具体、严格符合安全约束，可结合证据说明原因；
"followups" 是 1-2 句追问，帮助进一步确认灯色、闪烁、伴随症状等。"""

    data = await chat_completion_json(prompt)
    return data["now"].strip(), data["followups"].strip()


async def compose_incident(state: AgentState) -> dict:
    """对用户唯一出口：四段顺序固定。不自己算 level。"""
    brief = state.get("incident_brief") or {}
    rag = state.get("rag_result") or empty_rag_result()
    web = state.get("web_result") or empty_web_result()
    verdict = state.get("safety_verdict")
    if not verdict:
        raise RuntimeError("compose_incident 缺少 safety_verdict")
    level = verdict["level"]
    now, followups = await _compose_advice_with_llm(brief, rag, web, level)
    answer = "\n\n".join(
        [
            f"【现在怎么做】\n{now}",
            f"【手册依据】\n{_kb_block(rag)}",
            f"【网络补充】\n{_web_block(web)}",
            f"【建议追问】\n{followups}",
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

# 撰写 知识库 透传
def compose_kb_passthrough(state: AgentState) -> dict:
    """一期占位：只用库内作答，强制不 HITL。不输出安全四段。"""
    rag = state.get("rag_result") or empty_rag_result()
    if rag.get("grounded"):
        answer = rag.get("answer") or _kb_block(rag)
    else:
        answer = "知识库暂未覆盖该异常，请尽快在安全地点停车检查。本轮不询问是否联网。"
    sources = [
        {
            "origin": "kb",
            "title": src.get("section") or src.get("chapter") or "手册",
            "url": None,
            "page": src.get("page"),
            "chapter": src.get("chapter"),
            "section": src.get("section"),
        }
        for src in (rag.get("sources") or [])
    ]
    return {
        "answer": answer,
        "sources": sources,
        "await_web_confirm": False,
    }


def build_incident_subgraph_full():
    """二期连线：并行取证 → 对账 → 四段出口。一期主图不要调用。"""
    from langgraph.graph import END, START, StateGraph

    g = StateGraph(AgentState)
    g.add_node("rewrite_incident", rewrite_incident)
    g.add_node("rag_expert", rag_expert)
    g.add_node("web_scout", web_scout)
    g.add_node("safety_judge", safety_judge)
    g.add_node("compose_incident", compose_incident)
    g.add_edge(START, "rewrite_incident")
    g.add_edge("rewrite_incident", "rag_expert")
    g.add_edge("rewrite_incident", "web_scout")
    g.add_edge("rag_expert", "safety_judge")
    g.add_edge("web_scout", "safety_judge")
    g.add_edge("safety_judge", "compose_incident")
    g.add_edge("compose_incident", END)
    return g.compile()


def build_incident_subgraph():
    """稳定导出。一期 passthrough；二期把函数体换成 build_incident_subgraph_full 的连线。"""
    from langgraph.graph import END, START, StateGraph

    g = StateGraph(AgentState)
    g.add_node("rewrite_incident", rewrite_incident)
    g.add_node("rag_expert", rag_expert)
    g.add_node("compose_kb", compose_kb_passthrough)

    g.add_edge(START, "rewrite_incident")
    g.add_edge("rewrite_incident", "rag_expert")
    g.add_edge("rag_expert", "compose_kb")
    g.add_edge("compose_kb", END)
    return g.compile()
