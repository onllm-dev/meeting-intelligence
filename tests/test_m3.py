from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import REAL_RECORDING_1, REAL_RECORDING_2, REAL_RECORDING_3
from backend.pipeline import alignment, cues, frames
from backend.pipeline.recording import load_recording


def _cues_for(text: str, roman: str | None = None) -> list[dict]:
    rows = [{"segment_id": "s_000001", "start_ms": 0, "end_ms": 1000, "text": text}]
    roman_rows = [{"segment_id": "s_000001", "text_roman": roman or ""}]
    return cues.detect_text_cues(rows, roman_rows)


def test_cue_patterns_english_hindi_and_hinglish():
    english = _cues_for("Can you look at this? Can you read this?")
    assert [cue["type"] for cue in english] == ["visual_deixis"]
    assert english[0]["strength"] == 1.0
    assert "can you read this" in english[0]["matched_terms"]

    devanagari = _cues_for("इस स्लाइड में देखिए", "is slide mein dekhiye")
    assert devanagari[0]["type"] == "visual_deixis"

    hinglish = _cues_for("ye dekho ye wala part", "ye dekho ye wala part")
    assert hinglish[0]["type"] == "visual_deixis"

    content = _cues_for("the column has the number")
    assert content[0]["type"] == "content_reference"
    assert content[0]["strength"] == 0.8

    question = _cues_for("what is this")
    assert question[0]["type"] == "question_about_screen"
    assert question[0]["strength"] == 0.6


def test_cue_patterns_negative_sentences_do_not_fire():
    assert _cues_for("hello this is a test") == []
    assert _cues_for("look at the time") == []


def test_topic_shift_requires_lexical_similarity_drop():
    rows = [
        {"segment_id": "s_1", "start_ms": 0, "end_ms": 5000,
         "text": "dashboard revenue pipeline metrics customer growth"},
        {"segment_id": "s_2", "start_ms": 5000, "end_ms": 10000,
         "text": "quarterly pipeline revenue dashboard numbers"},
        {"segment_id": "s_3", "start_ms": 10000, "end_ms": 12000,
         "text": "next"},
        {"segment_id": "s_4", "start_ms": 12000, "end_ms": 17000,
         "text": "hiring interview candidate offer salary role"},
        {"segment_id": "s_5", "start_ms": 17000, "end_ms": 22000,
         "text": "candidate interview hiring offer letter"},
    ]
    dropped = cues.detect_text_cues(rows, [])
    assert any(cue["type"] == "topic_shift" for cue in dropped)

    same_topic = [dict(row) for row in rows]
    same_topic[3]["text"] = "dashboard revenue pipeline metrics customer growth"
    same_topic[4]["text"] = "quarterly pipeline revenue dashboard numbers"
    kept = cues.detect_text_cues(same_topic, [])
    assert not any(cue["type"] == "topic_shift" for cue in kept)


def test_cue_dedupe_keeps_strongest_per_type_and_keeps_slide_separate():
    rows = [
        {"cue_id": "a", "type": "visual_deixis", "strength": 0.6, "meeting_ms": 1000,
         "segment_ids": ["s_1"]},
        {"cue_id": "b", "type": "visual_deixis", "strength": 1.0, "meeting_ms": 3000,
         "segment_ids": ["s_2"]},
        {"cue_id": "c", "type": "slide_change", "strength": 0.4, "meeting_ms": 2000,
         "segment_ids": []},
    ]
    kept = cues.dedupe_cues(rows)
    assert [cue["type"] for cue in kept] == ["slide_change", "visual_deixis"]
    visual = next(cue for cue in kept if cue["type"] == "visual_deixis")
    assert visual["strength"] == 1.0
    assert visual["segment_ids"] == ["s_1", "s_2"]
    assert all(cue["cue_id"].startswith("cue_") for cue in kept)


def test_alignment_final_captions_speech_pairs_and_missing_stop(synth_copy: Path):
    events_path = synth_copy / "events.jsonl"
    events = [json.loads(line) for line in events_path.read_text().splitlines() if line.strip()]
    events = [event for event in events if event.get("type") != "screenshare_stop"]
    events_path.write_text("\n".join(json.dumps(event) for event in events) + "\n")

    recording = load_recording(synth_copy)
    transcript = [
        {"segment_id": "s_000001", "start_ms": 100, "end_ms": 1500,
         "speaker_name": "Sakshi", "speaker_source": "attribution"},
        {"segment_id": "s_000002", "start_ms": 1500, "end_ms": 2000,
         "speaker_name": "Tushar", "speaker_source": "attribution"},
    ]
    result = alignment.build_alignment(recording, transcript)

    captions = result["captions"]["matches"]
    caption_one = next(row for row in captions if row["caption_id"] == 1)
    assert caption_one["text"] == "hello there"  # latest version wins
    assert caption_one["name_agrees"] is True
    assert result["speech_events"]["pairs"] == 2

    interval = result["screenshare"]["intervals"][0]
    assert interval["stop_missing"] is True
    assert interval["end_ms"] == result["meeting_end_ms"]
    assert "no stop" in " ".join(result["warnings"])


