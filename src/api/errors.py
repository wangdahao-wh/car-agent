"""car-agent 错误处理：下游 RAG 不可用 → 503（而非裸 500）。

RagUnavailable 由节点/worker 抛出（不吞异常），最终冒泡到 /chat 路由；
在这里统一转成 503，语义正确（下游依赖不可用）。
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.tools.rag_client import RagUnavailable
from src.tools.rag_mcp import McpUnavailable

logger = logging.getLogger(__name__)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RagUnavailable)
    async def _rag_unavailable(request: Request, exc: RagUnavailable) -> JSONResponse:
        logger.warning("rag unavailable path=%s error=%s", request.url.path, exc)
        return JSONResponse({"detail": "知识库暂不可用，请稍后再试"}, status_code=503)

    @app.exception_handler(McpUnavailable)
    async def _mcp_unavailable(request: Request, exc: McpUnavailable) -> JSONResponse:
        logger.warning("mcp unavailable path=%s error=%s", request.url.path, exc)
        return JSONResponse({"detail": "知识库暂不可用，请稍后再试"}, status_code=503)
