from __future__ import annotations

from pathlib import Path

from conftest import FakeAsrBackend, FakeNotesProvider, FakeVisionProvider, fake_vad
from backend import store
from backend.pipeline import io, runner


def _run(meeting_id: str, **kwargs):
    return runner.run_pipeline(
        meeting_id, asr_backend=FakeAsrBackend(), vad=fake_vad,
        vision_provider=FakeVisionProvider(), notes_provider=FakeNotesProvider(),
        **kwargs,
    )


def test_pipeline_p0_to_publish_on_synthetic(tmp_store, synth_copy: Path):
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(synth_copy), status="recorded"
    )
    result = _run(meeting_id)
    assert result["stages"]["p0"] == {"ok": True}
    assert result["stages"]["p1"]["segments"] > 0
    assert result["stages"]["p2"]["segments_out"] > 0
    assert result["stages"]["p3"]["segments"] > 0
    assert result["stages"]["p7"]["frames"] >= 0
    assert result["stages"]["p8"]["claims"] > 0
    assert result["stages"]["p9"]["claims_published"] > 0
    assert result["stages"]["publish"]["segments"] > 0

    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["stage"] == "p9"
    assert meeting["status"] == "ready"
    assert meeting["counts"]["segments"] > 0
    assert meeting["counts"]["vision"] > 0
    assert meeting["counts"]["note_items"] > 0
    validated = io.read_json(synth_copy / "processed" / "notes.validated.json")
    for section in ("summary", "decisions", "action_items", "topics"):
        for claim in validated.get(section) or []:
            assert claim["citations"]
            assert claim["sources"]

    rows = io.read_jsonl(synth_copy / "processed" / "transcript.jsonl")
    assert rows
    roman_rows = io.read_jsonl(synth_copy / "processed" / "transcript_roman.jsonl")
    assert len(roman_rows) == len(rows)
    assert all(row["text_roman"] for row in roman_rows)

    transcript, total = tmp_store.list_segments(meeting_id)
    assert total == len(rows)
    assert tmp_store.search("manager", meeting_id=meeting_id)
    assert tmp_store.search("देखो", meeting_id=meeting_id)

    speakers = tmp_store.get_speakers(meeting_id)
    names = {speaker["display_name"] for speaker in speakers}
    assert {"Tushar", "Sakshi"} <= names
    assert any(speaker["is_bot"] for speaker in speakers)

    jobs = tmp_store.list_jobs(meeting_id)
    assert {job["stage"] for job in jobs} >= {
        "p0", "p1", "p2", "p3", "p4", "p5", "p6", "p7", "p8", "p9", "publish"}
    assert all(job["status"] == "done" for job in jobs)


def test_pipeline_resumes_and_skips_model_stage(tmp_store, synth_copy: Path):
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(synth_copy), status="recorded"
    )
    _run(meeting_id)
    second = _run(meeting_id)
    for name in ("p1", "p2", "p3", "p4", "p5", "p6", "p7", "p8", "p9"):
        assert second["stages"][name] == {"skipped": True}


def test_stage_done_files_are_written(tmp_store, synth_copy: Path):
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(synth_copy), status="recorded"
    )
    _run(meeting_id)
    stage_dir = synth_copy / "processed" / "stage"
    for name in ("p0", "p1", "p2", "p3", "p4", "p5", "p6", "p7", "p8", "p9",
                 "publish"):
        assert (stage_dir / f"{name}.done").exists()
    p2 = io.read_json(stage_dir / "p2.done")
    assert p2["model_id"]
    assert p2["input_hashes"]["segments_speaker.jsonl"]
    p7 = io.read_json(stage_dir / "p7.done")
    assert p7["usage"]["calls"] > 0
    assert p7["model_id"].startswith("fake:")
    p8 = io.read_json(stage_dir / "p8.done")
    assert p8["usage"]["calls"] > 0
    assert p8["counts"]["blocks"] >= 1


def test_pipeline_requires_recording(tmp_store):
    meeting_id = tmp_store.create_meeting(meeting_code="abc-defg-hij", status="joining")
    import pytest

    with pytest.raises(runner.StageError):
        runner.run_pipeline(meeting_id)


def test_pipeline_accepts_an_audio_only_recording(tmp_store, synth_copy: Path):
    (synth_copy / "frames" / "index.jsonl").unlink()
    for frame in (synth_copy / "frames").glob("*.jpg"):
        frame.unlink()
    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path=str(synth_copy), status="recorded"
    )

    result = _run(meeting_id)

    assert result["stages"]["p0"] == {"ok": True}
    manifest = io.read_json(synth_copy / "processed" / "manifest.json")
    assert manifest["valid"], manifest["errors"]
    assert manifest["counts"]["frames"] == 0
    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["status"] == "ready"
    assert tmp_store.get_note_items(meeting_id)


def test_pipeline_failure_is_written_to_the_meeting(tmp_store, monkeypatch):
    from backend import main

    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path="/tmp/missing", status="queued"
    )

    def boom(*_args, **_kwargs):
        raise runner.StageError("recording validation failed: no audio")

    monkeypatch.setattr(main.runner, "run_pipeline", boom)
    main._run_pipeline_params({"meeting_id": meeting_id, "from_stage": None})

    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["status"] == "failed"
    assert meeting["error"] == "recording validation failed: no audio"
    jobs = tmp_store.list_jobs(meeting_id)
    assert any(job["stage"] == "p0" and job["status"] == "failed" for job in jobs)


def test_pipeline_busy_does_not_fail_the_meeting(tmp_store, monkeypatch):
    from backend import main

    meeting_id = tmp_store.create_meeting(
        meeting_code="abc-defg-hij", recording_path="/tmp/missing", status="queued"
    )

    def busy(*_args, **_kwargs):
        raise runner.PipelineBusy("another pipeline run is active")

    monkeypatch.setattr(main.runner, "run_pipeline", busy)
    main._run_pipeline_params({"meeting_id": meeting_id, "from_stage": None})

    meeting = tmp_store.get_meeting(meeting_id)
    assert meeting["status"] == "queued"
    assert meeting["error"] is None