def _candidate(frame_id: str, meeting_ms: int, score: float, hashed: int,
               reasons: tuple[str, ...] = ("visual_deixis",)) -> dict:
    return {
        "frame_id": frame_id,
        "seq": int(frame_id.split("_")[1]),
        "meeting_ms": meeting_ms,
        "path": f"frames/{frame_id}.jpg",
        "score": score,
        "_hash": hashed,
        "cue_types": set(reasons),
        "cue_ids": set(),
        "segment_ids": set(),
        "coverage_bonus": 0,
    }


def test_selection_dedupes_identical_hashes_then_refills():
    candidates = [
        _candidate("f_000001", 0, 0.90, 0b0),
        _candidate("f_000002", 20000, 0.80, 0b0),
        _candidate("f_000003", 40000, 0.70, (1 << 64) - 1),
    ]
    selected, counts = frames.select_frames(candidates, budget=2)
    ids = {entry["frame_id"] for entry in selected}
    assert ids == {"f_000001", "f_000003"}
    assert counts["duplicates_dropped"] == 1
    assert [entry["rank"] for entry in selected] == [1, 2]


def test_selection_suppresses_frames_within_min_gap():
    candidates = [
        _candidate("f_000001", 0, 0.90, 0b0),
        _candidate("f_000002", 2000, 0.85, (1 << 64) - 1),
        _candidate("f_000003", 10000, 0.80, 0b1010101010101010),
    ]
    selected, _ = frames.select_frames(candidates, budget=3)
    assert [entry["frame_id"] for entry in selected] == ["f_000001", "f_000003"]


def test_selection_collapses_slide_changes_in_one_window():
    candidates = [
        _candidate("f_000001", 10000, 0.90, 0b0, ("slide_change",)),
        _candidate("f_000002", 12000, 0.85, (1 << 64) - 1, ("slide_change",)),
        _candidate("f_000003", 20000, 0.50, 0b1010101010101010, ("slide_change",)),
    ]
    selected, _ = frames.select_frames(candidates, budget=5)
    assert [entry["frame_id"] for entry in selected] == ["f_000001", "f_000003"]


def test_dhash_treats_a_cursor_move_as_a_duplicate(tmp_path: Path):
    from PIL import Image, ImageDraw

    def make(path: Path, cursor: tuple[int, int] | None = None) -> None:
        image = Image.new("RGB", (120, 90), (40, 40, 40))
        draw = ImageDraw.Draw(image)
        draw.rectangle((10, 10, 110, 40), fill=(220, 220, 220))
        draw.rectangle((10, 50, 60, 80), fill=(120, 160, 200))
        if cursor:
            draw.rectangle((cursor[0], cursor[1], cursor[0] + 3, cursor[1] + 3),
                           fill=(255, 255, 255))
        image.save(path, "JPEG", quality=90)

    base = tmp_path / "base.jpg"
    moved = tmp_path / "moved.jpg"
    other = tmp_path / "other.jpg"
    make(base)
    make(moved, cursor=(70, 60))
    image = Image.new("RGB", (120, 90), (250, 250, 250))
    ImageDraw.Draw(image).rectangle((10, 10, 50, 80), fill=(0, 0, 0))
    image.save(other, "JPEG", quality=90)

    base_hash = frames.dhash(base)
    moved_hash = frames.dhash(moved)
    other_hash = frames.dhash(other)
    assert frames.hamming(base_hash, moved_hash) <= 4
    assert frames.hamming(base_hash, other_hash) > 4


def test_frame_rows_are_scoped_per_meeting(tmp_store):
    first = tmp_store.create_meeting(meeting_code="aaa-bbbb-ccc", status="recorded")
    second = tmp_store.create_meeting(meeting_code="ddd-eeee-fff", status="recorded")
    candidates = [{
        "frame_id": "f_000001", "seq": 1, "meeting_ms": 1000, "timestamp_ms": 1000,
        "path": "frames/frame-000001.jpg", "width": 10, "height": 10,
        "source": "screenshare", "dhash": "0" * 16, "score": 0.5,
        "selection_reason": ["visual_deixis"],
    }]
    selected = [{
        "frame_id": "f_000001", "selection_reason": ["visual_deixis"],
        "cluster_id": "c_00001", "score": 0.5,
    }]
    tmp_store.replace_frames(first, candidates, selected)
    tmp_store.replace_frames(second, candidates, selected)
    assert len(tmp_store.get_frames(first)) == 1
    assert len(tmp_store.get_frames(second)) == 1
    assert tmp_store.get_frame(first, "f_000001")["meeting_id"] == first
    assert tmp_store.get_frame(second, "f_000001")["meeting_id"] == second


