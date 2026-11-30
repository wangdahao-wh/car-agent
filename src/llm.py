"""DeepSeek OpenAI 兼容客户端。

与 car-rag generate.py 保持同一 Key 语义（DEEPSEEK_API_KEY + deepseek-chat），
避免 car-agent 与 car-rag 各维护一套模型配置。
"""

from __future__ import annotations

import json
import os

from langsmith import traceable
from openai import AsyncOpenAI

from src.graph.contracts import Vehicle
from src.graph.router import VEHICLE_CATALOG, catalog_line

# incident 规则未命中时由 LLM 分类；LLM 仍可识别规则未覆盖的 incident
INTENT_OPTIONS = ("session", "chat", "manual", "search", "incident")

# 库内车型清单：让 LLM 归一化品牌车型，库外判断仍由代码完成
_CATALOG_TEXT = "\n".join(catalog_line(spec) for spec in VEHICLE_CATALOG)

_VEHICLE_RULES = f"""库内车型（brand/model）：
{_CATALOG_TEXT}

vehicle 规则：
- 只有本句明确说出品牌或车型才填写，库外品牌同样要填
- 库内品牌车型请归一化成上面清单的写法
- 只提品牌没提车型时 model 为空字符串
- 「我的车」「这辆车」「它」等指代返回 null
- 同时提到多个车型返回 null"""


def _client() -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=os.getenv("DEEPSEEK_API_KEY"),
        base_url="https://api.deepseek.com",
        timeout=30.0,
    )


@traceable(run_type="llm", name="deepseek_chat_completion")
async def chat_completion(messages: list[dict], temperature: float = 0.3) -> str:
    """单轮异步补全，返回回复文本。"""
    async with _client() as client:
        resp = await client.chat.completions.create(
            model="deepseek-chat",
            temperature=temperature,
            messages=messages,
        )
    return resp.choices[0].message.content or ""


@traceable(run_type="llm", name="deepseek_chat_completion_json")
async def chat_completion_json(prompt: str, temperature: float = 0.3) -> dict:
    """单轮异步补全并解析 JSON 对象。"""
    async with _client() as client:
        resp = await client.chat.completions.create(
            model="deepseek-chat",
            temperature=temperature,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": prompt}],
        )
    return json.loads(resp.choices[0].message.content or "{}")


def _parse_vehicle(data: dict) -> Vehicle | None:
    """只接受带品牌的车辆主体，其余一律视为未提及。"""
    raw = data.get("vehicle")
    if not isinstance(raw, dict):
        return None
    brand = str(raw.get("brand") or "").strip()
    if not brand:
        return None
    return {"brand": brand, "model": str(raw.get("model") or "").strip()}


async def classify_turn(
    text: str, history: list | None = None
) -> tuple[str, Vehicle | None]:
    """一次调用返回意图和显式车辆主体。"""
    history_text = "\n".join(
        f"{m.get('role')}: {m.get('content')}"
        for m in (history or [])[-4:]
        if isinstance(m, dict)
    )
    prompt = f"""判断下面用户输入的意图和显式车辆主体，只输出 JSON：
{{"intent": "类别", "vehicle": null 或 {{"brand": "品牌", "model": "车型"}}}}
- session：仅指会话管理操作（新建/删除/切换/清空会话）
- chat：闲聊、与汽车无关的通用知识，或关于本对话上文/历史的问题（如「我刚才问了什么」「你上面说了什么」）
- manual：汽车/用车知识问答（手册、配置、操作、参数、对比等）；承接上文的省略追问也属于 manual
- search：明确要求联网搜索
- incident：车辆已经出现异常或故障后的处置与安全判断，例如故障灯亮或闪烁、异响、焦味、漏液、无法行驶，以及询问还能否继续驾驶、是否需要停车。转向灯位置、大灯亮度调节、胎压查看等正常操作问题属于 manual，不属于 incident

{_VEHICLE_RULES}

最近对话（可能为空）：
{history_text or '（无）'}

当前输入：{text}"""
    data = await chat_completion_json(prompt, temperature=0)
    intent = data.get("intent")
    if intent not in INTENT_OPTIONS:
        raise ValueError(f"LLM 返回非法意图: {intent!r}")
    return intent, _parse_vehicle(data)


async def extract_vehicle(text: str) -> Vehicle | None:
    """incident 规则已确定意图时，只提取显式车辆主体。"""
    prompt = f"""提取用户这句话里明确提到的车辆主体，只输出 JSON：
{{"vehicle": null 或 {{"brand": "品牌", "model": "车型"}}}}

{_VEHICLE_RULES}

当前输入：{text}"""
    data = await chat_completion_json(prompt, temperature=0)
    return _parse_vehicle(data)
