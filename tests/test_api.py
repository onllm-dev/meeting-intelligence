from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from conftest import (FakeAsrBackend, FakeNotesProvider, FakeOllie,
                      FakeVisionProvider, fake_vad)
from backend import main


def make_client() -> tuple[TestClient, FakeOllie]:
    fake = FakeOllie()
    app = main.create_app(adapter=fake)
    return TestClient(app), fake


def test_health():
    client, _ = make_client()
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["pipeline_version"]


def test_join_validation_and_duplicate(tmp_store):
    client, fake = make_client()
    bad = client.post("/api/ollie/join", json={"meeting_url": "https://zoom.us/j/1"})
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "invalid_meeting_url"

    good = client.post("/api/ollie/join",
                       json={"meeting_url": "https://meet.google.com/abc-defg-hij"})
    assert good.status_code == 202
    assert good.json()["meeting_code"] == "abc-defg-hij"
    assert fake.joined

    duplicate = client.post("/api/ollie/join",
                            json={"meeting_url": "https://meet.google.com/abc-defg-hij"})
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "bot_active"


def test_status_surfaces_blocked_join(tmp_store):
    client, fake = make_client()
    client.post("/api/ollie/join", json={"meeting_url": "https://meet.google.com/abc-defg-hij"})
    fake.refresh = {"status": "failed", "error": "blocked_by_google_guest_check"}
    response = client.get("/api/ollie/status")
    assert response.status_code == 200
    body = response.json()
    assert body["last_error"] == "blocked_by_google_guest_check"
    meetings = client.get("/api/meetings").json()["meetings"]
    assert meetings[0]["status"] == "failed"


def test_status_discovers_recording(tmp_store, synth_copy: Path):
    client, fake = make_client()
    joined = client.post("/api/ollie/join",
                         json={"meeting_url": "https://meet.google.com/abc-defg-hij"}).json()
    fake.refresh = {
        "status": "recorded",
        "recording_path": str(synth_copy),
        "participants": {"p1": "Tushar"},
        "counts": {"frames": 3},
    }
    body = client.get("/api/ollie/status").json()
    assert body["bot"]["running"] is True
    assert body["active_meeting"]["status"] == "recorded"
    detail = client.get(f"/api/meetings/{joined['meeting_id']}").json()
    assert detail["recording_path"] == str(synth_copy)


def test_leave_marks_cancelled_without_recording(tmp_store):
    client, fake = make_client()
    joined = client.post("/api/ollie/join",
                         json={"meeting_url": "https://meet.google.com/abc-defg-hij"}).json()
    response = client.post(f"/api/meetings/{joined['meeting_id']}/leave")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert fake.left == 1


def test_import_and_process_end_to_end(tmp_store, synth_copy: Path):
    client, _ = make_client()
    imported = client.post("/api/meetings/import", json={"recording_path": str(synth_copy)})
    assert imported.status_code == 202
    body = imported.json()
    assert body["valid"] is True
    meeting_id = body["id"]

    app = client.app
    app.state.asr_backend = FakeAsrBackend()
    app.state.vad = fake_vad
    app.state.vision_provider = FakeVisionProvider()
    app.state.notes_provider = FakeNotesProvider()
    processed = client.post(f"/api/meetings/{meeting_id}/process", json={})
    assert processed.status_code == 202

    transcript = client.get(f"/api/meetings/{meeting_id}/transcript")
    assert transcript.status_code == 200
    transcript_body = transcript.json()
    assert transcript_body["total"] > 0
    assert transcript_body["segments"][0]["speaker_name"]

    latin = client.get("/api/search", params={"q": "manager", "meeting_id": meeting_id})
    assert latin.status_code == 200
    assert latin.json()["results"]

    devanagari = client.get("/api/search", params={"q": "देखो", "meeting_id": meeting_id})
    assert devanagari.status_code == 200
    assert devanagari.json()["results"]

    detail = client.get(f"/api/meetings/{meeting_id}").json()
    names = {speaker["display_name"] for speaker in detail["speakers"]}
    assert {"Tushar", "Sakshi"} <= names

    jobs = client.get(f"/api/meetings/{meeting_id}/jobs").json()["jobs"]
    assert {job["stage"] for job in jobs} >= {"p0", "p1", "p2", "p3", "publish"}


