"""P7: one structured observation per selected frame.

The default provider is DeepSeek `deepseek-v4.1-flash` through the OpenCode Go
gateway, with `glm-5.3-flash` as a one-shot fallback when the answer is empty
or not valid JSON. MiniMax `MiniMax-M3` and the local
`mlx-community/Qwen3-VL-4B-Instruct-4bit` model stay available as options. One
frame at a time, temperature 0, with a 2500 token cap (DeepSeek reasons before
it answers) and one retry when the first response is truncated or is not valid
JSON.

Output is `processed/vision.jsonl`, one record per selected frame keyed by
`frame_id`. The file is rewritten atomically after every frame, and a rerun
skips frames already done with the same provider, model and prompt version.

Rules from the plan:
  - `ocr_text` is verbatim. It is never paraphrased.
  - Meeting UI or participant-only frames become `screen_type="other"` with low
    confidence. Slide content is never invented from a face.
  - Model id, prompt version, latency, tokens and cost are recorded per frame.
"""

from __future__ import annotations

import gc
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Protocol

from .. import config
from . import io, stage
from . import providers

VISION_PROMPT = """You are reading one frame captured from a shared screen in a meeting.
Return ONLY one JSON object, no markdown fence, with these keys:
"screen_type": one of slide, document, dashboard, code, webpage, video, other
"title": the visible title, or ""
"ocr_text": every piece of text visible on the shared content, verbatim, in reading order, lines separated by \\n. Do not paraphrase, translate, summarize or add text that is not visible.
"bullets": visible bullet lines as strings
"tables": [{"caption": "", "columns": [], "rows": [[]]}]
"charts": [{"type": "", "title": "", "axes": [], "series": []}]
"language": one of en, hi, mixed, unknown
"key_facts": short factual observations visible on screen
"confidence": number between 0 and 1
If the frame is only the meeting UI or participant tiles and shows no shared
content, set screen_type to "other", ocr_text to the visible UI text only, and
confidence below 0.3. Never invent slide content."""

PROMPT_VERSION = config.VISION_PROMPT_VERSION
SCREEN_TYPES = {"slide", "document", "dashboard", "code", "webpage", "video", "other"}
LANGUAGES = {"en", "hi", "mixed", "unknown"}
# The retry after a truncated or invalid first answer keeps the same schema and
# the same 1800 token cap, but asks for a compact object that fits. A dense
# vendor table can otherwise exceed the cap a second time.
COMPACT_PROMPT = VISION_PROMPT + """

This time keep the answer compact so it fits the output limit: at most 30
lines in ocr_text, at most 5 bullets, at most 2 tables with at most 10 rows
each, at most 2 charts, and at most 4 key_facts. Close every string and every
bracket. Return the JSON object only."""


class VisionProvider(Protocol):
    provider: str
    model_id: str

    def describe(self, image_path: Path, prompt: str | None = None) -> dict[str, Any]: ...

    def close(self) -> None: ...


class CloudVisionProvider:
    """MiniMax M3 image input over the Anthropic-compatible API."""

    provider = "minimax"

    def __init__(self, model_id: str | None = None) -> None:
        self.model_id = model_id or config.VISION_MINIMAX_MODEL

    def describe(self, image_path: Path, prompt: str | None = None) -> dict[str, Any]:
        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt or VISION_PROMPT},
                providers.image_block(self.provider, image_path),
            ],
        }]
        return providers.minimax_chat(self.model_id, messages, config.VISION_MAX_TOKENS)

    def close(self) -> None:
        return None


class DeepSeekVisionProvider:
    """DeepSeek V4.1 Flash image input through the OpenCode Go gateway.

    The model reasons before it answers, so the token cap leaves room for the
    reasoning or the answer comes back empty. An empty answer or invalid JSON
    is retried once with the fallback model on the same endpoint.
    """

    provider = "deepseek"

    def __init__(self, model_id: str | None = None) -> None:
        self.model_id = model_id or config.VISION_MODEL

    def _call(self, model: str, image_path: Path, prompt: str | None) -> dict[str, Any]:
        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt or VISION_PROMPT},
                providers.image_block(self.provider, image_path),
            ],
        }]
        return providers.deepseek_chat(
            model, messages, max(config.VISION_MAX_TOKENS, 2500))

    def describe(self, image_path: Path, prompt: str | None = None) -> dict[str, Any]:
        response = self._call(self.model_id, image_path, prompt)
        text = str(response.get("text") or "")
        if text.strip() and parse_json_object(text) is not None:
            return response
        return self._call(config.VISION_FALLBACK_MODEL, image_path, prompt)

    def close(self) -> None:
        return None


