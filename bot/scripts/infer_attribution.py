#!/usr/bin/env python3
"""Fill unattributed, non-silent audio batches in an Ollie recording.

Live attribution resolves the loudest contributing source for every 150 ms
batch. Occasionally Meet exposes no source for an instant, so a real speech
batch is written with an empty participant_id. This script fills those batches
offline. It never modifies the raw attribution.jsonl.

Rules:
  - Only batches above --silence-threshold (batch RMS, default 0.01 or about
    -40 dBFS) are eligible. The 0.01 default matched the 4.35 s of real
    unlabeled speech in the 2026-10-29 live capture; a lower threshold pulls in
    low-level noise.
  - A track that resolved exactly one participant for the whole capture gets
    that participant on every unattributed non-silent batch
    (inference "single_speaker_track").
  - On a multi-speaker track, a batch is filled only when exactly one
    participant's speech_start/speech_stop interval covers it
    (inference "speech_window"), or when exactly one participant has a caption
    within --caption-window-ms (inference "caption_window").
  - An already attributed batch is never changed.

Without --infer the script prints a summary. With --infer it writes
audio/<track>/attribution.inferred.jsonl next to the raw sidecar and a report
at analysis/attribution-infer-report.json.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except FileNotFoundError:
        pass
    return rows


def load_tracks(root: Path) -> dict[str, list[dict]]:
    audio = root / "audio"
    tracks: dict[str, list[dict]] = {}
    if not audio.is_dir():
        return tracks
    for folder in sorted(audio.iterdir()):
        if not folder.is_dir():
            continue
        rows = read_jsonl(folder / "attribution.jsonl")
        if rows:
            tracks[folder.name] = rows
    return tracks


def track_speakers(rows: list[dict]) -> list[str]:
    return sorted({row.get("participant_id") for row in rows
                   if row.get("participant_id")})


def load_timing(root: Path) -> tuple[dict[str, list[tuple[float, float]]],
                                     dict[str, list[float]]]:
    """Speech intervals and caption times per participant.

    page_ts_ms is the browser clock at the transition, ts_ms is receipt time.
    Both are wall clocks like batch_start_wall_ms, so they are compared
    directly. The receipt timestamp is the fallback for older recordings.
    """
    events = read_jsonl(root / "events.jsonl")
    open_starts: dict[str, float] = {}
    intervals: dict[str, list[tuple[float, float]]] = defaultdict(list)
    captions: dict[str, list[float]] = defaultdict(list)
    last_ms = 0.0

    for event in events:
        kind = event.get("type")
        participant = event.get("participant_id") or ""
        when = event.get("page_ts_ms")
        if not isinstance(when, (int, float)):
            when = event.get("ts_ms")
        if not isinstance(when, (int, float)):
            continue
        when = float(when)
        last_ms = max(last_ms, when)
        if kind == "speech_start" and participant:
            open_starts[participant] = when
        elif kind == "speech_stop" and participant and participant in open_starts:
            intervals[participant].append((open_starts.pop(participant), when))
        elif kind == "caption" and participant:
            captions[participant].append(when)

    # A speech_start without a stop still defines a window up to the end.
    for participant, start in open_starts.items():
        intervals[participant].append((start, last_ms))

    return dict(intervals), dict(captions)


def infer_track(rows: list[dict],
                intervals: dict[str, list[tuple[float, float]]],
                captions: dict[str, list[float]],
                silence_threshold: float,
                caption_window_ms: float) -> tuple[list[dict], dict]:
    speakers = track_speakers(rows)
    output: list[dict] = []
    filled = 0
    filled_ms = 0.0
    unattributed = 0
    unattributed_non_silent = 0
    unattributed_non_silent_ms = 0.0
    by_reason: dict[str, int] = defaultdict(int)

    single = speakers[0] if len(speakers) == 1 else None

    for row in rows:
        new_row = dict(row)
        participant = row.get("participant_id") or ""
        level = float(row.get("audio_level") or 0.0)
        if participant:
            output.append(new_row)
            continue

        unattributed += 1
        if level <= silence_threshold:
            output.append(new_row)
            continue
        unattributed_non_silent += 1
        unattributed_non_silent_ms += float(row.get("duration_ms") or 0.0)

        chosen = ""
        how = ""
        if single:
            chosen = single
            how = "single_speaker_track"
        else:
            start = float(row.get("batch_start_wall_ms") or 0.0)
            end = start + float(row.get("duration_ms") or 0.0)
            midpoint = (start + end) / 2.0
            candidates = {
                who for who, spans in intervals.items()
                if any(begin - 100.0 <= midpoint <= finish + 200.0
                       for begin, finish in spans)
            }
            if len(candidates) == 1:
                chosen = next(iter(candidates))
                how = "speech_window"
            else:
                candidates = {
                    who for who, times in captions.items()
                    if any(abs(midpoint - stamp) <= caption_window_ms
                           for stamp in times)
                }
                if len(candidates) == 1:
                    chosen = next(iter(candidates))
                    how = "caption_window"

        if chosen:
            new_row["participant_id"] = chosen
            new_row["inferred"] = True
            new_row["inference"] = how
            filled += 1
            filled_ms += float(row.get("duration_ms") or 0.0)
            by_reason[how] += 1

        output.append(new_row)

    report = {
        "speakers": speakers,
        "batches": len(rows),
        "unattributed": unattributed,
        "unattributed_non_silent_batches": unattributed_non_silent,
        "unattributed_non_silent_ms": round(unattributed_non_silent_ms, 1),
        "filled": filled,
        "filled_ms": round(filled_ms, 1),
        "filled_by_reason": dict(by_reason),
    }
    return output, report


def infer_recording(root: Path, silence_threshold: float,
                    caption_window_ms: float, write: bool) -> dict:
    tracks = load_tracks(root)
    if not tracks:
        raise SystemExit(f"no audio/<track>/attribution.jsonl under {root}")
    intervals, captions = load_timing(root)

    report: dict = {
        "recording": str(root),
        "silence_threshold": silence_threshold,
        "caption_window_ms": caption_window_ms,
        "tracks": {},
    }

    for track_id, rows in tracks.items():
        _, track_report = infer_track(
            rows, intervals, captions, silence_threshold, caption_window_ms)
        report["tracks"][track_id] = track_report

    report["totals"] = {
        "batches": sum(t["batches"] for t in report["tracks"].values()),
        "unattributed_non_silent_batches": sum(
            t["unattributed_non_silent_batches"]
            for t in report["tracks"].values()),
        "unattributed_non_silent_ms": round(sum(
            t["unattributed_non_silent_ms"]
            for t in report["tracks"].values()), 1),
        "filled": sum(t["filled"] for t in report["tracks"].values()),
        "filled_ms": round(sum(t["filled_ms"]
                               for t in report["tracks"].values()), 1),
    }

    if write:
        # Re-run track by track so each inferred sidecar is written even if a
        # later track is malformed.
        for track_id, rows in tracks.items():
            output, _ = infer_track(
                rows, intervals, captions, silence_threshold, caption_window_ms)
            path = root / "audio" / track_id / "attribution.inferred.jsonl"
            with open(path, "w", encoding="utf-8") as handle:
                for row in output:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        report_path = root / "analysis" / "attribution-infer-report.json"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2) + "\n",
                               encoding="utf-8")
        report["report_path"] = str(report_path)

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Infer speaker labels for unattributed Ollie audio batches")
    parser.add_argument("recording", type=Path,
                        help="recording directory, e.g. /Volumes/Data/meetings/<code>_<ts>")
    parser.add_argument("--infer", action="store_true",
                        help="write attribution.inferred.jsonl and the report")
    parser.add_argument("--silence-threshold", type=float, default=0.01,
                        help="batch RMS at or below this is treated as silence "
                             "(default 0.01, about -40 dBFS)")
    parser.add_argument("--caption-window-ms", type=float, default=2000.0,
                        help="caption match window around a batch (default 2000)")
    args = parser.parse_args(argv)

    report = infer_recording(args.recording, args.silence_threshold,
                             args.caption_window_ms, args.infer)
    totals = report["totals"]
    print(f"recording: {args.recording}")
    for track_id, track in report["tracks"].items():
        print(f"  {track_id}: speakers={track['speakers']} "
              f"unattributed_non_silent="
              f"{track['unattributed_non_silent_batches']} batches/"
              f"{track['unattributed_non_silent_ms']} ms "
              f"filled={track['filled']} ({track['filled_ms']} ms)")
    print(f"  totals: filled={totals['filled']} of "
          f"{totals['unattributed_non_silent_batches']} non-silent "
          f"unattributed batches, {totals['filled_ms']} ms of "
          f"{totals['unattributed_non_silent_ms']} ms")
    if args.infer:
        print(f"  wrote inferred sidecars and {report['report_path']}")
    else:
        print("  report only; pass --infer to write attribution.inferred.jsonl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
