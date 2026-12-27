from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import FakeNotesProvider, FakeVisionProvider
from backend import config
from backend.pipeline import io, notes, providers, validate, vision


def _write_selected(root: Path, frame_ids_and_paths: list[tuple[str, str, int]]) -> None:
    payload = {
        "frames": [
            {"frame_id": frame_id, "meeting_ms": meeting_ms, "path": path,
             "selection_reason": ["visual_deixis"], "cue_ids": [], "segment_ids": []}
            for frame_id, path, meeting_ms in frame_ids_and_paths
        ]
    }
    (root / "processed").mkdir(parents=True, exist_ok=True)
    io.atomic_write_json(root / "processed" / "selected_frames.json", payload)


def test_vision_is_resumable_per_frame_and_retries_invalid_json(synth_copy: Path):
    frame_paths = [
        str(synth_copy / "frames" / name)
        for name in sorted(path.name for path in (synth_copy / "frames").glob("*.jpg"))
    ]
    _write_selected(synth_copy, [
        ("f_000001", frame_paths[0], 1000),
        ("f_000002", frame_paths[1], 2000),
    ])
    provider = FakeVisionProvider()
    provider.invalid_once.add(frame_paths[0])

    first = vision.run_vision(synth_copy, "meeting-1", provider=provider)
    assert first["described"] == 2
    assert first["retried"] == 1
    assert len(provider.calls) == 3
    rows = io.read_jsonl(synth_copy / "processed" / "vision.jsonl")
    assert [row["frame_id"] for row in rows] == ["f_000001", "f_000002"]
    assert all(row["ocr_text"] for row in rows)

    second = vision.run_vision(synth_copy, "meeting-1", provider=provider)
    assert second["skipped"] == 2
    assert len(provider.calls) == 3

    # Lose one frame's record; only that frame is described again.
    io.atomic_write_jsonl(synth_copy / "processed" / "vision.jsonl", rows[1:])
    third = vision.run_vision(synth_copy, "meeting-1", provider=provider)
    assert third["described"] == 1 and third["skipped"] == 1
    assert len(provider.calls) == 4


def _prepared_notes_recording(root: Path) -> None:
    processed = root / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    io.atomic_write_jsonl(processed / "transcript.jsonl", [
        {"segment_id": "s_000001", "speaker_id": "sp_1", "speaker_name": "Tushar",
         "start_ms": 0, "end_ms": 2000, "lang": "hi-en", "text": "ये मीटिंग है"},
        {"segment_id": "s_000002", "speaker_id": "sp_2", "speaker_name": "Sakshi",
         "start_ms": 2000, "end_ms": 4000, "lang": "en",
         "text": "send the deck by Friday"},
        {"segment_id": "s_000003", "speaker_id": "sp_1", "speaker_name": "Tushar",
         "start_ms": 4000, "end_ms": 6000, "lang": "hi",
         "text": "जो कंट्रीज में देख रहा हूँ वो है फ्रांस यूरोप"},
    ])
    io.atomic_write_jsonl(processed / "transcript_roman.jsonl", [
        {"segment_id": "s_000001", "text_roman": "ye meeting hai"},
        {"segment_id": "s_000002", "text_roman": "send the deck by Friday"},
        {"segment_id": "s_000003",
         "text_roman": "jo kantrij mein dekh raha hun wo hai phrans yurop"},
    ])
    io.atomic_write_json(processed / "selected_frames.json", {
        "frames": [{"frame_id": "f_000001", "meeting_ms": 3000,
                    "path": "frames/frame-000001.jpg",
                    "selection_reason": ["visual_deixis"],
                    "segment_ids": ["s_000002"],
                    "cues": [{"cue_id": "cue_000001", "type": "visual_deixis",
                              "segment_ids": ["s_000002"]}]}]
    })
    io.atomic_write_jsonl(processed / "cues.jsonl", [
        {"cue_id": "cue_000001", "type": "visual_deixis", "strength": 1.0,
         "meeting_ms": 2500, "segment_ids": ["s_000002"], "source": "asr_text"},
    ])
    io.atomic_write_jsonl(processed / "vision.jsonl", [{
        "frame_id": "f_000001", "meeting_ms": 3000, "screen_type": "slide",
        "title": "Q3 pipeline review", "ocr_text": "Action plan", "confidence": 0.9,
        "json_valid": True,
    }])