class LocalVisionProvider:
    """Qwen3-VL through mlx-vlm. Loaded once, released on close."""

    provider = "local"

    def __init__(self, model_id: str | None = None) -> None:
        self.model_id = model_id or config.VISION_LOCAL_MODEL
        self.model = None
        self.processor = None
        self._vlm = None
        self._mx = None

    def load(self) -> None:
        if self.model is not None:
            return
        import mlx.core as mx
        import mlx_vlm

        os.environ.setdefault("HF_HOME", str(config.HF_CACHE_DIR))
        self.model, self.processor = mlx_vlm.load(self.model_id)
        self._vlm = mlx_vlm
        self._mx = mx

    def describe(self, image_path: Path, prompt: str | None = None) -> dict[str, Any]:
        self.load()
        vlm = self._vlm
        started = time.perf_counter()
        try:
            prompt = vlm.apply_chat_template(
                self.processor, self.model.config, prompt or VISION_PROMPT, num_images=1
            )
            result = vlm.generate(
                self.model, self.processor, prompt, [str(image_path)],
                max_tokens=config.VISION_MAX_TOKENS, temperature=0.0, verbose=False,
            )
            text = result.text if hasattr(result, "text") else str(result)
            error = None
        except Exception as exc:
            text = ""
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if self._mx is not None:
                self._mx.clear_cache()
        return {
            "text": text,
            "seconds": round(time.perf_counter() - started, 3),
            "error": error,
            "finish_reason": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "reasoning_tokens": None,
            "cached_tokens": None,
            "cost": 0.0,
        }

    def close(self) -> None:
        try:
            del self.model
            del self.processor
            if self._vlm is not None:
                del self._vlm
            if self._mx is not None:
                self._mx.clear_cache()
        finally:
            self.model = None
            self.processor = None
            self._vlm = None
            self._mx = None
            gc.collect()


def configured_model_id(name: str | None = None) -> str:
    """`provider:model` identity recorded in stage done files."""
    name = (name or config.VISION_PROVIDER or "deepseek").lower()
    if name in ("minimax", "cloud"):
        return f"minimax:{config.VISION_MINIMAX_MODEL}"
    if name == "deepseek":
        return f"deepseek:{config.VISION_MODEL}"
    if name == "local":
        return f"local:{config.VISION_LOCAL_MODEL}"
    raise ValueError(f"unknown vision provider: {name}")


def require_credentials(name: str | None = None) -> None:
    """Fail early with a readable message when a cloud key is missing.

    The message names the variable, never a value. The local provider is a
    deliberate choice, not an automatic fallback.
    """
    name = (name or config.VISION_PROVIDER or "deepseek").lower()
    if name in ("minimax", "cloud") and not config.credential(config.MINIMAX_KEY_ENV):
        raise providers.ProviderUnavailable(
            "MiniMax API key not set, add "
            f"{config.MINIMAX_KEY_ENV} to .env. Or set "
            "OLLIE_VISION_PROVIDER=local for a private local run."
        )
    if name == "deepseek" and not config.credential(config.DEEPSEEK_KEY_ENV):
        raise providers.ProviderUnavailable(
            "DeepSeek API key not set, add "
            f"{config.DEEPSEEK_KEY_ENV} to .env. Or set "
            "OLLIE_VISION_PROVIDER=local for a private local run."
        )


def build_provider(name: str | None = None) -> VisionProvider:
    name = (name or config.VISION_PROVIDER or "deepseek").lower()
    if name in ("minimax", "cloud"):
        require_credentials(name)
        return CloudVisionProvider()
    if name == "deepseek":
        require_credentials(name)
        return DeepSeekVisionProvider()
    if name == "local":
        return LocalVisionProvider()
    raise ValueError(f"unknown vision provider: {name}")


