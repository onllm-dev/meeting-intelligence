from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import REAL_RECORDING_1, REAL_RECORDING_2
from backend.pipeline import io, recording, runner


def test_apple_double_and_ds_store_are_ignored():
    assert io.is_ignored_name("._meta.json")
    assert io.is_ignored_name(".DS_Store")
    assert not io.is_ignored_name("meta.json")
    assert not io.is_ignored_name("frame-000001.jpg")


def test_synthetic_manifest_is_valid(synth_copy: Path):
    manifest = recording.ingest(synth_copy)
    assert manifest["valid"], manifest["errors"]
    assert manifest["meeting_code"] == "abc-defg-hij"
    assert manifest["meeting_epoch_ms"] == 1_000_000
    assert manifest["counts"]["tracks"] == 3
    assert manifest["counts"]["frames"] == 3
    assert manifest["ignored_files"] >= 2
    assert (synth_copy / "processed" / "manifest.json").exists()
    assert (synth_copy / "processed" / "events.normalized.jsonl").exists()


def test_legacy_offsets_are_repaired_on_synthetic_track(synth_copy: Path):
    loaded = recording.load_recording(synth_copy)
    legacy = loaded.tracks["22222222-2222-4222-8222-222222222222"]
    rows, repaired = recording.load_attribution(legacy, loaded)
    assert repaired is True
    offsets = [row["sample_offset"] for row in rows]
    assert offsets == sorted(offsets)
    assert offsets[:4] == [0, 2400, 4800, 7200]
    assert all(row.get("legacy_offsets_repaired") for row in rows)
    assert rows[0]["sample_offset_original"] == 0
    assert rows[3]["sample_offset_original"] == 8000
    # The raw sidecar on disk is untouched.
    raw = io.read_jsonl(legacy.directory / "attribution.jsonl")
    assert raw[0]["sample_offset"] == 0
    assert "sample_offset_original" not in raw[0]


def test_monotonic_offsets_are_not_repaired(synth_copy: Path):
    loaded = recording.load_recording(synth_copy)
    track = loaded.tracks["11111111-1111-4111-8111-111111111111"]
    _, repaired = recording.load_attribution(track, loaded)
    assert repaired is False


def test_timeline_math(synth_copy: Path):
    loaded = recording.load_recording(synth_copy)
    track = loaded.tracks["11111111-1111-4111-8111-111111111111"]
    assert loaded.meeting_epoch_ms == 1_000_000
    assert track.epoch_ms == 1_000_100
    assert recording.track_meeting_ms(loaded, track, 0) == 100
    assert recording.track_meeting_ms(loaded, track, 16000) == 1100
    event = {"type": "caption", "ts_ms": 1_001_500}
    assert recording.event_meeting_ms(loaded, event) == (1500, False)
    negative = {"type": "caption", "ts_ms": 999_000}
    assert recording.event_meeting_ms(loaded, negative) == (0, True)


def test_repair_detects_decreasing_offsets():
    rows = [
        {"sample_offset": 0, "sample_count": 100},
        {"sample_offset": 100, "sample_count": 100},
        {"sample_offset": 50, "sample_count": 100},
        {"sample_offset": 200, "sample_count": 100},
    ]
    repaired, changed = recording.repair_attribution_offsets(rows)
    assert changed is True
    assert [row["sample_offset"] for row in repaired] == [0, 100, 200, 300]


def test_audio_only_recording_is_valid_with_zero_frames(synth_copy: Path):
    (synth_copy / "frames" / "index.jsonl").unlink()
    for frame in (synth_copy / "frames").glob("*.jpg"):
        frame.unlink()

    manifest = recording.ingest(synth_copy)

    assert manifest["valid"], manifest["errors"]
    assert manifest["counts"]["frames"] == 0
    assert manifest["inputs"]["frames/index.jsonl"] is None
    assert any("audio-only" in warning for warning in manifest["warnings"])


def test_missing_audio_index_is_still_a_validation_error(synth_copy: Path):
    (synth_copy / "audio" / "index.jsonl").unlink()

    manifest = recording.ingest(synth_copy)

    assert not manifest["valid"]
    assert any("index.jsonl" in error for error in manifest["errors"])


def test_p0_hashes_keep_audio_and_frame_indexes_separate(synth_copy: Path):
    hashes = runner._p0_hashes(synth_copy)

    assert set(hashes) == {
        "meta.json", "events.jsonl", "audio/index.jsonl", "frames/index.jsonl"
    }
    assert hashes["audio/index.jsonl"]
    assert hashes["frames/index.jsonl"]
    assert hashes["audio/index.jsonl"] != hashes["frames/index.jsonl"]


def test_apple_double_reference_is_a_validation_error(synth_copy: Path):
    index_path = synth_copy / "audio" / "index.jsonl"
    rows = io.read_jsonl(index_path)
    rows[0]["file"] = "audio/._chunk.wav"
    io.atomic_write_jsonl(index_path, rows)
    loaded = recording.load_recording(synth_copy)
    manifest = recording.build_manifest(loaded)
    assert not manifest["valid"]
    assert any("ignored metadata file" in error for error in manifest["errors"])


@pytest.mark.realdata
def test_recording_1_manifest_and_legacy_repair(real_recording_copy):
    root = real_recording_copy(REAL_RECORDING_1)
    # Runs against a temp copy, so the manifest write never reaches the real
    # recording folder.
    manifest = recording.ingest(root)
    assert manifest["valid"], manifest["errors"]
    assert manifest["meeting_code"] == "xsk-nxgq-gqr"
    assert manifest["counts"]["tracks"] == 3
    repaired = {track["track_id"]: track["legacy_offsets_repaired"] for track in manifest["tracks"]}
    assert any(repaired.values())
    assert manifest["counts"]["captions"] == 141


@pytest.mark.realdata
def test_recording_2_manifest_handles_gaps_and_silence(real_recording_copy):
    root = real_recording_copy(REAL_RECORDING_2)
    manifest = recording.ingest(root)
    assert manifest["valid"], manifest["errors"]
    assert manifest["meeting_code"] == "frc-gohr-iyz"
    assert manifest["counts"]["tracks"] == 3
    total_silence = sum(track["silence_chunks"] for track in manifest["tracks"])
    assert total_silence == 6
    repaired = {track["track_id"]: track["legacy_offsets_repaired"] for track in manifest["tracks"]}
    assert not any(repaired.values())
