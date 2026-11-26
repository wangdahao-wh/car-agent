"""car-agent HTTP 层：会话 CRUD + /chat + 静态前端挂载。

接口契约见 SDD 6.1-6.5。消息本体由 LangGraph checkpoint（graph.sqlite）
托管，会话元数据在 sessions.sqlite（见 src/memory/sessions.py）。
"""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from langgraph.types import Command
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(ROOT / ".env")

from src.graph.graph import build_graph
from src.memory import sessions

STATIC_DIR = ROOT / "static"
DATA_DIR = ROOT / "data"

# 全局图实例：启动时用 SqliteSaver 构建，请求时复用
graph = None
# checkpointer 底层的 sqlite3 连接，关闭阶段统一释放
checkpointer_conn: sqlite3.Connection | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global graph, checkpointer_conn
    from langgraph.checkpoint.sqlite import SqliteSaver

    sessions.init_db()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    checkpointer_conn = sqlite3.connect(
        str(DATA_DIR / "graph.sqlite"), check_same_thread=False
    )
    graph = build_graph(checkpointer=SqliteSaver(checkpointer_conn))
    yield
    if checkpointer_conn is not None:
        checkpointer_conn.close()
        checkpointer_conn = None


app = FastAPI(
    title="car-agent 车主助手",
    version="1.0",
    lifespan=lifespan,
)


class ChatRequest(BaseModel):
    session_id: str | None = None
    message: str | None = None
    web_confirm: bool | None = None


def _config(session_id: str) -> dict:
    return {"configurable": {"thread_id": session_id}}


def _load_messages(session_id: str) -> list:
    snapshot = graph.get_state(_config(session_id))
    values = snapshot.values or {}
    return list(values.get("messages") or [])


def _result_payload(session_id: str, title: str, result: dict) -> dict:
    """把图返回的 state 转成 /chat 响应体。"""
    return {
        "session_id": session_id,
        "title": title,
        "intent": result.get("intent") or "",
        "answer": result.get("answer") or "",
        "sources": result.get("sources") or [],
        "await_web_confirm": bool(result.get("await_web_confirm")),
    }


def _interrupt_payload(result: dict) -> dict | None:
    """从 invoke 结果提取 interrupt payload；无中断返回 None。"""
    interrupts = result.get("__interrupt__")
    if not interrupts:
        return None
    return interrupts[0].value


def _require_graph() -> None:
    """服务未就绪时抛 503；图实例是全局单例，就绪则直接返回。"""
    if graph is None:
        raise HTTPException(status_code=503, detail="服务正在启动")


def _ensure_session(session_id: str | None, title_hint: str) -> tuple[str, str]:
    """确保会话元数据存在。新会话用首条消息截断作标题并建行；旧会话只刷新 updated_at。

    返回 (session_id, title)。
    """
    session_id = session_id or uuid.uuid4().hex
    existing = sessions.get_session(session_id)
    if existing is None:
        title = title_hint[:20]
        sessions.create_session(session_id, title)
    else:
        title = existing["title"]
        sessions.touch(session_id)
    return session_id, title


def _append_assistant(session_id: str, config: dict, result: dict) -> None:
    """把图产出的最终 assistant 回复写回 checkpoint，作为后续轮次的历史。

    图节点只读 raw_input、不写 messages，因此 user/assistant 消息都靠 api 层落库。
    """
    current = _load_messages(session_id)
    assistant_msg = {
        "role": "assistant",
        "content": result.get("answer") or "",
        "sources": result.get("sources") or [],
    }
    graph.update_state(config, {"messages": current + [assistant_msg]})


def _handle_resume(session_id: str | None, web_confirm: bool) -> dict:
    """HITL 续跑：resume 上次中断（不重新 route），落 assistant 后返回结果。"""
    if not session_id:
        raise HTTPException(status_code=400, detail="resume 需要 session_id")
    config = _config(session_id)
    result = graph.invoke(Command(resume=web_confirm), config)
    _append_assistant(session_id, config, result)
    sessions.touch(session_id)
    title = (sessions.get_session(session_id) or {}).get("title", "")
    return _result_payload(session_id, title, result)


def _handle_chat(session_id: str | None, message: str) -> dict:
    """正常提问：确保会话 → 追加用户消息 → 跑图。

    中断（等联网确认）时不落 assistant，只返回中间答案；正常完成才落 assistant。
    """
    session_id, title = _ensure_session(session_id, message)
    config = _config(session_id)

    history = _load_messages(session_id)
    user_msg = {"role": "user", "content": message}
    result = graph.invoke(
        {"session_id": session_id, "raw_input": message, "messages": history + [user_msg]},
        config,
    )

    # 中断等待联网：从 interrupt payload 取中间答案，不写 assistant
    payload = _interrupt_payload(result)
    if payload is not None:
        return {
            "session_id": session_id,
            "title": title,
            "intent": result.get("intent") or "",
            "answer": payload.get("answer") or "",
            "sources": [],
            "await_web_confirm": True,
        }

    # session 是控制指令：messages 已在节点内处理，确认/引导回答不写历史
    if result.get("intent") == "session":
        return _result_payload(session_id, title, result)

    _append_assistant(session_id, config, result)
    return _result_payload(session_id, title, result)


@app.post("/chat")
def chat(req: ChatRequest) -> dict:
    """入口：分流 HITL 续跑与正常提问，具体逻辑在各自 handle 函数。"""
    _require_graph()

    # HITL resume：带 web_confirm 时续上次中断，不重新 route
    if req.web_confirm is not None:
        return _handle_resume(req.session_id, req.web_confirm)

    message = (req.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="message 不能为空")

    return _handle_chat(req.session_id, message)


@app.get("/sessions")
def list_sessions() -> list[dict]:
    return sessions.list_sessions()


@app.get("/sessions/{session_id}")
def get_session(session_id: str) -> dict:
    meta = sessions.get_session(session_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {
        "id": meta["id"],
        "title": meta["title"],
        "messages": _load_messages(session_id),
        "await_web_confirm": False,
    }


@app.delete("/sessions/{session_id}", status_code=204)
def delete_session(session_id: str) -> None:
    if sessions.get_session(session_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    graph.checkpointer.delete_thread(session_id)
    sessions.delete_session(session_id)


@app.get("/health")
def health() -> dict:
    from src.tools import rag_client

    return {"status": "ok", "rag": "ok" if rag_client.health() else "down"}


# 静态前端（index.html）挂在根路径，API 路由优先匹配
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