def test_frames_outside_screenshare_are_not_selected(synth_copy: Path, tmp_store):
    from conftest import (FakeAsrBackend, FakeNotesProvider, FakeVisionProvider,
                          fake_vad)
    from backend.pipeline import runner

    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(synth_copy), status="recorded")
    runner.run_pipeline(
        meeting_id, asr_backend=FakeAsrBackend(), vad=fake_vad,
        vision_provider=FakeVisionProvider(), notes_provider=FakeNotesProvider())

    events_path = synth_copy / "events.jsonl"
    events = [json.loads(line) for line in events_path.read_text().splitlines() if line.strip()]
    events = [event for event in events if not str(event.get("type", "")).startswith("screenshare")]
    events_path.write_text("\n".join(json.dumps(event) for event in events) + "\n")

    alignment.run_alignment(synth_copy)
    cues.run_cue_detection(synth_copy)
    result = frames.run_frame_selection(synth_copy)
    payload = json.loads((synth_copy / "processed" / "selected_frames.json").read_text())
    assert result["screenshare_intervals"] == 0
    assert result["selected"] == 0
    assert payload["frames"] == []


@pytest.mark.realdata
def test_real_frame_selection_recording_1(real_recording_copy):
    root = real_recording_copy(REAL_RECORDING_1)
    transcript = root / "processed" / "transcript.jsonl"
    if not transcript.exists():
        pytest.skip("recording 1 has no transcript yet")
    alignment.run_alignment(root)
    cues.run_cue_detection(root)
    result = frames.run_frame_selection(root)
    payload = json.loads((root / "processed" / "selected_frames.json").read_text())

    assert result["frames_in_screenshare"] == 107
    assert result["budget"] == 12
    assert 1 <= result["selected"] <= result["budget"]
    assert result["duplicates_dropped"] >= 1
    intervals = payload["screenshare_intervals"]
    for frame in payload["frames"]:
        assert any(item["start_ms"] <= frame["meeting_ms"] <= item["end_ms"]
                   for item in intervals)
        assert frame["selection_reason"]
        assert frame["cue_ids"] or frame["selection_reason"] == ["slide_change"]
    kinds = {kind for cue in
             [json.loads(line) for line in
              (root / "processed" / "cues.jsonl").read_text().splitlines()]
             for kind in [cue["type"]]}
    assert {"visual_deixis", "slide_change"} <= kinds


@pytest.mark.realdata
def test_real_frame_selection_recording_2(real_recording_copy):
    root = real_recording_copy(REAL_RECORDING_2)
    transcript = root / "processed" / "transcript.jsonl"
    if not transcript.exists():
        pytest.skip("recording 2 has no transcript yet")
    alignment.run_alignment(root)
    cues.run_cue_detection(root)
    result = frames.run_frame_selection(root)
    payload = json.loads((root / "processed" / "selected_frames.json").read_text())

    assert result["budget"] == 12
    assert 1 <= result["selected"] <= result["budget"]
    interval = payload["screenshare_intervals"][0]
    for frame in payload["frames"]:
        assert interval["start_ms"] <= frame["meeting_ms"] <= interval["end_ms"]
    cue_text = " ".join(
        cue["text"] or ""
        for frame in payload["frames"] for cue in frame["cues"])
    assert "action plan" in cue_text
    assert "Can you look at this" in cue_text or "can you read this" in cue_text.lower()


@pytest.mark.realdata
def test_real_frame_selection_recording_3(real_recording_copy):
    root = real_recording_copy(REAL_RECORDING_3)
    transcript = root / "processed" / "transcript.jsonl"
    if not transcript.exists():
        pytest.skip("recording 3 has no transcript yet")
    alignment.run_alignment(root)
    cues.run_cue_detection(root)
    result = frames.run_frame_selection(root)
    payload = json.loads((root / "processed" / "selected_frames.json").read_text())

    assert result["budget"] == 12
    assert 1 <= result["selected"] <= result["budget"]
    interval = payload["screenshare_intervals"][0]
    for frame in payload["frames"]:
        assert interval["start_ms"] <= frame["meeting_ms"] <= interval["end_ms"]
