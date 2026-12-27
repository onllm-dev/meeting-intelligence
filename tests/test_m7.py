from __future__ import annotations

from pathlib import Path

from conftest import FakeNotesProvider
from backend.pipeline import io, notes, validate


def _transcript() -> list[dict]:
    return [
        {"segment_id": "s_000001", "speaker_name": "Tushar", "speaker_id": "sp_1",
         "start_ms": 0, "end_ms": 2000, "lang": "en", "text": "let us start"},
        {"segment_id": "s_000002", "speaker_name": "Tushar", "speaker_id": "sp_1",
         "start_ms": 3000, "end_ms": 5000, "lang": "en",
         "text": "look at this chart on the screen"},
        {"segment_id": "s_000003", "speaker_name": "Sakshi", "speaker_id": "sp_2",
         "start_ms": 60000, "end_ms": 62000, "lang": "en", "text": "different topic"},
    ]


def _vision(frame_id: str, meeting_ms: int, ocr: str) -> dict:
    return {"frame_id": frame_id, "meeting_ms": meeting_ms, "screen_type": "slide",
            "title": f"Screen {frame_id}", "ocr_text": ocr, "confidence": 0.9}


def _frame(frame_id: str, meeting_ms: int, reasons: list[str],
           cues: list[dict] | None = None, segment_ids: list[str] | None = None,
           cue_ids: list[str] | None = None) -> dict:
    return {
        "frame_id": frame_id,
        "meeting_ms": meeting_ms,
        "path": f"frames/{frame_id}.jpg",
        "selection_reason": reasons,
        "segment_ids": segment_ids or [],
        "cue_ids": cue_ids or [],
        "cues": cues or [],
    }


def test_notes_evidence_is_speech_first():
    selected = [
        _frame("f_000001", 3000, ["visual_deixis"],
               cues=[{"cue_id": "cue_000001", "type": "visual_deixis",
                      "segment_ids": ["s_000002"]}],
               segment_ids=["s_000002"]),
        # A slide change with no spoken reference must stay out.
        _frame("f_000002", 5000, ["slide_change"]),
        # A topic shift alone is not a reference to the screen.
        _frame("f_000003", 60000, ["topic_shift"], segment_ids=["s_000003"]),
    ]
    vision = [
        _vision("f_000001", 3000, "Revenue grew 18 percent"),
        _vision("f_000002", 5000, "Provide input to Claude"),
        _vision("f_000003", 60000, "AXO report"),
    ]
    evidence = notes.build_evidence(
        "m1", _transcript(), [], vision, selected, [])

    frame_lines = [line for line in evidence if line["kind"] == "frame"]
    assert [line["id"] for line in frame_lines] == ["f_000001"]
    assert frame_lines[0]["spoken"] == ["s_000002"]
    rendered = notes.render_evidence(frame_lines[0])
    assert "spoken=s_000002" in rendered
    assert "Provide input to Claude" not in rendered


def test_frame_can_be_resolved_through_cues_jsonl_cue_ids():
    selected = [
        _frame("f_000001", 3000, ["visual_deixis"], cue_ids=["cue_000001"]),
    ]
    cues = [{"cue_id": "cue_000001", "type": "question_about_screen",
             "segment_ids": ["s_000002"], "meeting_ms": 2800}]
    evidence = notes.build_evidence(
        "m1", _transcript(), [], [_vision("f_000001", 3000, "chart")],
        selected, cues)
    frame_lines = [line for line in evidence if line["kind"] == "frame"]
    assert [line["id"] for line in frame_lines] == ["f_000001"]
    assert frame_lines[0]["spoken"] == ["s_000002"]


