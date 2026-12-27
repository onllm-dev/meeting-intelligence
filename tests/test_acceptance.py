"""First-release acceptance gate checks (plan section 11).

These tests read the real recordings under /Volumes/Data when the drive is
mounted and skip otherwise. Every test runs against a temp copy of the
recording, so nothing is ever written into the owner's real folder.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import (REAL_RECORDING_1, REAL_RECORDING_2, FakeAsrBackend,
                      FakeNotesProvider, FakeVisionProvider, fake_vad)
from backend import main, store
from backend.pipeline import io, runner

RECORDINGS = (REAL_RECORDING_1, REAL_RECORDING_2)


def _import(client: TestClient, path: Path) -> str:
    response = client.post("/api/meetings/import", json={"recording_path": str(path)})
    assert response.status_code in (200, 202), response.text
    body = response.json()
    assert body["valid"] is True
    return body["id"]


@pytest.mark.realdata
def test_both_real_recordings_have_complete_artifacts_and_publish_ready(
        tmp_store, real_recording_copy):
    client = TestClient(main.create_app())
    for source in RECORDINGS:
        root = real_recording_copy(source)
        for name in (
            "manifest.json", "events.normalized.jsonl", "segments_speaker.jsonl",
            "transcript.jsonl", "transcript_roman.jsonl", "alignment.json",
            "cues.jsonl", "frame_candidates.jsonl", "selected_frames.json",
            "vision.jsonl", "notes.json", "notes.validated.json",
            "validation.json",
        ):
            assert (root / "processed" / name).is_file(), (root.name, name)
        meeting_id = _import(client, root)
        detail = client.get(f"/api/meetings/{meeting_id}").json()
        assert detail["status"] == "ready", root.name
        assert detail["counts"]["segments"] > 0
        assert detail["counts"]["note_items"] > 0


@pytest.mark.realdata
def test_every_published_note_item_has_a_resolvable_citation(
        tmp_store, real_recording_copy):
    client = TestClient(main.create_app())
    checked = 0
    for source in RECORDINGS:
        root = real_recording_copy(source)
        meeting_id = _import(client, root)
        payload = client.get(f"/api/meetings/{meeting_id}/notes").json()
        items = payload["items"]
        assert items
        for item in items:
            ids = (item.get("citations") or {}).get("ids") or []
            assert ids, (root.name, item["kind"], item["text"])
            for citation_id in ids:
                segment = store.get_segment(meeting_id, citation_id)
                frame = store.find_frame(citation_id, meeting_id)
                assert segment or frame, (root.name, item["id"], citation_id)
                checked += 1
    assert checked > 50


def _claim_sources(claim: dict) -> str:
    pieces = []
    for source in claim.get("sources") or []:
        pieces.extend([
            str(source.get("text") or ""),
            str(source.get("title") or ""),
            str(source.get("ocr_text") or ""),
        ])
    return " \n ".join(pieces)


def _claims(root: Path) -> tuple[list[dict], set[str]]:
    notes = io.read_json(root / "processed" / "notes.validated.json", default={}) or {}
    meta = io.read_json(root / "meta.json", default={}) or {}
    claims: list[dict] = []
    for section in ("summary", "decisions", "action_items", "topics"):
        for claim in notes.get(section) or []:
            claims.append({"section": section, **claim})
    roster = set((meta.get("participants") or {}).values())
    return claims, roster


@pytest.mark.realdata
def test_twenty_claim_review_finds_no_invented_people_dates_or_numbers(
        real_recording_copy):
    sample: list[dict] = []
    rosters: dict[str, set[str]] = {}
    for source in RECORDINGS:
        root = real_recording_copy(source)
        claims, roster = _claims(root)
        rosters[root.name] = roster
        for claim in claims:
            sample.append({"recording": root.name, **claim})
    assert len(sample) >= 20

    for claim in sample[:20]:
        text = str(claim.get("text") or claim.get("title") or "")
        sources = _claim_sources(claim)
        owner = claim.get("owner")
        if owner:
            assert (owner in rosters[claim["recording"]]
                    or owner.lower() in sources.lower()), (text, owner)
        due = claim.get("due")
        if due:
            assert str(due).lower() in sources.lower(), (text, due)
        for number in re.findall(r"\d+(?:[.,]\d+)?", text):
            assert number in sources, (text, number)


@pytest.mark.realdata
def test_search_finds_the_same_fact_in_english_devanagari_and_roman_hinglish(
        tmp_store, real_recording_copy):
    root = real_recording_copy(REAL_RECORDING_1)
    client = TestClient(main.create_app())
    meeting_id = _import(client, root)

    devanagari = client.get(
        "/api/search", params={"q": "मीटिंग", "meeting_id": meeting_id}).json()["results"]
    assert devanagari
    target = devanagari[0]["segment_id"]

    for query in ("meeting", "kaun si meeting"):
        results = client.get(
            "/api/search", params={"q": query, "meeting_id": meeting_id}).json()["results"]
        assert any(row["segment_id"] == target for row in results), query


def test_crash_and_rerun_produce_the_same_published_notes_hash(tmp_store,
                                                              synth_copy: Path):
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(synth_copy), status="recorded")

    def run(**kwargs):
        return runner.run_pipeline(
            meeting_id, asr_backend=FakeAsrBackend(), vad=fake_vad,
            vision_provider=FakeVisionProvider(), notes_provider=FakeNotesProvider(),
            **kwargs)

    run()
    processed = synth_copy / "processed"
    first = io.sha256_file(processed / "notes.validated.json")
    first_items = json.dumps(
        tmp_store.get_note_items(meeting_id), sort_keys=True, default=str)
    assert first

    # Simulate a crash inside P7: remove its marker and fail the next frame.
    p7_done = synth_copy / "processed" / "stage" / "p7.done"
    p7_done.unlink()

    class CrashVision(FakeVisionProvider):
        # A different model id means the existing vision rows are not reused,
        # so the crash really happens inside P7 rather than in a skip path.
        model_id = "crash-vision"

        def describe(self, image_path, prompt=None):
            raise RuntimeError("simulated vision crash")

    with pytest.raises(RuntimeError):
        runner.run_pipeline(
            meeting_id, asr_backend=FakeAsrBackend(), vad=fake_vad,
            vision_provider=CrashVision(), notes_provider=FakeNotesProvider())
    assert not p7_done.exists()
    assert tmp_store.get_meeting(meeting_id)["status"] == "failed"

    run()
    second = io.sha256_file(processed / "notes.validated.json")
    second_items = json.dumps(
        tmp_store.get_note_items(meeting_id), sort_keys=True, default=str)
    assert second == first
    assert second_items == first_items
    assert tmp_store.get_meeting(meeting_id)["status"] == "ready"
