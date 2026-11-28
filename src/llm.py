"""DeepSeek OpenAI 兼容客户端。

与 car-rag generate.py 保持同一 Key 语义（DEEPSEEK_API_KEY + deepseek-chat），
避免 car-agent 与 car-rag 各维护一套模型配置。
"""

from __future__ import annotations

import json
import os

from openai import AsyncOpenAI

# LLM 意图分类的四类；incident 由规则前置判断，不经过 LLM
INTENT_OPTIONS = ("session", "chat", "manual", "search")


def _client() -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=os.getenv("DEEPSEEK_API_KEY"),
        base_url="https://api.deepseek.com",
        timeout=30.0,
    )


async def chat_completion(messages: list[dict], temperature: float = 0.3) -> str:
    """单轮异步补全，返回回复文本。"""
    async with _client() as client:
        resp = await client.chat.completions.create(
            model="deepseek-chat",
            temperature=temperature,
            messages=messages,
        )
    return resp.choices[0].message.content or ""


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


async def classify_intent(text: str) -> str:
    """LLM 意图分类，返回非法枚举时直接抛错。"""
    prompt = f"""判断下面用户输入的意图，从四类中选一个，只输出 JSON：{{"intent": "类别"}}
- session：仅指会话管理操作（新建/删除/切换/清空会话）
- chat：闲聊、与汽车无关的通用知识，或关于本对话上文/历史的问题（如「我刚才问了什么」「你上面说了什么」）
- manual：汽车/用车知识问答（手册、配置、操作、参数、对比等）
- search：明确要求联网搜索

用户输入：{text}"""
    data = await chat_completion_json(prompt, temperature=0)
    intent = data.get("intent")
    if intent not in INTENT_OPTIONS:
        raise ValueError(f"LLM 返回非法意图: {intent!r}")
    return intent
