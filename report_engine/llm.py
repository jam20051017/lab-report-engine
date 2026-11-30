"""LLM 适配层。

设计原则：模型是可选增强，不是运行前提。
未配置 API Key 时全部调用返回 None，上层必须走确定性的降级路径。
"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from . import config


class LLM:
    def __init__(self) -> None:
        self.base_url = config.LLM_BASE_URL.rstrip("/")
        self.api_key = config.LLM_API_KEY.strip()
        self.model = config.LLM_MODEL
        self._last_error: str | None = None

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def chat(
        self,
        system: str,
        user: str,
        temperature: float = 0.2,
        max_tokens: int = 2200,
    ) -> str | None:
        if not self.available:
            return None
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        try:
            with httpx.Client(timeout=config.LLM_TIMEOUT) as client:
                resp = client.post(
                    f"{self.base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()
            return data["choices"][0]["message"]["content"].strip()
        except Exception as exc:  # 网络、鉴权、配额、格式，全部降级处理
            self._last_error = f"{type(exc).__name__}: {exc}"
            return None

    def json_call(self, system: str, user: str, max_tokens: int = 2200) -> Any | None:
        """要求模型返回 JSON，容错解析（剥掉 ```json 围栏 / 截取首尾括号）。"""
        raw = self.chat(system, user, max_tokens=max_tokens)
        if not raw:
            return None
        return _loose_json(raw)


def _loose_json(raw: str) -> Any | None:
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except Exception:
                continue
    return None


_singleton: LLM | None = None


def get_llm() -> LLM:
    global _singleton
    if _singleton is None:
        _singleton = LLM()
    return _singleton
