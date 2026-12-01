"""轻量 OpenAI 兼容大模型客户端（只依赖 requests）。

- 自动把各种 base_url 写法归一成 /chat/completions 完整地址
- 429 / 5xx / 网络异常 指数退避重试
- 支持 response_format=json_object，并对返回文本做容错 JSON 解析
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from typing import Any

import requests

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """大模型调用失败（重试后仍失败）。"""


def normalize_chat_endpoint(base_url: str) -> str:
    """把各种写法的 base_url 归一成 chat/completions 完整地址。"""
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/chat/completions"):
        return url
    if url.endswith(("/v1", "/v4", "/v3", "/compatible-mode/v1", "/api/paas/v4")):
        return f"{url}/chat/completions"
    return f"{url}/v1/chat/completions"


def normalize_images_endpoint(base_url: str) -> str:
    """把各种写法的 base_url 归一成 images/generations 完整地址。"""
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/images/generations"):
        return url
    if url.endswith(("/v1", "/v4", "/v3", "/compatible-mode/v1", "/api/paas/v4")):
        return f"{url}/images/generations"
    return f"{url}/v1/images/generations"


def extract_json(text: str) -> dict[str, Any]:
    """从模型输出里抠出 JSON 对象，兼容 ```json 代码块和前后废话。"""
    if not text:
        raise LLMError("模型返回为空")

    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    candidates = [cleaned]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        candidates.append(cleaned[start : end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            # 常见毛病：尾逗号
            fixed = re.sub(r",\s*([}\]])", r"\1", candidate)
            try:
                parsed = json.loads(fixed)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue

    raise LLMError(f"无法解析模型返回的 JSON，前 200 字符：{text[:200]}")


class ChatClient:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = 0.2,
        timeout: int = 300,
        max_retries: int = 3,
        json_mode: bool = True,
    ) -> None:
        self.endpoint = normalize_chat_endpoint(base_url)
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.temperature = temperature
        self.timeout = timeout
        self.max_retries = max_retries
        self.json_mode = json_mode
        if not (self.endpoint and self.api_key and self.model):
            raise LLMError(
                "大模型配置不完整：需要 B2T_LLM_BASE_URL / B2T_LLM_API_KEY / B2T_LLM_MODEL "
                "（或在 .b2t/config.json 的 insight 段填写 llm_base_url / llm_api_key / llm_model）"
            )
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            }
        )

    def chat(self, messages: list[dict[str, str]], *, json_mode: bool | None = None) -> str:
        use_json = self.json_mode if json_mode is None else json_mode
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": False,
        }
        if use_json:
            payload["response_format"] = {"type": "json_object"}

        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                response = self._session.post(self.endpoint, json=payload, timeout=self.timeout)
                if response.status_code >= 400:
                    body = response.text[:500]
                    raise requests.HTTPError(f"HTTP {response.status_code}: {body}", response=response)
                data = response.json()
                choices = data.get("choices") or []
                if not choices:
                    raise LLMError(f"返回缺少 choices: {str(data)[:300]}")
                content = (choices[0].get("message") or {}).get("content")
                if not content:
                    raise LLMError("返回 content 为空")
                return content
            except Exception as exc:  # noqa: BLE001 - 统一退避重试
                last_error = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                retryable = status is None or status == 429 or 500 <= int(status) < 600
                if not retryable or attempt == self.max_retries:
                    break
                backoff = min(2 ** (attempt - 1) * 2, 20) + random.uniform(0, 1)
                log.warning(
                    "大模型调用失败（第 %d/%d 次），%.1fs 后重试：%s",
                    attempt,
                    self.max_retries,
                    backoff,
                    exc,
                )
                time.sleep(backoff)

        raise LLMError(f"大模型调用失败：{last_error}") from last_error

    def chat_json(self, messages: list[dict[str, str]], *, json_mode: bool | None = None) -> dict[str, Any]:
        return extract_json(self.chat(messages, json_mode=json_mode))
