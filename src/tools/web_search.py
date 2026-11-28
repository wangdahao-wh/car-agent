"""DuckDuckGo 异步搜索；同步网络调用放入有超时的独立线程。"""

from __future__ import annotations

import asyncio
import logging

from src.graph.contracts import WebResult, empty_web_result

logger = logging.getLogger(__name__)


def _search_sync(query: str, max_results: int) -> WebResult:
    try:
        from ddgs import DDGS

        with DDGS(timeout=10) as ddgs:
            raw = list(ddgs.text(query, max_results=max_results))
    except Exception as exc:  # 搜索引擎失败是协议里的指定信封
        return empty_web_result(query=query, error=str(exc))

    items = [
        {
            "title": row.get("title") or "",
            "url": row.get("href") or row.get("url") or "",
            "snippet": row.get("body") or row.get("snippet") or "",
        }
        for row in raw
    ]
    return {"query": query, "items": items}


async def search(query: str, max_results: int = 5) -> WebResult:
    q = (query or "").strip()
    if not q:
        return empty_web_result(query="", error="empty_query")

    logger.info("web search started query=%s", q)
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_search_sync, q, max_results),
            timeout=15.0,
        )
    except TimeoutError:
        logger.warning("web search timeout; late result discarded query=%s", q)
        return empty_web_result(query=q, error="search_timeout")
    except asyncio.CancelledError:
        logger.info("web search cancelled; late result discarded query=%s", q)
        raise
