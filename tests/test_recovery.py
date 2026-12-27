"""Startup recovery for meetings whose pipeline died with the process."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend import config, main
from backend.pipeline import runner


@pytest.fixture
def lock_path(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "pipeline.lock"
    monkeypatch.setattr(config, "LOCK_PATH", path)
    return path


def _meeting(tmp_store, tmp_path: Path, *, status: str,
             recording: bool = True) -> str:
    root = tmp_path / "recording"
    if recording:
        root.mkdir(exist_ok=True)
    return tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(root), status=status)


def test_processing_meeting_with_a_recording_becomes_failed(
        tmp_store, tmp_path: Path, lock_path: Path):
    meeting_id = _meeting(tmp_store, tmp_path, status="processing")
    tmp_store.update_meeting(meeting_id, stage="p6")
    tmp_store.upsert_job(meeting_id, "p6", status="running")

    recovered = main.recover_interrupted_meetings()

    assert recovered == [meeting_id]
    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["status"] == "failed"
    assert meeting["error"] == "Processing was interrupted. Click Process again."
    assert [job["status"] for job in tmp_store.list_jobs(meeting_id)] == ["failed"]


def test_queued_meeting_without_a_recording_says_so(
        tmp_store, tmp_path: Path, lock_path: Path):
    meeting_id = _meeting(tmp_store, tmp_path, status="queued", recording=False)
    tmp_store.upsert_job(meeting_id, "p0", status="pending")

    main.recover_interrupted_meetings()

    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["status"] == "failed"
    assert "recording is missing" in meeting["error"]
    assert "Click Process again" not in meeting["error"]


def test_ready_and_failed_meetings_are_left_alone(
        tmp_store, tmp_path: Path, lock_path: Path):
    ready = _meeting(tmp_store, tmp_path, status="ready")
    failed = _meeting(tmp_store, tmp_path, status="failed")
    tmp_store.update_meeting(failed, error="bot_process_died")

    assert main.recover_interrupted_meetings() == []
    assert tmp_store.get_meeting(ready)["status"] == "ready"
    assert tmp_store.get_meeting(failed)["error"] == "bot_process_died"


def test_a_meeting_this_process_is_running_is_skipped(
        tmp_store, tmp_path: Path, lock_path: Path):
    meeting_id = _meeting(tmp_store, tmp_path, status="processing")
    main._ACTIVE_MEETINGS.add(meeting_id)
    try:
        assert main.recover_interrupted_meetings() == []
    finally:
        main._ACTIVE_MEETINGS.discard(meeting_id)
    assert tmp_store.get_meeting(meeting_id)["status"] == "processing"


def test_a_live_pipeline_lock_skips_recovery(
        tmp_store, tmp_path: Path, lock_path: Path):
    meeting_id = _meeting(tmp_store, tmp_path, status="processing")
    with runner.pipeline_lock():
        assert main.recover_interrupted_meetings() == []
    assert tmp_store.get_meeting(meeting_id)["status"] == "processing"


def test_dead_lock_pid_does_not_block_recovery(
        tmp_store, tmp_path: Path, lock_path: Path):
    meeting_id = _meeting(tmp_store, tmp_path, status="processing")
    lock_path.write_text("999999999\n", encoding="utf-8")

    assert main.recover_interrupted_meetings() == [meeting_id]
    assert tmp_store.get_meeting(meeting_id)["status"] == "failed"


def test_create_app_runs_recovery_on_startup(
        tmp_store, tmp_path: Path, lock_path: Path):
    meeting_id = _meeting(tmp_store, tmp_path, status="processing")
    main.create_app()

    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["status"] == "failed"
    assert meeting["error"] == "Processing was interrupted. Click Process again."
