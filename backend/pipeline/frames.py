"""P6: frame candidate scoring, budget and near-duplicate dedupe.

Audio cues are primary. Screenshare slide changes and periodic coverage
candidates are lower priority. Selection is deterministic and model-free:

  score = 0.55 * cue_strength
        + 0.25 * proximity_score(cue_time, frame_time)
        + 0.15 * change_score(frame)
        + 0.05 * coverage_bonus

Frames are compared with a 64-bit difference hash (dhash). A hamming distance
of at most 4 counts as a near-duplicate, which covers cursor-only changes. The
selected list keeps cue and segment ids so a citation can always be rebuilt
from metadata.

A frame forced by a chat "screenshot" command (forced: true in
frames/index.jsonl) is always selected, outside the budget, the min-gap rule
and dedupe, so it always reaches vision and can be cited.

Outputs: processed/frame_candidates.jsonl and processed/selected_frames.json.
Raw JPEGs are referenced by path and never copied.
"""

from __future__ import annotations

import bisect
import math
from pathlib import Path
from typing import Any

from .. import config
from . import io
from .alignment import frame_meeting_ms, load_alignment, screenshare_intervals
from .recording import Recording, load_recording

CUE_PRIORITY = {
    "chat_screenshot": -1,
    "visual_deixis": 0,
    "content_reference": 1,
    "question_about_screen": 2,
    "topic_shift": 3,
    "slide_change": 4,
    "coverage": 5,
}


def dhash(path: Path) -> int | None:
    """64-bit horizontal difference hash. None when the JPEG cannot be read."""
    try:
        from PIL import Image

        with Image.open(path) as image:
            gray = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            pixels = list(gray.tobytes())
    except Exception:
        return None
    bits = 0
    for y in range(8):
        row = y * 9
        for x in range(8):
            if pixels[row + x] > pixels[row + x + 1]:
                bits |= 1 << (y * 8 + x)
    return bits


def hamming(a: int, b: int) -> int:
    return bin((a or 0) ^ (b or 0)).count("1")


def dhash_hex(value: int | None) -> str | None:
    return None if value is None else f"{value:016x}"


def frame_id_for(seq: int | None, index: int) -> str:
    value = seq if isinstance(seq, int) and seq >= 0 else index
    return f"f_{value:06d}"


def _inside(meeting_ms: int, intervals: list[dict[str, Any]]) -> bool:
    return any(interval["start_ms"] <= meeting_ms <= interval["end_ms"]
               for interval in intervals)


