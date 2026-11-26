"""DeepSeek OpenAI 兼容客户端。

与 car-rag generate.py 保持同一 Key 语义（DEEPSEEK_API_KEY + deepseek-chat），
避免 car-agent 与 car-rag 各维护一套模型配置。
"""

from __future__ import annotations

import json
import os

from openai import OpenAI

# LLM 意图分类的四类；incident 由规则前置判断，不经过 LLM
INTENT_OPTIONS = ("session", "chat", "manual", "search")


def _client() -> OpenAI:
    return OpenAI(
        api_key=os.getenv("DEEPSEEK_API_KEY"),
        base_url="https://api.deepseek.com",
    )


def chat_completion(messages: list[dict], temperature: float = 0.3) -> str:
    """单轮补全，返回回复文本。messages 为 OpenAI 格式（role/content）。"""
    resp = _client().chat.completions.create(
        model="deepseek-chat",
        temperature=temperature,
        messages=messages,
    )
    return resp.choices[0].message.content or ""


def chat_completion_json(prompt: str, temperature: float = 0.3) -> dict:
    """单轮补全并解析 JSON 对象，返回 dict。"""
    resp = _client().chat.completions.create(
        model="deepseek-chat",
        temperature=temperature,
        response_format={"type": "json_object"},
        messages=[{"role": "user", "content": prompt}],
    )
    return json.loads(resp.choices[0].message.content or "{}")


def classify_intent(text: str) -> str:
    """LLM 意图分类：session/chat/manual/search（incident 由规则前置，不在此列）。

    用 json_object 约束输出；返回非法枚举直接抛错，不静默兜底。
    """
    prompt = f"""判断下面用户输入的意图，从四类中选一个，只输出 JSON：{{"intent": "类别"}}
- session：仅指会话管理操作（新建/删除/切换/清空会话）
- chat：闲聊、与汽车无关的通用知识，或关于本对话上文/历史的问题（如「我刚才问了什么」「你上面说了什么」）
- manual：汽车/用车知识问答（手册、配置、操作、参数、对比等）
- search：明确要求联网搜索

用户输入：{text}"""
    resp = _client().chat.completions.create(
        model="deepseek-chat",
        temperature=0,
        response_format={"type": "json_object"},
        messages=[{"role": "user", "content": prompt}],
    )
    data = json.loads(resp.choices[0].message.content or "{}")
    intent = data.get("intent")
    if intent not in INTENT_OPTIONS:
        raise ValueError(f"LLM 返回非法意图: {intent!r}")
    return intent
