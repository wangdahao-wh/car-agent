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
from src.prompts import classify_turn_prompt, extract_vehicle_prompt

# incident 规则未命中时由 LLM 分类；LLM 仍可识别规则未覆盖的 incident
INTENT_OPTIONS = ("session", "chat", "manual", "search", "incident")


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
    prompt = classify_turn_prompt(text, history_text)
    data = await chat_completion_json(prompt, temperature=0)
    intent = data.get("intent")
    if intent not in INTENT_OPTIONS:
        raise ValueError(f"LLM 返回非法意图: {intent!r}")
    return intent, _parse_vehicle(data)


async def extract_vehicle(text: str) -> Vehicle | None:
    """incident 规则已确定意图时，只提取显式车辆主体。"""
    prompt = extract_vehicle_prompt(text)
    data = await chat_completion_json(prompt, temperature=0)
    return _parse_vehicle(data)