def parse_json_object(text: str) -> dict[str, Any] | None:
    """Strip a markdown fence and decode the first JSON object."""
    body = (text or "").strip()
    body = re.sub(r"^```(?:json)?\s*", "", body)
    body = re.sub(r"\s*```$", "", body)
    start = body.find("{")
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(body[start:])
    except (json.JSONDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _description(title: str, bullets: list[str], key_facts: list[str]) -> str:
    """Short gallery description derived deterministically from the output."""
    pieces = []
    for value in key_facts[:2] + bullets[:2]:
        if value and value not in pieces:
            pieces.append(value)
    text = " ".join(pieces) or title
    return text[:240]


def normalize_observation(
    parsed: dict[str, Any], *, frame_id: str, provider: str, model: str,
) -> dict[str, Any]:
    screen_type = str(parsed.get("screen_type") or "other").lower()
    if screen_type not in SCREEN_TYPES:
        screen_type = "other"
    language = str(parsed.get("language") or "unknown").lower()
    if language not in LANGUAGES:
        language = "unknown"
    try:
        confidence = float(parsed.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    title = str(parsed.get("title") or "").strip()
    bullets = _string_list(parsed.get("bullets"))
    key_facts = _string_list(parsed.get("key_facts"))
    return {
        "frame_id": frame_id,
        "model": model,
        "provider": provider,
        "prompt_version": PROMPT_VERSION,
        "screen_type": screen_type,
        "title": title,
        "ocr_text": str(parsed.get("ocr_text") or ""),
        "description": _description(title, bullets, key_facts),
        "bullets": bullets,
        "tables": parsed.get("tables") if isinstance(parsed.get("tables"), list) else [],
        "charts": parsed.get("charts") if isinstance(parsed.get("charts"), list) else [],
        "language": language,
        "key_facts": key_facts,
        "confidence": round(confidence, 3),
    }


def _is_truncated(response: dict[str, Any]) -> bool:
    return str(response.get("finish_reason") or "").lower() in {
        "length", "max_tokens", "max_output_tokens"
    }


def describe_frame(
    provider: VisionProvider, image_path: Path, frame: dict[str, Any]
) -> dict[str, Any]:
    """One frame with one retry on truncated or invalid JSON."""
    response = provider.describe(image_path)
    parsed = parse_json_object(str(response.get("text") or ""))
    retry: dict[str, Any] | None = None
    if parsed is None:
        retry_response = provider.describe(image_path, prompt=COMPACT_PROMPT)
        retry = providers.response_usage(retry_response)
        retry["finish_reason"] = retry_response.get("finish_reason")
        retry["error"] = retry_response.get("error")
        retry_parsed = parse_json_object(str(retry_response.get("text") or ""))
        if retry_parsed is not None:
            parsed = retry_parsed
        usage = providers.add_usage(providers.add_usage({}, response), retry_response)
        raw = str(retry_response.get("text") or "")
        error = retry_response.get("error")
        finish_reason = retry_response.get("finish_reason")
    else:
        usage = providers.add_usage({}, response)
        raw = str(response.get("text") or "")
        error = response.get("error")
        finish_reason = response.get("finish_reason")

    record = {
        "frame_id": frame.get("frame_id"),
        "meeting_ms": frame.get("meeting_ms"),
        "path": frame.get("path"),
        "provider": getattr(provider, "provider", "unknown"),
        "model": getattr(provider, "model_id", "unknown"),
        "prompt_version": PROMPT_VERSION,
        "latency_ms": int(round(float(usage.get("seconds") or 0.0) * 1000)),
        "usage": usage,
        "finish_reason": finish_reason,
        "retried": retry is not None,
        "retry": retry,
    }
    if parsed is None:
        record.update(
            {
                "screen_type": "other",
                "title": "",
                "ocr_text": "",
                "description": "",
                "bullets": [],
                "tables": [],
                "charts": [],
                "language": "unknown",
                "key_facts": [],
                "confidence": 0.0,
                "json_valid": False,
                "truncated": _is_truncated(response),
                "error": error or "invalid JSON after retry",
                "raw": raw[:4000],
            }
        )
        return record
    record.update(normalize_observation(
        parsed,
        frame_id=str(frame.get("frame_id") or ""),
        provider=str(getattr(provider, "provider", "unknown")),
        model=str(getattr(provider, "model_id", "unknown")),
    ))
    record["json_valid"] = True
    record["truncated"] = False
    record["error"] = error
    return record


def _accumulate_usage(total: dict[str, Any], row_usage: dict[str, Any]) -> None:
    """Add one frame's aggregate usage, including its retry calls."""
    for key in ("prompt_tokens", "completion_tokens", "reasoning_tokens",
                "cached_tokens", "cost_usd", "seconds"):
        total[key] = round(float(total.get(key) or 0.0)
                           + float(row_usage.get(key) or 0.0), 6)
    total["calls"] = int(total.get("calls") or 0) + int(row_usage.get("calls") or 0)


def _is_done(row: dict[str, Any], provider: VisionProvider) -> bool:
    return (
        row.get("provider") == getattr(provider, "provider", None)
        and row.get("model") == getattr(provider, "model_id", None)
        and row.get("prompt_version") == PROMPT_VERSION
        and bool(row.get("json_valid"))
        and not row.get("error")
    )


def run_vision(
    recording_root: Path | str,
    meeting_id: str,
    provider: VisionProvider | None = None,
    *,
    write: bool = True,
) -> dict[str, Any]:
    root = Path(recording_root)
    processed = config.processed_dir(root)
    selected = io.read_json(processed / "selected_frames.json", default=None) or {}
    frames = selected.get("frames") or []
    output_path = processed / "vision.jsonl"
    if not frames:
        if write:
            io.atomic_write_jsonl(output_path, [])
        return {
            "frames": 0, "described": 0, "skipped": 0, "failed": 0,
            "retried": 0, "model_id": configured_model_id(),
            "usage": {"calls": 0, "cost_usd": 0.0, "seconds": 0.0},
        }

    owns_provider = provider is None
    provider = provider or build_provider()
    existing = {row.get("frame_id"): row for row in io.read_jsonl(output_path)}
    rows: list[dict[str, Any]] = []
    usage: dict[str, Any] = {}
    skipped = described = failed = retried = 0
    failures: list[str] = []
    try:
        for frame in frames:
            frame_id = str(frame.get("frame_id") or "")
            previous = existing.get(frame_id)
            if previous is not None and _is_done(previous, provider):
                rows.append(previous)
                skipped += 1
                continue
            image_path = root / str(frame.get("path") or "")
            if not image_path.exists():
                row = {
                    "frame_id": frame_id,
                    "meeting_ms": frame.get("meeting_ms"),
                    "path": frame.get("path"),
                    "provider": getattr(provider, "provider", "unknown"),
                    "model": getattr(provider, "model_id", "unknown"),
                    "prompt_version": PROMPT_VERSION,
                    "json_valid": False,
                    "error": "frame file is missing",
                    "ocr_text": "",
                }
                rows.append(row)
                failed += 1
                failures.append(frame_id)
            else:
                row = describe_frame(provider, image_path, frame)
                rows.append(row)
                _accumulate_usage(usage, row.get("usage") or {})
                if row.get("json_valid"):
                    described += 1
                else:
                    failed += 1
                    failures.append(frame_id)
                if row.get("retried"):
                    retried += 1
            if write:
                io.atomic_write_jsonl(output_path, rows)
    finally:
        if owns_provider:
            provider.close()

    result = {
        "frames": len(frames),
        "described": described,
        "skipped": skipped,
        "failed": failed,
        "retried": retried,
        "model_id": f"{getattr(provider, 'provider', 'unknown')}:"
                    f"{getattr(provider, 'model_id', 'unknown')}",
        "usage": usage,
        "failed_frames": failures,
    }
    stage_config = {
        "provider": getattr(provider, "provider", "unknown"),
        "model": result["model_id"],
        "prompt_version": PROMPT_VERSION,
    }
    if write:
        stage.write_done(
            root, "p7",
            input_hashes={"selected_frames.json": io.sha256_file(
                processed / "selected_frames.json")},
            counts={"frames": len(frames), "described": described,
                    "skipped": skipped, "failed": failed},
            model_id=result["model_id"],
            timings={"elapsed_s": usage.get("seconds")},
            errors=[f"vision failed for {len(failures)} frame(s)"] if failures else [],
            extra={"vision_provider": getattr(provider, "provider", None),
                   "vision_model_id": result["model_id"],
                   "prompt_version": PROMPT_VERSION,
                   "usage": usage,
                   "failed_frames": failures},
            config_values=stage_config,
            outputs=["processed/vision.jsonl"],
        )
    if failures:
        raise RuntimeError(
            f"vision failed for {len(failures)} frame(s): {', '.join(failures[:10])}")
    return result


def _resolve_recording(arg: str) -> tuple[Path, str]:
    path = Path(arg)
    if path.is_dir():
        return path, path.name
    from .. import store

    meeting = store.get_meeting(arg)
    if not meeting or not meeting.get("recording_path"):
        raise SystemExit(f"no recording for meeting {arg}")
    return Path(meeting["recording_path"]), arg


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Describe selected frames (P7)")
    parser.add_argument("meeting", help="meeting id or recording directory")
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)
    os.environ.setdefault("HF_HOME", str(config.HF_CACHE_DIR))
    os.environ.setdefault("TORCH_HOME", str(config.HF_CACHE_DIR / "torch"))
    root, meeting_id = _resolve_recording(args.meeting)
    result = run_vision(root, meeting_id, write=not args.no_write)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
