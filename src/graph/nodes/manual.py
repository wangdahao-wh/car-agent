"""manual 子图：指代消解、车型澄清、知识库问答与联网确认。

rewrite → clarify_probe →（必要时 clarify_interrupt）→ rag → gate
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from src.graph.contracts import Vehicle, empty_rag_result, empty_web_result
from src.graph.router import (
    resolve_vehicle,
    strip_vehicle_terms,
    vehicle_label,
)
from src.graph.state import AgentState
from src.llm import chat_completion

CLARIFY_SCORE_GAP = 0.05
CLARIFY_CONF = 0.35

# 参数类问题查配置表，其余查用户手册；不含裸“车速”，避免把限速辅助误判为参数。
_PARAM_TERMS: tuple[str, ...] = (
    "配置",
    "参数",
    "最高时速",
    "最高车速",
    "时速",
    "油耗",
    "续航",
    "轴距",
    "尺寸",
    "百公里加速",
    "零百加速",
    "功率",
    "扭矩",
    "马力",
    "排量",
    "整备质量",
    "油箱容积",
    "后备箱容积",
)


async def _resolve_coref(text: str, history: list, vehicle: Vehicle | None) -> str:
    """用 LLM 消解指代，输出自包含问题；已知车型时约束指代优先指向车辆。"""
    hist = "\n".join(
        f"{m.get('role')}: {m.get('content')}" for m in history[-6:] if isinstance(m, dict)
    )
    current = vehicle_label(vehicle) if vehicle else "未确定"
    prompt = f"""结合对话历史，把用户当前输入里的指代词（那个/它/这个等）替换成具体对象，输出一个自包含的问题。没有指代就原样输出。

当前车辆：{current}
指代规则：
1. 询问车辆参数、性能、配置、使用或保养时，“它/这辆车/那个”指当前车辆。
2. 只有上一轮明确在讲某个随车物件或部件（如三角警示牌、备胎），且本句在问该物件自身属性时，才指向该物件。
3. 不要引入当前车辆之外的其他车型或公告型号，不要把单问拆成对比题。

对话历史：
{hist}

当前输入：{text}

