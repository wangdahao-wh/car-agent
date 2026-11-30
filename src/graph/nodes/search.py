"""search 节点：用户显式要求联网搜索，不查库、不确认，直接联网并整理。"""

from __future__ import annotations

from src.graph.router import vehicle_label
from src.graph.state import AgentState
from src.llm import chat_completion


async def search(state: AgentState) -> dict:
    """直接联网搜索并整理，返回 sources(origin=web)。"""
    from src.tools import web_search

    query = (state.get("raw_input") or "").strip()
    vehicle = state.get("effective_vehicle")
    search_query = (
        f"{vehicle_label(vehicle)} {query}"
        if vehicle and not state.get("explicit_vehicle")
        else query
    )
    result = await web_search.search(search_query)
    items = result.get("items") or []

    if not items:
        err = result.get("error")
        answer = f"联网搜索失败（{err}）。" if err else "未检索到相关结果。"
        return {"answer": answer, "sources": [], "await_web_confirm": False}

    snippets = "\n".join(
        f"- {it.get('title') or ''} {it.get('url') or ''}\n  {it.get('snippet') or ''}"
        for it in items
    )
    prompt = f"""用户要求联网搜索。请基于以下检索结果简洁回答，内容必须来自检索结果，不得编造，并保留来源链接。

用户问题：{query}

【检索结果】
{snippets}"""
    answer = (
        await chat_completion([{"role": "user", "content": prompt}], temperature=0.3)
    ).strip()

    sources = [
        {
            "origin": "web",
            "title": it.get("title") or "",
            "url": it.get("url"),
            "page": None,
            "chapter": None,
            "section": None,
        }
        for it in items
    ]
    return {"answer": answer, "sources": sources, "await_web_confirm": False}
