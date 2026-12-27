"""Chat commands through the pipeline: bookmarks, pinned actions, forced frames.

Uses the synthetic recording with chat_command events and one chat-forced
frame added, the fake ASR, vision and notes providers, and the temp store.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from conftest import FakeAsrBackend, FakeNotesProvider, FakeVisionProvider, fake_vad
from backend import main
from backend.pipeline import chat, frames, io, notes, runner, validate

EPOCH = 1_000_000


def _command(kind: str, at_ms: int, **fields) -> dict:
    return {"ts": "2026-10-30T00:00:02.900Z", "ts_ms": EPOCH + at_ms + 200,
            "type": "chat_command", "command_id": fields.pop("command_id", f"cmd_{kind}"),
            "kind": kind, "args": fields.pop("args", ""), "sender": fields.pop("sender", "Priya"),
            "ts_ms_message": EPOCH + at_ms, "at_meeting_ms": at_ms,
            "ok": fields.pop("ok", True), "reply_sent": True, **fields}


def _add_chat(root: Path) -> None:
    """Chat commands plus a forced frame, as the bot writes them."""
    events = [
        {"ts": "2026-10-30T00:00:01.400Z", "ts_ms": EPOCH + 1400, "type": "chat_message",
         "sender": "Priya", "text": "ollie bookmark pricing", "ts": EPOCH + 1400},
        _command("bookmark", 1400, args="pricing", command_id="cmd_0001"),
        _command("action", 1700, args="Send the deck to Sam by Friday",
                 command_id="cmd_0002", sender="Sam"),
        _command("screenshot", 1900, command_id="cmd_0003", frame_meeting_ms=2000,
                 frame_wall_ms=EPOCH + 2000),
        _command("help", 1950, command_id="cmd_0004"),
        _command("screenshot", 2500, command_id="cmd_0005", ok=False, reason="not_sharing"),
    ]
    with open(root / "events.jsonl", "a", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event) + "\n")
    index = root / "frames" / "index.jsonl"
    rows = io.read_jsonl(index)
    rows[2].update(forced=True, command_id="cmd_0003", trigger="chat_screenshot")
    io.atomic_write_jsonl(index, rows)


def _run(meeting_id: str, notes_provider: FakeNotesProvider | None = None):
    return runner.run_pipeline(
        meeting_id, asr_backend=FakeAsrBackend(), vad=fake_vad,
        vision_provider=FakeVisionProvider(),
        notes_provider=notes_provider or FakeNotesProvider())


# ------------------------------------------------------------------ units
def test_chat_rows_keep_note_commands_in_time_order():
    events = [
        _command("action", 5000, args="b", command_id="c2"),
        _command("bookmark", 1000, command_id="c1"),
        _command("help", 1500),
        _command("action", 1600, args=""),
        _command("screenshot", 2000, ok=False, reason="not_sharing"),
        _command("screenshot", 3000, command_id="c3", frame_meeting_ms=3100),
        {"type": "chat_message", "text": "ollie bookmark"},
    ]
    rows = chat.chat_rows(events)
    assert [(row["chat_id"], row["kind"], row["meeting_ms"]) for row in rows] == [
        ("c_000001", "bookmark", 1000), ("c_000002", "screenshot", 3100),
        ("c_000003", "action", 5000)]
    assert chat.chat_rows([]) == []


def test_context_segments_prefer_speech_around_the_moment():
    transcript = [
        {"segment_id": "s_000001", "start_ms": 0, "end_ms": 4000},
        {"segment_id": "s_000002", "start_ms": 30_000, "end_ms": 34_000},
        {"segment_id": "s_000003", "start_ms": 40_000, "end_ms": 44_000},
        {"segment_id": "s_000004", "start_ms": 45_000, "end_ms": 47_000},
        {"segment_id": "s_000005", "start_ms": 49_000, "end_ms": 52_000},
        {"segment_id": "s_000006", "start_ms": 80_000, "end_ms": 82_000},
    ]
    assert chat.context_segments(transcript, 46_000) == ["s_000003", "s_000004", "s_000005"]
    # Nothing inside the window: the last line said within a minute.
    assert chat.context_segments(transcript, 73_000) == ["s_000005"]
    assert chat.context_segments(transcript, 200_000) == []


def test_forced_frame_bypasses_budget_gap_and_dedupe():
    def entry(frame_id, ms, forced=False, score=0.5):
        return {"frame_id": frame_id, "meeting_ms": ms, "score": score, "_hash": 0,
                "cue_types": {"chat_screenshot"} if forced else {"visual_deixis"},
                "coverage_bonus": 0, "forced": forced, "command_id": "cmd_1" if forced else None}
    candidates = [entry("f_000001", 1000), entry("f_000002", 1500, forced=True, score=1.2)]
    selected, counts = frames.select_frames(candidates, budget=0)
    assert [item["frame_id"] for item in selected] == ["f_000002"]
    assert counts["forced"] == 1
    selected, _ = frames.select_frames(candidates, budget=5)
    # The regular frame repeats the forced one (same hash), so only it stays.
    assert [item["frame_id"] for item in selected] == ["f_000002"]


def test_pinned_actions_and_highlights_are_added_verbatim():
    transcript = [{"segment_id": "s_000001", "start_ms": 1000, "end_ms": 2000}]
    rows = chat.chat_rows([
        _command("action", 1500, args="Ship v2.1 by Friday", command_id="a", sender="Sam"),
        _command("bookmark", 1600, command_id="b"),
        _command("screenshot", 1700, command_id="s", frame_meeting_ms=1800)])
    action_id = next(row["chat_id"] for row in rows if row["kind"] == "action")
    model = {"action_items": [
        {"text": "Ship version two", "citations": ["s_000001", action_id]},
        {"text": "Call the client", "citations": ["s_000001"]}]}
    out = notes.add_chat_items(model, rows, transcript, {"s": "f_000009"})
    pinned = out["action_items"][0]
    assert pinned["text"] == "Ship v2.1 by Friday"
    assert pinned["pinned"] and pinned["pinned_by"] == "Sam"
    assert pinned["citations"] == [action_id, "s_000001"]
    assert [item["text"] for item in out["action_items"]] == [
        "Ship v2.1 by Friday", "Call the client"]
    kinds = [(item["kind"], item["frame_id"]) for item in out["highlights"]]
    assert kinds == [("bookmark", None), ("screenshot", "f_000009")]


def test_evidence_and_prompt_carry_chat_lines():
    transcript = [{"segment_id": "s_000001", "start_ms": 1000, "end_ms": 2000,
                   "speaker_name": "Tushar", "text": "pricing is final"}]
    rows = chat.chat_rows([_command("bookmark", 1500, args="pricing", sender="Priya")])
    lines = notes.build_evidence("m", transcript, [], [], [], [], rows)
    assert [line["id"] for line in lines] == ["s_000001", "c_000001"]
    rendered = notes.render_evidence(lines[1])
    assert "[c_000001] chat time=1.5s from=Priya command=bookmark" in rendered
    assert "pricing" in notes.block_prompt("m", "x", lines)
    # Older meetings: no chat, no chat lines.
    assert [line["kind"] for line in notes.build_evidence("m", transcript, [], [])] == ["seg"]


def test_validation_resolves_chat_citations_and_drops_unknown_ones():
    transcript = [{"segment_id": "s_000001", "start_ms": 1000, "end_ms": 2000,
                   "speaker_name": "Tushar", "text": "we ship v2.1 friday"}]
    rows = chat.chat_rows([_command("action", 1500, args="Ship v2.1 by Friday",
                                    sender="Sam")])
    draft = {"summary": [{"text": "Chat only claim", "citations": ["c_000001"]},
                         {"text": "Bad id", "citations": ["c_000099"]}],
             "decisions": [], "action_items": [], "topics": [], "screen_insights": []}
    draft = notes.add_chat_items(draft, rows, transcript)
    validated, stats = validate.validate_notes(draft, transcript, [], [], [], [], rows)
    assert [item["text"] for item in validated["summary"]] == ["Chat only claim"]
    pinned = validated["action_items"][0]
    assert pinned["pinned"] and pinned["pinned_by"] == "Sam"
    chat_source = next(s for s in pinned["sources"] if s["kind"] == "chat")
    assert chat_source == {"id": "c_000001", "kind": "chat", "command": "action",
                           "sender": "Sam", "meeting_ms": 1500, "start_ms": 1500,
                           "end_ms": 1500, "text": "Ship v2.1 by Friday"}
    assert "c_000099" in stats["unknown_ids"]
    assert stats["chat_citations"] >= 2


# ------------------------------------------------------------- end to end
def test_pipeline_publishes_bookmarks_actions_and_forced_frames(tmp_store, synth_copy: Path):
    _add_chat(synth_copy)
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(synth_copy), status="recorded")
    notes_provider = FakeNotesProvider()
    _run(meeting_id, notes_provider)
    processed = synth_copy / "processed"

    selected = io.read_json(processed / "selected_frames.json")["frames"]
    forced = [frame for frame in selected if frame.get("forced")]
    assert [(frame["frame_id"], frame["command_id"]) for frame in forced] == [
        ("f_000002", "cmd_0003")]
    assert "chat_screenshot" in forced[0]["selection_reason"]
    vision_ids = {row["frame_id"] for row in io.read_jsonl(processed / "vision.jsonl")}
    assert "f_000002" in vision_ids

    validated = io.read_json(processed / "notes.validated.json")
    pinned = [item for item in validated["action_items"] if item.get("pinned")]
    assert [(item["text"], item["pinned_by"]) for item in pinned] == [
        ("Send the deck to Sam by Friday", "Sam")]
    assert pinned[0]["citations"][0].startswith("c_")
    assert any(cid.startswith("s_") for cid in pinned[0]["citations"])
    highlights = validated["highlights"]
    assert [(item["kind"], item["text"], item["sender"]) for item in highlights] == [
        ("bookmark", "pricing", "Priya"), ("screenshot", "", "Priya")]
    assert highlights[0]["meeting_ms"] == 1400
    assert highlights[1]["frame_id"] == "f_000002"
    assert "f_000002" in highlights[1]["citations"]
    assert all(source["kind"] in ("chat", "segment", "frame")
               for item in highlights for source in item["sources"])

    # Every chat line reached the notes model.
    p8 = io.read_json(processed / "stage" / "p8.done")
    assert "events.normalized.jsonl" in p8["input_hashes"]
    prompts = "\n".join(notes_provider.calls)
    assert "[c_000001] chat time=1.4s from=Priya command=bookmark\ntext: pricing" in prompts
    assert "command=action\ntext: Send the deck to Sam by Friday" in prompts
    assert "[c_000003] chat time=2.0s from=Priya command=screenshot" in prompts

    client = TestClient(main.create_app())
    body = client.get(f"/api/meetings/{meeting_id}/notes").json()
    assert body["notes"]["highlights"][0]["kind"] == "bookmark"
    kinds = [item["kind"] for item in body["items"]]
    assert kinds.count("highlight") == 2
    assert any(item["text"] == "Bookmark at 00:01: pricing" for item in body["items"])
    timeline = client.get(f"/api/meetings/{meeting_id}/timeline").json()
    marks = [m for m in timeline["markers"] if m["kind"] == "highlight"]
    assert sorted(m["at_ms"] for m in marks) == [1400, 2000]
    frames_body = client.get(f"/api/meetings/{meeting_id}/frames").json()
    assert any("chat_screenshot" in frame["reasons"] for frame in frames_body["frames"])


def test_meeting_without_chat_has_no_highlights(tmp_store, synth_copy: Path):
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(synth_copy), status="recorded")
    _run(meeting_id)
    validated = io.read_json(synth_copy / "processed" / "notes.validated.json")
    assert validated["highlights"] == []
    assert not any(item.get("pinned") for item in validated["action_items"])
    assert validated["action_items"]
    # A validated file from before chat commands still publishes.
    del validated["highlights"]
    io.atomic_write_json(synth_copy / "processed" / "notes.validated.json", validated)
    result = runner.publish_artifacts(meeting_id, synth_copy)
    assert result["note_items"] > 0
