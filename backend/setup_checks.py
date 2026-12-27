"""First-run setup checks for the setup wizard.

Each check returns ``{id, label, status, detail, fix}`` where status is
``ok``, ``warn`` or ``fail``. Values of API keys are never read into the
response; a check only reports whether a key is present and whether this
process has tested it.

The slow checks (container engine, image, disk, model cache, memory) are
cached for a few seconds so the wizard can poll without spawning a docker
command every time. The Recheck button passes ``force=True``.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import config

CACHE_TTL_S = 5.0
_CACHE: dict[str, Any] = {"at": 0.0, "checks": None}
_LOCK = threading.Lock()
# Providers whose key was tested in this process. Never stores the key.
_TESTED_KEYS: set[str] = set()

DEFAULT_FIX_ENGINE = "brew install orbstack, then quit Docker Desktop"
IMAGE = "ollie-bot:latest"
DISPLAY_NAMES = {"minimax": "MiniMax", "deepseek": "DeepSeek"}

# Presentation names for the Settings model card. Keys are the exact model ids
# from config, so an unknown or changed id falls back to the short id instead
# of showing a stale label.
MODEL_NAMES = {
    "Qwen/Qwen3-ASR-1.7B-hf": "Qwen3-ASR",
    "MiniMax-M3": "MiniMax-M3",
    "MiniMax-M3.1-Flash": "MiniMax M3.1 Flash",
    "deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
    "deepseek-v4-pro": "DeepSeek v4 pro",
    "glm-5.3-flash": "GLM 5.3 Flash",
    "mlx-community/Qwen3-VL-4B-Instruct-4bit": "Qwen3-VL-4B",
    "mlx-community/Qwen3.5-4B-4bit": "Qwen3.5-4B",
}
PROVIDER_VENDORS = {"deepseek": "OpenCode Go"}


def _model_name(model_id: str) -> str:
    return MODEL_NAMES.get(model_id) or model_id.rsplit("/", 1)[-1]


def _stage_summary(provider: str, cloud_model: str, local_model: str) -> dict[str, Any]:
    name = (provider or "").strip().lower()
    if name == "cloud":
        name = "minimax"
    is_local = name == "local"
    model_id = local_model if is_local else cloud_model
    summary: dict[str, Any] = {
        "provider": name,
        "provider_name": DISPLAY_NAMES.get(name, name.replace("-", " ").title()),
        "model": model_id,
        "display": _model_name(model_id),
        "location": "local" if is_local else "cloud",
        "local": is_local,
    }
    vendor = PROVIDER_VENDORS.get(name)
    if vendor and not is_local:
        summary["vendor"] = vendor
    return summary


def model_summary() -> dict[str, dict[str, Any]]:
    """The model each pipeline stage will use, with no key values.

    Read from the same environment and config constants as the pipeline, so
    the Settings card cannot drift from what actually runs. Provider names are
    read live because the setup flow rewrites them after the process starts.
    """
    vision = os.environ.get("OLLIE_VISION_PROVIDER", "deepseek")
    notes = os.environ.get("OLLIE_NOTES_PROVIDER", "deepseek")
    notes_cloud_model = (
        config.NOTES_MINIMAX_MODEL if notes.strip().lower() == "minimax"
        else config.NOTES_MODEL
    )
    vision_cloud_model = (
        config.VISION_MINIMAX_MODEL if vision.strip().lower() in ("minimax", "cloud")
        else config.VISION_MODEL
    )
    return {
        "transcription": {
            "provider": "local",
            "provider_name": "On this Mac",
            "model": config.ASR_MODEL_ID,
            "display": _model_name(config.ASR_MODEL_ID),
            "location": "local",
            "local": True,
        },
        "vision": _stage_summary(
            vision, vision_cloud_model, config.VISION_LOCAL_MODEL),
        "notes": _stage_summary(
            notes, notes_cloud_model, config.NOTES_LOCAL_MODEL),
    }


def mark_key_tested(provider: str) -> None:
    _TESTED_KEYS.add(provider.strip().lower())


def mark_key_untested(provider: str) -> None:
    """A replaced key must be tested again, even if the old one was."""
    _TESTED_KEYS.discard(provider.strip().lower())


def key_test_state(provider: str) -> str:
    """``present``, ``tested`` or ``missing`` for one provider."""
    name = _env_name(provider)
    if not name or not config.credential(name):
        return "missing"
    return "tested" if provider.strip().lower() in _TESTED_KEYS else "present"


def _env_name(provider: str) -> str | None:
    return {
        "minimax": config.MINIMAX_KEY_ENV,
        "deepseek": config.DEEPSEEK_KEY_ENV,
    }.get(provider.strip().lower())


def _run(argv: list[str], timeout: float = 3.0) -> tuple[int, str, str]:
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return 127, "", ""
    return result.returncode, result.stdout or "", result.stderr or ""


def _check(identifier: str, label: str, status: str, detail: str,
           fix: str = "") -> dict[str, str]:
    return {
        "id": identifier,
        "label": label,
        "status": status,
        "detail": detail,
        "fix": fix,
    }


def _engine_check() -> dict[str, str]:
    docker = shutil.which("docker")
    orb_app = Path("/Applications/OrbStack.app").exists()
    if not docker:
        fix = ("Open OrbStack, or install it with: " + DEFAULT_FIX_ENGINE
               if not orb_app else "Open OrbStack and wait for it to start.")
        return _check(
            "container_engine", "Container engine", "fail",
            "No container engine was found. Meeting Intelligence runs the "
            "bot in OrbStack.", fix)

    context_code, context_out, _ = _run(["docker", "context", "show"], 3.0)
    info_code, info_out, _ = _run(
        ["docker", "info", "--format", "{{.OperatingSystem}}"], 3.0)
    context = context_out.strip()
    operating_system = info_out.strip()
    if info_code != 0:
        fix = ("Open OrbStack and wait for it to start."
               if orb_app else "Install OrbStack: " + DEFAULT_FIX_ENGINE)
        return _check(
            "container_engine", "Container engine", "fail",
            "The container engine is installed but is not running.",
            fix)

    looks_orbstack = (
        context.lower() == "orbstack"
        or "orbstack" in operating_system.lower()
    )
    if looks_orbstack:
        return _check(
            "container_engine", "Container engine", "ok",
            f"OrbStack is running ({operating_system or context or 'orbstack'}).")
    if context_code != 0 and not context:
        # Docker info succeeded but the context name was unreadable. Treat it
        # as a generic engine rather than guessing.
        return _check(
            "container_engine", "Container engine", "warn",
            "A container engine is running but it could not be identified. "
            "Meeting Intelligence is built for OrbStack. Docker Desktop's "
            "idle CPU and memory use is much higher.",
            DEFAULT_FIX_ENGINE)
    # The exact detail is required by the brief.
    return _check(
        "container_engine", "Container engine", "warn",
        "Meeting Intelligence is built for OrbStack. Docker Desktop's idle "
        "CPU and memory use is much higher.",
        DEFAULT_FIX_ENGINE)


def _image_check(engine_ok: bool) -> dict[str, str]:
    if not engine_ok:
        return _check(
            "bot_image", "Bot image", "fail",
            "The bot image cannot be checked because the container engine is "
            "not running.",
            "Start OrbStack, then rerun this check.")
    code, _, _ = _run(["docker", "image", "inspect", IMAGE], 5.0)
    if code == 0:
        return _check(
            "bot_image", "Bot image", "ok", f"{IMAGE} is built.")
    return _check(
        "bot_image", "Bot image", "fail",
        f"{IMAGE} is not built yet.",
        "Run ./setup.sh, or: cd bot && ./ollie build")


def _ffmpeg_check() -> dict[str, str]:
    path = shutil.which("ffmpeg")
    if path:
        return _check("ffmpeg", "ffmpeg", "ok", f"ffmpeg found at {path}.")
    return _check(
        "ffmpeg", "ffmpeg", "fail", "ffmpeg was not found.",
        "brew install ffmpeg, then rerun ./setup.sh")


def _asr_model_check() -> dict[str, str]:
    root = Path(config.HF_CACHE_DIR)
    # huggingface_hub puts repos under HF_HOME/hub when HF_HOME is set; older
    # layouts and a direct TRANSFORMERS_CACHE put them beside it.
    repos = [
        root / "hub" / "models--Qwen--Qwen3-ASR-1.7B-hf",
        root / "models--Qwen--Qwen3-ASR-1.7B-hf",
    ]
    found = None
    for repo in repos:
        snapshots = repo / "snapshots"
        try:
            for snapshot in snapshots.iterdir() if snapshots.is_dir() else ():
                for item in snapshot.iterdir():
                    if item.is_file() and item.suffix.lower() in (".safetensors", ".bin") \
                            and item.stat().st_size > 100_000_000:
                        found = item
                        break
                if found:
                    break
        except OSError:
            found = None
        if found:
            break
    if found:
        return _check(
            "asr_model", "ASR model", "ok",
            f"Qwen3-ASR is cached under {root}.")
    return _check(
        "asr_model", "ASR model", "warn",
        f"Qwen3-ASR is not cached under {root}. The first transcription "
        "downloads about 3.5 GB.",
        "Run ./setup.sh to download the model once.")


def _silero_check() -> dict[str, str]:
    if importlib.util.find_spec("silero_vad") is not None:
        return _check(
            "silero", "Silero VAD", "ok", "Silero voice detection is available.")
    return _check(
        "silero", "Silero VAD", "fail",
        "The Silero VAD package is not importable.",
        "Run ./setup.sh to reinstall the Python environment.")


def _storage_check(storage_path: str | None) -> dict[str, str]:
    path = Path(storage_path or config.MEETINGS_ROOT)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _check(
            "storage", "Storage folder", "fail",
            f"Cannot create {path}: {exc.strerror or exc}.",
            "Choose a writable folder in the step above.")
    if not path.is_dir():
        return _check(
            "storage", "Storage folder", "fail",
            f"{path} is not a folder.", "Choose a folder path.")
    probe = path / ".meeting-intelligence-write-test"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return _check(
            "storage", "Storage folder", "fail",
            f"{path} is not writable: {exc.strerror or exc}.",
            "Choose a writable folder or fix its permissions.")
    try:
        usage = shutil.disk_usage(path)
        free_gb = usage.free / (1024 ** 3)
        detail = f"{path} is writable, {free_gb:.1f} GB free."
        if free_gb < 2.0:
            return _check(
                "storage", "Storage folder", "warn", detail,
                "Free some disk space before recording long meetings.")
    except OSError:
        detail = f"{path} is writable."
    return _check("storage", "Storage folder", "ok", detail)


def _provider_needed(provider: str) -> bool:
    vision = os.environ.get("OLLIE_VISION_PROVIDER", "deepseek").lower()
    notes = os.environ.get("OLLIE_NOTES_PROVIDER", "deepseek").lower()
    if provider == "minimax":
        return vision in ("minimax", "cloud") or notes == "minimax"
    if provider == "deepseek":
        return vision == "deepseek" or notes == "deepseek"
    return False


def _key_check(provider: str, label: str, purpose: str) -> dict[str, str]:
    state = key_test_state(provider)
    name = DISPLAY_NAMES.get(provider, provider.title())
    if state == "missing":
        if not _provider_needed(provider):
            return _check(
                f"{provider}_key", label, "ok",
                f"{purpose} is not used by the current providers, so no key is needed.")
        return _check(
            f"{provider}_key", label, "fail",
            f"{purpose} needs a {name} key and none is saved.",
            "Paste the key above, or choose the local models.")
    if state == "tested":
        return _check(
            f"{provider}_key", label, "ok",
            f"A {name} key is saved and was tested.")
    return _check(
        f"{provider}_key", label, "warn",
        f"A {name} key is saved but has not been tested.",
        "Press Test next to the key.")


def _memory_check() -> dict[str, str]:
    available_gb = None
    try:
        import psutil

        available_gb = psutil.virtual_memory().available / (1024 ** 3)
    except Exception:
        try:
            code, out, _ = _run(["vm_stat"], 3.0)
            if code == 0:
                page = 4096
                free = 0
                for line in out.splitlines():
                    if line.startswith("Pages free:"):
                        free += int(line.split(":")[1].strip().rstrip("."))
                    elif line.startswith("Pages inactive:"):
                        free += int(line.split(":")[1].strip().rstrip("."))
                available_gb = free * page / (1024 ** 3)
        except Exception:
            available_gb = None
    if available_gb is None:
        return _check(
            "memory", "Free memory", "warn",
            "Free memory could not be measured.",
            "Install psutil with ./setup.sh.")
    detail = f"{available_gb:.1f} GB free."
    if available_gb < 2.0:
        return _check(
            "memory", "Free memory", "warn", detail,
            "Close some applications before a meeting or a local model run.")
    return _check("memory", "Free memory", "ok", detail)


def _collect(storage_path: str | None) -> list[dict[str, str]]:
    engine = _engine_check()
    engine_ok = engine["status"] != "fail"
    return [
        engine,
        _image_check(engine_ok),
        _ffmpeg_check(),
        _asr_model_check(),
        _silero_check(),
        _storage_check(storage_path),
        _key_check("minimax", "MiniMax key", "Reading the shared screen with MiniMax"),
        _key_check("deepseek", "DeepSeek key", "Reading the shared screen and writing the notes"),
        _memory_check(),
    ]


def get_checks(storage_path: str | None = None, *, force: bool = False) -> list[dict[str, str]]:
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE["checks"]
        if not force and cached is not None and now - _CACHE["at"] < CACHE_TTL_S:
            return cached
        checks = _collect(storage_path)
        _CACHE["at"] = now
        _CACHE["checks"] = checks
        return checks


def clear_cache() -> None:
    with _LOCK:
        _CACHE["at"] = 0.0
        _CACHE["checks"] = None
