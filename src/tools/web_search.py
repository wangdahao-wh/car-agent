"""DuckDuckGo 搜索。incident 路径失败时返回空 items + error，不抛给用户。"""

from __future__ import annotations

from src.graph.contracts import WebResult, empty_web_result


def search(query: str, max_results: int = 5) -> WebResult:
    q = (query or "").strip()
    if not q:
        return empty_web_result(query="", error="empty_query")
    try:
        from ddgs import DDGS

        with DDGS() as ddgs:
            raw = list(ddgs.text(q, max_results=max_results))
    except Exception as exc:  # 搜索引擎失败是协议里的指定信封
        return empty_web_result(query=q, error=str(exc))

    items = []
    for row in raw:
        items.append(
            {
                "title": row.get("title") or "",
                "url": row.get("href") or row.get("url") or "",
                "snippet": row.get("body") or row.get("snippet") or "",
            }
        )
    return {"query": q, "items": items}
