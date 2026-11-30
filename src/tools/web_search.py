"""基于 Tavily 的异步联网搜索，结果统一封装为协议约定信封。"""

from __future__ import annotations

import asyncio
import logging
import os

from langsmith import traceable
from tavily import AsyncTavilyClient

from src.graph.contracts import WebResult, empty_web_result

logger = logging.getLogger(__name__)

# Tavily 单次请求超时；外层 wait_for 再兜住整体耗时
_REQUEST_TIMEOUT = 10.0
_TOTAL_TIMEOUT = 15.0


async def _search(query: str, max_results: int) -> WebResult:
    client = AsyncTavilyClient(api_key=os.getenv("TAVILY_API_KEY"))
    resp = await client.search(
        query=query,
        search_depth="basic",
        max_results=max_results,
        timeout=_REQUEST_TIMEOUT,
    )
    items = [
        {
            "title": row.get("title") or "",
            "url": row.get("url") or "",
            "snippet": row.get("content") or "",
        }
        for row in resp.get("results") or []
    ]
    return {"query": query, "items": items}


@traceable(run_type="tool", name="web_search")
async def search(query: str, max_results: int = 5) -> WebResult:
    q = (query or "").strip()
    if not q:
        return empty_web_result(query="", error="empty_query")

    logger.info("web search started query=%s", q)
    try:
        return await asyncio.wait_for(_search(q, max_results), timeout=_TOTAL_TIMEOUT)
    except TimeoutError:
        logger.warning("web search timeout query=%s", q)
        return empty_web_result(query=q, error="search_timeout")
    except asyncio.CancelledError:
        logger.info("web search cancelled query=%s", q)
        raise
    except Exception as exc:  # 搜索失败走协议里的 error 信封，不中断问答
        logger.warning("web search failed query=%s error=%s", q, exc)
        return empty_web_result(query=q, error=str(exc))
