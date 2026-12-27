"""Runtime configuration for the Ollie meeting pipeline.

ASR stays local. Vision and notes default to DeepSeek v4.1 flash through the
OpenCode Go gateway, with MiniMax and local MLX models as configurable
options. Credentials come from environment variables
only and are read at call time, never at import time, so a key value is never
stored in this module, in logs, or in artifacts.

Values can be overridden with environment variables so tests can point at a
temporary DB or a fixture recording directory.
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_env_file(path: Path | str) -> list[str]:
    """Load a repo-root .env without overriding variables already exported.

    Values are never printed or logged. Returns the names that were set, not
    their values. `.env` is gitignored; `.env.example` holds the placeholders.
    """
    path = Path(path)
    if not path.is_file():
        return []
    loaded: list[str] = []
    try:
        from dotenv import dotenv_values
    except ImportError:
        pairs = _parse_env_file(path)
    else:
        try:
            values = dotenv_values(path) or {}
        except Exception:
            pairs = _parse_env_file(path)
        else:
            pairs = {key: value for key, value in values.items() if value is not None}
    for key, value in pairs.items():
        if not key or key in os.environ:
            continue
        os.environ[key] = str(value)
        loaded.append(key)
    return loaded


def _parse_env_file(path: Path) -> dict[str, str]:
    """Minimal KEY=VALUE parser used when python-dotenv is not installed."""
    pairs: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return pairs
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, _, value = text.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            pairs[key] = value
    return pairs


# The env file the setup wizard writes to. OLLIE_ENV_FILE lets tests point at a
# temporary file so a real .env is never touched.
ENV_FILE = Path(os.environ.get("OLLIE_ENV_FILE", REPO_ROOT / ".env"))

# Load the repo-root .env once at startup, before any setting is read. An
# already-exported variable wins over the file.
load_env_file(ENV_FILE)

DATA_DIR = Path(os.environ.get("OLLIE_DATA_DIR", REPO_ROOT / "data"))
DB_PATH = Path(os.environ.get("OLLIE_DB_PATH", DATA_DIR / "meetings.db"))
THUMBS_DIR = Path(os.environ.get("OLLIE_THUMBS_DIR", DATA_DIR / "thumbs"))
LOGS_DIR = Path(os.environ.get("OLLIE_LOGS_DIR", DATA_DIR / "logs"))
LOCK_PATH = Path(os.environ.get("OLLIE_PIPELINE_LOCK", DATA_DIR / "pipeline.lock"))
# Imported (shared) meetings live in the app's own data directory, never on
# the raw recording drive, so the raw-retention sweep cannot touch them.
IMPORTED_DIR = Path(os.environ.get("OLLIE_IMPORTED_DIR", DATA_DIR / "imported"))

# Raw recordings live under an app-owned folder by default, so a fresh install
# works with no external drive. Set OLLIE_MEETINGS_ROOT to use another location,
# for example a folder on an external drive. Processed artifacts go next
# to the recording under <recording>/processed/ and are never written into
# audio/ or frames/. The bot reads the same variable, so both agree.
MEETINGS_ROOT = Path(os.environ.get(
    "OLLIE_MEETINGS_ROOT", Path.home() / "MeetingIntelligence" / "meetings"))

# bot/ is owned by another component. The app only calls its CLI.
BOT_DIR = REPO_ROOT / "bot"
OLLIE_CLI = Path(os.environ.get("OLLIE_BOT_CLI", BOT_DIR / "ollie"))

PIPELINE_VERSION = "0.7-m7"
ASR_MODEL_ID = os.environ.get("OLLIE_ASR_MODEL", "Qwen/Qwen3-ASR-1.7B-hf")
ASR_SAMPLE_RATE = 16000

# ---------------------------------------------------------------- M4 vision
# Provider is per stage and read from the environment. Cloud is the default;
# the local MLX path is the fallback for offline or private runs.
VISION_PROVIDER = os.environ.get("OLLIE_VISION_PROVIDER", "deepseek")
VISION_MODEL = os.environ.get("OLLIE_VISION_MODEL", "deepseek-v4.1-flash")
VISION_FALLBACK_MODEL = os.environ.get(
    "OLLIE_VISION_FALLBACK_MODEL", "glm-5.3-flash")
VISION_MINIMAX_MODEL = os.environ.get("OLLIE_VISION_MINIMAX_MODEL", "MiniMax-M3")
VISION_LOCAL_MODEL = os.environ.get(
    "OLLIE_VISION_LOCAL_MODEL", "mlx-community/Qwen3-VL-4B-Instruct-4bit")
# DeepSeek reasons before it answers, so the cap must leave room for the
# reasoning tokens or the answer comes back empty.
VISION_MAX_TOKENS = int(os.environ.get("OLLIE_VISION_MAX_TOKENS", "2500"))
VISION_PROMPT_VERSION = "v1"

# ---------------------------------------------------------------- M5 notes
NOTES_PROVIDER = os.environ.get("OLLIE_NOTES_PROVIDER", "deepseek")
NOTES_MODEL = os.environ.get("OLLIE_NOTES_MODEL", "deepseek-v4.1-flash")
NOTES_MINIMAX_MODEL = os.environ.get("OLLIE_NOTES_MINIMAX_MODEL", "MiniMax-M3")
NOTES_LOCAL_MODEL = os.environ.get(
    "OLLIE_NOTES_LOCAL_MODEL", "mlx-community/Qwen3.5-4B-4bit")
# v3 keeps the speech-first evidence rules and adds the English-only output
# rules: Hindi and Hinglish are translated by meaning, loanwords and names use
# their normal English spelling, and romanized ASR text is never quoted.
# v4 adds chat command lines (c_ ids) to the evidence and the rule that
# pinned actions and highlights are added separately.
NOTES_PROMPT_VERSION = "v4"
# Contiguous evidence block size in characters, from the benchmark harness.
NOTES_BLOCK_CHARS = int(os.environ.get("OLLIE_NOTES_BLOCK_CHARS", "7600"))
# Cloud caps from the benchmark; local MLX caps are much smaller and are set on
# the local provider itself.
NOTES_CLOUD_BLOCK_TOKENS = int(os.environ.get("OLLIE_NOTES_BLOCK_TOKENS", "16000"))
NOTES_CLOUD_MERGE_TOKENS = int(os.environ.get("OLLIE_NOTES_MERGE_TOKENS", "24000"))
NOTES_LOCAL_BLOCK_TOKENS = int(os.environ.get("OLLIE_NOTES_LOCAL_BLOCK_TOKENS", "2000"))
NOTES_LOCAL_MERGE_TOKENS = int(os.environ.get("OLLIE_NOTES_LOCAL_MERGE_TOKENS", "4500"))

# Cloud endpoints and credential variable names. Values are read at call time
# by `credential()`; no secret is ever stored here.
MINIMAX_BASE_URL = os.environ.get(
    "OLLIE_MINIMAX_BASE_URL", "https://api.minimax.io/anthropic")
DEEPSEEK_BASE_URL = os.environ.get(
    "OLLIE_DEEPSEEK_BASE_URL", "https://opencode.ai/inference/go/v1")
MINIMAX_KEY_ENV = "OLLIE_MINIMAX_API_KEY"
DEEPSEEK_KEY_ENV = "OLLIE_DEEPSEEK_API_KEY"
HTTP_TIMEOUT_S = float(os.environ.get("OLLIE_HTTP_TIMEOUT_S", "900"))

# Per-million-token prices in USD, from the benchmark report (2026-10-30).
MODEL_PRICES = {
    "deepseek-v4.1-flash": {"in": 0.15, "cache": 0.003, "out": 0.60},
    "deepseek-v4-pro": {"in": 0.66, "cache": 0.022, "out": 1.98},
    "MiniMax-M3": {"in": 0.30, "cache": 0.06, "out": 1.20},
    "MiniMax-M3.1-Flash": {"in": 0.15, "cache": 0.015, "out": 0.60},
}


def credential(name: str) -> str | None:
    """Read a credential from the environment at call time."""
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None

# M3 frame selection defaults (plan section P6). The per-meeting budget uses
# the call duration; min_frames is a floor for every call (so a 6 minute call
# never gets fewer frames than a 2 minute one), and max_frames caps every call.
FRAMES_PER_HOUR = 40
MIN_FRAMES = 12
MAX_FRAMES = 60
MIN_GAP_S = 5.0
COVERAGE_GAP_S = 300.0
SLIDE_CHANGE_SHARE = 0.4
DEDUPE_DHASH_HAMMING = 4
CUE_WINDOW_PRE_MS = 2000
CUE_WINDOW_POST_MS = 6000
CUE_PROXIMITY_DECAY_MS = 6000
CUE_TIME_OFFSET_MS = 300
SLIDE_CHANGE_DHASH = 10
CUES_DEDUPE_WINDOW_MS = 8000
TOPIC_SHIFT_WINDOW_MS = 60000
TOPIC_SHIFT_JACCARD = 0.10

# Transliteration choice, fixed after the 2026-10-30 benchmark. The `akf`
# candidate stays, with the loanword defects fixed. Version 3 maps the
# Devanagari danda and double danda to a period in the Roman copy.
TRANSLIT_METHOD = os.environ.get("OLLIE_TRANSLIT_METHOD", "akf")
TRANSLIT_VERSION = os.environ.get("OLLIE_TRANSLIT_VERSION", "3")

# Retention: raw audio, frames and events are deleted after this many days.
# Processed notes, selected frames and transcript artifacts are kept.
RAW_RETENTION_DAYS = int(os.environ.get("OLLIE_RAW_RETENTION_DAYS", "7"))

# Defaults that are also stored in the settings row.
DEFAULT_SETTINGS = {
    "agent_name": "Notetaker",
    # The human sharing a meeting. Kept separate from the bot name so a
    # recipient sees "Shared by <person>", not the bot label.
    "user_name": "",
    "storage_path": str(MEETINGS_ROOT),
    "frames_per_hour": 40,
    "min_frames": 12,
    "max_frames": 60,
    "retention_days": RAW_RETENTION_DAYS,
    # Kept for older databases. The settings API reports the effective
    # provider and model from the constants above, not these stored strings.
    "vision_model": "deepseek:deepseek-v4.1-flash",
    "notes_model": "deepseek:deepseek-v4.1-flash",
    "chat_enabled": 1,
    # First-run onboarding is done once the wizard finishes. 0 shows the
    # wizard at startup; Settings can reopen it.
    "onboarded": 0,
    # Terms the transcriber should expect, used as ASR context biasing
    # together with the meeting's participant names.
    "vocabulary": ["Hinglish"],
}

# Downloaded weights. Defaults to an app-owned folder; set HF_HOME to reuse an
# existing cache. The runner passes this to every model subprocess.
HF_CACHE_DIR = Path(os.environ.get("HF_HOME",
                                   Path.home() / "MeetingIntelligence" / "models"))
# Silero VAD ships its ONNX weights inside the wheel. Keeping torch's hub cache
# under HF_HOME together with the app keeps all model files in one place.
os.environ.setdefault("TORCH_HOME", str(HF_CACHE_DIR / "torch"))

# A local model stage is refused when free memory is below this. Cloud stages
# skip the guard because no model is resident. Tests may monkeypatch the value
# or point it at a fake reader.
MIN_FREE_MEMORY_GB = float(os.environ.get("OLLIE_MIN_FREE_MEMORY_GB", "1.0"))
MEMORY_GUARD_ATTEMPTS = int(os.environ.get("OLLIE_MEMORY_GUARD_ATTEMPTS", "3"))
MEMORY_GUARD_DELAY_S = float(os.environ.get("OLLIE_MEMORY_GUARD_DELAY_S", "2.0"))

# A bot meeting that is still joining or recording is only marked failed after
# this grace period, so a process that has not written its pidfile yet is not
# reported as dead.
BOT_START_GRACE_S = float(os.environ.get("OLLIE_BOT_START_GRACE_S", "75"))

# The server watches a joining or recording call itself and queues processing as
# soon as the bot finishes. Auto-processing must never depend on a browser tab
# polling /api/ollie/status.
BOT_WATCH_INTERVAL_S = float(os.environ.get("OLLIE_BOT_WATCH_INTERVAL_S", "1.5"))

# Raw-retention runs in the server lifespan. It waits a short moment after
# startup so the database and settings are ready, then runs once a day.
RETENTION_START_DELAY_S = float(os.environ.get("OLLIE_RETENTION_START_DELAY_S", "10"))
RETENTION_INTERVAL_S = float(os.environ.get("OLLIE_RETENTION_INTERVAL_S", "86400"))


def ensure_dirs() -> None:
    """Create app-owned directories. Never touches the recording drive."""
    for path in (DATA_DIR, DB_PATH.parent, THUMBS_DIR, LOGS_DIR, IMPORTED_DIR):
        path.mkdir(parents=True, exist_ok=True)


def processed_dir(recording_path: Path) -> Path:
    return Path(recording_path) / "processed"


def stage_dir(recording_path: Path) -> Path:
    return processed_dir(recording_path) / "stage"
