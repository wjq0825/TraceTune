"""Optional multi-vendor LLM diagnostic & tuning-policy adapter (zero third-party deps).

Supports 13 mainstream global & domestic model vendors via 3 unified protocols:
- openai_compatible: OpenAI, DeepSeek, Qwen (DashScope), Zhipu GLM, Moonshot Kimi,
  Doubao (Volcengine Ark), MiniMax, SiliconFlow, xAI Grok, OpenRouter, Ollama/vLLM
- anthropic: Claude Messages API
- gemini: Google Gemini GenerateContent API
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ModelProviderConfig:
    vendor: str
    protocol: str  # "openai_compatible" | "anthropic" | "gemini"
    base_url: str
    model: str
    api_key_env: str


BUILTIN_PROVIDERS: dict[str, ModelProviderConfig] = {
    "openai": ModelProviderConfig(
        "OpenAI", "openai_compatible", "https://api.openai.com/v1/chat/completions", "gpt-4.1-mini", "OPENAI_API_KEY"
    ),
    "anthropic": ModelProviderConfig(
        "Anthropic", "anthropic", "https://api.anthropic.com/v1/messages", "claude-sonnet-4-6", "ANTHROPIC_API_KEY"
    ),
    "gemini": ModelProviderConfig(
        "Google Gemini", "gemini", "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", "gemini-2.5-flash", "GEMINI_API_KEY"
    ),
    "deepseek": ModelProviderConfig(
        "DeepSeek", "openai_compatible", "https://api.deepseek.com/v1/chat/completions", "deepseek-chat", "DEEPSEEK_API_KEY"
    ),
    "qwen": ModelProviderConfig(
        "Alibaba Qwen", "openai_compatible", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions", "qwen-plus", "DASHSCOPE_API_KEY"
    ),
    "zhipu": ModelProviderConfig(
        "Zhipu GLM", "openai_compatible", "https://open.bigmodel.cn/api/paas/v4/chat/completions", "glm-4.7", "ZHIPU_API_KEY"
    ),
    "moonshot": ModelProviderConfig(
        "Moonshot Kimi", "openai_compatible", "https://api.moonshot.cn/v1/chat/completions", "kimi-k2", "MOONSHOT_API_KEY"
    ),
    "minimax": ModelProviderConfig(
        "MiniMax", "openai_compatible", "https://api.minimax.chat/v1/text/chatcompletion_v2", "MiniMax-M2", "MINIMAX_API_KEY"
    ),
    "doubao": ModelProviderConfig(
        "ByteDance Doubao", "openai_compatible", "https://ark.cn-beijing.volces.com/api/v3/chat/completions", "doubao-seed-1-6-251015", "ARK_API_KEY"
    ),
    "siliconflow": ModelProviderConfig(
        "SiliconFlow", "openai_compatible", "https://api.siliconflow.cn/v1/chat/completions", "Qwen/Qwen3-32B", "SILICONFLOW_API_KEY"
    ),
    "grok": ModelProviderConfig(
        "xAI Grok", "openai_compatible", "https://api.x.ai/v1/chat/completions", "grok-3-mini", "XAI_API_KEY"
    ),
    "openrouter": ModelProviderConfig(
        "OpenRouter", "openai_compatible", "https://openrouter.ai/api/v1/chat/completions", "openai/gpt-4.1-mini", "OPENROUTER_API_KEY"
    ),
    "ollama": ModelProviderConfig(
        "Ollama Local", "openai_compatible", "http://127.0.0.1:11434/v1/chat/completions", "qwen3:8b", "OLLAMA_API_KEY"
    ),
}


SYSTEM_PROMPT = (
    "You are a senior high-speed PCB Signal Integrity (SI) engineer driving TraceTune. "
    "Given a deterministic PCB analysis JSON, respond ONLY with a valid JSON object matching:\n"
    '{"target_group": "<string>", "max_group_skew_mil": <number>, "max_diff_skew_mil": <number>, '
    '"clearance_mil": <number>, "priority_fixes": ["<string>", ...]}'
)


def build_advisor_prompt(analysis_payload: dict[str, Any]) -> str:
    compact = {
        "equal_length_groups": [
            {"group_name": g["group_name"], "skew_mil": g["skew_mil"], "member_count": g["member_count"]}
            for g in analysis_payload.get("equal_length_groups", [])
        ],
        "differential_pairs": [
            {"group_name": d["group_name"], "skew_mil": d["skew_mil"]}
            for d in analysis_payload.get("differential_pairs", [])
        ],
        "violations": analysis_payload.get("violations", [])[:12],
    }
    return (
        "Analyze this high-speed PCB report and output the optimal JSON tuning policy "
        "for the highest-priority group:\n" + json.dumps(compact, ensure_ascii=False)
    )


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract and parse a JSON object from raw LLM output (handles fenced code blocks)."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    if fence:
        text = fence.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            text = text[start : end + 1]
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("Model output is not a JSON object")
    return obj


def validate_tuning_policy(policy: dict[str, Any], valid_groups: set[str]) -> tuple[bool, str]:
    """Validate an LLM-generated tuning policy against deterministic engineering bounds."""
    target = policy.get("target_group")
    if not isinstance(target, str) or target not in valid_groups:
        return False, f"Invalid target_group '{target}'; expected one of {sorted(valid_groups)}"
    for key, lo, hi in [
        ("max_group_skew_mil", 0.5, 50.0),
        ("max_diff_skew_mil", 0.2, 20.0),
        ("clearance_mil", 3.0, 30.0),
    ]:
        val = policy.get(key)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not (lo <= float(val) <= hi):
            return False, f"Field '{key}' out of bounds [{lo}, {hi}]: {val}"
    fixes = policy.get("priority_fixes")
    if not isinstance(fixes, list) or not all(isinstance(x, str) for x in fixes):
        return False, "Field 'priority_fixes' must be a list of strings"
    return True, "OK"


def request_tuning_policy(
    provider: ModelProviderConfig,
    analysis_payload: dict[str, Any],
    api_key: str | None = None,
    timeout_s: int = 45,
) -> dict[str, Any]:
    """Call a configured LLM vendor and return structured policy + latency telemetry."""
    key = api_key if api_key is not None else os.environ.get(provider.api_key_env, "")
    if not key and provider.vendor != "Ollama Local":
        raise RuntimeError(f"Missing API key in env var {provider.api_key_env}")

    user_prompt = build_advisor_prompt(analysis_payload)
    t0 = time.perf_counter()

    if provider.protocol == "openai_compatible":
        body = {
            "model": provider.model,
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        url = provider.base_url
    elif provider.protocol == "anthropic":
        body = {
            "model": provider.model,
            "max_tokens": 512,
            "temperature": 0.0,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
        }
        url = provider.base_url
    elif provider.protocol == "gemini":
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.0},
        }
        headers = {"Content-Type": "application/json"}
        url = f"{provider.base_url.format(model=provider.model)}?key={key}"
    else:
        raise ValueError(f"Unsupported protocol: {provider.protocol}")

    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        detail = err_body[:800] if err_body else str(exc.reason)
        raise RuntimeError(
            f"{provider.vendor} ({provider.model}) HTTP {exc.code}: {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"{provider.vendor} ({provider.model}) request failed: {exc.reason}"
        ) from exc

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    if provider.protocol == "openai_compatible":
        text = raw["choices"][0]["message"]["content"]
    elif provider.protocol == "anthropic":
        text = "".join(b.get("text", "") for b in raw.get("content", []) if b.get("type") == "text")
    else:
        text = raw["candidates"][0]["content"]["parts"][0]["text"]

    policy = extract_json_object(text)
    return {
        "vendor": provider.vendor,
        "model": provider.model,
        "protocol": provider.protocol,
        "latency_ms": latency_ms,
        "policy": policy,
    }
