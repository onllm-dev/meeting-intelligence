from __future__ import annotations

from backend.pipeline import translit


def test_fixed_choice_is_akf_version_3():
    assert translit.DEFAULT_TRANSLITERATOR.method == "akf"
    assert translit.DEFAULT_TRANSLITERATOR.version == "3"


def test_devanagari_danda_becomes_a_period_with_no_leading_space():
    assert translit.DEFAULT_TRANSLITERATOR.token("मीटिंग।") == "meeting."
    assert translit.DEFAULT_TRANSLITERATOR.token("मीटिंग॥") == "meeting."
    assert translit.DEFAULT_TRANSLITERATOR.romanize(
        "तो ये देखो। the point") == "to ye dekho. the point"
    assert translit.DEFAULT_TRANSLITERATOR.romanize(
        "मीटिंग । अच्छा") == "meeting. accha"


def test_token_count_is_preserved():
    text = "तो ये देखो, the point is ये manager है..."
    roman = translit.DEFAULT_TRANSLITERATOR.romanize(text)
    assert len(roman.split()) == len(text.split())
    assert roman == "to ye dekho, the point is ye manager hai..."


def test_latin_tokens_pass_through():
    assert translit.DEFAULT_TRANSLITERATOR.token("WhatsApp") == "WhatsApp"
    assert translit.DEFAULT_TRANSLITERATOR.romanize("hello world") == "hello world"


def test_english_loanwords_are_restored():
    roman = translit.DEFAULT_TRANSLITERATOR.romanize("मीटिंग में प्रोजेक्ट अपडेट")
    assert roman == "meeting mein project update"


def test_loanword_lookup_happens_on_the_devanagari_source():
    assert translit.DEFAULT_TRANSLITERATOR.token("मीटिंग") == "meeting"
    assert translit.DEFAULT_TRANSLITERATOR.token("डैशबोर्ड") == "dashboard"
    assert translit.DEFAULT_TRANSLITERATOR.token("माइग्रेशन") == "migration"
    assert translit.DEFAULT_TRANSLITERATOR.token("रिपोर्ट") == "report"
    assert translit.DEFAULT_TRANSLITERATOR.token("टिकट") == "ticket"
    assert translit.DEFAULT_TRANSLITERATOR.token("क्लाइंट") == "client"
    assert translit.DEFAULT_TRANSLITERATOR.token("प्लान") == "plan"


def test_loanword_suffixes_still_match():
    assert translit.DEFAULT_TRANSLITERATOR.token("मीटिंगों") == "meeting"
    assert translit.DEFAULT_TRANSLITERATOR.token("टिकट्स") == "tickets"


def test_skeleton_matches_across_scripts():
    devanagari = translit.DEFAULT_TRANSLITERATOR.skeleton("मैनेजर")
    latin = translit.DEFAULT_TRANSLITERATOR.skeleton("manager")
    assert devanagari == latin == "mngr"


def test_transliterate_records_shape():
    rows = translit.transliterate_records([
        {"segment_id": "s_000001", "text": "तो ये देखो the manager"},
    ])
    assert rows[0]["segment_id"] == "s_000001"
    assert rows[0]["text_roman"].startswith("to ye dekho")
    assert rows[0]["translit_method"] == "akf"
    assert "skeleton" in rows[0]


def test_hinglish_detection():
    assert translit.looks_hinglish("to kya hai ye dekho")
    assert translit.looks_hinglish("ये मीटिंग है")
    assert not translit.looks_hinglish("hello this is a normal English sentence")


def test_empty_transcript_is_a_valid_no_speech_outcome(tmp_path):
    from backend.pipeline import io

    processed = tmp_path / "processed"
    processed.mkdir()
    (processed / "transcript.jsonl").write_text("", encoding="utf-8")
    result = translit.run_transliteration(tmp_path)
    assert result["segments"] == 0
    assert io.read_jsonl(processed / "transcript_roman.jsonl") == []


def test_missing_transcript_still_asks_for_p2(tmp_path):
    import pytest

    from backend.pipeline.recording import RecordingError

    (tmp_path / "processed").mkdir()
    with pytest.raises(RecordingError):
        translit.run_transliteration(tmp_path)