def test_notes_chunk_and_merge_then_validate(tmp_path: Path):
    root = tmp_path / "meeting"
    _prepared_notes_recording(root)
    provider = FakeNotesProvider()
    result = notes.run_notes(root, "meeting-1", provider=provider, block_chars=40)

    assert result["blocks"] > 1
    assert result["merged"] is True
    assert any("Block notes from one meeting" in call for call in provider.calls)
    assert (root / "processed" / "notes_raw" / "merge.json").exists()
    assert list((root / "processed" / "notes_raw").glob("block_*.json"))

    validated_result = validate.run_validation(root)
    assert validated_result["claims_published"] > 0
    assert validated_result["citations_invalid"] == 0
    validated = io.read_json(root / "processed" / "notes.validated.json")
    for section in ("summary", "decisions", "action_items", "topics"):
        for claim in validated[section]:
            assert claim["citations"]
            assert claim["sources"][0]["id"] in claim["citations"]
    for group in validated["screen_insights"]:
        for insight in group["insights"]:
            assert group["frame_id"] in insight["citations"]
            assert any(source["kind"] == "frame" for source in insight["sources"])


class RomanizedNotesProvider(FakeNotesProvider):
    """Writes a romanized quote first, then answers the one rewrite call."""

    def __init__(self, rewrite_texts: list[str] | None = None) -> None:
        super().__init__()
        self.rewrite_calls = 0
        self.rewrite_texts = rewrite_texts

    def chat(self, messages: list[dict], max_tokens: int) -> dict:
        user = str(messages[-1].get("content") or "")
        if "Rewrite each note item" in user:
            self.rewrite_calls += 1
            texts = self.rewrite_texts
            if texts is None:
                texts = ["He is looking at France and Europe."]
            return _response_helper(json.dumps({"rewrites": texts}))
        segments, frames = self._ids(user)
        self.calls.append(user)
        if not segments:
            return _response_helper(json.dumps({
                "schema_version": 1, "summary": [], "decisions": [],
                "action_items": [], "topics": [], "screen_insights": [],
            }))
        return _response_helper(json.dumps({
            "schema_version": 1,
            "summary": [{
                "text": 'He asked about countries like "phrans yurop" and '
                        '"kya main rimot buk".',
                "citations": [segments[0]],
            }],
            "decisions": [], "action_items": [], "topics": [],
            "screen_insights": [],
        }))


def _response_helper(text: str) -> dict:
    return {
        "text": text, "reasoning": "", "seconds": 0.01, "error": None,
        "finish_reason": "end_turn", "prompt_tokens": 10,
        "completion_tokens": 10, "reasoning_tokens": 0, "cached_tokens": 0,
        "cost": 0.0,
    }


def test_evidence_carries_devanagari_as_text_and_roman_as_aid(tmp_path: Path):
    root = tmp_path / "meeting"
    _prepared_notes_recording(root)
    transcript = io.read_jsonl(root / "processed" / "transcript.jsonl")
    roman = io.read_jsonl(root / "processed" / "transcript_roman.jsonl")
    evidence = notes.build_evidence(
        "meeting-1", transcript, roman, [], [], [])
    by_id = {line["id"]: line for line in evidence}
    assert by_id["s_000003"]["text"].startswith("जो कंट्रीज")
    rendered = notes.render_evidence(by_id["s_000003"])
    assert "text: जो कंट्रीज में देख रहा हूँ वो है फ्रांस यूरोप" in rendered
    assert "pronunciation aid (romanized, never quote): jo kantrij" in rendered
    prompt = notes.block_prompt("meeting-1", "fake-notes", [by_id["s_000003"]])
    assert "जो कंट्रीज में देख रहा हूँ" in prompt
    assert "Never quote or copy romanized" in prompt


def test_romanized_quote_is_flagged_and_rewritten_once(tmp_path: Path):
    root = tmp_path / "meeting"
    _prepared_notes_recording(root)
    provider = RomanizedNotesProvider()
    result = notes.run_notes(root, "meeting-1", provider=provider)

    assert provider.rewrite_calls == 1
    assert result["romanized_items_rewritten"] == 1
    saved = io.read_json(root / "processed" / "notes.json")
    assert saved["summary"][0]["text"] == "He is looking at France and Europe."
    validated_result = validate.run_validation(root)
    assert validated_result["romanized_quote_warnings"] == 0


