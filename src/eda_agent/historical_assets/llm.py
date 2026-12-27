"""最小可选的 LLM 接入层：只从环境变量读取配置，不硬编码 API Key。

本模块只返回文本/建议，不直接生成 EDA TypedOperation；关键兼容性门禁由
`compat.py` 中的确定性规则给出。没有密钥或调用失败时，规划器自动回退到纯确定性路径。

Token 计量只记录 API 实际报告的数据：
- 输入、输出、缓存命中输入、推理输出与总 Token；
- 调用次数与调用耗时由上层审计补充；
- 费用仅在配置了完整百万 Token 单价且缓存用量可核对时估算，绝不把未知值写成 0。
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from .models import LLMTokenUsage

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_AUTH_HEADER = "Authorization"
_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]+$")


class LLMError(RuntimeError):
    """LLM 调用失败（消息已脱敏，不包含 API Key）。"""


@dataclass(frozen=True, slots=True)
class LLMPricing:
    """OpenAI 兼容接口的百万 Token 单价（美元）。"""

    cache_hit_input_usd_per_million: float
    cache_miss_input_usd_per_million: float
    output_usd_per_million: float
    basis: str = "CONFIGURED_USD_PER_MILLION"

    def estimate(
        self,
        *,
        input_tokens: int | None,
        cached_input_tokens: int | None,
        output_tokens: int | None,
    ) -> tuple[float | None, str]:
        if input_tokens is None or output_tokens is None:
            return None, "TOKEN_USAGE_INCOMPLETE"
        if cached_input_tokens is None:
            return None, "CACHE_USAGE_UNREPORTED"
        if cached_input_tokens < 0 or cached_input_tokens > input_tokens:
            return None, "CACHE_USAGE_INVALID"
        cache_miss = input_tokens - cached_input_tokens
        cost = (
            cached_input_tokens * self.cache_hit_input_usd_per_million
            + cache_miss * self.cache_miss_input_usd_per_million
            + output_tokens * self.output_usd_per_million
        ) / 1_000_000.0
        return round(cost, 8), self.basis


@dataclass(frozen=True, slots=True)
class LLMCompletion:
    provider: str
    model: str
    text: str
    usage: LLMTokenUsage | None = None


class LLMProvider(Protocol):
    provider_name: str
    model: str

    def complete(self, *, purpose: str, system: str, user: str) -> LLMCompletion:
        """返回原始文本；调用方负责 JSON 解析与 Schema 校验。"""


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _nested_dict(data: Any, key: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    value = data.get(key)
    return value if isinstance(value, dict) else {}


def _extract_usage(
    data: dict[str, Any],
    *,
    pricing: LLMPricing | None,
) -> LLMTokenUsage:
    """从 OpenAI/DeepSeek 兼容 usage 中提取 Token 与费用，缺项保持 None。"""
    raw_usage = data.get("usage")
    if not isinstance(raw_usage, dict):
        return LLMTokenUsage(call_count=1, cost_basis="USAGE_NOT_REPORTED")

    prompt_details = _nested_dict(raw_usage, "prompt_tokens_details")
    completion_details = _nested_dict(raw_usage, "completion_tokens_details")
    input_tokens = _optional_int(raw_usage.get("prompt_tokens"))
    output_tokens = _optional_int(raw_usage.get("completion_tokens"))
    total_tokens = _optional_int(raw_usage.get("total_tokens"))
    cached_input_tokens = _optional_int(prompt_details.get("cached_tokens"))
    if cached_input_tokens is None:
        cached_input_tokens = _optional_int(raw_usage.get("prompt_cache_hit_tokens"))
    cache_miss_tokens = _optional_int(raw_usage.get("prompt_cache_miss_tokens"))
    if input_tokens is None and cached_input_tokens is not None and cache_miss_tokens is not None:
        input_tokens = cached_input_tokens + cache_miss_tokens
    reasoning_tokens = _optional_int(completion_details.get("reasoning_tokens"))
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens

    if pricing is None:
        cost_usd, cost_basis = None, "PRICING_NOT_CONFIGURED"
    else:
        cost_usd, cost_basis = pricing.estimate(
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
        )

    return LLMTokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached_input_tokens,
        reasoning_tokens=reasoning_tokens,
        total_tokens=total_tokens,
        call_count=1,
        cost_usd=cost_usd,
        cost_basis=cost_basis,
    )


class OpenAICompatibleProvider:
    """通过环境变量配置的 OpenAI 兼容 Chat Completions 客户端。"""

    provider_name = "openai-compatible"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str | None = None,
        timeout_seconds: float = 60.0,
        api_key_header: str = DEFAULT_AUTH_HEADER,
        pricing: LLMPricing | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("LLM API Key 为空")
        if not model.strip():
            raise ValueError("LLM 模型名称为空")
        header = api_key_header.strip() or DEFAULT_AUTH_HEADER
        if not _HEADER_NAME.fullmatch(header):
            raise ValueError("LLM 鉴权请求头名称非法")
        self._api_key = api_key.strip()
        self.model = model.strip()
        self._base_url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
        self._timeout = timeout_seconds
        self._api_key_header = header
        self._pricing = pricing

    def _auth_headers(self) -> dict[str, str]:
        if self._api_key_header.lower() == "authorization":
            return {"Authorization": f"Bearer {self._api_key}"}
        return {self._api_key_header: self._api_key}

    def complete(self, *, purpose: str, system: str, user: str) -> LLMCompletion:
        url = f"{self._base_url}/chat/completions"
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "stream": False,
        }
        try:
            response = httpx.post(
                url,
                headers={
                    **self._auth_headers(),
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=self._timeout,
            )
            response.raise_for_status()
            data = response.json()
            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices:
                raise LLMError("LLM 响应缺少 choices")
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, str) or not content.strip():
                raise LLMError("LLM 响应内容为空")
            usage = _extract_usage(data, pricing=self._pricing)
            return LLMCompletion(
                provider=self.provider_name,
                model=self.model,
                text=content,
                usage=usage,
            )
        except httpx.HTTPStatusError as exc:
            raise LLMError(f"LLM HTTP 错误：{exc.response.status_code}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise LLMError(f"LLM 调用失败：{type(exc).__name__}") from exc


def _parse_price_env(name: str) -> float | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"LLM 价格环境变量 {name} 不是数字") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"LLM 价格环境变量 {name} 必须为非负有限数")
    return value


def _pricing_from_env() -> LLMPricing | None:
    names = (
        "EDA_AGENT_LLM_CACHE_HIT_USD_PER_MILLION",
        "EDA_AGENT_LLM_CACHE_MISS_USD_PER_MILLION",
        "EDA_AGENT_LLM_OUTPUT_USD_PER_MILLION",
    )
    values = [_parse_price_env(name) for name in names]
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise ValueError(
            "LLM 价格配置不完整：必须同时设置缓存命中输入、缓存未命中输入和输出三项百万 Token 单价"
        )
    hit, miss, output = values
    assert hit is not None and miss is not None and output is not None
    basis = (os.environ.get("EDA_AGENT_LLM_PRICING_BASIS") or "CONFIGURED_USD_PER_MILLION").strip()
    return LLMPricing(
        cache_hit_input_usd_per_million=hit,
        cache_miss_input_usd_per_million=miss,
        output_usd_per_million=output,
        basis=basis or "CONFIGURED_USD_PER_MILLION",
    )


def provider_from_env() -> LLMProvider | None:
    """仅当显式配置密钥与模型时启用 LLM；绝不读取或打印密钥之外的信息。"""
    api_key = os.environ.get("EDA_AGENT_LLM_API_KEY") or ""
    model = os.environ.get("EDA_AGENT_LLM_MODEL") or ""
    if not api_key.strip() or not model.strip():
        return None
    base_url = os.environ.get("EDA_AGENT_LLM_BASE_URL") or None
    header = os.environ.get("EDA_AGENT_LLM_API_KEY_HEADER") or DEFAULT_AUTH_HEADER
    return OpenAICompatibleProvider(
        api_key=api_key,
        model=model,
        base_url=base_url,
        api_key_header=header,
        pricing=_pricing_from_env(),
    )


def extract_json_object(text: str) -> dict[str, Any]:
    """从模型文本中提取 JSON 对象；拒绝数组、重复键与非法 JSON。"""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.I)
        stripped = re.sub(r"\s*```$", "", stripped)
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("LLM 文本中没有 JSON 对象")
    raw = stripped[start : end + 1]

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"LLM JSON 存在重复键：{key}")
            result[key] = value
        return result

    value = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("LLM 输出顶层必须是 JSON 对象")
    return value
