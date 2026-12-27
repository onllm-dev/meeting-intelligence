from __future__ import annotations

from pathlib import Path

import numpy as np

from conftest import FakeAsrBackend, fake_vad
from backend.pipeline import asr, io, segments, stage


class HinglishBackend:
    model_id = "fake-hinglish"

    def __init__(self):
        self.calls = []

    def transcribe(self, audio, language=None, context=None):
        self.calls.append(language)
        if language == "hi":
            return {"text": "तो क्या है ये देखो", "language": "Hindi"}
        return {"text": "to kya hai ye dekho", "language": "English"}

    def close(self):
        pass


class ScriptBackend:
    model_id = "fake-script"

    def __init__(self):
        self.calls = 0

    def transcribe(self, audio, language=None, context=None):
        self.calls += 1
        if language == "hi":
            return {"text": "यह हिंदी है", "language": "Hindi"}
        return {"text": "嗯。", "language": "Chinese"}

    def close(self):
        pass


def _segment(sample_count=16000):
    return {
        "segment_id": "s_000001",
        "speaker_id": "sp_0001",
        "speaker_name": "Tushar",
        "start_ms": 0,
        "end_ms": 1000,
        "track_id": "track",
        "audio": {"sample_offset": 0, "sample_count": sample_count},
    }


def test_post_filters_drop_filler():
    assert asr.filter_text("") is None
    assert asr.filter_text("nan") is None
    assert asr.filter_text("Thank you for watching") is None
    assert asr.filter_text("test test test test test test") is None
    assert asr.filter_text("hello there") == "hello there"


def test_hinglish_english_output_is_redecoded():
    backend = HinglishBackend()
    result = asr.transcribe_segment(backend, _segment(), np.zeros(16000, dtype=np.float32))
    assert result is not None
    assert backend.calls == [None, "hi"]
    assert result["asr"]["redecoded"] is True
    assert result["asr"]["route"] == "forced_hi"
    assert result["script"] == "devanagari"
    assert result["lang"] == "hi"


def test_short_wrong_script_is_dropped():
    backend = ScriptBackend()
    result = asr.transcribe_segment(backend, _segment(sample_count=8000),
                                    np.zeros(8000, dtype=np.float32))
    assert result is None
    assert backend.calls == 1


def test_long_wrong_script_redecodes_hindi():
    backend = ScriptBackend()
    result = asr.transcribe_segment(backend, _segment(sample_count=32000),
                                    np.zeros(32000, dtype=np.float32))
    assert result is not None
    assert backend.calls == 2
    assert result["asr"]["redecoded"] is True
    assert result["text"] == "यह हिंदी है"


def test_transcribe_recording_writes_transcript(synth_copy: Path):
    segments.run_segmentation(synth_copy, "meeting-synth", vad=fake_vad)
    backend = FakeAsrBackend()
    result = asr.transcribe_recording(synth_copy, "meeting-synth", backend=backend)
    assert result["segments_out"] > 0
    rows = io.read_jsonl(synth_copy / "processed" / "transcript.jsonl")
    assert len(rows) == result["segments_out"]
    assert all(row["text"] for row in rows)
    assert all(row["speaker_name"] in ("Tushar", "Sakshi", "Unknown") for row in rows)
    assert all(row["segment_id"].startswith("s_") for row in rows)
    assert all(row["asr"]["model"] == "fake-qwen3-asr" for row in rows)
    assert (synth_copy / "processed" / "stage" / "p2.done").exists()


def test_asr_context_carries_vocabulary_and_participant_names(synth_copy: Path):
    segments.run_segmentation(synth_copy, "meeting-synth", vad=fake_vad)
    backend = FakeAsrBackend()
    result = asr.transcribe_recording(
        synth_copy, "meeting-synth", backend=backend,
        vocabulary=["Hinglish", "Acme Cloud"])
    assert result["context"] == (
        "Vocabulary: Hinglish, Acme Cloud, Ollie, Sakshi, Tushar.")
    assert backend.contexts
    assert all(context == result["context"] for context in backend.contexts)


def test_vocabulary_hash_is_recorded_in_the_asr_done_marker(synth_copy: Path):
    segments.run_segmentation(synth_copy, "meeting-synth", vad=fake_vad)
    backend = FakeAsrBackend()
    asr.transcribe_recording(synth_copy, "meeting-synth", backend=backend,
                             vocabulary=["Hinglish"])
    done = stage.read_done(synth_copy, "p2")
    assert done["config"]["vocabulary_hash"] == asr.vocabulary_hash(["Hinglish"])
    assert done["config"]["vocabulary_hash"] != asr.vocabulary_hash(
        ["Hinglish", "Acme Cloud"])
