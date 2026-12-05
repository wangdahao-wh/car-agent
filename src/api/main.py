"""car-agent HTTP 层：会话 CRUD、运行停止和静态前端。"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(ROOT / ".env")

from src.api.run_manager import RunManager
from src.graph.graph import build_graph
from src.memory import sessions
from src.tools import rag_mcp
from src.api.errors import register_error_handlers
from src.logging_setup import RequestIDMiddleware, setup_logging

STATIC_DIR = ROOT / "static"
DATA_DIR = ROOT / "data"
logger = logging.getLogger(__name__)

graph = None
run_manager: RunManager | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global graph, run_manager
    if not os.getenv("TAVILY_API_KEY"):
        raise RuntimeError("缺少 TAVILY_API_KEY：联网搜索依赖 Tavily，请在 .env 中配置")

    # 启动容错：car-rag 暂不可用时不阻断 Agent 启动；首个请求会懒重连
    try:
        await rag_mcp.connect()
    except rag_mcp.McpUnavailable as exc:
        logger.warning("car-rag 暂不可用，启动继续（请求时自动重连）: %s", exc)

    sessions.init_db()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(DATA_DIR / "graph.sqlite")) as saver:
        graph = build_graph(checkpointer=saver)
        run_manager = RunManager(graph)
        try:
            yield
        finally:
            await run_manager.shutdown()
            await rag_mcp.close()
            run_manager = None
            graph = None


app = FastAPI(
    title="car-agent 车主助手",
    version="1.0",
    lifespan=lifespan,
)

register_error_handlers(app)
setup_logging()
app.add_middleware(RequestIDMiddleware)


class ChatRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=64)
    run_id: str = Field(..., min_length=1, max_length=64)
    message: str | None = None
    web_confirm: bool | None = None
    clarify_answer: str | None = Field(default=None, max_length=100)


class StopChatRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=64)
    run_id: str = Field(..., min_length=1, max_length=64)


def _manager() -> RunManager:
    if run_manager is None:
        raise HTTPException(status_code=503, detail="服务正在启动")
    return run_manager


@app.post("/chat")
async def chat(req: ChatRequest) -> dict:
    manager = _manager()
    if req.web_confirm is not None or req.clarify_answer is not None:
        record = await manager.resume(
            req.session_id,
            req.run_id,
            web_confirm=req.web_confirm,
            clarify_answer=req.clarify_answer,
        )
    else:
        message = (req.message or "").strip()
        if not message:
            raise HTTPException(status_code=400, detail="message 不能为空")
        record = await manager.start(req.session_id, req.run_id, message)

    # 浏览器断开只取消当前等待，不取消独立 worker；显式 stop 才取消任务。
    return await asyncio.shield(record.task)


@app.post("/chat/stop")
async def stop_chat(req: StopChatRequest) -> dict:
    return await _manager().stop(req.session_id, req.run_id)


@app.get("/sessions")
def list_sessions() -> list[dict]:
    return sessions.list_sessions()


@app.get("/sessions/{session_id}")
async def get_session(session_id: str) -> dict:
    return await _manager().get_session(session_id)


@app.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: str) -> None:
    await _manager().delete(session_id)


@app.get("/health")
async def health() -> dict:
    from src.tools import rag_client

    ok = await rag_client.health()
    return {"status": "ok", "rag": "ok" if ok else "down"}


app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
