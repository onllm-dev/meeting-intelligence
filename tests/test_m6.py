from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from conftest import (FakeAsrBackend, FakeNotesProvider, FakeOllie,
                      FakeVisionProvider, fake_vad)
from backend import main


def _client_with_fakes() -> tuple[TestClient, FakeOllie]:
    fake = FakeOllie()
    app = main.create_app(adapter=fake)
    client = TestClient(app)
    app.state.asr_backend = FakeAsrBackend()
    app.state.vad = fake_vad
    app.state.vision_provider = FakeVisionProvider()
    app.state.notes_provider = FakeNotesProvider()
    return client, fake


def _processed_meeting(client: TestClient, recording: Path) -> str:
    meeting_id = client.post(
        "/api/meetings/import", json={"recording_path": str(recording)}).json()["id"]
    response = client.post(f"/api/meetings/{meeting_id}/process", json={})
    assert response.status_code == 202
    assert client.get(f"/api/meetings/{meeting_id}").json()["status"] == "ready"
    return meeting_id


def test_frames_notes_citations_and_status_updates(tmp_store, synth_copy: Path):
    client, _ = _client_with_fakes()
    meeting_id = _processed_meeting(client, synth_copy)

    frames = client.get(f"/api/meetings/{meeting_id}/frames").json()["frames"]
    assert frames
    assert frames[0]["vision"]["title"]
    assert frames[0]["image_url"].startswith("/api/frames/")

    image = client.get(frames[0]["image_url"])
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/jpeg"
    assert image.content

    notes = client.get(f"/api/meetings/{meeting_id}/notes").json()
    assert notes["notes"]["summary"]
    assert notes["items"]
    assert notes["providers"]["vision"]["cloud"] is False

    item = notes["items"][0]
    patched = client.patch(f"/api/note-items/{item['id']}", json={"status": "confirmed"})
    assert patched.status_code == 200
    assert patched.json()["status"] == "confirmed"

    missing = client.patch("/api/note-items/ni_missing", json={"status": "confirmed"})
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_timeline_reports_lanes_screenshare_frames_and_markers(tmp_store, synth_copy: Path):
    client, _ = _client_with_fakes()
    meeting_id = _processed_meeting(client, synth_copy)

    response = client.get(f"/api/meetings/{meeting_id}/timeline")
    assert response.status_code == 200
    timeline = response.json()
    assert timeline["meeting_id"] == meeting_id
    assert timeline["duration_ms"] > 0
    assert timeline["segment_count"] > 0

    assert timeline["speakers"]
    assert any(lane["intervals"] for lane in timeline["speakers"])
    interval = timeline["speakers"][0]["intervals"][0]
    assert interval["end_ms"] > interval["start_ms"]

    assert timeline["has_screenshare"] is True
    assert timeline["screenshare"]
    assert timeline["screenshare"][0]["end_ms"] >= timeline["screenshare"][0]["start_ms"]

    assert timeline["frames"]
    assert timeline["frames"][0]["image_url"].startswith("/api/frames/")

    kinds = {marker["kind"] for marker in timeline["markers"]}
    assert "decision" in kinds
    assert "action_item" in kinds
    for marker in timeline["markers"]:
        assert marker["at_ms"] >= 0

    missing = client.get("/api/meetings/missing/timeline")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_segment_audio_supports_http_range(tmp_store, synth_copy: Path):
    client, _ = _client_with_fakes()
    meeting_id = _processed_meeting(client, synth_copy)
    segment = client.get(f"/api/meetings/{meeting_id}/transcript").json()["segments"][0]
    assert segment["sample_count"]

    full = client.get(f"/api/meetings/{meeting_id}/segments/{segment['id']}/audio")
    assert full.status_code == 200
    assert full.headers["content-type"] == "audio/wav"
    assert full.headers["accept-ranges"] == "bytes"
    assert full.content[:4] == b"RIFF"

    partial = client.get(
        f"/api/meetings/{meeting_id}/segments/{segment['id']}/audio",
        headers={"Range": "bytes=0-99"},
    )
    assert partial.status_code == 206
    assert partial.headers["content-range"] == f"bytes 0-99/{len(full.content)}"
    assert len(partial.content) == 100

    missing = client.get(f"/api/meetings/{meeting_id}/segments/s_999999/audio")
    assert missing.status_code == 404


