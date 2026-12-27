from __future__ import annotations

import io
import json
import wave
import zipfile
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from conftest import (FakeAsrBackend, FakeNotesProvider, FakeOllie,
                      FakeVisionProvider, fake_vad)
from backend import config, main, sharing


def _client_with_fakes() -> TestClient:
    app = main.create_app(adapter=FakeOllie())
    client = TestClient(app)
    app.state.asr_backend = FakeAsrBackend()
    app.state.vad = fake_vad
    app.state.vision_provider = FakeVisionProvider()
    app.state.notes_provider = FakeNotesProvider()
    return client


def _processed_meeting(client: TestClient, recording: Path) -> str:
    meeting_id = client.post(
        "/api/meetings/import", json={"recording_path": str(recording)}).json()["id"]
    response = client.post(f"/api/meetings/{meeting_id}/process", json={})
    assert response.status_code == 202
    assert client.get(f"/api/meetings/{meeting_id}").json()["status"] == "ready"
    return meeting_id


def _export(client: TestClient, meeting_id: str, password: str = "correct horse"):
    return client.post(
        f"/api/meetings/{meeting_id}/export", json={"password": password})


def _import(client: TestClient, data: bytes, password: str, replace: bool = False):
    return client.post(
        "/api/import/mtg",
        files={"file": ("shared.mtg", data, "application/vnd.meeting-intelligence.mtg")},
        data={"password": password, "replace": "true" if replace else "false"},
    )


def _wav_samples(payload: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(payload), "rb") as handle:
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        return np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")


@pytest.fixture
def sender(tmp_store, synth_copy: Path):
    client = _client_with_fakes()
    tmp_store.update_settings(user_name="Tushar")
    meeting_id = _processed_meeting(client, synth_copy)
    return client, meeting_id


def test_export_import_round_trip_carries_everything(sender, tmp_store):
    client, meeting_id = sender
    notes = client.get(f"/api/meetings/{meeting_id}/notes").json()
    first_item = notes["items"][0]
    client.patch(f"/api/note-items/{first_item['id']}", json={"status": "confirmed"})

    sender_transcript = client.get(
        f"/api/meetings/{meeting_id}/transcript").json()["segments"]
    sender_frames = client.get(f"/api/meetings/{meeting_id}/frames").json()["frames"]

    response = _export(client, meeting_id)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == sharing.MEDIA_TYPE
    assert ".mtg" in response.headers["content-disposition"]
    exported = response.content
    assert exported[:4] == sharing.MAGIC

    imported = _import(client, exported, "correct horse")
    assert imported.status_code == 201, imported.text
    shared_id = imported.json()["meeting_id"]
    assert shared_id != meeting_id

    detail = client.get(f"/api/meetings/{shared_id}").json()
    assert detail["source"] == "shared"
    assert detail["shared_by"] == "Tushar"
    assert detail["read_only"] is True
    assert detail["status"] == "ready"

    shared_transcript = client.get(
        f"/api/meetings/{shared_id}/transcript").json()["segments"]
    assert len(shared_transcript) == len(sender_transcript)
    assert any(row.get("text_roman") for row in shared_transcript)

    shared_frames = client.get(f"/api/meetings/{shared_id}/frames").json()["frames"]
    assert len(shared_frames) == len(sender_frames)
    image = client.get(shared_frames[0]["image_url"])
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/webp"
    assert image.content[:4] == b"RIFF" or image.content[8:12] == b"WEBP"

    shared_notes = client.get(f"/api/meetings/{shared_id}/notes").json()
    assert shared_notes["notes"]["summary"]
    matching = [
        item for item in shared_notes["items"]
        if item["kind"] == first_item["kind"] and item["text"] == first_item["text"]
    ]
    assert matching and matching[0]["status"] == "confirmed"

    # The audio endpoint still serves WAV with range support from the mixed file.
    segment = shared_transcript[0]
    full = client.get(f"/api/meetings/{shared_id}/segments/{segment['id']}/audio")
    assert full.status_code == 200
    assert full.headers["content-type"] == "audio/wav"
    assert full.content[:4] == b"RIFF"
    ranged = client.get(
        f"/api/meetings/{shared_id}/segments/{segment['id']}/audio",
        headers={"Range": "bytes=0-99"},
    )
    assert ranged.status_code == 206
    assert ranged.headers["content-range"] == f"bytes 0-99/{len(full.content)}"

    # The time map points at the same moment in the mixed track, and the served
    # audio matches the original speaker track at that moment.
    imported_dir = Path(tmp_store.get_meeting(shared_id)["recording_path"])
    audio_map = json.loads((imported_dir / "audio_map.json").read_text())
    entry = audio_map["segments"][segment["id"]]
    assert entry["start_ms"] == segment["start_ms"]
    assert entry["end_ms"] == segment["end_ms"]
    served = _wav_samples(full.content)
    assert served.size > 0
    assert abs(served.size / 16000 - (segment["end_ms"] - segment["start_ms"]) / 1000) < 0.12

    source_audio = next(
        row for row in sender_transcript if row["id"] == segment["id"])
    sender_meeting = tmp_store.get_meeting(meeting_id)
    from backend import media

    expected_payload = media.segment_wav(
        sender_meeting["recording_path"],
        source_audio.get("track_id"),
        source_audio.get("sample_offset"),
        source_audio.get("sample_count"),
    )
    expected = _wav_samples(expected_payload)
    size = min(expected.size, served.size)
    correlation = float(np.corrcoef(
        expected[:size].astype(np.float64), served[:size].astype(np.float64))[0, 1])
    assert correlation > 0.7