def test_rewrite_is_attempted_only_once_and_leftovers_are_warned(tmp_path: Path):
    root = tmp_path / "meeting"
    _prepared_notes_recording(root)
    provider = RomanizedNotesProvider(
        rewrite_texts=['Still "phrans yurop" and "kya main rimot buk".'])
    result = notes.run_notes(root, "meeting-1", provider=provider)

    assert provider.rewrite_calls == 1
    assert result["romanized_items_remaining"] == 1
    validate.run_validation(root)
    stats = io.read_json(root / "processed" / "validation.json")
    assert stats["romanized_quote_warnings"]
    assert "phrans" in stats["romanized_quote_warnings"][0]["tokens"]


def test_validation_drops_invented_ids_and_clears_unsupported_owner_and_due():
    transcript = [
        {"segment_id": "s_000001", "speaker_name": "Tushar", "speaker_id": "sp_1",
         "start_ms": 0, "end_ms": 2000, "text": "send the deck by Friday, 12 tickets"},
        {"segment_id": "s_000002", "speaker_name": "Sakshi", "speaker_id": "sp_2",
         "start_ms": 2000, "end_ms": 4000, "text": "the dashboard looks good"},
    ]
    selected = [{"frame_id": "f_000001", "meeting_ms": 3000,
                 "path": "frames/one.jpg", "selection_reason": ["visual_deixis"],
                 "segment_ids": ["s_000002"],
                 "cues": [{"cue_id": "cue_000001", "type": "visual_deixis",
                           "segment_ids": ["s_000002"]}]}]
    cues_rows = [{"cue_id": "cue_000001", "type": "visual_deixis",
                  "meeting_ms": 2500, "segment_ids": ["s_000002"]}]
    vision_rows = [{"frame_id": "f_000001", "meeting_ms": 3000, "screen_type": "slide",
                    "title": "Q3", "ocr_text": "Pipeline 42 percent", "json_valid": True}]
    model_notes = {
        "meeting_id": "m1", "model": "fake", "provider": "fake",
        "summary": [
            {"text": "The deck goes out Friday.", "citations": ["s_000001"]},
            {"text": "A claim with no real id.", "citations": ["s_999999"]},
            {"text": "Ticket volume is 12.", "citations": ["s_000001"]},
            {"text": "The number 77 was invented.", "citations": ["s_000001"]},
            {"text": "A frame-only claim.", "citations": ["f_000001"]},
        ],
        "decisions": [],
        "action_items": [
            {"text": "Send the deck.", "owner": "Priya", "due": "Monday",
             "citations": ["s_000001"]},
            {"text": "Send the deck Friday.", "owner": "Tushar", "due": "Friday",
             "citations": ["s_000001"]},
        ],
        "topics": [{"title": "Dashboard", "start_ms": 0, "end_ms": 4000,
                    "summary": "", "citations": ["s_000002", "s_777777"]}],
        "screen_insights": [
            {"frame_id": "f_000001", "insights": [
                {"text": "The slide shows 42 percent.",
                 "citations": ["f_000001", "s_000002"]}]},
            {"frame_id": "f_000002", "insights": [
                {"text": "An unselected frame.", "citations": ["f_000002"]}]},
        ],
    }

    validated, stats = validate.validate_notes(
        model_notes, transcript, selected, vision_rows, cues_rows)

    summary_texts = [claim["text"] for claim in validated["summary"]]
    assert "A claim with no real id." not in summary_texts
    assert "A frame-only claim." not in summary_texts
    assert stats["claims_dropped"] >= 3
    assert stats["claims_dropped_frame_only"] >= 1
    assert "s_999999" in stats["unknown_ids"]
    assert "s_777777" in stats["unknown_ids"]

    owner_claim, due_claim = validated["action_items"]
    assert owner_claim["owner"] is None
    assert owner_claim["due"] is None
    assert "owner_unsupported" in owner_claim["flags"]
    assert due_claim["owner"] == "Tushar"
    assert due_claim["due"] == "Friday"

    assert stats["owners_cleared"] == 1
    assert stats["due_cleared"] == 1
    assert any("77" in flag["missing"] for flag in stats["number_flags"])

    assert len(validated["screen_insights"]) == 1
    assert validated["screen_insights"][0]["frame_id"] == "f_000001"
    # A screen insight keeps the segment that spoke about the screen.
    insight = validated["screen_insights"][0]["insights"][0]
    assert "s_000002" in insight["citations"]
    assert all(citation in {"s_000001", "s_000002", "f_000001"}
               for section in ("summary", "decisions", "action_items", "topics")
               for claim in validated[section]
               for citation in claim["citations"])


