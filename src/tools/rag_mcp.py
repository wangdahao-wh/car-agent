"""car-rag MCP 客户端：进程内长连接 + 断线重连 + 退避重试 + 熔断。"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from src.tools.mcp_resilience import CircuitBreaker, CircuitOpenError, backoff_delay

logger = logging.getLogger(__name__)

RAG_MCP_URL = os.getenv("RAG_MCP_URL", "http://127.0.0.1:8000/mcp/")
RAG_MCP_TOKEN = os.getenv("RAG_MCP_TOKEN", "").strip()

_stack: AsyncExitStack | None = None
_session: ClientSession | None = None
_http_client: httpx2.AsyncClient | None = None
_connect_lock = asyncio.Lock()
_breaker = CircuitBreaker()


class McpUnavailable(Exception):
    """MCP 通道不可用或调用失败"""


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {RAG_MCP_TOKEN}"} if RAG_MCP_TOKEN else {}


async def connect() -> None:
    """建立长连接，并校验 car-rag 工具契约。"""
    global _stack, _session, _http_client

    _stack = AsyncExitStack()
    try:
        # streamable_http_client 不接受 headers=，需传入预配置的 httpx2 客户端；
        # read=None 避免流式/长任务被 HTTP 读超时切断，超时交给每次 call 的 wait_for。
        _http_client = httpx2.AsyncClient(
            headers=_auth_headers(),
            timeout=httpx2.Timeout(10.0, read=None),
        )
        read, write = await _stack.enter_async_context(
            streamable_http_client(RAG_MCP_URL, http_client=_http_client)
        )
        _session = await _stack.enter_async_context(ClientSession(read, write))
        await asyncio.wait_for(_session.initialize(), timeout=15.0)

        result = await asyncio.wait_for(_session.list_tools(), timeout=10.0)
        names = {tool.name for tool in result.tools}
        required = {"ask", "retrieve", "stop"}
        missing = required - names
        if missing:
            raise McpUnavailable(f"car-rag 缺少 MCP 工具，{sorted(missing)}")
        logger.info("rag mcp connected tools=%s", sorted(names))
    except Exception as exc:
        await close()
        raise McpUnavailable(f"连接 {RAG_MCP_URL} 失败 {exc}") from exc


async def close() -> None:
    """关闭 MCP 会话和 HTTP 连接（容忍已损坏的会话）。"""
    global _stack, _session, _http_client

    if _stack is not None:
        try:
            # 🔥 关键：调用 aclose() 清理栈中所有资源
            await _stack.aclose()
            # 这会按逆序调用：
            # 1. ClientSession.__aexit__()
            # 2. streamable_http_client.__aexit__()
        except Exception:
            logger.debug("close stack error", exc_info=True)
    if _http_client is not None:
        try:
            await _http_client.aclose()
        except Exception:
            logger.debug("close http client error", exc_info=True)
    _stack = None
    _session = None
    _http_client = None


async def _ensure_connected() -> None:
    """会话缺失时单飞重连。"""
    if _session is not None:
        return
    async with _connect_lock:
        if _session is not None:
            return
        logger.warning("rag mcp (re)connecting url=%s", RAG_MCP_URL)
        await close()
        await connect()


def connected() -> bool:
    return _session is not None

# probe 探测
async def probe(timeout: float = 2.0) -> bool:
    """真实存活探测：发送 MCP ping（比 connected() 更可信）。"""
    if _session is None:
        return False
    try:
        await asyncio.wait_for(_session.send_ping(), timeout=timeout)
        return True
    except Exception:
        return False


async def call(name: str, arguments: dict, timeout: float = 120.0, retries: int = 2) -> dict:
    """调用 MCP 工具：断线自动重连、传输错误退避重试、熔断快速失败。

    - 超时、工具级错误（is_error，含 forbidden/run stopped）不重试。
    - ask 的重试依赖服务端「同 run_id + 同 owner 幂等 join」，不会重复执行。
    """
    global _session

    try:
        await _breaker.before_call()
    except CircuitOpenError as exc:
        raise McpUnavailable(f"MCP 熔断中：{exc}") from exc

    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            await _ensure_connected()
        except McpUnavailable as exc:
            last_exc = exc
            await _breaker.record_failure()
            if attempt < retries:
                await asyncio.sleep(backoff_delay(attempt))
                continue
            raise

        try:
            result = await asyncio.wait_for(_session.call_tool(name, arguments), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise McpUnavailable(f"MCP {name} 调用超时") from exc
        except Exception as exc:
            # 传输层异常：丢弃损坏会话以便下次重连，计一次失败并退避重试
            _session = None
            last_exc = exc
            await _breaker.record_failure()
            if attempt < retries:
                delay = backoff_delay(attempt)
                logger.warning("rag mcp %s transport error, retry in %.1fs: %s", name, delay, exc)
                await asyncio.sleep(delay)
                continue
            raise McpUnavailable(f"MCP {name} 传输失败: {exc}") from exc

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
        await _breaker.record_success()
        return data

    raise McpUnavailable(f"MCP {name} 调用失败") from last_exc
