"""M7 part 2: resumability, memory guard, bot failure handling and keys."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import (REPO_ROOT, FakeAsrBackend, FakeNotesProvider,
                      FakeVisionProvider, fake_vad)
from backend import config, main, ollie, store
from backend.pipeline import io, memory, notes, runner, stage, vision


# --------------------------------------------------------------------- helpers
class CrashAsr(FakeAsrBackend):
    """Fails on the Nth segment, after earlier segments were transcribed."""

    def __init__(self, fail_at: int = 2) -> None:
        super().__init__()
        self.fail_at = fail_at

    def transcribe(self, audio, language=None, context=None):
        if len(self.calls) + 1 >= self.fail_at:
            raise RuntimeError("simulated ASR crash")
        return super().transcribe(audio, language, context)


class LocalFakeVision(FakeVisionProvider):
    provider = "local"


class LocalFakeNotes(FakeNotesProvider):
    provider = "local"


def _run(meeting_id: str, **kwargs):
    kwargs.setdefault("asr_backend", FakeAsrBackend())
    kwargs.setdefault("vad", fake_vad)
    kwargs.setdefault("vision_provider", FakeVisionProvider())
    kwargs.setdefault("notes_provider", FakeNotesProvider())
    return runner.run_pipeline(meeting_id, **kwargs)


def _meeting(tmp_store, recording: Path) -> str:
    return tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(recording),
        status="recorded")


def _done_times(recording: Path, names: tuple[str, ...]) -> dict[str, str]:
    result = {}
    for name in names:
        payload = io.read_json(config.stage_dir(recording) / f"{name}.done") or {}
        result[name] = payload.get("finished_at") or ""
    return result


def _write_recording(root: Path, code: str, state: str, *, audio: bool,
                     events: list[dict] | None = None) -> Path:
    directory = root / f"{code}_20261104T000000Z"
    directory.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
    (directory / "meta.json").write_text(json.dumps({
        "meeting_code": code,
        "meeting_url": f"https://meet.google.com/{code}",
        "started_at": now,
        "state": state,
        "participants": {"p1": "Tushar"},
        "counts": {"frames": 0},
    }), encoding="utf-8")
    (directory / "events.jsonl").write_text(
        "\n".join(json.dumps(event) for event in (events or [])) + "\n",
        encoding="utf-8")
    audio_dir = directory / "audio"
    audio_dir.mkdir(exist_ok=True)
    (audio_dir / "index.jsonl").write_text("", encoding="utf-8")
    if audio:
        track = audio_dir / "track-1"
        track.mkdir(exist_ok=True)
        payload = b"RIFF" + b"\x00" * 16000
        (track / "chunk-000000.wav").write_bytes(payload)
        (audio_dir / "index.jsonl").write_text(json.dumps({
            "track_id": "track-1", "seq": 0, "file": "audio/track-1/chunk-000000.wav",
            "silence": False, "duration_ms": 500.0,
        }) + "\n", encoding="utf-8")
    return directory


class _Result:
    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


def _stopped_adapter(root: Path) -> ollie.OllieAdapter:
    return ollie.OllieAdapter(
        cli=root / "ollie", meetings_root=root,
        run=lambda *args, **kwargs: _Result("not running (no pidfile)\n"),
        popen=lambda *args, **kwargs: None,
    )


# ------------------------------------------------------------------ resumable
def test_crash_mid_asr_resumes_at_the_failed_stage(tmp_store, synth_copy: Path,
                                                   monkeypatch):
    meeting_id = _meeting(tmp_store, synth_copy)
    with pytest.raises(RuntimeError):
        _run(meeting_id, asr_backend=CrashAsr(fail_at=2))

    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["status"] == "failed"
    assert not (config.stage_dir(synth_copy) / "p2.done").exists()
    before = _done_times(synth_copy, ("p0", "p1"))

    second = _run(meeting_id)
    assert second["stages"]["p1"] == {"skipped": True}
    assert second["stages"]["p2"] != {"skipped": True}
    assert _done_times(synth_copy, ("p0", "p1")) == before
    assert (config.stage_dir(synth_copy) / "p2.done").exists()
    assert tmp_store.get_meeting(meeting_id)["status"] == "ready"


def test_partial_or_deleted_output_is_never_treated_as_done(tmp_store,
                                                            synth_copy: Path):
    meeting_id = _meeting(tmp_store, synth_copy)
    _run(meeting_id)

    # A done marker without its declared output is stale.
    (synth_copy / "processed" / "notes.json").unlink()
    second = _run(meeting_id)
    assert second["stages"]["p8"] != {"skipped": True}
    assert second["stages"]["p9"] != {"skipped": True}
    assert (synth_copy / "processed" / "notes.json").exists()

    # A partial output without a done marker is also re-run.
    (config.stage_dir(synth_copy) / "p3.done").unlink()
    third = _run(meeting_id)
    assert third["stages"]["p3"] != {"skipped": True}
    assert third["stages"]["p4"] != {"skipped": True}
    assert (config.stage_dir(synth_copy) / "p3.done").exists()


def test_stale_lock_from_a_dead_pid_is_recovered(tmp_path: Path, monkeypatch):
    lock_path = tmp_path / "pipeline.lock"
    lock_path.write_text("2000000\n", encoding="utf-8")
    monkeypatch.setattr(config, "LOCK_PATH", lock_path)
    with runner.pipeline_lock():
        assert lock_path.read_text(encoding="utf-8").strip() == str(os.getpid())
    assert lock_path.read_text(encoding="utf-8").strip() == ""


def test_version_bump_invalidates_only_affected_and_downstream(tmp_store,
                                                               synth_copy: Path,
                                                               monkeypatch):
    meeting_id = _meeting(tmp_store, synth_copy)
    _run(meeting_id)

    monkeypatch.setattr(config, "TRANSLIT_VERSION", "4-test")
    second = _run(meeting_id)
    assert second["stages"]["p1"] == {"skipped": True}
    assert second["stages"]["p2"] == {"skipped": True}
    assert second["stages"]["p3"] != {"skipped": True}
    for name in ("p4", "p5", "p6", "p7", "p8", "p9"):
        assert second["stages"][name] != {"skipped": True}, name
    done = io.read_json(config.stage_dir(synth_copy) / "p3.done")
    assert done["config"]["version"] == "4-test"

    monkeypatch.setattr(vision, "PROMPT_VERSION", "v2-test")
    before = _done_times(synth_copy, ("p0", "p1", "p2", "p3", "p4", "p5", "p6"))
    third = _run(meeting_id)
    for name in ("p1", "p2", "p3", "p4", "p5", "p6"):
        assert third["stages"][name] == {"skipped": True}, name
    assert _done_times(synth_copy, ("p0", "p1", "p2", "p3", "p4", "p5", "p6")) == before
    assert third["stages"]["p7"] != {"skipped": True}
    assert third["stages"]["p8"] != {"skipped": True}
    assert third["stages"]["p9"] != {"skipped": True}
    done = io.read_json(config.stage_dir(synth_copy) / "p7.done")
    assert done["config"]["prompt_version"] == "v2-test"


# ------------------------------------------------------------------- memory
def test_free_memory_uses_psutil_then_falls_back_to_vm_stat(monkeypatch):
    monkeypatch.setattr(memory, "_psutil_free_gb", lambda: 3.25)
    assert memory.free_memory_gb() == 3.25
    monkeypatch.setattr(memory, "_psutil_free_gb", lambda: None)
    monkeypatch.setattr(memory, "_vm_stat_free_gb", lambda: 2.5)
    assert memory.free_memory_gb() == 2.5


def test_vm_stat_parser_reads_page_size_and_reclaimable_pages(monkeypatch):
    class Result:
        returncode = 0
        stdout = (
            "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            "Pages free:                         1000.\n"
            "Pages inactive:                     2000.\n"
            "Pages speculative:                   500.\n"
        )

    monkeypatch.setattr(memory.subprocess, "run", lambda *args, **kwargs: Result())
    expected = (1000 + 2000 + 500) * 16384 / 1_000_000_000
    assert abs((memory._vm_stat_free_gb() or 0) - expected) < 1e-9


def test_memory_guard_retries_then_succeeds():
    readings = iter([0.2, 0.4, 4.0])
    visited: list[float] = []

    def reader():
        value = next(readings)
        visited.append(value)
        return value

    result = memory.ensure_free_memory(
        "test", required_gb=1.0, attempts=3, delay_s=0, reader=reader)
    assert result == 4.0
    assert visited == [0.2, 0.4, 4.0]


def test_low_memory_fails_the_asr_stage_with_a_retryable_message(
        tmp_store, synth_copy: Path, monkeypatch):
    monkeypatch.setattr(config, "MIN_FREE_MEMORY_GB", 8.0)
    monkeypatch.setattr(config, "MEMORY_GUARD_ATTEMPTS", 1)
    monkeypatch.setattr(config, "MEMORY_GUARD_DELAY_S", 0.0)
    monkeypatch.setattr(memory, "free_memory_gb", lambda: 0.5)

    meeting_id = _meeting(tmp_store, synth_copy)
    with pytest.raises(memory.MemoryGuardError):
        _run(meeting_id, asr_backend=None)

    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["status"] == "failed"
    assert "Not enough free memory for the local ASR model" in meeting["error"]
    assert "Reprocess" in meeting["error"]
    assert not (config.stage_dir(synth_copy) / "p2.done").exists()

    # The failure left no done marker, so the existing Reprocess path resumes.
    monkeypatch.setattr(memory, "free_memory_gb", lambda: 16.0)
    assert _run(meeting_id)["stages"]["p2"] != {"skipped": True}
    assert tmp_store.get_meeting(meeting_id)["status"] == "ready"


def test_cloud_and_injected_providers_skip_the_memory_guard(
        tmp_store, synth_copy: Path, monkeypatch):
    monkeypatch.setattr(memory, "free_memory_gb", lambda: 0.0)
    monkeypatch.setattr(
        memory, "ensure_free_memory",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("guard called")))
    meeting_id = _meeting(tmp_store, synth_copy)
    _run(meeting_id)
    assert tmp_store.get_meeting(meeting_id)["status"] == "ready"


def test_local_vision_fallback_is_guarded(tmp_store, synth_copy: Path,
                                          monkeypatch):
    monkeypatch.setattr(config, "MIN_FREE_MEMORY_GB", 8.0)
    monkeypatch.setattr(config, "MEMORY_GUARD_ATTEMPTS", 1)
    monkeypatch.setattr(config, "MEMORY_GUARD_DELAY_S", 0.0)
    monkeypatch.setattr(memory, "free_memory_gb", lambda: 0.5)

    meeting_id = _meeting(tmp_store, synth_copy)
    with pytest.raises(memory.MemoryGuardError):
        _run(meeting_id, vision_provider=LocalFakeVision())
    meeting = tmp_store.get_meeting(meeting_id)
    assert "the local vision model" in meeting["error"]
    assert not (config.stage_dir(synth_copy) / "p7.done").exists()

    monkeypatch.setattr(memory, "free_memory_gb", lambda: 16.0)
    assert _run(meeting_id)["stages"]["p7"] != {"skipped": True}
    assert tmp_store.get_meeting(meeting_id)["status"] == "ready"


def test_local_notes_fallback_is_guarded(tmp_store, synth_copy: Path,
                                         monkeypatch):
    monkeypatch.setattr(config, "MIN_FREE_MEMORY_GB", 8.0)
    monkeypatch.setattr(config, "MEMORY_GUARD_ATTEMPTS", 1)
    monkeypatch.setattr(config, "MEMORY_GUARD_DELAY_S", 0.0)
    monkeypatch.setattr(memory, "free_memory_gb", lambda: 0.5)

    meeting_id = _meeting(tmp_store, synth_copy)
    with pytest.raises(memory.MemoryGuardError):
        _run(meeting_id, notes_provider=LocalFakeNotes())
    meeting = tmp_store.get_meeting(meeting_id)
    assert "the local notes model" in meeting["error"]
    assert not (config.stage_dir(synth_copy) / "p8.done").exists()

    monkeypatch.setattr(memory, "free_memory_gb", lambda: 16.0)
    assert _run(meeting_id)["stages"]["p8"] != {"skipped": True}
    assert tmp_store.get_meeting(meeting_id)["status"] == "ready"


# --------------------------------------------------------------- bot states
@pytest.mark.parametrize("state", sorted(ollie.FAILED_STATES))
def test_every_bot_failure_state_is_failed_with_its_reason(state):
    status = ollie.derive_status({"state": state})
    assert status["status"] == "failed"
    assert status["error"] == state
    assert status["state"] == state


def test_terminal_event_overrides_a_stale_recording_meta():
    events = [
        {"type": "meeting_joined", "ts_ms": 1000},
        {"type": "bot_finished", "state": "denied", "leave_reason": "denied"},
    ]
    status = ollie.derive_status({"state": "recording"}, events)
    assert status["status"] == "failed"
    assert status["error"] == "denied"
    assert status["state"] == "denied"


def test_partial_crash_with_audio_is_offered_not_auto_processed(tmp_path: Path):
    root = tmp_path / "meetings"
    root.mkdir()
    recording = _write_recording(root, "abc-defg-hij", "crashed", audio=True)
    adapter = _stopped_adapter(root)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    updates = adapter.refresh_meeting({
        "meeting_code": "abc-defg-hij", "created_at": now,
    })
    assert updates["status"] == "recorded"
    assert updates["error"].startswith("Partial recording")
    assert updates["bot_state"] == "crashed"
    assert ollie.is_normal_leave(updates["bot_state"], updates.get("leave_reason")) is False


def test_failed_bot_without_audio_stays_failed(tmp_path: Path):
    root = tmp_path / "meetings"
    root.mkdir()
    _write_recording(root, "abc-defg-hij", "crashed", audio=False)
    adapter = _stopped_adapter(root)
    updates = adapter.refresh_meeting({
        "meeting_code": "abc-defg-hij",
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    })
    assert updates["status"] == "failed"
    assert updates["error"] == "crashed"


def test_dead_bot_without_a_recording_becomes_failed(tmp_store, tmp_path: Path,
                                                     monkeypatch):
    monkeypatch.setattr(config, "BOT_START_GRACE_S", 0.0)
    root = tmp_path / "meetings"
    root.mkdir()
    adapter = _stopped_adapter(root)
    client = TestClient(main.create_app(adapter=adapter))
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", status="joining")

    response = client.get("/api/ollie/status")
    assert response.status_code == 200
    detail = tmp_store.get_meeting(meeting_id)
    assert detail["status"] == "failed"
    assert detail["error"] == "bot_process_died"
    assert response.json()["last_error"] == "bot_process_died"


def test_dead_bot_mid_call_with_audio_shows_process_without_auto_processing(
        tmp_store, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "BOT_START_GRACE_S", 0.0)
    root = tmp_path / "meetings"
    root.mkdir()
    recording = _write_recording(root, "abc-defg-hij", "in_call", audio=True)
    adapter = _stopped_adapter(root)
    client = TestClient(main.create_app(adapter=adapter))
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(recording),
        status="recording")

    response = client.get("/api/ollie/status")
    assert response.status_code == 200
    detail = tmp_store.get_meeting(meeting_id)
    assert detail["status"] == "recorded"
    assert detail["error"].startswith("Partial recording")
    assert detail["bot_state"] == "bot_process_died"
    # No pipeline job was queued or started by the status poll.
    jobs = tmp_store.list_jobs(meeting_id)
    assert not any(job["status"] in ("running", "done") for job in jobs)


# --------------------------------------------------------------- credentials
def test_missing_notes_key_fails_clearly_and_stays_reprocessable(
        tmp_store, synth_copy: Path, monkeypatch):
    monkeypatch.setenv("OLLIE_NOTES_PROVIDER", "deepseek")
    monkeypatch.setattr(config, "NOTES_PROVIDER", "deepseek")
    monkeypatch.delenv(config.DEEPSEEK_KEY_ENV, raising=False)

    meeting_id = _meeting(tmp_store, synth_copy)
    with pytest.raises(Exception) as exc:
        _run(meeting_id, notes_provider=None)
    message = str(exc.value)
    assert "DeepSeek API key not set" in message
    assert "OLLIE_DEEPSEEK_API_KEY" in message
    assert ".env" in message

    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["status"] == "failed"
    assert "OLLIE_DEEPSEEK_API_KEY" in meeting["error"]
    assert not (config.stage_dir(synth_copy) / "p8.done").exists()

    assert _run(meeting_id)["stages"]["p8"] != {"skipped": True}
    assert tmp_store.get_meeting(meeting_id)["status"] == "ready"


def test_missing_vision_key_fails_clearly_and_stays_reprocessable(
        tmp_store, synth_copy: Path, monkeypatch):
    monkeypatch.setenv("OLLIE_VISION_PROVIDER", "minimax")
    monkeypatch.setattr(config, "VISION_PROVIDER", "minimax")
    monkeypatch.delenv(config.MINIMAX_KEY_ENV, raising=False)

    meeting_id = _meeting(tmp_store, synth_copy)
    with pytest.raises(Exception) as exc:
        _run(meeting_id, vision_provider=None)
    message = str(exc.value)
    assert "MiniMax API key not set" in message
    assert "OLLIE_MINIMAX_API_KEY" in message
    assert not (config.stage_dir(synth_copy) / "p7.done").exists()

    assert _run(meeting_id)["stages"]["p7"] != {"skipped": True}
    assert tmp_store.get_meeting(meeting_id)["status"] == "ready"


def test_env_file_loader_never_overrides_exported_values(tmp_path: Path,
                                                         monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\nOLLIE_TEST_FROM_FILE=from-file\nOLLIE_TEST_EXPORTED=file\n",
        encoding="utf-8")
    monkeypatch.delenv("OLLIE_TEST_FROM_FILE", raising=False)
    monkeypatch.setenv("OLLIE_TEST_EXPORTED", "exported")
    loaded = config.load_env_file(env_file)
    assert "OLLIE_TEST_FROM_FILE" in loaded
    assert os.environ["OLLIE_TEST_FROM_FILE"] == "from-file"
    assert os.environ["OLLIE_TEST_EXPORTED"] == "exported"
    monkeypatch.delenv("OLLIE_TEST_FROM_FILE", raising=False)


def test_backend_import_loads_the_repo_env_file(tmp_path: Path):
    env_file = tmp_path / "ollie-env"
    env_file.write_text("OLLIE_STARTUP_TEST=loaded-at-startup\n", encoding="utf-8")
    environment = dict(os.environ)
    environment.pop("OLLIE_STARTUP_TEST", None)
    environment["OLLIE_ENV_FILE"] = str(env_file)
    result = subprocess.run(
        [sys.executable, "-c",
         "from backend import config; import os; "
         "print(os.environ.get('OLLIE_STARTUP_TEST', ''))"],
        cwd=str(REPO_ROOT), env=environment, capture_output=True, text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "loaded-at-startup"
