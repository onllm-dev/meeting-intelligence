"""P1: audio assembly and speaker segmentation.

The audio is placed with sample offsets. Silero VAD is the default speech
detector; an energy detector exists only as a fallback when Silero is not
installed (for example in a bare test environment). Speaker labels come from
attribution.jsonl and the roster. A single-track inference is used only when a
track resolved exactly one participant. Otherwise unattributed audio stays
Unknown. The bot only ever sees platform metadata, never diarization.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from .. import config
from . import audio as audio_io
from . import io
from .recording import Recording, Track, load_attribution, load_recording, track_meeting_ms

SAMPLE_RATE = config.ASR_SAMPLE_RATE

VAD_THRESHOLD = 0.5
VAD_MIN_SILENCE_MS = 500
VAD_PAD_MS = 200
VAD_MERGE_GAP_MS = 800
VAD_MAX_SPEECH_S = 25.0
SEGMENT_PAD_MS = 200
MIN_SEGMENT_MS = 250
SPEAKER_MERGE_GAP_MS = 800
AUDIBLE_LEVEL = 1e-5
AUDIBLE_RMS = 0.008

# Meet's WebRTC receive audio arrives at a very low level: a normal speaking
# voice can peak around 0.13 and sit near 0.0007 RMS, which is far below what
# Silero and a fixed energy threshold expect. Both detectors are therefore run
# on a copy scaled so the loud frames reach a usable level. The scale is
# derived from the track itself, so a loud recording is left almost untouched
# and a quiet one is lifted. The original PCM is never modified: segment audio
# is always sliced from the untouched track.
VAD_TARGET_LEVEL = 0.1
VAD_FRAME_MS = 30
VAD_REFERENCE_PERCENTILE = 99
# A track whose loud frames never reach this level carries no speech, only
# silence and clicks. The live silent recording (hye-fjcd-mei) measured 0.00037
# at the 99th percentile, while real speech at a Meet-like peak of 0.13
# measured 0.027 and speech scaled down to peak 0.01 still measured 0.0021.
# The floor sits between the two, so a click-only track is left at its real
# level and the detectors reject it instead of amplifying clicks into speech.
VAD_SILENCE_FLOOR = 0.002
# A track just above the floor would otherwise be scaled by 50x or more. Real
# speech needs at most about 10x, so the cap keeps the boost bounded.
VAD_MAX_GAIN = 20.0
# Silero must cover at least this share of the energy detector's speech time,
# or the energy regions win. A degraded track can make Silero return a sliver.
VAD_SILERO_MIN_COVERAGE = 0.25

VadBackend = Callable[[np.ndarray, int], list[tuple[int, int]]]


def normalize_for_vad(audio: np.ndarray, sample_rate: int = SAMPLE_RATE,
                      target: float = VAD_TARGET_LEVEL) -> np.ndarray:
    """Scale a track so its loud frames reach `target`, without clipping.

    The reference is the 99th percentile of 30 ms frame RMS, not the peak: a
    single click must not set the scale, and a track that is quiet throughout
    still gets lifted. A track whose reference is below `VAD_SILENCE_FLOOR`
    carries no speech, so it is returned unchanged: boosting it would turn
    clicks and room noise into fake speech. The gain is capped at
    `VAD_MAX_GAIN` so a borderline track is not amplified without limit.
    """
    if len(audio) == 0:
        return audio
    frame = max(1, int(VAD_FRAME_MS / 1000 * sample_rate))
    count = len(audio) // frame
    if count == 0:
        return audio
    levels = np.sqrt(np.mean(np.square(audio[: count * frame].reshape(count, frame)), axis=1))
    reference = float(np.percentile(levels, VAD_REFERENCE_PERCENTILE))
    if reference < VAD_SILENCE_FLOOR:
        return audio
    scale = min(target / reference, VAD_MAX_GAIN)
    if 0.25 <= scale <= 4.0:
        # Already in a usable range; leave it alone so a normal recording is
        # not altered by a rounding-level rescale.
        return audio
    return np.clip(audio * scale, -1.0, 1.0)


def silero_vad(audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> list[tuple[int, int]]:
    """Silero VAD regions in sample indices. Raises when unavailable."""
    import torch
    from silero_vad import get_speech_timestamps, load_silero_vad

    # Silero ships its ONNX weights in the wheel. TORCH_HOME keeps any hub
    # files next to the other app models.
    os.environ.setdefault("TORCH_HOME", str(config.HF_CACHE_DIR / "torch"))
    model = load_silero_vad(onnx=True)
    prepared = normalize_for_vad(audio, sample_rate)
    timestamps = get_speech_timestamps(
        torch.from_numpy(prepared.astype(np.float32)),
        model,
        sampling_rate=sample_rate,
        threshold=VAD_THRESHOLD,
        min_speech_duration_ms=MIN_SEGMENT_MS,
        min_silence_duration_ms=VAD_MIN_SILENCE_MS,
        speech_pad_ms=VAD_PAD_MS,
        max_speech_duration_s=VAD_MAX_SPEECH_S,
    )
    return [(int(item["start"]), int(item["end"])) for item in timestamps]


def energy_vad(audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> list[tuple[int, int]]:
    """Cheap fallback used only when Silero is unavailable.

    Frame RMS gating with the same minimum silence, padding and merge rules as
    the Silero path. It is not a model and it is never used for the real run
    when Silero is installed. The track is normalized first, so a quiet Meet
    track is detected the same way a loud one is.
    """
    if len(audio) == 0:
        return []
    prepared = normalize_for_vad(audio, sample_rate)
    frame = max(1, int(0.03 * sample_rate))
    count = len(prepared) // frame
    if count == 0:
        return []
    trimmed = prepared[: count * frame].reshape(count, frame)
    levels = np.sqrt(np.mean(np.square(trimmed), axis=1))
    noise_floor = float(np.percentile(levels, 20))
    # The cap keeps a constant-amplitude signal (a test sine) detectable while
    # still rejecting a room-noise floor around -40 dBFS.
    threshold = max(0.005, min(noise_floor * 3.0, 0.012))
    active = levels > threshold

    regions: list[list[int]] = []
    start: int | None = None
    for index, flag in enumerate(active):
        if flag and start is None:
            start = index
        elif not flag and start is not None:
            regions.append([start * frame, index * frame])
            start = None
    if start is not None:
        regions.append([start * frame, count * frame])

    min_speech = int(MIN_SEGMENT_MS / 1000 * sample_rate)
    regions = [region for region in regions if region[1] - region[0] >= min_speech]
    return _merge_regions(regions, int(VAD_MERGE_GAP_MS / 1000 * sample_rate),
                          int(VAD_MAX_SPEECH_S * sample_rate))


def _merge_regions(regions: Iterable[list[int]], max_gap: int, max_len: int) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for start, end in sorted(regions):
        if merged and start - merged[-1][1] <= max_gap and end - merged[-1][0] <= max_len:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(region[0], region[1]) for region in merged]


def default_vad(audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> list[tuple[int, int]]:
    """Silero first, energy as a safety net.

    Silero is a speech model: on a very quiet or degraded track it can return
    nothing, or a sliver, even when the track clearly carries a minute of
    speech. When Silero finds no region, or covers less than a quarter of what
    the energy detector finds, the energy regions are used instead. A normal
    recording is unaffected because Silero covers it fully.
    """
    try:
        regions = silero_vad(audio, sample_rate)
    except Exception:
        return energy_vad(audio, sample_rate)
    energy = energy_vad(audio, sample_rate)
    if not energy:
        return regions
    silero_ms = sum(end - start for start, end in regions)
    energy_ms = sum(end - start for start, end in energy)
    if silero_ms < energy_ms * VAD_SILERO_MIN_COVERAGE:
        return energy
    return regions


def _batch_bounds(row: dict[str, Any], cursor: int) -> tuple[int, int]:
    offset = row.get("sample_offset")
    if not isinstance(offset, int) or offset < 0:
        offset = cursor
    count = int(row.get("sample_count") or 0)
    return offset, offset + max(0, count)


def _group_batches(batches: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    cursor = 0
    for row in batches:
        start, end = _batch_bounds(row, cursor)
        cursor = end
        if not groups:
            groups.append([row])
            continue
        previous = groups[-1][-1]
        prev_start, prev_end = _batch_bounds(previous, 0)
        gap = start - prev_end
        same_speaker = (row.get("participant_id") or "") == (previous.get("participant_id") or "")
        if same_speaker and gap <= SPEAKER_MERGE_GAP_MS * SAMPLE_RATE // 1000:
            groups[-1].append(row)
        else:
            groups.append([row])
    return groups


def _group_bounds(group: list[dict[str, Any]], cursor: int) -> tuple[int, int]:
    starts: list[int] = []
    ends: list[int] = []
    running = cursor
    for row in group:
        start, end = _batch_bounds(row, running)
        running = end
        starts.append(start)
        ends.append(end)
    return min(starts), max(ends)


def _final_captions(recording: Recording) -> list[dict[str, Any]]:
    latest: dict[Any, dict[str, Any]] = {}
    for event in recording.events:
        if event.get("type") != "caption":
            continue
        caption_id = event.get("caption_id")
        version = event.get("version") or 0
        key = caption_id if caption_id is not None else id(event)
        previous = latest.get(key)
        if previous is None or version >= (previous.get("version") or 0):
            latest[key] = event
    return list(latest.values())


def _caption_speaker(recording: Recording, start_ms: int, end_ms: int,
                     captions: list[dict[str, Any]]) -> str | None:
    names: set[str] = set()
    for caption in captions:
        timestamp = caption.get("ts_ms")
        if not isinstance(timestamp, (int, float)):
            continue
        meeting_ms = int(timestamp - recording.meeting_epoch_ms)
        if start_ms <= meeting_ms <= end_ms:
            name = caption.get("name")
            if name:
                names.add(str(name))
    if len(names) == 1:
        return next(iter(names))
    return None


def _resolved_participants(batches: list[dict[str, Any]]) -> list[str]:
    return sorted({str(row.get("participant_id")) for row in batches if row.get("participant_id")})


def segment_track(
    recording: Recording,
    track: Track,
    meeting_id: str,
    vad: VadBackend | None = None,
    captions: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    vad = vad or default_vad
    captions = captions if captions is not None else _final_captions(recording)
    pcm = audio_io.track_audio(recording, track)
    if len(pcm) == 0:
        return []
    batches, repaired = load_attribution(track, recording)
    if not batches:
        return []

    regions = vad(pcm, SAMPLE_RATE)
    # The audibility check runs on the same normalized copy the VAD sees, so a
    # quiet Meet track is judged by its shape rather than its absolute level.
    # Segment audio is still sliced from the untouched `pcm`.
    prepared = normalize_for_vad(pcm, SAMPLE_RATE)
    track_participants = _resolved_participants(batches)
    roster = recording.participants
    preliminary: list[dict[str, Any]] = []

    for region_start, region_end in regions:
        inside = []
        for row in batches:
            start, end = _batch_bounds(row, 0)
            if end > region_start and start < region_end:
                inside.append(row)
        if not inside:
            continue
        for group in _group_batches(inside):
            group_start, group_end = _group_bounds(group, 0)
            group_start = max(group_start, region_start)
            group_end = min(group_end, region_end)
            if group_end <= group_start:
                continue
            level = max(float(row.get("audio_level") or 0.0) for row in group)
            group_rms = audio_io.rms(audio_io.slice_audio(prepared, group_start, group_end - group_start))
            audible = level > AUDIBLE_LEVEL or group_rms > AUDIBLE_RMS
            duration_ms = (group_end - group_start) / SAMPLE_RATE * 1000
            if duration_ms < MIN_SEGMENT_MS and not audible:
                continue

            participant_id = str(group[0].get("participant_id") or "")
            flags: list[str] = []
            if repaired:
                flags.append("legacy_offsets_repaired")

            if participant_id:
                speaker_name = roster.get(participant_id) or participant_id
                speaker_source = "attribution"
                inferred = False
            elif len(track_participants) == 1 and audible:
                participant_id = track_participants[0]
                speaker_name = roster.get(participant_id) or participant_id
                speaker_source = "inferred_single_track"
                inferred = True
                flags.append("inferred")
            else:
                participant_id = ""
                speaker_name = "Unknown"
                speaker_source = "unattributed"
                inferred = False

            start_ms = track_meeting_ms(recording, track, group_start)
            end_ms = track_meeting_ms(recording, track, group_end)
            preliminary.append(
                {
                    "meeting_id": meeting_id,
                    "track_id": track.track_id,
                    "participant_id": participant_id,
                    "speaker_name": speaker_name,
                    "speaker_source": speaker_source,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "sample_offset": group_start,
                    "sample_count": group_end - group_start,
                    "inferred": inferred,
                    "flags": flags,
                }
            )

    # Caption fallback only when attribution is empty and the name is unique.
    for item in preliminary:
        if item["speaker_source"] == "unattributed":
            name = _caption_speaker(recording, item["start_ms"], item["end_ms"], captions)
            if name:
                item["speaker_name"] = name
                item["speaker_source"] = "caption_overlap"

    # Pad each segment by 200 ms, bounded by neighbours and the track length.
    preliminary.sort(key=lambda item: (item["start_ms"], item["track_id"]))
    track_end_ms = track.duration_ms
    previous_end_ms = 0
    for item in preliminary:
        start_ms = max(previous_end_ms, item["start_ms"] - SEGMENT_PAD_MS, 0)
        end_ms = min(item["end_ms"] + SEGMENT_PAD_MS, int(track_end_ms))
        if end_ms <= start_ms:
            end_ms = min(start_ms + MIN_SEGMENT_MS, int(track_end_ms))
        item["start_ms"] = int(start_ms)
        item["end_ms"] = int(end_ms)
        # Keep the audio slice in sync with the padded meeting interval.
        pad_start = int(round((item["start_ms"] - _base_ms(recording, track)) * SAMPLE_RATE / 1000))
        pad_start = max(0, pad_start)
        item["sample_offset"] = pad_start
        item["sample_count"] = min(
            int(round((item["end_ms"] - item["start_ms"]) * SAMPLE_RATE / 1000)),
            max(0, len(pcm) - pad_start),
        )
        item["vad"] = {"padded": True}
        previous_end_ms = end_ms
    return preliminary


def _base_ms(recording: Recording, track: Track) -> int:
    return int(track.epoch_ms - recording.meeting_epoch_ms)


def assign_ids(segments: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    segments = sorted(segments, key=lambda item: (item["start_ms"], item["track_id"], item["sample_offset"]))
    speaker_ids: dict[str, str] = {}
    speakers: list[dict[str, Any]] = []
    out: list[dict[str, Any]] = []
    for index, item in enumerate(segments, start=1):
        pid = item.get("participant_id") or ""
        key = pid or "unknown"
        if key not in speaker_ids:
            if pid:
                speaker_id = f"sp_{len([value for value in speaker_ids.values() if value.startswith('sp_')]) + 1:04d}"
            else:
                speaker_id = "sp_unknown"
            speaker_ids[key] = speaker_id
            speakers.append(
                {
                    "speaker_id": speaker_id,
                    "participant_id": pid,
                    "display_name": item.get("speaker_name") or "Unknown",
                }
            )
        row = {
            "segment_id": f"s_{index:06d}",
            "meeting_id": item["meeting_id"],
            "track_id": item["track_id"],
            "participant_id": pid,
            "speaker_id": speaker_ids[key],
            "speaker_name": item.get("speaker_name") or "Unknown",
            "speaker_source": item["speaker_source"],
            "start_ms": int(item["start_ms"]),
            "end_ms": int(item["end_ms"]),
            "audio": {"sample_offset": int(item["sample_offset"]),
                      "sample_count": int(item["sample_count"])},
            "vad": item.get("vad") or {"padded": True},
            "inferred": bool(item.get("inferred")),
            "flags": item.get("flags") or [],
        }
        out.append(row)
    return out, speakers


def run_segmentation(
    recording_root: Path | str,
    meeting_id: str,
    vad: VadBackend | None = None,
    recording: Recording | None = None,
) -> dict[str, Any]:
    recording = recording or load_recording(recording_root)
    captions = _final_captions(recording)
    all_segments: list[dict[str, Any]] = []
    repaired_tracks: list[str] = []
    for track in recording.tracks.values():
        batches, repaired = load_attribution(track, recording)
        if repaired:
            repaired_tracks.append(track.track_id)
        all_segments.extend(segment_track(recording, track, meeting_id, vad=vad, captions=captions))
    segments, speakers = assign_ids(all_segments)

    processed = config.processed_dir(recording.root)
    io.ensure_dir(processed)
    io.atomic_write_jsonl(processed / "segments_speaker.jsonl", segments)
    return {
        "segments": len(segments),
        "speakers": len(speakers),
        "speaker_rows": speakers,
        "legacy_offsets_repaired_tracks": repaired_tracks,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Segment a recording by speaker (P1)")
    parser.add_argument("recording")
    parser.add_argument("--meeting-id", default="local")
    args = parser.parse_args(argv)
    result = run_segmentation(args.recording, args.meeting_id)
    print(json.dumps({key: value for key, value in result.items() if key != "speaker_rows"},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
