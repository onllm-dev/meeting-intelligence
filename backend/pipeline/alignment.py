"""P4: alignment with captions, speech events and screenshare intervals.

Captions are incremental revisions, not a transcript. Only the latest version
of each `caption_id` is used, and only as a cross-check for speaker names and
timing. Speech events are coarse start/stop pairs and remain a weak signal.
Attribution is never overwritten from either source.

Output: processed/alignment.json. It is deterministic, model-free and cheap.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .. import config
from . import io
from .recording import Recording, event_meeting_ms, load_recording

CAPTION_WINDOW_MS = 1000
LARGE_DELTA_MS = 5000


def final_captions(recording: Recording) -> list[dict[str, Any]]:
    """Latest version per caption_id. Revision events do not all carry is_final."""
    latest: dict[Any, dict[str, Any]] = {}
    order: list[Any] = []
    for index, event in enumerate(recording.events):
        if event.get("type") != "caption":
            continue
        caption_id = event.get("caption_id")
        key = caption_id if caption_id is not None else f"_event_{index}"
        version = event.get("version") or 0
        previous = latest.get(key)
        if previous is None:
            latest[key] = event
            order.append(key)
        elif version >= (previous.get("version") or 0):
            latest[key] = event
    rows = [latest[key] for key in order]
    rows.sort(key=lambda event: event.get("ts_ms") or 0)
    return rows


def frame_meeting_ms(recording: Recording, frame: dict[str, Any]) -> int | None:
    """Map a frame to meeting time. Newer recordings may carry media time."""
    value = frame.get("timestamp_ms")
    if isinstance(value, (int, float)):
        return max(0, int(round(float(value) - recording.meeting_epoch_ms)))
    media = frame.get("media_offset_ms")
    if isinstance(media, (int, float)):
        return max(0, int(round(float(media))))
    media = frame.get("page_ts_ms")
    if isinstance(media, (int, float)):
        return max(0, int(round(float(media) - recording.meeting_epoch_ms)))
    return None


def meeting_end_ms(recording: Recording) -> int:
    """End of the meeting timeline: latest track, event or frame time."""
    end = 0
    for track in recording.tracks.values():
        end = max(end, int(round(track.epoch_ms - recording.meeting_epoch_ms + track.duration_ms)))
    for event in recording.events:
        meeting_ms, _ = event_meeting_ms(recording, event)
        end = max(end, meeting_ms)
    for frame in recording.frames_index:
        meeting_ms = frame_meeting_ms(recording, frame)
        if meeting_ms is not None:
            end = max(end, meeting_ms)
    return max(0, end)


def _overlap(start: int, end: int, other_start: int, other_end: int) -> int:
    return max(0, min(end, other_end) - max(start, other_start))


def speech_pairs(recording: Recording) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pair speech_start/speech_stop per participant in event order."""
    open_starts: dict[str, list[dict[str, Any]]] = {}
    pairs: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    for event in recording.events:
        kind = event.get("type")
        participant = str(event.get("participant_id") or "")
        if kind == "speech_start":
            open_starts.setdefault(participant, []).append(event)
        elif kind == "speech_stop":
            queue = open_starts.get(participant) or []
            if not queue:
                unmatched.append({"kind": "stop_without_start", "participant_id": participant,
                                  "meeting_ms": event_meeting_ms(recording, event)[0]})
                continue
            start = queue.pop(0)
            start_ms, _ = event_meeting_ms(recording, start)
            stop_ms, _ = event_meeting_ms(recording, event)
            pairs.append(
                {
                    "participant_id": participant,
                    "name": event.get("name") or start.get("name"),
                    "start_ms": start_ms,
                    "end_ms": max(start_ms, stop_ms),
                }
            )
    for participant, queue in open_starts.items():
        for event in queue:
            unmatched.append({"kind": "start_without_stop", "participant_id": participant,
                              "meeting_ms": event_meeting_ms(recording, event)[0]})
    pairs.sort(key=lambda row: (row["start_ms"], row["participant_id"]))
    return pairs, unmatched


