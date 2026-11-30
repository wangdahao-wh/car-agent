"""异步调用 car-rag，取消时通过独立连接显式通知下游停止。"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import httpx
from langsmith import traceable

from src.graph.contracts import RagResult, RetrieveResult, Vehicle, empty_rag_result

RAG_URL = os.getenv("RAG_URL", "http://127.0.0.1:8000")
logger = logging.getLogger(__name__)


class RagUnavailable(Exception):
    """知识库不可用。调用方应返回 503，不得改走联网。"""


async def _post_stop(run_id: str) -> None:
    # 内部服务直连，避免 macOS 系统代理把本机请求转发到代理端口
    async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
        resp = await client.post(
            f"{RAG_URL.rstrip('/')}/ask/stop",
            json={"run_id": run_id},
        )
    if resp.status_code >= 400:
        raise httpx.HTTPError(f"car-rag stop {resp.status_code}")
    logger.info("rag remote stop acknowledged run_id=%s", run_id)


async def _notify_remote_stop(run_id: str) -> None:
    """停止通知必须有界，通知失败也不能改变本地取消语义。"""
    try:
        await asyncio.wait_for(_post_stop(run_id), timeout=3.0)
    except Exception as exc:
        logger.warning("rag remote stop failed run_id=%s error=%s", run_id, exc)


async def _post(path: str, payload: dict[str, Any], run_id: str) -> httpx.Response:
    """调用下游；本地取消时用独立连接通知同一 run_id 停止。"""
    logger.info("rag request started run_id=%s path=%s", run_id, path)
    try:
        async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
            return await client.post(f"{RAG_URL.rstrip('/')}{path}", json=payload)
    except asyncio.CancelledError:
        logger.info("rag request cancelled run_id=%s", run_id)
        await _notify_remote_stop(run_id)
        raise
    except httpx.HTTPError as exc:
        raise RagUnavailable(str(exc)) from exc


@traceable(run_type="tool", name="car_rag_ask")
async def ask(
    question: str,
    run_id: str,
    vehicle: Vehicle | None = None,
    required_doc_types: list[str] | None = None,
) -> RagResult:
    """调用 car-rag /ask，车型与文档类型使用独立结构字段。"""
    payload: dict[str, Any] = {
        "question": question[:200],
        "run_id": run_id,
        "vehicle": vehicle,
        "required_doc_types": required_doc_types or [],
    }
    resp = await _post("/ask", payload, run_id)
    if resp.status_code >= 500:
        raise RagUnavailable(f"car-rag {resp.status_code}")
    if resp.status_code >= 400:
        return empty_rag_result(grounded=False, error=f"ask {resp.status_code}")

    data = resp.json()
    return {
        "answer": data.get("answer") or "",
        "sources": data.get("sources") or [],
        "grounded": bool(data["grounded"]),
        "coverage": data["coverage"],
    }


@traceable(run_type="tool", name="car_rag_retrieve")
async def retrieve(question: str, run_id: str) -> RetrieveResult:
    """只检索不生成，用于车型歧义探测。"""
    payload = {"question": question[:200], "run_id": run_id, "top_k": 5}
    resp = await _post("/retrieve", payload, run_id)
    if resp.status_code >= 400:
        raise RagUnavailable(f"car-rag retrieve {resp.status_code}")
    return resp.json()


def health() -> bool:
    try:
        with httpx.Client(timeout=3.0, trust_env=False) as client:
            resp = client.get(f"{RAG_URL.rstrip('/')}/health")
        return resp.status_code == 200
    except httpx.HTTPError:
        return False