def test_note_items_persist_and_keep_status_across_republish(tmp_store):
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", status="ready")
    notes_payload = {
        "schema_version": 1, "meeting_id": meeting_id, "model": "fake",
        "summary": [{"text": "The team shipped the dashboard.",
                     "citations": ["s_000001"],
                     "sources": [{"id": "s_000001", "kind": "segment"}]}],
        "decisions": [{"text": "Ship on Friday.", "citations": ["s_000001"],
                       "sources": [{"id": "s_000001", "kind": "segment"}]}],
        "action_items": [{"text": "Send the deck.", "owner": "Tushar", "due": "Friday",
                          "citations": ["s_000001"],
                          "sources": [{"id": "s_000001", "kind": "segment"}]}],
        "topics": [], "screen_insights": [],
    }
    tmp_store.replace_notes(meeting_id, notes_payload)
    assert tmp_store.replace_note_items(meeting_id, notes_payload) == 3
    items = tmp_store.get_note_items(meeting_id)
    assert {item["kind"] for item in items} == {"summary", "decision", "action_item"}
    confirmed = next(item for item in items if item["kind"] == "action_item")
    assert tmp_store.update_note_item_status(confirmed["id"], "confirmed")

    # A re-run of the same notes keeps the confirmed status.
    tmp_store.replace_note_items(meeting_id, notes_payload)
    again = {item["id"]: item for item in tmp_store.get_note_items(meeting_id)}
    assert again[confirmed["id"]]["status"] == "confirmed"
    published = tmp_store.get_notes(meeting_id)
    assert published["json"]["summary"][0]["text"] == "The team shipped the dashboard."


def test_vision_metadata_is_stored_per_meeting(tmp_store):
    first = tmp_store.create_meeting(meeting_code="aaa-bbbb-ccc", status="ready")
    second = tmp_store.create_meeting(meeting_code="ddd-eeee-fff", status="ready")
    row = {"frame_id": "f_000001", "model": "fake", "title": "Q3",
           "screen_type": "slide", "ocr_text": "Action plan",
           "description": "Action plan", "confidence": 0.9, "latency_ms": 12}
    tmp_store.replace_vision(first, [row])
    tmp_store.replace_vision(second, [row])
    assert tmp_store.get_vision(first)[0]["ocr_text"] == "Action plan"
    assert tmp_store.get_vision(second)[0]["frame_id"] == "f_000001"
    assert tmp_store.get_vision(first, "f_999999") == []


def test_missing_provider_credential_is_reported_clearly(monkeypatch):
    from backend.pipeline import providers

    monkeypatch.delenv("OLLIE_MINIMAX_API_KEY", raising=False)
    with pytest.raises(providers.ProviderUnavailable) as error:
        vision.build_provider("minimax")
    assert "OLLIE_MINIMAX_API_KEY" in str(error.value)


def test_missing_deepseek_vision_credential_is_reported_clearly(monkeypatch):
    monkeypatch.delenv(config.DEEPSEEK_KEY_ENV, raising=False)
    with pytest.raises(providers.ProviderUnavailable) as error:
        vision.build_provider("deepseek")
    assert "OLLIE_DEEPSEEK_API_KEY" in str(error.value)


