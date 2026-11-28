"""manual 子图：知识库问答主流程（一期，无 clarify）。

rewrite → rag → gate → compose_kb（库内足够）
                    → compose_partial → interrupt 联网确认 → web → compose_mixed

车型过滤由 car-rag 的 query_filter 从 query 文本正则提取；无车型词问题走全库检索，
二期由 clarify 追问车型（见 SDD 3.3）。
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from src.graph.contracts import empty_rag_result, empty_web_result
from src.graph.state import AgentState
from src.llm import chat_completion


async def _resolve_coref(text: str, history: list) -> str:
    """用 LLM 消解指代，输出自包含问题。"""
    hist = "\n".join(
        f"{m.get('role')}: {m.get('content')}" for m in history[-6:] if isinstance(m, dict)
    )
    prompt = f"""结合对话历史，把用户当前输入里的指代词（那个/它/这个等）替换成具体对象，输出一个自包含的问题。没有指代就原样输出。

对话历史：
{hist}

当前输入：{text}

只输出改写后的问题。"""
    answer = await chat_completion([{"role": "user", "content": prompt}], temperature=0)
    return answer.strip()


async def rewrite(state: AgentState) -> dict:
    """消解指代，输出自包含问题。"""
    text = (state.get("raw_input") or "").strip()
    history = state.get("messages") or []
    resolved = await _resolve_coref(text, history) if history else text # 解析核心
    return {"rewrite_query": resolved}


async def rag_tool(state: AgentState) -> dict:
    """调 car-rag，只写 rag_result。"""
    from src.tools import rag_client

    question = (state.get("rewrite_query") or state.get("raw_input") or "")[:200]
    result = await rag_client.ask(question, state["run_id"])
    return {"rag_result": result}


def gate(state: AgentState) -> dict:
    """库内未命中（sources 为空）→ HITL；命中则直接作答。"""
    rag = state.get("rag_result") or empty_rag_result()
    return {"await_web_confirm": not bool(rag.get("sources"))}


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
    }


def compose_partial(state: AgentState) -> dict:
    """库内空：写占位答案，交由 await_confirm 中断确认是否联网。"""
    return {"answer": "库内暂无相关内容。", "await_web_confirm": True}


def await_confirm(state: AgentState) -> dict:
    """中断等用户确认是否联网；resume 值是 bool（同意联网=True）。

    子图内部 state 不会在 interrupt 时同步到主图，因此把占位答案放进
    interrupt payload，由调用方取出返回给前端。
    """
    agree = interrupt({
        "type": "web_confirm",
        "answer": state.get("answer") or "",
    })
    return {"agree_web": bool(agree), "await_web_confirm": False}


async def web_tool(state: AgentState) -> dict:
    """直接用消解后的完整问题联网搜。"""
    from src.tools import web_search

    query = state.get("rewrite_query") or state.get("raw_input") or ""
    result = await web_search.search(query)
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
        f"- {it.get('title')} {it.get('url') or ''}".strip()
        for it in (web.get("items") or [])
    )
    prompt = f"""基于知识库答案与网络检索，回答用户问题。网络内容必须单独成段并标注「以下来自网络检索」，不得写成手册规定。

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
    g.add_node("rag", rag_tool)
    g.add_node("gate", gate)
    g.add_node("compose_kb", compose_kb)
    g.add_node("compose_partial", compose_partial)
    g.add_node("await_confirm", await_confirm)
    g.add_node("web", web_tool)
    g.add_node("compose_mixed", compose_mixed)

    g.add_edge(START, "rewrite")
    g.add_edge("rewrite", "rag")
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