def screenshare_intervals(recording: Recording, end_ms: int | None = None) -> list[dict[str, Any]]:
    """Screenshare intervals. A start without a stop runs to the end of the call."""
    end_ms = meeting_end_ms(recording) if end_ms is None else end_ms
    starts: list[tuple[int, dict[str, Any]]] = []
    stops: list[tuple[int, dict[str, Any]]] = []
    for event in recording.events:
        kind = event.get("type")
        meeting_ms, _ = event_meeting_ms(recording, event)
        if kind == "screenshare_start":
            starts.append((meeting_ms, event))
        elif kind == "screenshare_stop":
            stops.append((meeting_ms, event))
    intervals: list[dict[str, Any]] = []
    for start_ms, event in starts:
        stop = next(((ms, item) for ms, item in stops if ms >= start_ms), None)
        stop_missing = stop is None
        interval_end = end_ms if stop_missing else stop[0]
        if interval_end < start_ms:
            continue
        frames = [
            frame for frame in recording.frames_index
            if (frame_meeting_ms(recording, frame) is not None
                and start_ms <= frame_meeting_ms(recording, frame) <= interval_end)
        ]
        intervals.append(
            {
                "start_ms": int(start_ms),
                "end_ms": int(interval_end),
                "duration_ms": int(interval_end - start_ms),
                "participant_id": event.get("participant_id"),
                "name": event.get("name"),
                "stop_missing": stop_missing,
                "frames": len(frames),
            }
        )
    intervals.sort(key=lambda row: row["start_ms"])
    return intervals


def _track_rows(recording: Recording) -> list[dict[str, Any]]:
    rows = []
    for track in sorted(recording.tracks.values(), key=lambda item: item.track_id):
        rows.append(
            {
                "track_id": track.track_id,
                "epoch_ms": track.epoch_ms,
                "media_start_ms": int(round(track.epoch_ms - recording.meeting_epoch_ms)),
                "duration_ms": round(track.duration_ms, 1),
                "samples": track.samples,
                "chunks": len(track.chunks),
                "silence_chunks": track.silence_chunks,
            }
        )
    return rows