def load_frame_rows(
    recording: Recording,
    root: Path,
    intervals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Frames inside screenshare intervals with dhash and change distance.

    A chat-forced frame is kept even when its time falls just outside an
    interval, since a participant asked for it.
    """
    rows: list[dict[str, Any]] = []
    for index, frame in enumerate(recording.frames_index):
        meeting_ms = frame_meeting_ms(recording, frame)
        forced = bool(frame.get("forced"))
        if meeting_ms is None or (not forced and not _inside(meeting_ms, intervals)):
            continue
        rel = str(frame.get("file") or "")
        if not rel or io.is_ignored_name(Path(rel).name):
            continue
        path = root / rel
        hashed = dhash(path)
        rows.append(
            {
                "frame_id": frame_id_for(frame.get("seq"), index),
                "seq": frame.get("seq"),
                "meeting_ms": int(meeting_ms),
                "timestamp_ms": frame.get("timestamp_ms"),
                "path": rel,
                "width": frame.get("width"),
                "height": frame.get("height"),
                "source": frame.get("source") or "screenshare",
                "dhash": hashed,
                "change_distance": 0,
                "forced": forced,
                "command_id": frame.get("command_id") if forced else None,
            }
        )
    rows.sort(key=lambda row: (row["meeting_ms"], row["frame_id"]))
    previous: dict[int, int | None] = {}
    for row in rows:
        interval_index = next(
            (idx for idx, interval in enumerate(intervals)
             if interval["start_ms"] <= row["meeting_ms"] <= interval["end_ms"]),
            -1,
        )
        prev_hash = previous.get(interval_index)
        if prev_hash is not None and row["dhash"] is not None:
            row["change_distance"] = hamming(row["dhash"], prev_hash)
        previous[interval_index] = row["dhash"]
    return rows


def _ensure_candidate(candidates: dict[str, dict[str, Any]], frame: dict[str, Any]) -> dict[str, Any]:
    entry = candidates.get(frame["frame_id"])
    if entry is None:
        entry = {
            "frame_id": frame["frame_id"],
            "seq": frame.get("seq"),
            "meeting_ms": frame["meeting_ms"],
            "timestamp_ms": frame.get("timestamp_ms"),
            "path": frame["path"],
            "width": frame.get("width"),
            "height": frame.get("height"),
            "source": frame.get("source"),
            "dhash": dhash_hex(frame.get("dhash")),
            "_hash": frame.get("dhash"),
            "change_distance": frame.get("change_distance") or 0,
            "cue_ids": set(),
            "cue_types": set(),
            "segment_ids": set(),
            "cue_strength": 0.0,
            "proximity": 0.0,
            "cue_component": 0.0,
            "coverage_bonus": 0,
            "forced": bool(frame.get("forced")),
            "command_id": frame.get("command_id"),
        }
        candidates[frame["frame_id"]] = entry
    return entry


def _add_cue_component(entry: dict[str, Any], cue: dict[str, Any], proximity: float) -> None:
    component = 0.55 * float(cue.get("strength") or 0.0) + 0.25 * proximity
    entry["cue_ids"].add(cue.get("cue_id"))
    entry["cue_types"].add(cue.get("type") or "unknown")
    for segment_id in cue.get("segment_ids") or []:
        entry["segment_ids"].add(segment_id)
    if component > entry["cue_component"]:
        entry["cue_component"] = component
        entry["cue_strength"] = float(cue.get("strength") or 0.0)
        entry["proximity"] = proximity


def compute_budget(duration_ms: int, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or {}
    frames_per_hour = int(settings.get("frames_per_hour", config.FRAMES_PER_HOUR))
    min_frames = int(settings.get("min_frames", config.MIN_FRAMES))
    max_frames = int(settings.get("max_frames", config.MAX_FRAMES))
    hours = max(0, int(duration_ms)) / 3_600_000
    raw = max(int(round(frames_per_hour * hours)), min_frames)
    budget = max(0, min(raw, max_frames))
    return {
        "frames_per_hour": frames_per_hour,
        "min_frames": min_frames,
        "max_frames": max_frames,
        "budget": budget,
        "duration_ms": int(duration_ms),
    }


def _finalize_scores(entry: dict[str, Any]) -> None:
    change_score = min(1.0, (entry.get("change_distance") or 0) / 64.0)
    entry["change_score"] = round(change_score, 4)
    entry["score"] = round(
        entry["cue_component"] + 0.15 * change_score + 0.05 * entry["coverage_bonus"], 4
    )


def _reasons(entry: dict[str, Any]) -> list[str]:
    reasons = set(entry["cue_types"])
    if entry.get("coverage_bonus"):
        reasons.add("coverage")
    return sorted(reasons, key=lambda name: CUE_PRIORITY.get(name, 99))


def build_candidates(
    frames: list[dict[str, Any]],
    cues: list[dict[str, Any]],
    intervals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    candidates: dict[str, dict[str, Any]] = {}
    times = [frame["meeting_ms"] for frame in frames]

    # 1. Cue windows. A slide change is a point, not a 6 s window, so it only
    # attaches to the frame that actually changed. Audio cues keep the full
    # [-2 s, +6 s] search window.
    for cue in cues:
        cue_ms = int(cue.get("meeting_ms") or 0)
        if cue.get("type") == "slide_change":
            window_start = cue_ms - 100
            window_end = cue_ms + 100
        else:
            window_start = cue_ms - config.CUE_WINDOW_PRE_MS
            window_end = cue_ms + config.CUE_WINDOW_POST_MS
        start_index = bisect.bisect_left(times, window_start)
        end_index = bisect.bisect_right(times, window_end)
        for frame in frames[start_index:end_index]:
            delta = abs(frame["meeting_ms"] - cue_ms)
            proximity = max(0.0, 1.0 - delta / config.CUE_PROXIMITY_DECAY_MS)
            entry = _ensure_candidate(candidates, frame)
            _add_cue_component(entry, cue, proximity)

    # 2. Chat screenshots: always candidates, ranked first.
    for frame in frames:
        if frame.get("forced"):
            entry = _ensure_candidate(candidates, frame)
            entry["cue_types"].add("chat_screenshot")
            entry["cue_component"] = max(entry["cue_component"], 1.0)
            entry["cue_strength"] = 1.0
            entry["proximity"] = 1.0

    # 3. Slide-change points, even when cues.jsonl was produced elsewhere.
    for frame in frames:
        if (frame.get("change_distance") or 0) >= config.SLIDE_CHANGE_DHASH:
            entry = _ensure_candidate(candidates, frame)
            entry["cue_types"].add("slide_change")
            component = 0.55 * 0.4 + 0.25 * 1.0
            if component > entry["cue_component"]:
                entry["cue_component"] = component
                entry["cue_strength"] = 0.4
                entry["proximity"] = 1.0

    # 4. Coverage candidates every coverage_gap inside each screenshare.
    for interval in intervals:
        start = interval["start_ms"]
        end = interval["end_ms"]
        point = start
        while point <= end:
            nearest = None
            best_delta = None
            for frame in frames:
                if not (start <= frame["meeting_ms"] <= end):
                    continue
                delta = abs(frame["meeting_ms"] - point)
                if best_delta is None or delta < best_delta:
                    best_delta = delta
                    nearest = frame
            if nearest is not None:
                entry = _ensure_candidate(candidates, nearest)
                entry["coverage_bonus"] = 1
            point += int(config.COVERAGE_GAP_S * 1000)

    for entry in candidates.values():
        _finalize_scores(entry)
    return sorted(candidates.values(), key=lambda item: (-item["score"], item["meeting_ms"]))


def _is_slide_only(entry: dict[str, Any]) -> bool:
    return set(_reasons(entry)) == {"slide_change"}


def _accept(
    entry: dict[str, Any],
    selected: list[dict[str, Any]],
    *,
    min_gap_ms: int,
    slide_cap: int,
    kept_hashes: list[int],
) -> bool:
    reasons = _reasons(entry)
    if _is_slide_only(entry):
        slide_count = sum(1 for item in selected if _is_slide_only(item))
        if slide_count >= slide_cap:
            return False
    # A slide change is exempt from the min-gap suppression caused by an audio
    # cue frame, but two slide-change frames inside one 5 s window are still
    # collapsed to the higher scoring one. Selecting three frames around one
    # transition would waste the per-meeting budget without adding evidence.
    if "slide_change" in reasons:
        near = any(abs(entry["meeting_ms"] - item["meeting_ms"]) < min_gap_ms
                   and "slide_change" in _reasons(item) for item in selected)
    else:
        near = any(abs(entry["meeting_ms"] - item["meeting_ms"]) < min_gap_ms
                   for item in selected)
    if near:
        return False
    if entry.get("_hash") is not None:
        if any(hamming(entry["_hash"], other) <= config.DEDUPE_DHASH_HAMMING
               for other in kept_hashes):
            return False
    return True


def select_frames(
    candidates: list[dict[str, Any]],
    budget: int,
    *,
    min_gap_s: float = config.MIN_GAP_S,
    slide_change_share: float = config.SLIDE_CHANGE_SHARE,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    min_gap_ms = int(min_gap_s * 1000)
    slide_cap = max(1, int(math.floor(budget * slide_change_share))) if budget else 0
    selected: list[dict[str, Any]] = []
    # Chat screenshots are kept outright and do not use the budget.
    forced = [entry for entry in candidates if entry.get("forced")]
    candidates = [entry for entry in candidates if not entry.get("forced")]

    for entry in candidates:
        if len(selected) >= budget:
            break
        if _accept(entry, selected, min_gap_ms=min_gap_ms, slide_cap=slide_cap,
                   kept_hashes=[]):
            selected.append(entry)

    # Post-selection near-duplicate dedupe: keep the highest scoring frame per
    # dhash cluster, then re-fill from the remaining candidates.
    clusters: list[dict[str, Any]] = []
    for entry in sorted(selected, key=lambda item: (-item["score"], item["meeting_ms"])):
        for cluster in clusters:
            if (entry.get("_hash") is not None and cluster["hash"] is not None
                    and hamming(entry["_hash"], cluster["hash"])
                    <= config.DEDUPE_DHASH_HAMMING):
                cluster["members"].append(entry)
                break
        else:
            clusters.append({"hash": entry.get("_hash"), "members": [entry]})
    deduped = [cluster["members"][0] for cluster in clusters]
    duplicates_dropped = len(selected) - len(deduped)

    kept = {entry["frame_id"] for entry in deduped}
    kept_hashes = [entry["_hash"] for entry in deduped if entry.get("_hash") is not None]
    for entry in candidates:
        if len(deduped) >= budget:
            break
        if entry["frame_id"] in kept:
            continue
        if _accept(entry, deduped, min_gap_ms=min_gap_ms, slide_cap=slide_cap,
                   kept_hashes=kept_hashes):
            deduped.append(entry)
            kept.add(entry["frame_id"])
            if entry.get("_hash") is not None:
                kept_hashes.append(entry["_hash"])

    # A regular frame that repeats a chat screenshot adds nothing.
    forced_hashes = [entry["_hash"] for entry in forced if entry.get("_hash") is not None]
    before_forced = len(deduped)
    deduped = [
        entry for entry in deduped
        if entry.get("_hash") is None or not any(
            hamming(entry["_hash"], other) <= config.DEDUPE_DHASH_HAMMING
            for other in forced_hashes)
    ]
    duplicates_dropped += before_forced - len(deduped)
    deduped = forced + deduped

    deduped.sort(key=lambda item: (-item["score"], item["meeting_ms"]))
    final_clusters: list[dict[str, Any]] = []
    for entry in deduped:
        for cluster in final_clusters:
            if (entry.get("_hash") is not None and cluster["hash"] is not None
                    and hamming(entry["_hash"], cluster["hash"])
                    <= config.DEDUPE_DHASH_HAMMING):
                entry["cluster_id"] = cluster["id"]
                break
        else:
            cluster_id = f"c_{len(final_clusters) + 1:05d}"
            final_clusters.append({"id": cluster_id, "hash": entry.get("_hash"),
                                   "meeting_ms": entry["meeting_ms"]})
            entry["cluster_id"] = cluster_id
    for index, entry in enumerate(deduped, start=1):
        entry["rank"] = index

    counts = {
        "candidates": len(candidates) + len(forced),
        "forced": len(forced),
        "selected_before_dedupe": len(selected),
        "selected": len(deduped),
        "duplicates_dropped": duplicates_dropped,
        "suppressed": max(0, len(candidates) - len(selected)),
        "slide_cap": slide_cap,
    }
    return deduped, counts


def _cue_metadata(cues: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {cue.get("cue_id"): cue for cue in cues if cue.get("cue_id")}


def _selected_record(entry: dict[str, Any], cue_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    cue_rows = []
    for cue_id in sorted(entry["cue_ids"]):
        cue = cue_by_id.get(cue_id)
        if not cue:
            continue
        cue_rows.append(
            {
                "cue_id": cue_id,
                "type": cue.get("type"),
                "strength": cue.get("strength"),
                "meeting_ms": cue.get("meeting_ms"),
                "segment_ids": cue.get("segment_ids") or [],
                "text": cue.get("text"),
                "matched_terms": cue.get("matched_terms") or [],
            }
        )
    return {
        "frame_id": entry["frame_id"],
        "seq": entry.get("seq"),
        "meeting_ms": entry["meeting_ms"],
        "timestamp_ms": entry.get("timestamp_ms"),
        "path": entry["path"],
        "score": entry["score"],
        "selection_reason": _reasons(entry),
        "cue_ids": sorted(entry["cue_ids"]),
        "segment_ids": sorted(entry["segment_ids"]),
        "cluster_id": entry["cluster_id"],
        "rank": entry["rank"],
        "dhash": entry.get("dhash"),
        "change_distance": entry.get("change_distance"),
        "cues": cue_rows,
        **({"forced": True, "command_id": entry.get("command_id")}
           if entry.get("forced") else {}),
    }


def _candidate_record(entry: dict[str, Any], selected_ids: set[str]) -> dict[str, Any]:
    return {
        "frame_id": entry["frame_id"],
        "seq": entry.get("seq"),
        "meeting_ms": entry["meeting_ms"],
        "timestamp_ms": entry.get("timestamp_ms"),
        "path": entry["path"],
        "width": entry.get("width"),
        "height": entry.get("height"),
        "source": entry.get("source"),
        "dhash": entry.get("dhash"),
        "change_distance": entry.get("change_distance"),
        "cue_ids": sorted(entry["cue_ids"]),
        "cue_types": sorted(entry["cue_types"], key=lambda name: CUE_PRIORITY.get(name, 99)),
        "segment_ids": sorted(entry["segment_ids"]),
        "cue_strength": entry.get("cue_strength"),
        "proximity": round(entry.get("proximity") or 0.0, 4),
        "change_score": entry.get("change_score"),
        "coverage_bonus": entry.get("coverage_bonus") or 0,
        "score": entry["score"],
        "selection_reason": _reasons(entry),
        "selected": entry["frame_id"] in selected_ids,
        **({"forced": True, "command_id": entry.get("command_id")}
           if entry.get("forced") else {}),
    }


def run_frame_selection(
    recording_root: Path | str,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    root = Path(recording_root)
    processed = config.processed_dir(root)
    recording = load_recording(root)
    alignment = load_alignment(root)
    if alignment is None:
        intervals = screenshare_intervals(recording)
        duration_ms = max([interval["end_ms"] for interval in intervals], default=0)
    else:
        intervals = alignment.get("screenshare", {}).get("intervals") or []
        duration_ms = int(alignment.get("duration_ms") or 0)
    cues = io.read_jsonl(processed / "cues.jsonl")
    frames = load_frame_rows(recording, root, intervals)
    candidates = build_candidates(frames, cues, intervals)
    budget_info = compute_budget(duration_ms, settings)
    selected, counts = select_frames(candidates, budget_info["budget"])
    cue_by_id = _cue_metadata(cues)
    selected_ids = {entry["frame_id"] for entry in selected}

    io.atomic_write_jsonl(
        processed / "frame_candidates.jsonl",
        [_candidate_record(entry, selected_ids) for entry in candidates],
    )
    selected_records = [_selected_record(entry, cue_by_id) for entry in selected]
    payload = {
        "schema_version": 1,
        "pipeline_version": config.PIPELINE_VERSION,
        "budget": budget_info,
        "counts": counts,
        "screenshare_intervals": intervals,
        "frame_count_index": len(recording.frames_index),
        "frame_count_in_screenshare": len(frames),
        "frames": selected_records,
    }
    io.atomic_write_json(processed / "selected_frames.json", payload)
    return {
        "candidates": counts["candidates"],
        "selected": counts["selected"],
        "duplicates_dropped": counts["duplicates_dropped"],
        "budget": budget_info["budget"],
        "frames_in_screenshare": len(frames),
        "screenshare_intervals": len(intervals),
        "counts": counts,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Select frames by cue and change (P6)")
    parser.add_argument("recording")
    args = parser.parse_args(argv)
    result = run_frame_selection(args.recording)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
