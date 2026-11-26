"""调用 car-rag /ask，只传 question，返回 answer/sources/grounded。"""

from __future__ import annotations

import os
from typing import Any

import httpx

from src.graph.contracts import RagResult, empty_rag_result

RAG_URL = os.getenv("RAG_URL", "http://127.0.0.1:8000")


class RagUnavailable(Exception):
    """知识库不可用。调用方应返回 503，不得改走联网。"""


def ask(question: str) -> RagResult:
    """调 car-rag /ask；grounded 由 sources 是否为空决定。"""
    payload: dict[str, Any] = {"question": question[:200]}
    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(f"{RAG_URL.rstrip('/')}/ask", json=payload)
    except httpx.HTTPError as exc:
        raise RagUnavailable(str(exc)) from exc

    if resp.status_code >= 500:
        raise RagUnavailable(f"car-rag {resp.status_code}")
    if resp.status_code >= 400:
        return empty_rag_result(grounded=False, error=f"ask {resp.status_code}")

    data = resp.json()
    sources = data.get("sources") or []
    return {
        "answer": data.get("answer") or "",
        "sources": sources,
        "grounded": bool(sources) if "grounded" not in data else bool(data["grounded"]),
    }


def health() -> bool:
    try:
        with httpx.Client(timeout=3.0) as client:
            resp = client.get(f"{RAG_URL.rstrip('/')}/health")
        return resp.status_code == 200
    except httpx.HTTPError:
        return False