def test_validation_drops_frame_only_items_and_unlinked_frame_citations():
    selected = [
        _frame("f_000001", 3000, ["visual_deixis"],
               cues=[{"cue_id": "cue_000001", "type": "visual_deixis",
                      "segment_ids": ["s_000002"]}],
               segment_ids=["s_000002"]),
        _frame("f_000002", 5000, ["slide_change"]),
        _frame("f_000003", 60000, ["visual_deixis"],
               cues=[{"cue_id": "cue_000003", "type": "visual_deixis",
                      "segment_ids": ["s_000003"]}],
               segment_ids=["s_000003"]),
    ]
    vision = [
        _vision("f_000001", 3000, "Revenue grew 18 percent"),
        _vision("f_000002", 5000, "Provide input to Claude"),
        _vision("f_000003", 60000, "AXO report"),
    ]
    cues = [
        {"cue_id": "cue_000001", "type": "visual_deixis", "segment_ids": ["s_000002"]},
        {"cue_id": "cue_000003", "type": "visual_deixis", "segment_ids": ["s_000003"]},
    ]
    model_notes = {
        "meeting_id": "m1", "model": "fake", "provider": "fake",
        "summary": [
            {"text": "Background terminal text became a claim.",
             "citations": ["f_000002"]},
            {"text": "Revenue grew 18 percent.", "citations": ["s_000002", "f_000001"]},
        ],
        "decisions": [
            {"text": "Keep the plan.", "citations": ["s_000001", "f_000002"]},
        ],
        "action_items": [
            {"text": "Send the report.", "owner": None, "due": None,
             "citations": ["s_000001", "f_000003"]},
        ],
        "topics": [
            {"title": "Frame only topic", "summary": "", "citations": ["f_000001"]},
        ],
        "screen_insights": [
            {"frame_id": "f_000002", "insights": [
                {"text": "A terminal is waiting for input.",
                 "citations": ["f_000002", "s_000001"]}]},
            {"frame_id": "f_000001", "insights": [
                {"text": "The chart shows 18 percent growth.",
                 "citations": ["f_000001", "s_000002"]}]},
        ],
    }

    validated, stats = validate.validate_notes(
        model_notes, _transcript(), selected, vision, cues)

    summary = [claim["text"] for claim in validated["summary"]]
    assert summary == ["Revenue grew 18 percent."]
    assert validated["summary"][0]["citations"] == ["s_000002", "f_000001"]

    # An unlinked frame citation is removed, but the spoken claim survives.
    assert validated["decisions"][0]["citations"] == ["s_000001"]
    assert validated["action_items"][0]["citations"] == ["s_000001"]
    assert validated["topics"] == []
    assert [group["frame_id"] for group in validated["screen_insights"]] == ["f_000001"]
    assert stats["claims_dropped_frame_only"] >= 2
    assert stats["frame_citations_dropped"] >= 3


def _prepared_recording(root: Path) -> None:
    processed = root / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    io.atomic_write_jsonl(processed / "transcript.jsonl", _transcript())
    io.atomic_write_jsonl(processed / "transcript_roman.jsonl", [
        {"segment_id": row["segment_id"], "text_roman": row["text"]}
        for row in _transcript()
    ])
    selected = [
        _frame("f_000001", 3000, ["visual_deixis"],
               cues=[{"cue_id": "cue_000001", "type": "visual_deixis",
                      "segment_ids": ["s_000002"]}],
               segment_ids=["s_000002"]),
        _frame("f_000002", 5000, ["slide_change"]),
    ]
    io.atomic_write_json(processed / "selected_frames.json", {"frames": selected})
    io.atomic_write_jsonl(processed / "cues.jsonl", [
        {"cue_id": "cue_000001", "type": "visual_deixis",
         "segment_ids": ["s_000002"], "meeting_ms": 2800},
    ])
    io.atomic_write_jsonl(processed / "vision.jsonl", [
        _vision("f_000001", 3000, "Revenue grew 18 percent"),
        _vision("f_000002", 5000, "Provide input to Claude"),
    ])


def test_notes_prompt_never_contains_unreferenced_screen_text(tmp_path: Path):
    root = tmp_path / "meeting"
    _prepared_recording(root)
    provider = FakeNotesProvider()

    notes.run_notes(root, "m1", provider=provider, block_chars=100_000)

    prompts = "\n".join(provider.calls)
    assert "f_000001" in prompts
    assert "f_000002" not in prompts
    assert "Provide input to Claude" not in prompts
    assert "Revenue grew 18 percent" in prompts


def test_no_speech_recording_writes_empty_notes_without_calling_a_model(tmp_path: Path):
    root = tmp_path / "silent-meeting"
    processed = root / "processed"
    processed.mkdir(parents=True)
    (processed / "transcript.jsonl").write_text("", encoding="utf-8")
    (processed / "transcript_roman.jsonl").write_text("", encoding="utf-8")
    (processed / "vision.jsonl").write_text("", encoding="utf-8")
    (processed / "cues.jsonl").write_text("", encoding="utf-8")
    io.atomic_write_json(processed / "selected_frames.json", {"frames": []})
    io.atomic_write_jsonl(processed / "events.normalized.jsonl", [])
    provider = FakeNotesProvider()

    result = notes.run_notes(root, "m-silent", provider=provider)

    assert result["no_speech"] is True
    assert result["claims"] == 0
    assert provider.calls == []
    written = io.read_json(processed / "notes.json")
    assert written["summary"] == []
    assert written["action_items"] == []