def _deepseek_reply(content: str, model: str = "deepseek-v4.1-flash"):
    return {
        "model": model,
        "choices": [{
            "message": {"content": content, "reasoning_content": "thinking"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 900, "completion_tokens": 600,
                  "completion_tokens_details": {"reasoning_tokens": 550}},
    }


def _vision_json(title: str = "Q3 pipeline review") -> str:
    return json.dumps({
        "screen_type": "slide",
        "title": title,
        "ocr_text": "Q3 Pipeline Review\nAction plan",
        "bullets": ["Action plan for the quarter"],
        "tables": [],
        "charts": [],
        "language": "en",
        "key_facts": ["Pipeline grew 18 percent"],
        "confidence": 0.9,
    })


def _fake_image(tmp_path: Path) -> Path:
    path = tmp_path / "frame.jpg"
    path.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
    return path


def _pin_deepseek_vision(monkeypatch) -> None:
    monkeypatch.setattr(config, "VISION_MODEL", "deepseek-v4.1-flash")
    monkeypatch.setattr(config, "VISION_FALLBACK_MODEL", "glm-5.3-flash")
    monkeypatch.setattr(config, "VISION_MAX_TOKENS", 2500)


def test_deepseek_vision_sends_image_url_and_parses_the_record(tmp_path, monkeypatch):
    _pin_deepseek_vision(monkeypatch)
    monkeypatch.setenv(config.DEEPSEEK_KEY_ENV, "sk-test")
    calls: list[dict] = []

    def fake_post(url, headers, payload):
        calls.append({"url": url, "headers": headers, "payload": payload})
        return _deepseek_reply(_vision_json()), 0.5, None

    monkeypatch.setattr(providers, "_post", fake_post)
    provider = vision.build_provider("deepseek")
    assert provider.provider == "deepseek"
    assert provider.model_id == "deepseek-v4.1-flash"

    image = _fake_image(tmp_path)
    frame = {"frame_id": "f_000001", "meeting_ms": 1000, "path": "frames/frame.jpg"}
    record = vision.describe_frame(provider, image, frame)

    assert len(calls) == 1
    payload = calls[0]["payload"]
    assert payload["model"] == "deepseek-v4.1-flash"
    assert payload["max_tokens"] >= 2500
    assert calls[0]["url"].endswith("/chat/completions")
    assert calls[0]["headers"]["User-Agent"]
    assert calls[0]["headers"]["x-opencode-session"]
    content = payload["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    assert record["json_valid"] is True
    assert record["provider"] == "deepseek"
    assert record["model"] == "deepseek-v4.1-flash"
    assert record["screen_type"] == "slide"
    assert record["title"] == "Q3 pipeline review"
    assert record["ocr_text"] == "Q3 Pipeline Review\nAction plan"
    assert record["confidence"] == 0.9
    assert record["retried"] is False


def test_deepseek_vision_empty_content_uses_the_fallback_model(tmp_path, monkeypatch):
    _pin_deepseek_vision(monkeypatch)
    monkeypatch.setenv(config.DEEPSEEK_KEY_ENV, "sk-test")
    models: list[str] = []

    def fake_post(url, headers, payload):
        models.append(payload["model"])
        if len(models) == 1:
            return _deepseek_reply(""), 0.5, None
        return _deepseek_reply(_vision_json("Fallback slide"), "glm-5.3-flash"), 0.4, None

    monkeypatch.setattr(providers, "_post", fake_post)
    provider = vision.build_provider("deepseek")
    response = provider.describe(_fake_image(tmp_path))

    assert models == ["deepseek-v4.1-flash", "glm-5.3-flash"]
    assert "Fallback slide" in response["text"]
    assert response["error"] is None


def test_deepseek_vision_invalid_json_uses_the_fallback_model(tmp_path, monkeypatch):
    _pin_deepseek_vision(monkeypatch)
    monkeypatch.setenv(config.DEEPSEEK_KEY_ENV, "sk-test")
    models: list[str] = []

    def fake_post(url, headers, payload):
        models.append(payload["model"])
        if len(models) == 1:
            return _deepseek_reply("not json at all"), 0.5, None
        return _deepseek_reply(_vision_json("Recovered slide"), "glm-5.3-flash"), 0.4, None

    monkeypatch.setattr(providers, "_post", fake_post)
    provider = vision.build_provider("deepseek")
    frame = {"frame_id": "f_000002", "meeting_ms": 2000, "path": "frames/frame.jpg"}
    record = vision.describe_frame(provider, _fake_image(tmp_path), frame)

    assert models == ["deepseek-v4.1-flash", "glm-5.3-flash"]
    assert record["json_valid"] is True
    assert record["title"] == "Recovered slide"
    assert record["retried"] is False
