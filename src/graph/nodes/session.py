"""session 节点：会话管理指令（清空/新建/删除），不查库不联网。"""

from __future__ import annotations

from src.graph.state import AgentState


def session(state: AgentState) -> dict:
    """识别会话管理操作。清空对话直接清空历史；新建/删除引导用前端按钮。"""
    text = (state.get("raw_input") or "").strip()

    if any(k in text for k in ("清空", "重置", "重新开始")):
        # 清空当前会话历史：messages 置空，确认回复本身也不进历史
        return {
            "answer": "已清空当前对话，我们可以重新开始。",
            "messages": [],
            "await_web_confirm": False,
        }

    if any(k in text for k in ("新建", "新会话", "新对话", "开启")):
        return {
            "answer": "请点击左上角「开启新会话」按钮，或直接开始新话题。",
            "await_web_confirm": False,
        }

    if any(k in text for k in ("删除", "移除")):
        return {
            "answer": "删除会话请使用左侧会话列表的删除按钮。",
            "await_web_confirm": False,
        }

    return {
        "answer": "会话管理请使用左侧按钮操作。",
        "await_web_confirm": False,
    }
