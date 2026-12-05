"""异步调用 car-rag，取消时通过独立连接显式通知下游停止。"""

from __future__ import annotations

import asyncio
import logging

from langsmith import traceable

from src.graph.contracts import RagResult, RetrieveResult, Vehicle, empty_rag_result
from src.tools import rag_mcp
logger = logging.getLogger(__name__)


class RagUnavailable(Exception):
    """知识库不可用。调用方应返回 503，不得改走联网。"""

async def _call(name: str, arguments: dict, run_id: str) -> dict:
    try:
        return await rag_mcp.call(name, arguments)
    except asyncio.CancelledError:
        # 本地任务取消后，通知 car-rag 停止同一个 run_id
        await notify_stop(run_id)
        raise
    except rag_mcp.McpUnavailable as exc:
        raise RagUnavailable(str(exc)) from exc


@traceable(run_type="tool", name="car_rag_ask")
async def ask(
    question: str,
    run_id: str,
    vehicle: Vehicle | None = None,
    required_doc_types: list[str] | None = None,
) -> RagResult:
    data = await _call(
        "ask",
        {
            "question": question[:200],
            "run_id": run_id,
            "vehicle": vehicle,
            "required_doc_types": required_doc_types or [],
        },
        run_id,
    )

    return {
        "answer": data.get("answer") or "",
        "sources": data.get("sources") or [],
        "grounded": bool(data["grounded"]),
        "coverage": data["coverage"] or {"found": [], "missing": []},
    }


@traceable(run_type="tool", name="car_rag_retrieve")
async def retrieve(question: str, run_id: str) -> RetrieveResult:
    """只检索不生成，用于车型歧义探测。"""
    return await _call(
        "retrieve",
        {
            "question": question[:200],
            "run_id": run_id,
            "top_k": 5,
        },
        run_id,
    )

async def notify_stop(run_id: str) -> None:
    """停止通知有界，通知失败不影响本地取消。"""
    try:
        await rag_mcp.call("stop", {"run_id": run_id}, timeout=5.0)
    except rag_mcp.McpUnavailable as exc:
        logger.warning("rag mcp stop failed run_id=%s error=%s", run_id, exc)

async def health() -> bool:
    """真实存活探测（ping car-rag MCP）。"""
    return await rag_mcp.probe()
