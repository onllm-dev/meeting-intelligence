from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

def _dotenv_value(path: Path, key: str) -> str | None:
    """Read one key from a .env without loading the file into the environment."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        name, _, value = text.partition("=")
        name = name.strip()
        if name.startswith("export "):
            name = name[len("export "):].strip()
        if name == key:
            return value.strip().strip("'\"") or None
    return None


DEFAULT_MEETINGS_ROOT = Path.home() / "MeetingIntelligence" / "meetings"

# Every location that holds the owner's real data. The suite must never write
# here. The hardcoded /Volumes/Data path is included because realdata tests
# name those recordings directly even when .env is not loaded.
_protected_candidates = [
    os.environ.get("OLLIE_MEETINGS_ROOT"),
    _dotenv_value(REPO_ROOT / ".env", "OLLIE_MEETINGS_ROOT"),
    str(DEFAULT_MEETINGS_ROOT),
    "/Volumes/Data/meetings",
    str(REPO_ROOT / "data"),
]
PROTECTED_ROOTS = tuple(
    Path(value).expanduser()
    for value in dict.fromkeys(value for value in _protected_candidates if value)
)

# backend.config reads OLLIE_ENV_FILE at import time and loads that file. Point
# it at a scratch file before any backend module is imported so the suite never
# reads or writes the user's real .env. An autouse fixture below also pins
# config.ENV_FILE per test for anything that resolves it later.
_TEST_ENV_DIR = Path(tempfile.mkdtemp(prefix="mi-tests-env-"))
os.environ["OLLIE_ENV_FILE"] = str(_TEST_ENV_DIR / ".env")

# Point every app-owned path at a scratch directory before backend.config is
# imported. Otherwise the default DB, lock, thumbs, logs and imported folders
# all resolve into the repo's real data/ directory, and create_app() opens and
# writes the real meetings.db.
_TEST_STATE_DIR = Path(tempfile.mkdtemp(prefix="mi-tests-state-"))
os.environ["OLLIE_DATA_DIR"] = str(_TEST_STATE_DIR / "data")
os.environ["OLLIE_DB_PATH"] = str(_TEST_STATE_DIR / "data" / "meetings.db")
os.environ["OLLIE_THUMBS_DIR"] = str(_TEST_STATE_DIR / "thumbs")
os.environ["OLLIE_LOGS_DIR"] = str(_TEST_STATE_DIR / "logs")
os.environ["OLLIE_PIPELINE_LOCK"] = str(_TEST_STATE_DIR / "pipeline.lock")
os.environ["OLLIE_IMPORTED_DIR"] = str(_TEST_STATE_DIR / "imported")
os.environ["OLLIE_MEETINGS_ROOT"] = str(_TEST_STATE_DIR / "meetings")

# backend.pipeline.io refuses any write under one of these roots while this
# variable is set. Belt and braces for the mtime guard below.
os.environ["OLLIE_READONLY_ROOTS"] = os.pathsep.join(
    str(root) for root in PROTECTED_ROOTS)


@pytest.fixture(autouse=True)
def _never_use_the_real_env_file(tmp_path: Path, monkeypatch):
    """Every test writes keys to its own temp .env, never the repo-root one."""
    from backend import config

    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    # No background retention sweep may run against real recordings when a test
    # builds the app with the watcher on. Point the default root at a path that
    # does not exist and keep the first sweep effectively forever away.
    monkeypatch.setattr(config, "MEETINGS_ROOT", tmp_path / "no-real-recordings")
    monkeypatch.setattr(config, "RETENTION_START_DELAY_S", 10 ** 9)


def _snapshot_mtimes(root: Path) -> dict[str, int]:
    """Stat-only snapshot of every file under root. No reads, no writes."""
    snapshot: dict[str, int] = {}
    if not root.is_dir():
        return snapshot
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                snapshot[str(path)] = path.stat().st_mtime_ns
            except OSError:
                continue
    return snapshot


@pytest.fixture(scope="session", autouse=True)
def _real_data_is_never_modified():
    """Fail the session if any real recording or the real data/ dir changed.

    The snapshot is stat-only, so it is cheap even with thousands of files.
    A test that writes into a real folder is a bug: it destroys the owner's
    processed artifacts. This turns that into a loud failure instead of silent
    corruption.
    """
    before = {root: _snapshot_mtimes(root) for root in PROTECTED_ROOTS}
    yield
    problems: list[str] = []
    for root, snapshot in before.items():
        after = _snapshot_mtimes(root)
        added = sorted(set(after) - set(snapshot))
        removed = sorted(set(snapshot) - set(after))
        changed = sorted(
            path for path in set(snapshot) & set(after)
            if snapshot[path] != after[path])
        if added or removed or changed:
            problems.append(
                f"{root}: {len(added)} added, {len(removed)} removed, "
                f"{len(changed)} modified")
            for path in (added + removed + changed)[:10]:
                problems.append(f"  {path}")
    if problems:
        pytest.fail(
            "tests wrote into real data; every test must use tmp_path:\n"
            + "\n".join(problems), pytrace=False)


SYNTHETIC = REPO_ROOT / "tests" / "fixtures" / "recordings" / "synthetic_small"
REAL_RECORDING_1 = Path("/Volumes/Data/meetings/xsk-nxgq-gqr_20261029T170044Z")
REAL_RECORDING_2 = Path("/Volumes/Data/meetings/frc-gohr-iyz_20261030T082129Z")
REAL_RECORDING_3 = Path("/Volumes/Data/meetings/kmq-yswt-yfp_20261030T085220Z")

# The raw capture files a real recording needs. Retention cleans old recordings
# down to processed/ only, so a mounted directory is not enough: without these
# the tests would fail, and the ones that rerun a stage would overwrite the
# surviving processed artifacts with empty output.
RAW_RECORDING_FILES = ("meta.json", "events.jsonl", "audio/index.jsonl")


def require_raw_recording(path: Path) -> Path:
    """Skip unless the real recording is mounted with its raw files intact."""
    if not path.is_dir():
        pytest.skip(f"real recording not mounted: {path}")
    missing = [name for name in RAW_RECORDING_FILES if not (path / name).is_file()]
    if missing:
        pytest.skip(f"real recording has no raw files (cleaned to processed/): "
                    f"{path.name} is missing {', '.join(missing)}")
    return path


def _copy_recording(source: Path, destination: Path) -> Path:
    """Copy a real recording into a temp dir, leaving the original untouched.

    The raw tree and processed/ are copied because the stages read them. The
    `analysis/` review folder (contact sheets, speaker splits) is not read by
    any test and is skipped, which keeps the copy small. AppleDouble files are
    skipped too.
    """
    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = {name for name in names if name.startswith("._")
                   or name == ".DS_Store"}
        if Path(directory) == source:
            skipped.add("analysis")
        return skipped

    shutil.copytree(source, destination, ignore=ignore, dirs_exist_ok=True)
    return destination


@pytest.fixture
def real_recording_copy(tmp_path: Path):
    """Return a function that copies a real recording into this test's tmp_path.

    The copy is what the test runs against, so a stage rerun can never touch
    the owner's real folder. Skips when the raw files are missing, exactly as
    the old direct-path tests did.
    """
    def copy(source: Path) -> Path:
        require_raw_recording(source)
        return _copy_recording(source, tmp_path / source.name)
    return copy


@pytest.fixture
def synth_copy(tmp_path: Path) -> Path:
    destination = tmp_path / "synthetic_small"
    shutil.copytree(SYNTHETIC, destination)
    return destination


@pytest.fixture
def tmp_store(tmp_path: Path):
    from backend import config, store

    previous = store.DB_PATH
    previous_imported = config.IMPORTED_DIR
    store.configure(tmp_path / "meetings.db")
    config.IMPORTED_DIR = tmp_path / "imported"
    store.init_db()
    yield store
    store.configure(previous)
    config.IMPORTED_DIR = previous_imported
    assert config.DB_PATH  # keep the import used


def fake_vad(audio: np.ndarray, sample_rate: int = 16000) -> list[tuple[int, int]]:
    """Deterministic VAD for tests: one region when there is audible energy."""
    if len(audio) == 0:
        return []
    level = float(np.sqrt(np.mean(np.square(audio.astype(np.float64)))))
    if level < 0.005:
        return []
    return [(0, len(audio))]


class FakeAsrBackend:
    """Deterministic ASR backend. Never loads a model."""

    model_id = "fake-qwen3-asr"

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.contexts: list[str | None] = []

    def transcribe(self, audio: np.ndarray, language: str | None = None,
                   context: str | None = None) -> dict:
        self.calls.append({"samples": len(audio), "language": language,
                           "context": context})
        self.contexts.append(context)
        index = len(self.calls)
        if language == "hi":
            return {"text": "नमस्ते ये मीटिंग है", "language": "Hindi"}
        if index % 2 == 0:
            return {"text": "तो ये देखो the manager की बात", "language": "Hindi"}
        return {"text": "hello this is a test", "language": "English"}

    def close(self) -> None:
        pass


def _response(text: str, *, seconds: float = 0.01, cost: float = 0.0) -> dict:
    return {
        "text": text, "reasoning": "", "seconds": seconds,
        "error": None, "finish_reason": "end_turn",
        "prompt_tokens": 100, "completion_tokens": 40,
        "reasoning_tokens": 0, "cached_tokens": 0, "cost": cost,
    }


class FakeVisionProvider:
    """Deterministic structured vision output. Never loads a model."""

    provider = "fake"
    model_id = "fake-vision"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.failures: dict[str, int] = {}
        self.invalid_once: set[str] = set()

    def describe(self, image_path: Path, prompt: str | None = None) -> dict:
        key = str(image_path)
        self.calls.append(key)
        if key in self.invalid_once:
            self.invalid_once.discard(key)
            return _response('{"title": "Q3 pipeline')
        payload = {
            "screen_type": "slide",
            "title": "Q3 pipeline review",
            "ocr_text": "Q3 Pipeline Review\nAction plan\nPipeline grew 18 percent",
            "bullets": ["Action plan for the quarter", "Pipeline grew 18 percent"],
            "tables": [],
            "charts": [{"type": "bar", "title": "Pipeline", "axes": ["quarter", "value"],
                        "series": ["18 percent"]}],
            "language": "en",
            "key_facts": ["Pipeline grew 18 percent quarter over quarter"],
            "confidence": 0.9,
        }
        return _response(json.dumps(payload))

    def close(self) -> None:
        pass


class FakeNotesProvider:
    """Notes output citing real ids read from the prompt. Never loads a model."""

    provider = "fake"
    model_id = "fake-notes"
    block_tokens = 2000
    merge_tokens = 4500

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.invalid_once = False

    def _ids(self, user: str) -> tuple[list[str], list[str]]:
        segments = list(dict.fromkeys(re.findall(r"\bs_\d{6}\b", user)))
        frames = list(dict.fromkeys(re.findall(r"\bf_\d{6}\b", user)))
        return segments, frames

    def chat(self, messages: list[dict], max_tokens: int) -> dict:
        user = str(messages[-1].get("content") or "")
        self.calls.append(user)
        if self.invalid_once:
            self.invalid_once = False
            return _response("not json")
        segments, frames = self._ids(user)
        segment = segments[0] if segments else None
        frame = frames[0] if frames else None
        citations = [value for value in (segment, frame) if value]
        if not citations:
            return _response(json.dumps({
                "schema_version": 1, "summary": [], "decisions": [],
                "action_items": [], "topics": [], "screen_insights": [],
            }))
        summary = [{"text": "The team reviewed the action plan.",
                    "citations": [citations[0]]}]
        decisions = [{"text": "The action plan stays as the plan of record.",
                      "citations": [citations[0]]}]
        actions = [{"text": "Send the revised deck to the client.",
                    "owner": "Tushar", "due": None, "citations": citations}]
        topics = [{"title": "Q3 pipeline", "start_ms": 0, "end_ms": 1000,
                   "summary": "Pipeline review", "citations": [citations[0]]}]
        insights = []
        if frame:
            insights = [{"frame_id": frame, "title": "Q3 pipeline review",
                         "insights": [{"text": "The slide lists the action plan.",
                                       "citations": citations}]}]
        return _response(json.dumps({
            "schema_version": 1,
            "meeting_id": "synthetic",
            "model": self.model_id,
            "summary": summary,
            "decisions": decisions,
            "action_items": actions,
            "topics": topics,
            "screen_insights": insights,
        }))

    def close(self) -> None:
        pass


class FakeOllie:
    """In-process stand-in for the bot CLI. No subprocess, no Google join."""

    def __init__(self) -> None:
        self.running = False
        self.refresh: dict | None = None
        self.joined: list[tuple[str, str]] = []
        self.left = 0

    def is_active(self) -> bool:
        return self.running

    def join(self, meeting_url: str, display_name: str = "Notetaker") -> dict:
        from backend import ollie

        code = ollie.parse_meeting_url(meeting_url)
        self.running = True
        self.joined.append((meeting_url, display_name))
        return {"meeting_code": code, "meeting_url": meeting_url,
                "display_name": display_name, "launched_at": "2026-10-30T00:00:00Z",
                "status": "joining"}

    def leave(self, display_name: str = "the agent") -> dict:
        self.running = False
        self.left += 1
        return {"returncode": 0, "stdout": "stopped"}

    def refresh_meeting(self, meeting: dict) -> dict:
        return self.refresh or {}

    def discover(self, meeting_code: str, since_ms: int | None = None):
        return None

    def read_state(self, recording):
        return {}