只输出改写后的问题。"""
    answer = await chat_completion([{"role": "user", "content": prompt}], temperature=0)
    return answer.strip()


async def rewrite(state: AgentState) -> dict:
    """消解指代，输出自包含问题，并重新计算本轮车型。"""
    text = (state.get("raw_input") or "").strip()
    history = state.get("messages") or []
    # 原始输入已明确车辆主体时，只允许使用本轮车型，避免 rewrite 注入旧记忆。
    vehicle = (
        state.get("effective_vehicle")
        if state.get("explicit_vehicle")
        else state.get("vehicle_memory")
    )
    # 消解指代
    resolved = await _resolve_coref(text, history, vehicle) if history else text
    _, effective, explicit = resolve_vehicle(
        resolved, state.get("explicit_vehicle"), vehicle
    )
    return {
        "rewrite_query": resolved,
        "effective_vehicle": effective,
        "explicit_vehicle": explicit,
    }


def _vehicle_from_source(source: dict) -> Vehicle:
    return {"brand": source.get("brand") or "", "model": source.get("model") or ""}


async def clarify_probe(state: AgentState) -> dict:
    """无车型时只探测一次；结果跨车型且低区分度才追问。"""
    question = state.get("rewrite_query") or state.get("raw_input") or ""
    # 1. 已有车型，或问题中明确出现车型/品牌：不澄清
    if state.get("effective_vehicle") or state.get("explicit_vehicle"):
        return {"await_clarify": False, "clarify_options": []}

    from src.tools import rag_client

    # 2. 无车型：先调用 RAG 做一次纯检索探测
    probe = await rag_client.retrieve(question, state["run_id"])
    sources = probe["sources"]
    source_vehicles = {
        (src.get("brand") or "", src.get("model") or "")
        for src in sources
        if src.get("model")
    }
    result = {"await_clarify": False, "clarify_options": []}
    # 3. 检索不到任何车型：不澄清，继续后面的 RAG 流程
    if not source_vehicles:
        return result

    top_vehicle = _vehicle_from_source(sources[0])
    # 4. 结果只涉及一个车型：本轮直接使用，不写入跨轮记忆
    if len(source_vehicles) == 1:
        result["effective_vehicle"] = top_vehicle
        return result

    top_score = float(sources[0].get("score") or 0.0)
    last_score = float(sources[-1].get("score") or 0.0)
    ambiguous = top_score < CLARIFY_CONF or top_score - last_score < CLARIFY_SCORE_GAP
    # 5. 结果涉及多个车型：判断是否有明显领先的车型
    if ambiguous:
        result.update({
            "await_clarify": True,
            "clarify_options": probe["vehicle_options"],
        })
    else:
        # 仅本轮采用显著领先车型，不写入跨轮记忆。
        result["effective_vehicle"] = top_vehicle
    return result


def clarify_interrupt(state: AgentState) -> dict:
    """独立中断节点；resume 只接收车型，不会重复 clarify_probe。"""
    vehicle = interrupt({
        "type": "clarify",
        "answer": "请选择要咨询的车型：",
        "clarify_options": state.get("clarify_options") or [],
    })
    history = list(state.get("messages") or [])
    return {
        "messages": history + [{"role": "user", "content": vehicle_label(vehicle)}],
        "vehicle_memory": vehicle,
        "effective_vehicle": vehicle,
        "await_clarify": False,
        "clarify_options": [],
    }


def _route_after_clarify(state: AgentState) -> str:
    return "interrupt" if state.get("await_clarify") else "rag"


async def rag_tool(state: AgentState) -> dict:
    """调 car-rag，只写 rag_result。"""
    from src.tools import rag_client

    question = (state.get("rewrite_query") or state.get("raw_input") or "")[:200]
    required_doc_types = ["配置表"] if any(term in question for term in _PARAM_TERMS) else ["用户手册"]
    result = await rag_client.ask(
        question,
        state["run_id"],
        state.get("effective_vehicle"),
        required_doc_types,
    )
    return {"rag_result": result}


def gate(state: AgentState) -> dict:
    """以主体级 coverage 判定缺失；无主体的整问未命中也进入 HITL。"""
    rag = state.get("rag_result") or empty_rag_result()
    missing = rag["coverage"]["missing"]
    await_web = bool(missing) or not rag["grounded"]
    return {"await_web_confirm": await_web, "pending_web": missing}


def _kb_sources(rag: dict[str, Any]) -> list[dict]:
    """把 rag.sources 转成 agent 的 AnswerSource（origin=kb）。"""
    return [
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
            "text": src.get("text") or "",
        }
        for src in (rag.get("sources") or [])
    ]


def compose_kb(state: AgentState) -> dict:
    """库内足够：直接用 rag 的答案。"""
    rag = state.get("rag_result") or empty_rag_result()
    return {
        "answer": rag.get("answer") or "",
        "sources": _kb_sources(rag),
        "await_web_confirm": False,
        "pending_web": [],
    }


def compose_partial(state: AgentState) -> dict:
    """先展示库内已有答案，再明确缺失主体和联网范围。"""
    rag = state.get("rag_result") or empty_rag_result()
    sources = _kb_sources(rag)
    if rag.get("answer") and sources:
        known = rag["answer"]
    else:
        known = "库内暂无相关内容。"
    missing = state.get("pending_web") or []
    if missing:
        missing_text = "、".join(vehicle_label(vehicle) for vehicle in missing)
        gap = f"知识库已命中部分主体，但缺少 {missing_text} 的所需文档。"
    else:
        gap = "知识库未覆盖该问题。"
    answer = f"【知识库】\n{known}\n\n【缺失】\n{gap}\n\n是否联网搜索补齐？"
    return {
        "answer": answer,
        "sources": sources,
        "await_web_confirm": True,
        "pending_web": missing,
    }


def await_confirm(state: AgentState) -> dict:
    """中断等用户确认是否联网；resume 值是 bool（同意联网=True）。"""
    agree = interrupt({
        "type": "web_confirm",
        "answer": state.get("answer") or "",
        "sources": state.get("sources") or [],
        "pending_web": state.get("pending_web") or [],
    })
    return {"agree_web": bool(agree), "await_web_confirm": False}


async def web_tool(state: AgentState) -> dict:
    """只搜索 coverage 缺失主体；无主体整问缺失时搜索原问题。"""
    from src.tools import web_search

    question = state.get("rewrite_query") or state.get("raw_input") or ""
    pending = state.get("pending_web") or []
    if pending:
        subjects = "、".join(vehicle_label(vehicle) for vehicle in pending)
        information_need = strip_vehicle_terms(question) or "相关资料"
        query = f"{subjects} {information_need}"
    else:
        vehicle = state.get("effective_vehicle")
        prefix = (
            vehicle_label(vehicle)
            if vehicle and not state.get("explicit_vehicle")
            else ""
        )
        query = f"{prefix} {question}".strip()
    result = await web_search.search(query[:200])
    result["query"] = query[:200]
    return {"web_result": result}


def _web_sources(web: dict[str, Any]) -> list[dict]:
    return [
        {
            "origin": "web",
            "title": it.get("title") or "",
            "url": it.get("url"),
            "page": None,
            "chapter": None,
            "section": None,
        }
        for it in (web.get("items") or [])
    ]


async def compose_mixed(state: AgentState) -> dict:
    """合并库内 + 网络：LLM 生成，网络单独成段。"""
    rag = state.get("rag_result") or empty_rag_result()
    web = state.get("web_result") or empty_web_result()
    question = state.get("rewrite_query") or state.get("raw_input") or ""

    web_items = "\n".join(
        f"- {it.get('title')} {it.get('url') or ''}\n  {it.get('snippet') or ''}".rstrip()
        for it in (web.get("items") or [])
    )
    missing_text = "、".join(
        vehicle_label(vehicle) for vehicle in (state.get("pending_web") or [])
    )
    prompt = f"""基于知识库答案与网络检索，回答用户问题。网络内容必须单独成段并标注「以下来自网络检索」，不得写成手册规定，不得覆盖知识库已有结论。
