"""多 Agent 信封：角色之间只交换这些结构，不互发自然语言。"""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

Intent = Literal["session", "chat", "manual", "search", "incident"]
SafetyLevel = Literal["continue", "check_soon", "stop_now"]
ManualLevel = Literal["continue", "check_soon", "stop_now", "unknown"]
Symptom = Literal["lamp", "noise", "burn_smell", "leak", "other"]  # 症状类型：警示灯/异响/焦味/漏液/其他
LampColor = Literal["red", "yellow", "other"]
UserSeverity = Literal["smoke", "cannot_drive", "strong_odor"]  # 用户描述的严重情况：烟雾/无法行驶/强烈异味
SourceOrigin = Literal["kb", "web"]  # 来源：知识库 knowledge base /网络

class KbSource(TypedDict, total=False):
    page: int | None
    chapter: str
    section: str
    text: str
    brand: str
    model: str
    doc_type: str
    is_table: bool


class RagResult(TypedDict):
    answer: str
    sources: list[KbSource]
    grounded: bool
    error: NotRequired[str | None]


class WebItem(TypedDict, total=False):
    title: str
    url: str
    snippet: str


class WebResult(TypedDict):
    query: str
    items: list[WebItem]
    error: NotRequired[str | None]


class IncidentBrief(TypedDict): # 事件 简报
    symptom: Symptom # 症状
    lamp_color: LampColor | None
    flashing: bool | None
    location: str | None
    can_drive_asked: bool
    user_severity: UserSeverity | None


class SafetyVerdict(TypedDict): # 安全结论
    level: SafetyLevel
    reason: str
    manual_level: ManualLevel # 手动水平
    web_tightened: bool # 网络收紧


class AnswerSource(TypedDict, total=False):
    origin: SourceOrigin
    title: str
    url: str | None
    page: int | None
    chapter: str | None
    section: str | None


def empty_rag_result(*, grounded: bool = False, error: str | None = None) -> RagResult:
    result: RagResult = {
        "answer": "",
        "sources": [],
        "grounded": grounded,
    }
    if error:
        result["error"] = error
    return result


def empty_web_result(*, query: str = "", error: str | None = None) -> WebResult:
    result: WebResult = {"query": query, "items": []}
    if error:
        result["error"] = error
    return result