def test_transcript_script_modes_and_errors(tmp_store, synth_copy: Path):
    client, _ = make_client()
    meeting_id = client.post("/api/meetings/import",
                             json={"recording_path": str(synth_copy)}).json()["id"]
    app = client.app
    app.state.asr_backend = FakeAsrBackend()
    app.state.vad = fake_vad
    app.state.vision_provider = FakeVisionProvider()
    app.state.notes_provider = FakeNotesProvider()
    client.post(f"/api/meetings/{meeting_id}/process", json={})

    roman = client.get(f"/api/meetings/{meeting_id}/transcript", params={"script": "roman"})
    segment = roman.json()["segments"][0]
    assert "text" not in segment and segment["text_roman"]

    bad = client.get(f"/api/meetings/{meeting_id}/transcript", params={"script": "nope"})
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "invalid_script"

    missing = client.get("/api/meetings/does-not-exist/transcript")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_import_errors(tmp_store):
    client, _ = make_client()
    missing = client.post("/api/meetings/import", json={"recording_path": "/nope/nothing"})
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "invalid_recording_path"


def test_search_validation(tmp_store):
    client, _ = make_client()
    blank = client.get("/api/search", params={"q": "  "})
    assert blank.status_code == 400
    assert blank.json()["error"]["code"] == "invalid_query"
    missing = client.get("/api/search", params={"q": "x", "meeting_id": "nope"})
    assert missing.status_code == 404


def test_settings(tmp_store):
    client, _ = make_client()
    current = client.get("/api/settings").json()
    assert current["retention_days"] == 7
    assert current["agent_name"] == "Notetaker"
    updated = client.post("/api/settings", json={"frames_per_hour": 60, "chat_enabled": False})
    assert updated.status_code == 200
    assert updated.json()["frames_per_hour"] == 60
    assert updated.json()["chat_enabled"] == 0


def test_vocabulary_setting_is_stored_and_normalized(tmp_store):
    client, _ = make_client()
    assert client.get("/api/settings").json()["vocabulary"] == ["Hinglish"]
    updated = client.post("/api/settings", json={
        "vocabulary": [" Acme Cloud ", "Hinglish", "", "acme cloud", "Priya"]})
    assert updated.status_code == 200
    assert updated.json()["vocabulary"] == ["Acme Cloud", "Hinglish", "Priya"]
    assert client.get("/api/settings").json()["vocabulary"] == [
        "Acme Cloud", "Hinglish", "Priya"]


def test_agent_name_is_trimmed_and_persisted(tmp_store):
    client, _ = make_client()
    updated = client.post("/api/settings", json={"agent_name": "  Note Bot  "})
    assert updated.status_code == 200
    assert updated.json()["agent_name"] == "Note Bot"
    assert client.get("/api/settings").json()["agent_name"] == "Note Bot"


def test_agent_name_validation(tmp_store):
    client, _ = make_client()
    for value in ("", "   ", "x" * 41, "bad\u0007name", "line\nbreak"):
        response = client.post("/api/settings", json={"agent_name": value})
        assert response.status_code == 422, value
        assert response.json()["error"]["code"] == "validation_error"
    assert client.get("/api/settings").json()["agent_name"] == "Notetaker"
    longest = "x" * 40
    assert client.post("/api/settings", json={"agent_name": longest}).json()["agent_name"] == longest


def test_join_uses_the_configured_agent_name(tmp_store):
    client, fake = make_client()
    client.post("/api/settings", json={"agent_name": "Meeting Scribe"})
    joined = client.post(
        "/api/ollie/join", json={"meeting_url": "https://meet.google.com/abc-defg-hij"})
    assert joined.status_code == 202
    assert fake.joined[-1][1] == "Meeting Scribe"
    detail = client.get(f"/api/meetings/{joined.json()['meeting_id']}").json()
    assert detail["agent_name"] == "Meeting Scribe"


def test_delete_meeting(tmp_store, synth_copy: Path):
    client, _ = make_client()
    meeting_id = client.post("/api/meetings/import",
                             json={"recording_path": str(synth_copy)}).json()["id"]
    deleted = client.delete(f"/api/meetings/{meeting_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.get(f"/api/meetings/{meeting_id}").status_code == 404
