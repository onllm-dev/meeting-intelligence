"""Meeting timeline data for the UI.

The timeline is rebuilt from data the pipeline already publishes: transcript
segments (speech lanes), the alignment artifact (screenshare intervals),
selected frames, and note items (decision, action and chat highlight
markers). Nothing here
runs a model or touches the raw recording.

When an older recording has no alignment artifact the screenshare lane falls
back to the span of its selected frames, so the strip still shows something
truthful. Every interval is clamped to the meeting duration.
"""

from __future__ import annotations

from typing import Any

from . import store
from .pipeline import alignment as alignment_stage

MERGE_GAP_MS = 400


def _segment_end(segment: dict[str, Any]) -> int:
    start = int(segment.get("start_ms") or 0)
    end = int(segment.get("end_ms") or start)
    return max(start, end)


def _speaker_lanes(meeting_id: str, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    speakers = {row["id"]: row for row in store.get_speakers(meeting_id)}
    lanes: dict[str, dict[str, Any]] = {}
    for segment in segments:
        key = str(segment.get("speaker_id") or segment.get("speaker_name") or "unknown")
        lane = lanes.get(key)
        if lane is None:
            meta = speakers.get(key) or {}
            lane = {
                "id": key,
                "name": segment.get("speaker_name") or meta.get("display_name") or "Unknown",
                "is_bot": bool(meta.get("is_bot")),
                "intervals": [],
            }
            lanes[key] = lane
        start = int(segment.get("start_ms") or 0)
        end = _segment_end(segment)
        intervals = lane["intervals"]
        if intervals and start <= intervals[-1]["end_ms"] + MERGE_GAP_MS:
            intervals[-1]["end_ms"] = max(intervals[-1]["end_ms"], end)
        else:
            intervals.append({"start_ms": start, "end_ms": end})
    return sorted(lanes.values(), key=lambda lane: (lane["is_bot"], str(lane["name"]).lower()))


def _load_screenshare(
    meeting: dict[str, Any],
    frames: list[dict[str, Any]],
    end_ms: int,
) -> list[dict[str, Any]]:
    intervals: list[dict[str, Any]] = []
    recording_path = meeting.get("recording_path")
    if recording_path:
        alignment = alignment_stage.load_alignment(recording_path)
        if alignment:
            for row in (alignment.get("screenshare") or {}).get("intervals") or []:
                intervals.append({
                    "start_ms": int(row.get("start_ms") or 0),
                    "end_ms": int(row.get("end_ms") or 0),
                    "participant_id": row.get("participant_id"),
                    "name": row.get("name"),
                    "stop_missing": bool(row.get("stop_missing")),
                })
    if not intervals and frames:
        times = [int(frame["meeting_ms"]) for frame in frames
                 if frame.get("meeting_ms") is not None]
        if times:
            intervals.append({
                "start_ms": min(times),
                "end_ms": max(times),
                "participant_id": None,
                "name": None,
                "stop_missing": False,
            })
    clamped = []
    for interval in intervals:
        start = max(0, min(interval["start_ms"], end_ms))
        stop = max(start, min(interval["end_ms"], end_ms))
        clamped.append({**interval, "start_ms": start, "end_ms": stop})
    return clamped


def _timeline_frames(meeting_id: str) -> list[dict[str, Any]]:
    vision_by_frame = {row["frame_id"]: row for row in store.get_vision(meeting_id)}
    rows = []
    for frame in store.get_frames(meeting_id, selected_only=True):
        vision = vision_by_frame.get(frame["id"]) or {}
        rows.append({
            "id": frame["id"],
            "seq": frame.get("seq"),
            "meeting_ms": frame.get("meeting_ms"),
            "title": vision.get("title") or f"Frame {frame.get('seq')}",
            "screen_type": vision.get("screen_type"),
            "image_url": f"/api/frames/{frame['id']}/image?meeting_id={meeting_id}",
        })
    rows.sort(key=lambda row: (row["meeting_ms"] is None, row["meeting_ms"] or 0))
    return rows


def _markers(
    meeting_id: str,
    segments: list[dict[str, Any]],
    frames: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    segment_times = {row["id"]: int(row.get("start_ms") or 0) for row in segments}
    frame_times = {
        row["id"]: int(row["meeting_ms"])
        for row in frames
        if row.get("meeting_ms") is not None
    }
    markers = []
    for item in store.get_note_items(meeting_id):
        kind = item.get("kind")
        if kind not in ("decision", "action_item", "highlight"):
            continue
        citations = item.get("citations") or {}
        sources = citations.get("sources") or []
        times = []
        # A highlight sits at the chat message, not at the speech it cites.
        if kind == "highlight":
            times = [int(source["meeting_ms"]) for source in sources
                     if source.get("kind") == "chat" and source.get("meeting_ms") is not None]
        for source in sources if not times else []:
            if source.get("kind") == "frame" and source.get("meeting_ms") is not None:
                times.append(int(source["meeting_ms"]))
            elif source.get("kind") != "frame" and source.get("start_ms") is not None:
                times.append(int(source["start_ms"]))
        if not times:
            for citation_id in citations.get("ids") or []:
                if citation_id in frame_times:
                    times.append(frame_times[citation_id])
                elif citation_id in segment_times:
                    times.append(segment_times[citation_id])
        if not times:
            continue
        markers.append({
            "kind": kind,
            "note_id": item["id"],
            "text": item.get("text"),
            "owner": item.get("owner"),
            "due": item.get("due"),
            "status": item.get("status"),
            "at_ms": min(times),
        })
    markers.sort(key=lambda marker: (marker["at_ms"], marker["kind"], marker["note_id"]))
    return markers


def build_timeline(meeting: dict[str, Any]) -> dict[str, Any]:
    meeting_id = meeting["id"]
    segments, _ = store.list_segments(meeting_id, limit=100000)
    frames = _timeline_frames(meeting_id)

    end_candidates = [int(meeting.get("duration_ms") or 0)]
    end_candidates.extend(_segment_end(segment) for segment in segments)
    end_candidates.extend(int(frame["meeting_ms"]) for frame in frames
                          if frame.get("meeting_ms") is not None)
    recording_path = meeting.get("recording_path")
    if recording_path:
        alignment = alignment_stage.load_alignment(recording_path)
        if alignment:
            end_candidates.append(int(alignment.get("meeting_end_ms") or 0))
            end_candidates.append(int(alignment.get("duration_ms") or 0))
    duration_ms = max(0, max(end_candidates))

    speakers = _speaker_lanes(meeting_id, segments)
    screenshare = _load_screenshare(meeting, frames, duration_ms)
    speech_ms = sum(
        interval["end_ms"] - interval["start_ms"]
        for lane in speakers
        for interval in lane["intervals"]
    )

    return {
        "meeting_id": meeting_id,
        "duration_ms": duration_ms,
        "speakers": speakers,
        "screenshare": screenshare,
        "has_screenshare": bool(screenshare),
        "frames": frames,
        "markers": _markers(meeting_id, segments, frames),
        "speech_ms": speech_ms,
        "segment_count": len(segments),
        "frame_count": len(frames),
    }
