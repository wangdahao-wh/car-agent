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


def build_graph(checkpointer=None):
    g = StateGraph(AgentState)
    g.add_node("route", route)
    g.add_node("incident", build_incident_subgraph())
    g.add_node("manual", build_manual_subgraph())
    g.add_node("chat", chat)
    g.add_node("search", search)
    g.add_node("session", session)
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
    g.add_edge("incident", END)
    g.add_edge("manual", END)
    g.add_edge("chat", END)
    g.add_edge("search", END)
    g.add_edge("session", END)
    return g.compile(checkpointer=checkpointer)