def test_wrong_password_is_a_clear_error(sender):
    client, meeting_id = sender
    exported = _export(client, meeting_id).content
    response = _import(client, exported, "not the password")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "wrong_password"
    assert "wrong" in response.json()["error"]["message"].lower()


def test_tampered_byte_fails_gcm_authentication(sender):
    client, meeting_id = sender
    exported = bytearray(_export(client, meeting_id).content)
    exported[-40] ^= 0xFF
    response = _import(client, bytes(exported), "correct horse")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "wrong_password"


def test_bad_checksum_is_rejected(sender):
    client, meeting_id = sender
    exported = _export(client, meeting_id).content
    plaintext = sharing.open_container(exported, "correct horse")
    with zipfile.ZipFile(io.BytesIO(plaintext)) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    members["transcript.jsonl"] += b'{"segment_id": "tampered"}\n'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    tampered = sharing.build_container(buffer.getvalue(), "correct horse")

    response = _import(client, tampered, "correct horse")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "checksum_mismatch"


def test_unknown_version_is_rejected(sender):
    client, meeting_id = sender
    exported = bytearray(_export(client, meeting_id).content)
    exported[4:6] = (99).to_bytes(2, "big")
    response = _import(client, bytes(exported), "correct horse")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsupported_version"


def test_empty_password_is_refused_on_both_paths(sender):
    client, meeting_id = sender
    response = _export(client, meeting_id, password="")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "password_required"

    exported = _export(client, meeting_id).content
    response = _import(client, exported, "")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "password_required"


def test_reimport_does_not_duplicate_and_replace_overwrites(sender, tmp_store):
    client, meeting_id = sender
    exported = _export(client, meeting_id).content
    first = _import(client, exported, "correct horse")
    assert first.status_code == 201
    first_id = first.json()["meeting_id"]
    first_dir = Path(tmp_store.get_meeting(first_id)["recording_path"])
    count_after_first = len(client.get("/api/meetings").json()["meetings"])

    duplicate = _import(client, exported, "correct horse")
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "already_imported"
    assert len(client.get("/api/meetings").json()["meetings"]) == count_after_first

    replaced = _import(client, exported, "correct horse", replace=True)
    assert replaced.status_code == 201
    assert replaced.json()["meeting_id"] != first_id
    assert replaced.json()["replaced"] is True
    assert not first_dir.exists()
    meetings = client.get("/api/meetings").json()["meetings"]
    assert len(meetings) == count_after_first


def test_shared_meetings_are_read_only_on_the_api(sender, tmp_store):
    client, meeting_id = sender
    exported = _export(client, meeting_id).content
    shared_id = _import(client, exported, "correct horse").json()["meeting_id"]

    item = client.get(f"/api/meetings/{shared_id}/notes").json()["items"][0]
    patched = client.patch(f"/api/note-items/{item['id']}", json={"status": "confirmed"})
    assert patched.status_code == 403
    assert patched.json()["error"]["code"] == "read_only"

    processed = client.post(f"/api/meetings/{shared_id}/process", json={})
    assert processed.status_code == 403
    assert processed.json()["error"]["code"] == "read_only"

    reshared = _export(client, shared_id)
    assert reshared.status_code == 403
    assert reshared.json()["error"]["code"] == "read_only"

    left = client.post(f"/api/meetings/{shared_id}/leave")
    assert left.status_code == 403


def test_import_writes_nothing_under_the_raw_meetings_root(
    sender, tmp_store, tmp_path: Path, monkeypatch
):
    client, meeting_id = sender
    raw_root = tmp_path / "raw-meetings-root"
    raw_root.mkdir()
    monkeypatch.setattr(config, "MEETINGS_ROOT", raw_root)
    exported = _export(client, meeting_id).content
    shared_id = _import(client, exported, "correct horse").json()["meeting_id"]
    assert not any(raw_root.rglob("*"))
    imported_dir = Path(tmp_store.get_meeting(shared_id)["recording_path"])
    assert imported_dir.resolve().is_relative_to(config.IMPORTED_DIR.resolve())
    assert (imported_dir / "audio.opus").is_file()


def test_export_filename_uses_the_meeting_date_and_title(sender, tmp_store):
    client, meeting_id = sender
    meeting = tmp_store.get_meeting(meeting_id)
    tmp_store.update_meeting(meeting_id, title="Weekly Review: Q3 & Ops")
    response = _export(client, meeting_id)
    disposition = response.headers["content-disposition"]
    date = str(meeting.get("joined_at") or meeting.get("created_at"))[:10]
    assert date in disposition
    assert "weekly-review-q3-ops" in disposition
    assert disposition.endswith('.mtg"') or disposition.endswith(".mtg")


def test_export_refuses_an_empty_sharer_name(sender, tmp_store):
    client, meeting_id = sender
    tmp_store.update_settings(user_name=None)
    response = _export(client, meeting_id)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "sharer_name_required"
