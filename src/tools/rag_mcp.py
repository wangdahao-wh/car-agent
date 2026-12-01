"""car-rag MCP 客户端：进程内长连接，统一处理超时与错误。"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

logger = logging.getLogger(__name__)

RAG_MCP_URL = os.getenv("RAG_MCP_URL", "http://127.0.0.1:8000/mcp/")

_stack: AsyncExitStack | None = None
_session: ClientSession | None = None

class McpUnavailable(Exception):
    """MCP 通道不可用或调用失败"""

async def connect() -> None:
    """建立长连接，并校验 car-rag 工具契约"""
    global _stack, _session

    _stack = AsyncExitStack()
    try:
        read, write = await _stack.enter_async_context(
            streamable_http_client(RAG_MCP_URL)
        )
        _session = await _stack.enter_async_context(ClientSession(read, write))
        await _session.initialize()

        result = await _session.list_tools()
        names = {tool.name for tool in result.tools}
        required = {"ask", "retrieve", "stop"}
        missing = required - names
        if missing:
            print("缺少工具", sorted(names))
            raise McpUnavailable(f"car-rag 缺少 MCP 工具，{sorted(missing)}")
        logger.info("rag mcp connected tools=%s", sorted(names))
        print("工具", sorted(names))
    except Exception as exc:
        # 连接失败时立即在当前 task 释放已进入的资源，避免异步生成器残留
        await close()
        raise McpUnavailable(f"连接 {RAG_MCP_URL} 失败 {exc}") from exc

async def close() -> None:
    """关闭 MCP 会话和 HTTP 连接。"""
    global _stack, _session

    if _stack is not None:
        await _stack.aclose()
    _stack = None
    _session = None

def connected() -> bool:
    return _session is not None

async def call(name: str, arguments: dict, timeout: float = 120.0) -> dict:
    """调用 MCP 工具并返回结构化结果"""
    if _session is None:
        raise McpUnavailable("MCP 尚未连接")

    try:
        result = await asyncio.wait_for(
            _session.call_tool(name, arguments),
            timeout=timeout
        )
    except TimeoutError as exc:
        raise McpUnavailable(f"MCP {name} 调用超时") from exc

    if result.is_error:
        detail = "; ".join(
            block.text
            for block in result.content
            if getattr(block, "type", "") == "text"
        )
        raise McpUnavailable(f"MCP {name} 调用失败: {detail}")
    data = result.structured_content
    if not isinstance(data, dict):
        raise McpUnavailable(f"MCP {name} 未返回结构化对象")
    return data