网络只补充缺失主体：{missing_text or '当前问题'}。

问题：{question}

【知识库答案】
{rag.get('answer') or '（无）'}

【网络检索】
{web_items or '（无）'}"""

    answer = (
        await chat_completion([{"role": "user", "content": prompt}], temperature=0.3)
    ).strip()
    return {
        "answer": answer,
        "sources": _kb_sources(rag) + _web_sources(web),
        "await_web_confirm": False,
    }


def _route_after_gate(state: AgentState) -> str:
    return "partial" if state.get("await_web_confirm") else "kb"


def _route_after_confirm(state: AgentState) -> str:
    return "web" if state.get("agree_web") else "end"


def build_manual_subgraph():
    g = StateGraph(AgentState)
    g.add_node("rewrite", rewrite)
    g.add_node("clarify_probe", clarify_probe)
    g.add_node("clarify_interrupt", clarify_interrupt)
    g.add_node("rag", rag_tool)
    g.add_node("gate", gate)
    g.add_node("compose_kb", compose_kb)
    g.add_node("compose_partial", compose_partial)
    g.add_node("await_confirm", await_confirm)
    g.add_node("web", web_tool)
    g.add_node("compose_mixed", compose_mixed)

    g.add_edge(START, "rewrite")
    g.add_edge("rewrite", "clarify_probe")
    g.add_conditional_edges(
        "clarify_probe",
        _route_after_clarify,
        {"interrupt": "clarify_interrupt", "rag": "rag"},
    )
    g.add_edge("clarify_interrupt", "rag")
    g.add_edge("rag", "gate")
    g.add_conditional_edges(
        "gate", _route_after_gate, {"kb": "compose_kb", "partial": "compose_partial"}
    )
    g.add_edge("compose_kb", END)
    g.add_edge("compose_partial", "await_confirm")
    g.add_conditional_edges(
        "await_confirm", _route_after_confirm, {"web": "web", "end": END}
    )
    g.add_edge("web", "compose_mixed")
    g.add_edge("compose_mixed", END)
    return g.compile()
