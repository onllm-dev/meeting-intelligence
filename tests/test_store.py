from __future__ import annotations

from backend import store


def _seed(meeting_id: str, segment_id: str = "s_000001") -> None:
    rows = [{
        "segment_id": segment_id,
        "speaker_id": "sp_0001",
        "start_ms": 0,
        "end_ms": 2000,
        "lang": "hi-en",
        "script": "devanagari-latin-mixed",
        "text": "तो ये देखो the manager",
        "source_audio": {"track_id": "track-1"},
    }]
    roman = [{
        "segment_id": segment_id,
        "text_roman": "to ye dekho the manager",
        "skeleton": "t y dk th mngr",
    }]
    speakers = [{
        "id": "sp_0001", "participant_id": "p1", "display_name": "Tushar",
        "track_ids": ["track-1"], "is_bot": 0, "source": "attribution",
    }]
    store.replace_transcript(meeting_id, rows, roman, speakers)


def test_fts_search_latin_and_devanagari(tmp_store):
    meeting_id = tmp_store.create_meeting(meeting_code="abc-defg-hij", status="recorded")
    _seed(meeting_id)

    latin = tmp_store.search("manager")
    assert latin and latin[0]["segment_id"] == "s_000001"
    assert latin[0]["matched_in"] == "text_roman"
    assert latin[0]["speaker_name"] == "Tushar"

    devanagari = tmp_store.search("देखो")
    assert devanagari and devanagari[0]["segment_id"] == "s_000001"
    assert devanagari[0]["matched_in"] == "text"

    both = tmp_store.search("dekho")
    assert both and both[0]["segment_id"] == "s_000001"


def test_search_is_meeting_scoped(tmp_store):
    first = tmp_store.create_meeting(meeting_code="aaa-bbbb-ccc", status="recorded")
    second = tmp_store.create_meeting(meeting_code="ddd-eeee-fff", status="recorded")
    _seed(first, "s_000001")
    _seed(second, "s_000001")
    results = tmp_store.search("manager", meeting_id=second)
    assert len(results) == 1
    assert results[0]["meeting_id"] == second


def test_skeleton_fallback_handles_spelling_variants(tmp_store):
    meeting_id = tmp_store.create_meeting(meeting_code="abc-defg-hij", status="recorded")
    store.replace_transcript(
        meeting_id,
        [{
            "segment_id": "s_000002", "speaker_id": "sp_0001", "start_ms": 0,
            "end_ms": 1000, "lang": "hi", "script": "devanagari",
            "text": "मैनेजर से बात करो", "source_audio": {"track_id": "t"},
        }],
        [{"segment_id": "s_000002", "text_roman": "mainejar se baat karo",
          "skeleton": "mngr s bt kr"}],
        [{"id": "sp_0001", "participant_id": "p1", "display_name": "Tushar",
          "track_ids": [], "is_bot": 0, "source": "attribution"}],
    )
    results = store.search("managr")
    assert results and results[0]["segment_id"] == "s_000002"


def test_transcript_pagination_and_script_modes(tmp_store):
    meeting_id = tmp_store.create_meeting(meeting_code="abc-defg-hij", status="recorded")
    _seed(meeting_id)
    rows, total = tmp_store.list_segments(meeting_id, script="both", limit=10)
    assert total == 1
    assert "text_roman" in rows[0]
    roman_rows, _ = tmp_store.list_segments(meeting_id, script="roman")
    assert "text" not in roman_rows[0] and roman_rows[0]["text_roman"]
    original_rows, _ = tmp_store.list_segments(meeting_id, script="original")
    assert "text_roman" not in original_rows[0] and original_rows[0]["text"]


def test_settings_round_trip(tmp_store):
    settings = tmp_store.get_settings()
    assert settings["retention_days"] == 7
    updated = tmp_store.update_settings(frames_per_hour=55, chat_enabled=0)
    assert updated["frames_per_hour"] == 55
    assert updated["chat_enabled"] == 0
