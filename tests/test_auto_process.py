"""Auto-processing must not depend on a browser polling the bot status.

The live regression: the bot finished at 16:20Z, the meeting stayed in
"recording" and the pipeline only ran at 16:28Z when a status request finally
arrived. These tests drive the server-side watcher directly.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import FakeOllie
from backend import main


@pytest.fixture(autouse=True)
def clean_scheduler():
    main._ACTIVE_MEETINGS.clear()
    main._PENDING.clear()
    yield
    main._ACTIVE_MEETINGS.clear()
    main._PENDING.clear()


class FinishedBot:
    """A bot whose process is gone and whose recording is complete."""

    def __init__(self, updates: dict | None = None) -> None:
        self.running = False
        self.active_calls = 0
        self.updates = updates if updates is not None else {}

    def is_active(self) -> bool:
        self.active_calls += 1
        return self.running

    def refresh_meeting(self, meeting: dict) -> dict:
        return dict(self.updates)


def _recorded(recording: Path) -> dict:
    return {
        "status": "recorded",
        "recording_path": str(recording),
        "bot_state": "left",
        "leave_reason": "alone_timeout",
        "participants": {"p1": "Tushar"},
    }


def _recording_meeting(tmp_store, recording: Path | None = None) -> str:
    return tmp_store.create_meeting(
        meeting_code="abc-defg-hij",
        title="Meeting abc-defg-hij",
        status="recording",
        recording_path=str(recording) if recording else None,
        created_at="2026-11-04T16:17:10Z",
    )


def test_watcher_queues_pipeline_without_a_status_poll(
    tmp_store, synth_copy: Path, monkeypatch
):
    scheduled: list[str] = []
    done = threading.Event()

    def record(params):
        scheduled.append(params["meeting_id"])
        done.set()

    monkeypatch.setattr(main, "_pipeline_entry", record)
    meeting_id = _recording_meeting(tmp_store, synth_copy)
    bot = FinishedBot(_recorded(synth_copy))
    app = main.create_app(adapter=bot)

    seen = main._watch_active_meetings(app, bot)

    assert [meeting["id"] for meeting in seen] == [meeting_id]
    assert done.wait(2), "the watcher did not start the pipeline"
    assert scheduled == [meeting_id]
    assert tmp_store.get_meeting(meeting_id)["status"] == "queued"
    assert bot.active_calls == 1


def test_idle_watcher_does_not_call_the_bot_cli(tmp_store, synth_copy: Path):
    bot = FinishedBot(_recorded(synth_copy))
    app = main.create_app(adapter=bot)

    assert main._watch_active_meetings(app, bot) == []
    assert bot.active_calls == 0


def test_watcher_leaves_a_partial_recording_for_manual_process(
    tmp_store, synth_copy: Path, monkeypatch
):
    scheduled: list[str] = []

    monkeypatch.setattr(main, "_pipeline_entry", lambda params: scheduled.append(params))
    meeting_id = _recording_meeting(tmp_store, synth_copy)
    bot = FinishedBot({
        "status": "recorded",
        "recording_path": str(synth_copy),
        "bot_state": "bot_process_died",
        "error": "Partial recording: the bot process stopped without finishing.",
    })
    app = main.create_app(adapter=bot)

    main._watch_active_meetings(app, bot)

    assert scheduled == []
    row = tmp_store.get_meeting(meeting_id)
    assert row["status"] == "recorded"
    assert row["error"].startswith("Partial recording")


def test_watcher_thread_processes_after_bot_leaves(
    tmp_store, synth_copy: Path, monkeypatch
):
    """End to end: a join, then a silent bot leave, no status request at all."""
    monkeypatch.setattr(main.config, "BOT_WATCH_INTERVAL_S", 0.05)
    scheduled: list[str] = []
    done = threading.Event()

    def record(params):
        scheduled.append(params["meeting_id"])
        done.set()

    monkeypatch.setattr(main, "_pipeline_entry", record)
    fake = FakeOllie()
    app = main.create_app(adapter=fake, watch=True)
    with TestClient(app) as client:
        joined = client.post(
            "/api/ollie/join",
            json={"meeting_url": "https://meet.google.com/abc-defg-hij"}).json()
        fake.running = False
        fake.refresh = {
            "status": "recorded",
            "recording_path": str(synth_copy),
            "bot_state": "left",
            "leave_reason": "alone_timeout",
        }
        assert done.wait(3), "no pipeline started without a status poll"
        assert scheduled == [joined["meeting_id"]]
        assert fake.left == 0


def test_recording_output_counts_even_during_container_teardown(
    tmp_store, synth_copy: Path, monkeypatch
):
    """bot_finished is authoritative; a lingering container must not delay ASR."""
    scheduled: list[str] = []
    done = threading.Event()

    def record(params):
        scheduled.append(params["meeting_id"])
        done.set()

    monkeypatch.setattr(main, "_pipeline_entry", record)
    meeting_id = _recording_meeting(tmp_store, synth_copy)
    bot = FinishedBot(_recorded(synth_copy))
    bot.running = True
    app = main.create_app(adapter=bot)

    main._watch_active_meetings(app, bot)

    assert done.wait(2)
    assert scheduled == [meeting_id]
    assert tmp_store.get_meeting(meeting_id)["status"] == "queued"


def test_same_meeting_is_not_queued_twice(tmp_store, synth_copy: Path):
    meeting_id = _recording_meeting(tmp_store, synth_copy)
    main._ACTIVE_MEETINGS.add("another-meeting")
    params = {"meeting_id": meeting_id}

    assert main._schedule_now(params, background=None) is True
    assert main._schedule_now(params, background=None) is True
    assert [item["meeting_id"] for item in main._PENDING] == [meeting_id]


def test_join_clears_a_stale_failure_from_an_older_run(tmp_store):
    tmp_store.create_meeting(
        meeting_code="old-code",
        title="Old meeting",
        status="failed",
        created_at="2026-11-04T10:40:24Z",
    )
    old = tmp_store.list_meetings()[0]
    tmp_store.update_meeting(old["id"], status="failed", error="bot_process_died")

    fake = FakeOllie()
    app = main.create_app(adapter=fake)
    client = TestClient(app)
    joined = client.post(
        "/api/ollie/join", json={"meeting_url": "https://meet.google.com/abc-defg-hij"})
    assert joined.status_code == 202

    body = client.get("/api/ollie/status").json()
    assert body["last_error"] is None
    assert body["bot"]["meeting_id"] == joined.json()["meeting_id"]


def test_status_still_reports_the_newest_failure(tmp_store):
    tmp_store.create_meeting(
        meeting_code="old-code",
        title="Old meeting",
        status="ready",
        created_at="2026-11-04T10:40:24Z",
    )
    newest = tmp_store.create_meeting(
        meeting_code="abc-defg-hij",
        title="New meeting",
        status="failed",
        created_at="2026-11-04T16:17:10Z",
    )
    tmp_store.update_meeting(newest, error="blocked_by_google_guest_check")

    from backend import ollie

    assert ollie.read_latest_error(tmp_store.list_meetings()) == \
        "blocked_by_google_guest_check"