def build_alignment(
    recording: Recording,
    transcript_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    epoch = recording.meeting_epoch_ms
    end_ms = meeting_end_ms(recording)
    captions = final_captions(recording)
    segments = sorted(transcript_rows, key=lambda row: (row.get("start_ms") or 0,
                                                        row.get("end_ms") or 0))
    speaker_by_segment = {}
    for row in segments:
        speaker_by_segment[row.get("segment_id")] = {
            "name": row.get("speaker_name"),
            "source": row.get("speaker_source"),
            "start_ms": int(row.get("start_ms") or 0),
            "end_ms": int(row.get("end_ms") or 0),
        }

    # Caption matches: a caption is a timestamped revision, so it is matched
    # against a short forward window. Overlap is with ASR segment intervals.
    caption_matches: list[dict[str, Any]] = []
    unmatched_captions: list[dict[str, Any]] = []
    caption_segment_ids: set[str] = set()
    for caption in captions:
        caption_ms, _ = event_meeting_ms(recording, caption)
        window_start = caption_ms
        window_end = caption_ms + CAPTION_WINDOW_MS
        matched: list[str] = []
        overlap_total = 0
        name_agrees = False
        for row in segments:
            segment_id = row.get("segment_id")
            start = int(row.get("start_ms") or 0)
            end = int(row.get("end_ms") or 0)
            if start > window_end or end < window_start:
                continue
            # A caption is a point event; touching a segment boundary still
            # counts as a match.
            overlap = max(1, _overlap(window_start, window_end, start, end))
            matched.append(segment_id)
            overlap_total += overlap
            caption_segment_ids.add(segment_id)
            segment_name = row.get("speaker_name")
            if (caption.get("name") and segment_name
                    and str(caption.get("name")) == str(segment_name)):
                name_agrees = True
        record = {
            "caption_id": caption.get("caption_id"),
            "version": caption.get("version"),
            "caption_name": caption.get("name"),
            "participant_id": caption.get("participant_id"),
            "language": caption.get("language"),
            "text": caption.get("text"),
            "meeting_ms": caption_ms,
            "segment_ids": matched,
            "overlap_ms": overlap_total,
            "name_agrees": name_agrees,
        }
        if matched:
            caption_matches.append(record)
        else:
            unmatched_captions.append(record)

    pairs, unmatched_speech = speech_pairs(recording)
    speech_matches: list[dict[str, Any]] = []
    event_segment_ids: set[str] = set()
    for pair in pairs:
        overlapping = [
            row for row in segments
            if _overlap(pair["start_ms"], pair["end_ms"],
                        int(row.get("start_ms") or 0), int(row.get("end_ms") or 0)) > 0
        ]
        ids = [row.get("segment_id") for row in overlapping]
        event_segment_ids.update(ids)
        delta = None
        if overlapping:
            delta = min(abs(int(row.get("start_ms") or 0) - pair["start_ms"])
                        for row in overlapping)
        speech_matches.append(
            {
                **pair,
                "segment_ids": ids,
                "start_delta_ms": delta,
                "large_delta": bool(delta is not None and delta > LARGE_DELTA_MS),
            }
        )

    intervals = screenshare_intervals(recording, end_ms)
    for interval in intervals:
        interval["frames"] = sum(
            1 for frame in recording.frames_index
            if frame_meeting_ms(recording, frame) is not None
            and interval["start_ms"] <= frame_meeting_ms(recording, frame) <= interval["end_ms"]
        )

    associated = caption_segment_ids | event_segment_ids
    unmatched_segments = [
        row.get("segment_id") for row in segments
        if row.get("segment_id") not in associated
    ]

    warnings: list[str] = []
    if unmatched_captions:
        warnings.append(f"unmatched captions: {len(unmatched_captions)}")
    if unmatched_segments:
        warnings.append(f"segments without caption or speech event: {len(unmatched_segments)}")
    for interval in intervals:
        if interval["stop_missing"]:
            warnings.append(
                f"screenshare interval from {interval['start_ms']}ms has no stop; "
                f"extended to meeting end {end_ms}ms")

    return {
        "schema_version": 1,
        "pipeline_version": config.PIPELINE_VERSION,
        "meeting_epoch_ms": epoch,
        "meeting_end_ms": end_ms,
        "duration_ms": end_ms,
        "tracks": _track_rows(recording),
        "segments": {
            "total": len(segments),
            "with_caption": len(caption_segment_ids),
            "with_speech_event": len(event_segment_ids),
            "unmatched": unmatched_segments,
        },
        "captions": {
            "total_events": sum(1 for event in recording.events
                                if event.get("type") == "caption"),
            "final": len(captions),
            "matched": len(caption_matches),
            "unmatched": len(unmatched_captions),
            "matches": caption_matches,
            "unmatched_rows": unmatched_captions,
        },
        "speech_events": {
            "pairs": len(pairs),
            "matched": sum(1 for row in speech_matches if row["segment_ids"]),
            "unmatched": len(unmatched_speech),
            "matches": speech_matches,
            "unmatched_rows": unmatched_speech,
        },
        "screenshare": {
            "intervals": intervals,
            "total_ms": sum(interval["duration_ms"] for interval in intervals),
            "frame_count": sum(interval["frames"] for interval in intervals),
        },
        "warnings": warnings,
    }


def load_alignment(recording_root: Path | str) -> dict[str, Any] | None:
    return io.read_json(config.processed_dir(Path(recording_root)) / "alignment.json", default=None)


def run_alignment(recording_root: Path | str) -> dict[str, Any]:
    root = Path(recording_root)
    processed = config.processed_dir(root)
    transcript = io.read_jsonl(processed / "transcript.jsonl")
    recording = load_recording(root)
    alignment = build_alignment(recording, transcript)
    io.atomic_write_json(processed / "alignment.json", alignment)
    return {
        "segments": alignment["segments"]["total"],
        "captions_matched": alignment["captions"]["matched"],
        "captions_unmatched": alignment["captions"]["unmatched"],
        "speech_pairs": alignment["speech_events"]["pairs"],
        "screenshare_intervals": len(alignment["screenshare"]["intervals"]),
        "screenshare_total_ms": alignment["screenshare"]["total_ms"],
        "warnings": len(alignment["warnings"]),
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Align transcript, captions and events (P4)")
    parser.add_argument("recording")
    args = parser.parse_args(argv)
    result = run_alignment(args.recording)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