def test_import_publishes_existing_processed_output(tmp_store, synth_copy: Path):
    client, _ = _client_with_fakes()
    first = _processed_meeting(client, synth_copy)
    client.delete(f"/api/meetings/{first}")

    imported = client.post(
        "/api/meetings/import", json={"recording_path": str(synth_copy)}).json()
    assert imported["status"] == "ready"
    assert client.get(f"/api/meetings/{imported['id']}/transcript").json()["total"] > 0


def test_normal_leave_triggers_processing(tmp_store, synth_copy: Path):
    client, fake = _client_with_fakes()
    joined = client.post(
        "/api/ollie/join", json={"meeting_url": "https://meet.google.com/abc-defg-hij"})
    meeting_id = joined.json()["meeting_id"]
    fake.refresh = {
        "status": "recorded",
        "bot_state": "left",
        "leave_reason": "meeting_ended",
        "recording_path": str(synth_copy),
        "participants": {"p1": "Tushar"},
        "counts": {},
    }

    response = client.get("/api/ollie/status")
    assert response.status_code == 200

    detail = client.get(f"/api/meetings/{meeting_id}").json()
    assert detail["status"] == "ready"
    assert detail["bot_state"] == "left"
    assert client.get(f"/api/meetings/{meeting_id}/transcript").json()["total"] > 0


def test_bot_identification_uses_the_recording_name_after_a_rename(
    tmp_store, synth_copy: Path
):
    client, _ = _client_with_fakes()
    client.post("/api/settings", json={"agent_name": "Current Agent"})
    meeting_id = _processed_meeting(client, synth_copy)

    detail = client.get(f"/api/meetings/{meeting_id}").json()
    assert detail["agent_name"] == "Ollie"  # from the fixture recording meta
    by_name = {speaker["display_name"]: speaker for speaker in detail["speakers"]}
    assert by_name["Ollie"]["is_bot"] == 1
    assert by_name["Tushar"]["is_bot"] == 0

    client.post("/api/settings", json={"agent_name": "Renamed Agent"})
    client.delete(f"/api/meetings/{meeting_id}")
    again = client.post(
        "/api/meetings/import", json={"recording_path": str(synth_copy)}).json()
    assert again["agent_name"] == "Ollie"
    refreshed = client.get(f"/api/meetings/{again['id']}").json()
    by_name = {speaker["display_name"]: speaker for speaker in refreshed["speakers"]}
    assert by_name["Ollie"]["is_bot"] == 1
    assert by_name["Tushar"]["is_bot"] == 0


def test_detail_backfills_a_missing_agent_name_from_the_recording(
    tmp_store, synth_copy: Path
):
    client, _ = _client_with_fakes()
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij",
        recording_path=str(synth_copy),
        status="recorded",
    )
    detail = client.get(f"/api/meetings/{meeting_id}").json()
    assert detail["agent_name"] == "Ollie"
    assert tmp_store.get_meeting(meeting_id)["agent_name"] == "Ollie"


def test_blocked_join_never_triggers_processing(tmp_store, synth_copy: Path):
    client, fake = _client_with_fakes()
    joined = client.post(
        "/api/ollie/join", json={"meeting_url": "https://meet.google.com/abc-defg-hij"})
    meeting_id = joined.json()["meeting_id"]
    fake.refresh = {
        "status": "failed",
        "error": "blocked_by_google_guest_check",
        "bot_state": "blocked_by_google_guest_check",
        "recording_path": str(synth_copy),
    }

    client.get("/api/ollie/status")
    detail = client.get(f"/api/meetings/{meeting_id}").json()
    assert detail["status"] == "failed"
    assert detail["error"] == "blocked_by_google_guest_check"
    assert client.get(f"/api/meetings/{meeting_id}/transcript").json()["total"] == 0
