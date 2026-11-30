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

class Vehicle(TypedDict):
    brand: str
    model: str
    year: NotRequired[str | None]


class Coverage(TypedDict):
    found: list[Vehicle]
    missing: list[Vehicle]


class KbSource(TypedDict, total=False):
    page: int | None
    chapter: str
    section: str
    text: str
    brand: str
    model: str
    doc_type: str
    score: float | None
    is_table: bool


class RagResult(TypedDict):
    answer: str
    sources: list[KbSource]
    grounded: bool
    coverage: Coverage
    error: NotRequired[str | None]


class RetrieveResult(TypedDict):
    sources: list[KbSource]
    vehicle_options: list[Vehicle]


class WebItem(TypedDict, total=False):
    title: str
    url: str
    snippet: str


class WebResult(TypedDict):
    query: str
    items: list[WebItem]
    error: NotRequired[str | None]


class IncidentBrief(TypedDict):
    """事件简报：结构化的症状线索"""
    symptom: Symptom                        # 症状类型：lamp/noise/burn_smell/leak/other
    lamp_color: LampColor | None            # 灯色：red/yellow/other
    flashing: bool | None                    # 是否闪烁：True/False/None
    location: str | None                    # 位置："发动机"/"变速箱"/"底盘"...
    can_drive_asked: bool                   # 用户是否询问能否继续驾驶
    user_severity: UserSeverity | None      # 用户描述的严重程度


class SafetyVerdict(TypedDict): # 安全结论
    level: SafetyLevel
    reason: str
    manual_level: ManualLevel
    web_tightened: bool # 网络收紧


class AnswerSource(TypedDict, total=False):
    origin: SourceOrigin
    title: str
    url: str | None
    page: int | None
    chapter: str | None
    section: str | None
    brand: str
    model: str
    doc_type: str
    text: str


def empty_rag_result(*, grounded: bool = False, error: str | None = None) -> RagResult:
    result: RagResult = {
        "answer": "",
        "sources": [],
        "grounded": grounded,
        "coverage": {"found": [], "missing": []},
    }
    if error:
        result["error"] = error
    return result


def empty_web_result(*, query: str = "", error: str | None = None) -> WebResult:
    result: WebResult = {"query": query, "items": []}
    if error:
        result["error"] = error
    return result
