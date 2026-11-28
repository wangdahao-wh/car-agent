"""主图：incident 边挂 build_incident_subgraph()。一～三期不引入 research。"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from src.graph.nodes.chat import chat
from src.graph.nodes.incident import build_incident_subgraph
from src.graph.nodes.manual import build_manual_subgraph
from src.graph.nodes.route import route
from src.graph.nodes.search import search
from src.graph.nodes.session import session
from src.graph.router import assert_intent
from src.graph.state import AgentState

# intent → 主图节点名；assert_intent 保证 intent 合法，此处必然命中
_DISPATCH = {
    "incident": "incident",
    "manual": "manual",
    "chat": "chat",
    "search": "search",
    "session": "session",
}


def _dispatch(state: AgentState) -> str:
    return _DISPATCH[assert_intent(state.get("intent") or "")]


def finish(state: AgentState) -> dict:
    """公共终止边界，不修改状态。"""
    return {}


def build_graph(checkpointer=None):
    g = StateGraph(AgentState)
    g.add_node("route", route)
    g.add_node("incident", build_incident_subgraph())
    g.add_node("manual", build_manual_subgraph())
    g.add_node("chat", chat)
    g.add_node("search", search)
    g.add_node("session", session)
    g.add_node("finish", finish)
    g.add_edge(START, "route")
    g.add_conditional_edges(
        "route",
        _dispatch,
        {
            "incident": "incident",
            "manual": "manual",
            "chat": "chat",
            "search": "search",
            "session": "session",
        },
    )
    g.add_edge("incident", "finish")
    g.add_edge("manual", "finish")
    g.add_edge("chat", "finish")
    g.add_edge("search", "finish")
    g.add_edge("session", "finish")
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)
