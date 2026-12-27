"""Plain-HTTP clients for the cloud vision and notes providers.

No provider SDK is imported. The request shapes mirror the working benchmark
code from the M3.5 model benchmark:

  - DeepSeek through the OpenCode Go gateway (OpenAI-compatible chat).
  - MiniMax through its Anthropic-compatible Messages API.

Credentials are read from environment variables at call time. A key is never
logged, written to an artifact, or included in an exception message.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .. import config

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"
)
SESSION = str(uuid.uuid4())


class ProviderUnavailable(RuntimeError):
    """Raised when a provider is selected but its credential is missing."""


def _empty_response(seconds: float, error: str | None) -> dict[str, Any]:
    return {
        "text": "",
        "reasoning": "",
        "seconds": round(seconds, 3),
        "error": error,
        "prompt_tokens": None,
        "completion_tokens": None,
        "reasoning_tokens": None,
        "cached_tokens": None,
        "cache_write_tokens": None,
        "cost": None,
        "finish_reason": None,
        "raw_model": None,
    }


def _post(
    url: str, headers: dict[str, str], payload: dict[str, Any]
) -> tuple[dict[str, Any] | None, float, str | None]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=config.HTTP_TIMEOUT_S) as response:
            return json.load(response), time.perf_counter() - started, None
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        message = f"HTTP {exc.code}"
        if body:
            message += f": {body}"
        return None, time.perf_counter() - started, message
    except Exception as exc:  # network, timeout, JSON decode
        name = type(exc).__name__
        return None, time.perf_counter() - started, f"{name}"


def _required_key(name: str) -> str:
    value = config.credential(name)
    if not value:
        raise ProviderUnavailable(
            f"{name} is not set; export it or choose the local provider"
        )
    return value


def _list_cost(model: str, prompt: int, completion: int, cached: int,
               cache_write: int) -> float:
    prices = config.MODEL_PRICES.get(model) or config.MODEL_PRICES["deepseek-v4.1-flash"]
    return round(
        (prompt * prices["in"] + cached * prices["cache"]
         + cache_write * prices["in"] + completion * prices["out"]) / 1_000_000,
        6,
    )


def deepseek_chat(
    model: str, messages: list[dict[str, Any]], max_tokens: int, temperature: float = 0.0
) -> dict[str, Any]:
    """OpenAI-compatible chat through the OpenCode Go gateway."""
    key = _required_key(config.DEEPSEEK_KEY_ENV)
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "x-opencode-session": SESSION,
    }
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    data, seconds, error = _post(
        config.DEEPSEEK_BASE_URL.rstrip("/") + "/chat/completions", headers, payload
    )
    if data is None:
        return _empty_response(seconds, error)
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    usage = data.get("usage") or {}
    result = _empty_response(seconds, None)
    result.update(
        {
            "text": message.get("content") or "",
            "reasoning": message.get("reasoning_content") or "",
            "finish_reason": choice.get("finish_reason"),
            "raw_model": data.get("model"),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get(
                "reasoning_tokens"),
            "cached_tokens": (usage.get("prompt_tokens_details") or {}).get(
                "cached_tokens") or 0,
            "cache_write_tokens": 0,
        }
    )
    gateway = data.get("opencode") or {}
    if gateway.get("list_cost") is not None:
        result["cost"] = gateway["list_cost"]
        result["billing_source"] = gateway.get("billing_source")
    elif result["prompt_tokens"] is not None:
        result["cost"] = _list_cost(
            model,
            int(result["prompt_tokens"] or 0),
            int(result["completion_tokens"] or 0),
            int(result["cached_tokens"] or 0),
            0,
        )
    return result


def minimax_chat(
    model: str, messages: list[dict[str, Any]], max_tokens: int, temperature: float = 0.0
) -> dict[str, Any]:
    """Anthropic-compatible Messages API on api.minimax.io."""
    key = _required_key(config.MINIMAX_KEY_ENV)
    system = "\n\n".join(
        str(message.get("content") or "")
        for message in messages
        if message.get("role") == "system"
    )
    rest = [message for message in messages if message.get("role") != "system"]
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": model,
        "messages": rest,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if system:
        payload["system"] = system
    data, seconds, error = _post(
        config.MINIMAX_BASE_URL.rstrip("/") + "/v1/messages", headers, payload
    )
    if data is None:
        return _empty_response(seconds, error)
    texts: list[str] = []
    thoughts: list[str] = []
    for block in data.get("content") or []:
        if block.get("type") == "text":
            texts.append(block.get("text") or "")
        elif block.get("type") == "thinking":
            thoughts.append(block.get("thinking") or "")
    usage = data.get("usage") or {}
    result = _empty_response(seconds, None)
    result.update(
        {
            "text": "".join(texts),
            "reasoning": "".join(thoughts),
            "finish_reason": data.get("stop_reason"),
            "raw_model": data.get("model"),
            "prompt_tokens": usage.get("input_tokens"),
            "completion_tokens": usage.get("output_tokens"),
            "cached_tokens": usage.get("cache_read_input_tokens") or 0,
            "cache_write_tokens": usage.get("cache_creation_input_tokens") or 0,
        }
    )
    if result["prompt_tokens"] is not None:
        result["cost"] = _list_cost(
            model,
            int(result["prompt_tokens"] or 0),
            int(result["completion_tokens"] or 0),
            int(result["cached_tokens"] or 0),
            int(result["cache_write_tokens"] or 0),
        )
    return result


def image_block(provider: str, path: Path | str) -> dict[str, Any]:
    """One image content block in the shape the provider expects."""
    path = Path(path)
    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    if provider == "deepseek":
        return {
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{encoded}"},
        }
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": mime, "data": encoded},
    }


def response_usage(response: dict[str, Any]) -> dict[str, Any]:
    """Normalized usage and cost fields copied into stage artifacts."""
    return {
        "prompt_tokens": int(response.get("prompt_tokens") or 0),
        "completion_tokens": int(response.get("completion_tokens") or 0),
        "reasoning_tokens": int(response.get("reasoning_tokens") or 0),
        "cached_tokens": int(response.get("cached_tokens") or 0),
        "cost_usd": round(float(response.get("cost") or 0.0), 6),
        "seconds": round(float(response.get("seconds") or 0.0), 3),
    }


def add_usage(total: dict[str, Any], response: dict[str, Any]) -> dict[str, Any]:
    usage = response_usage(response)
    for key in ("prompt_tokens", "completion_tokens", "reasoning_tokens",
                "cached_tokens", "cost_usd", "seconds"):
        total[key] = round(float(total.get(key) or 0.0) + usage[key], 6)
    total["calls"] = int(total.get("calls") or 0) + 1
    return total
