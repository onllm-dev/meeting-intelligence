from __future__ import annotations

import json
import wave
from pathlib import Path

import numpy as np
import pytest

from conftest import fake_vad
from backend.pipeline import io, segments

SAMPLE_RATE = 16000


def _run(synth_copy: Path):
    result = segments.run_segmentation(synth_copy, "meeting-synth", vad=fake_vad)
    rows = io.read_jsonl(synth_copy / "processed" / "segments_speaker.jsonl")
    return result, rows


def _write_wav(path: Path, samples: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.clip(samples, -1.0, 1.0)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes((pcm * 32767.0).astype("<i2").tobytes())


def _run_dir(root: Path, tracks: list[tuple[str, str, np.ndarray]]) -> Path:
    """A run dir shaped like the rewritten bot's output.

    `tracks` is (track_id, display name, samples). There are no captions and
    no speech_start/speech_stop events, which is the shape that produced zero
    segments in the live run.
    """
    root.mkdir(parents=True, exist_ok=True)
    epoch = 1_000_000
    (root / "meta.json").write_text(json.dumps({
        "meeting_code": "quiet-run",
        "meeting_url": "https://meet.google.com/quiet-run",
        "started_at": "2026-11-22T09:00:00+00:00",
        "state": "left",
        "participants": {
            "spaces/q/devices/1": "Tushar",
            "spaces/q/devices/2": "Ollie",
        },
        "counts": {"audio_chunks": len(tracks)},
    }), encoding="utf-8")
    (root / "events.jsonl").write_text(
        json.dumps({"ts": "2026-11-22T09:00:00.000Z", "ts_ms": epoch,
                    "type": "meeting_joined", "meeting_code": "quiet-run"}) + "\n",
        encoding="utf-8")
    (root / "frames").mkdir(exist_ok=True)
    (root / "frames" / "index.jsonl").write_text("", encoding="utf-8")

    index_rows = []
    for track_id, name, samples in tracks:
        seconds = len(samples) / SAMPLE_RATE
        track_dir = root / "audio" / track_id
        track_dir.mkdir(parents=True, exist_ok=True)
        rel = f"audio/{track_id}/chunk-000000-{epoch}.wav"
        _write_wav(root / rel, samples)
        index_rows.append({
            "track_id": track_id, "name": name, "seq": 0, "sample_offset": 0,
            "file": rel, "start_wall_ms": epoch,
            "end_wall_ms": epoch + int(seconds * 1000),
            "duration_ms": seconds * 1000.0, "samples": len(samples),
            "sample_rate": SAMPLE_RATE, "silence": False,
        })
        participant = ("spaces/q/devices/1" if name == "Tushar"
                       else "spaces/q/devices/2")
        with open(track_dir / "attribution.jsonl", "w", encoding="utf-8") as handle:
            for offset in range(0, len(samples), 2400):
                handle.write(json.dumps({
                    "sample_offset": offset, "sample_count": 2400,
                    "batch_start_wall_ms": epoch + offset // 16,
                    "duration_ms": 150.0, "participant_id": participant,
                    "audio_level": float(np.sqrt(np.mean(samples[offset:offset + 2400] ** 2))),
                    "gap_ms": 0.0, "track_id": track_id,
                }) + "\n")
    (root / "audio" / "index.jsonl").write_text(
        "\n".join(json.dumps(row) for row in index_rows) + "\n", encoding="utf-8")
    return root


def _quiet_run(root: Path, *, amplitude: float = 0.01) -> Path:
    """One quiet speaking track and one silent track.

    The amplitude is a quiet Meet level: peak 0.01, far below the 0.13 a
    normal voice reaches, but its 99th-percentile frame RMS (about 0.007) is
    above the silence floor, so it must still be detected.
    """
    seconds = 3
    t = np.arange(SAMPLE_RATE * seconds) / SAMPLE_RATE
    speech = (amplitude * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    silence = np.zeros(SAMPLE_RATE * seconds, dtype=np.float32)
    return _run_dir(root, [
        ("11111111-1111-4111-8111-111111111111", "Tushar", speech),
        ("22222222-2222-4222-8222-222222222222", "Ollie", silence),
    ])


def _click_only_run(root: Path) -> Path:
    """A track that carries only silence and a few small clicks.

    This is the live hye-fjcd-mei shape: the host never talked, so the track
    is silence plus a handful of clicks. Normalization must not lift those
    clicks into fake speech. The track is long enough that the clicks are a
    tiny share of the frames, as they were in the live recording (4 loud
    frames out of 4261).
    """
    seconds = 20
    click = np.zeros(SAMPLE_RATE * seconds, dtype=np.float32)
    for second in (3, 11):
        start = second * SAMPLE_RATE
        click[start:start + 480] = 0.05 * np.sin(
            2 * np.pi * 1000 * np.arange(480) / SAMPLE_RATE)
    return _run_dir(root, [
        ("33333333-3333-4333-8333-333333333333", "Tushar", click),
    ])


def test_normalize_for_vad_lifts_a_quiet_track():
    t = np.arange(SAMPLE_RATE) / SAMPLE_RATE
    # Peak 0.01 is a quiet Meet level, but its 99th-percentile frame RMS is
    # about 0.007, above the silence floor, so it must be lifted.
    quiet = (0.01 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    prepared = segments.normalize_for_vad(quiet)
    assert float(np.abs(prepared).max()) > 0.05
    # The original is untouched.
    assert float(np.abs(quiet).max()) < 0.02


def test_normalize_for_vad_leaves_a_loud_track_alone():
    t = np.arange(SAMPLE_RATE) / SAMPLE_RATE
    loud = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    assert np.array_equal(segments.normalize_for_vad(loud), loud)


def test_normalize_for_vad_keeps_silence_silent():
    silence = np.zeros(SAMPLE_RATE, dtype=np.float32)
    assert np.array_equal(segments.normalize_for_vad(silence), silence)


def test_normalize_for_vad_does_not_lift_a_click_only_track():
    # The live silent recording measured 0.00037 at the 99th percentile. A
    # track below the floor carries no speech, so it must be returned as is
    # rather than amplified into fake speech.
    click = np.zeros(SAMPLE_RATE * 20, dtype=np.float32)
    for second in (3, 11):
        start = second * SAMPLE_RATE
        click[start:start + 480] = 0.05 * np.sin(
            2 * np.pi * 1000 * np.arange(480) / SAMPLE_RATE)
    assert np.array_equal(segments.normalize_for_vad(click), click)


def test_normalize_for_vad_caps_the_gain():
    # A track just above the floor would otherwise be scaled by about 47x.
    # The gain is capped, so the prepared peak is the original peak times the
    # cap, not the target.
    t = np.arange(SAMPLE_RATE) / SAMPLE_RATE
    borderline = (0.003 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    prepared = segments.normalize_for_vad(borderline)
    assert float(np.abs(prepared).max()) == pytest.approx(
        0.003 * segments.VAD_MAX_GAIN, rel=0.01)


def test_energy_vad_detects_a_quiet_track():
    t = np.arange(SAMPLE_RATE) / SAMPLE_RATE
    tone = (0.01 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    audio = np.concatenate([tone, np.zeros(SAMPLE_RATE, dtype=np.float32), tone])
    regions = segments.energy_vad(audio)
    assert regions
    assert any(start < SAMPLE_RATE for start, _end in regions)


def test_energy_vad_rejects_a_click_only_track():
    click = np.zeros(SAMPLE_RATE * 20, dtype=np.float32)
    for second in (3, 11):
        start = second * SAMPLE_RATE
        click[start:start + 480] = 0.05 * np.sin(
            2 * np.pi * 1000 * np.arange(480) / SAMPLE_RATE)
    assert segments.energy_vad(click) == []


def test_default_vad_falls_back_when_silero_returns_a_sliver(monkeypatch):
    # A degraded track can make Silero return a tiny region while the energy
    # detector finds the real speech. The energy regions must win then.
    audio = np.zeros(SAMPLE_RATE * 4, dtype=np.float32)
    monkeypatch.setattr(segments, "silero_vad",
                        lambda _audio, _rate: [(0, 160)])
    monkeypatch.setattr(segments, "energy_vad",
                        lambda _audio, _rate: [(0, SAMPLE_RATE * 3)])
    assert segments.default_vad(audio) == [(0, SAMPLE_RATE * 3)]


def test_default_vad_keeps_silero_when_it_covers_the_speech(monkeypatch):
    audio = np.zeros(SAMPLE_RATE * 4, dtype=np.float32)
    monkeypatch.setattr(segments, "silero_vad",
                        lambda _audio, _rate: [(0, SAMPLE_RATE * 3)])
    monkeypatch.setattr(segments, "energy_vad",
                        lambda _audio, _rate: [(0, SAMPLE_RATE * 3)])
    assert segments.default_vad(audio) == [(0, SAMPLE_RATE * 3)]


def test_segmentation_works_without_captions_or_speech_events(tmp_path: Path):
    root = _quiet_run(tmp_path / "quiet-run")
    result = segments.run_segmentation(root, "meeting-quiet")
    rows = io.read_jsonl(root / "processed" / "segments_speaker.jsonl")
    assert result["segments"] >= 1
    assert rows
    assert all(row["speaker_name"] == "Tushar" for row in rows)
    assert all(row["speaker_source"] == "attribution" for row in rows)
    # The silent track produces nothing.
    assert all(row["track_id"].startswith("11111111") for row in rows)


def test_segmentation_uses_audio_when_attribution_is_empty(tmp_path: Path):
    root = _quiet_run(tmp_path / "quiet-run")
    # Strip every participant id: the audio is still there, so the single
    # resolved track must still be inferred from it.
    for path in (root / "audio").glob("*/attribution.jsonl"):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            row["participant_id"] = ""
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n",
                        encoding="utf-8")
    result = segments.run_segmentation(root, "meeting-quiet")
    assert result["segments"] >= 1


def test_click_only_track_produces_no_segments(tmp_path: Path):
    # The live hye-fjcd-mei recording had no speech, only silence and a few
    # clicks. It must yield zero segments, not five fake ones.
    root = _click_only_run(tmp_path / "click-run")
    result = segments.run_segmentation(root, "meeting-click")
    rows = io.read_jsonl(root / "processed" / "segments_speaker.jsonl")
    assert result["segments"] == 0
    assert rows == []


def test_quiet_speech_track_still_produces_segments(tmp_path: Path):
    # A quiet but real speech track must survive the floor and the gain cap.
    root = _quiet_run(tmp_path / "quiet-run", amplitude=0.01)
    result = segments.run_segmentation(root, "meeting-quiet")
    rows = io.read_jsonl(root / "processed" / "segments_speaker.jsonl")
    assert result["segments"] >= 1
    assert rows
    assert all(row["track_id"].startswith("11111111") for row in rows)


def test_segments_have_platform_speakers(synth_copy: Path):
    result, rows = _run(synth_copy)
    assert result["segments"] >= 4
    sources = {row["speaker_source"] for row in rows}
    assert "attribution" in sources
    assert "inferred_single_track" in sources
    assert "unattributed" in sources
    sakshi = [row for row in rows if row["speaker_name"] == "Sakshi"]
    tushar = [row for row in rows if row["speaker_name"] == "Tushar"]
    assert sakshi and tushar
    # Ollie's track is silent, so it produces no segments.
    assert all(row["track_id"] != "33333333-3333-4333-8333-333333333333" for row in rows)


def test_inferred_segments_are_flagged(synth_copy: Path):
    _, rows = _run(synth_copy)
    inferred = [row for row in rows if row["speaker_source"] == "inferred_single_track"]
    assert inferred
    assert all(row["inferred"] is True for row in inferred)
    assert all("inferred" in row["flags"] for row in inferred)


def test_legacy_repair_is_flagged_on_segments(synth_copy: Path):
    result, rows = _run(synth_copy)
    assert result["legacy_offsets_repaired_tracks"] == ["22222222-2222-4222-8222-222222222222"]
    legacy_rows = [row for row in rows if row["track_id"].startswith("22222222")]
    assert legacy_rows
    assert all("legacy_offsets_repaired" in row["flags"] for row in legacy_rows)


def test_segment_ids_and_order_are_deterministic(synth_copy: Path):
    _, first = _run(synth_copy)
    _, second = _run(synth_copy)
    assert [row["segment_id"] for row in first] == [row["segment_id"] for row in second]
    ids = [row["segment_id"] for row in first]
    assert ids == sorted(ids)
    assert ids[0] == "s_000001"
    starts = [row["start_ms"] for row in first]
    assert starts == sorted(starts)


def test_segment_audio_bounds_are_valid(synth_copy: Path):
    _, rows = _run(synth_copy)
    for row in rows:
        audio = row["audio"]
        assert audio["sample_count"] > 0
        assert audio["sample_offset"] >= 0
        assert row["end_ms"] > row["start_ms"]
        assert row["segment_id"].startswith("s_")
        assert row["speaker_id"].startswith("sp_")


def test_caption_fallback_requires_unambiguous_name(synth_copy: Path):
    # Track A has two resolved participants, so an empty batch stays Unknown
    # rather than being assigned from a caption.
    _, rows = _run(synth_copy)
    unknown = [row for row in rows if row["track_id"].startswith("11111111")
               and row["speaker_source"] == "unattributed"]
    assert unknown
    assert all(row["speaker_name"] == "Unknown" for row in unknown)


@pytest.mark.realdata
def test_recording_1_segmentation_yields_speaking_tracks(real_recording_copy):
    from conftest import REAL_RECORDING_1
    from backend.pipeline import recording

    # Runs against a temp copy. The real folder is never opened for writing.
    root = real_recording_copy(REAL_RECORDING_1)
    loaded = recording.load_recording(root)
    all_segments = []
    for track in loaded.tracks.values():
        all_segments.extend(
            segments.segment_track(loaded, track, "real-1", vad=fake_vad)
        )
    rows, speakers = segments.assign_ids(all_segments)
    names = {row["display_name"] for row in speakers}
    assert rows
    assert {"Tushar", "Sakshi"} <= names
    assert any(row["speaker_source"] == "attribution" for row in rows)
