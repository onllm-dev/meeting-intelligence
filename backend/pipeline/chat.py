"""Chat commands from the meeting, as note evidence.

The bot records every command a participant typed in the Meet chat as a
`chat_command` event. Three kinds reach the notes:

  bookmark    a highlighted moment, with the transcript around it cited
  action      an action item pinned verbatim, credited to the sender
  screenshot  a highlighted moment with the frame it forced (a chat-forced
              frame always survives frame selection, see frames.py)

Each command becomes one chat evidence row with a `c_` id. The id is stable
for a recording because it follows the event order. Help commands and
commands that did not run are not evidence. Recordings without chat events
simply have no rows.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import config
from . import io

NOTE_KINDS = ("bookmark", "action", "screenshot")
# The transcript cited around a chat moment: speech shortly before the
# message (what the participant reacted to) and a little after it.
CONTEXT_BEFORE_MS = 20_000
CONTEXT_AFTER_MS = 5_000
CONTEXT_LIMIT = 3
CONTEXT_FALLBACK_MS = 60_000


def chat_id_for(index: int) -> str:
    return f"c_{index:06d}"


def _meeting_ms(event: dict[str, Any]) -> int:
    """When the message was sent, on the meeting timeline.

    The bot stores `at_meeting_ms` from the message time and admission, which
    is also the time in its chat reply. The event's own write time is the
    fallback for older or partial records.
    """
    for key in ("at_meeting_ms", "meeting_ms"):
        value = event.get(key)
        if isinstance(value, (int, float)):
            return max(0, int(value))
    return 0


def chat_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chat evidence rows from normalized events, in order, with c_ ids."""
    rows: list[dict[str, Any]] = []
    for event in events:
        if event.get("type") != "chat_command":
            continue
        kind = str(event.get("kind") or "")
        if kind not in NOTE_KINDS or event.get("ok") is False:
            continue
        text = str(event.get("args") or "").strip()
        if kind == "action" and not text:
            continue
        at_ms = _meeting_ms(event)
        if kind == "screenshot" and isinstance(event.get("frame_meeting_ms"), (int, float)):
            at_ms = max(0, int(event["frame_meeting_ms"]))
        rows.append({
            "kind": kind,
            "command_id": event.get("command_id"),
            "sender": str(event.get("sender") or "").strip() or "Someone",
            "text": text,
            "message": str(event.get("text") or ""),
            "meeting_ms": at_ms,
        })
    rows.sort(key=lambda row: row["meeting_ms"])
    for index, row in enumerate(rows, start=1):
        row["chat_id"] = chat_id_for(index)
    return rows


def load_chat_rows(recording_root: Path | str) -> list[dict[str, Any]]:
    processed = config.processed_dir(Path(recording_root))
    return chat_rows(io.read_jsonl(processed / "events.normalized.jsonl"))


def context_segments(
    transcript_rows: list[dict[str, Any]],
    at_ms: int,
    *,
    before_ms: int = CONTEXT_BEFORE_MS,
    after_ms: int = CONTEXT_AFTER_MS,
    limit: int = CONTEXT_LIMIT,
) -> list[str]:
    """Ids of the segments around a moment, closest first, in time order."""
    window_start, window_end = at_ms - before_ms, at_ms + after_ms
    scored: list[tuple[int, int, str]] = []
    for row in transcript_rows:
        segment_id = str(row.get("segment_id") or "")
        if not segment_id:
            continue
        start = int(row.get("start_ms") or 0)
        end = max(start, int(row.get("end_ms") or start))
        if end < window_start or start > window_end:
            continue
        distance = 0 if start <= at_ms <= end else min(abs(start - at_ms), abs(end - at_ms))
        scored.append((distance, start, segment_id))
    if not scored:
        # Quiet stretch: the last thing said before the moment, if recent.
        earlier = [
            (int(row.get("start_ms") or 0), str(row.get("segment_id")))
            for row in transcript_rows
            if row.get("segment_id")
            and at_ms - CONTEXT_FALLBACK_MS <= int(row.get("end_ms") or 0) <= at_ms
        ]
        return [max(earlier)[1]] if earlier else []
    chosen = sorted(scored)[:limit]
    return [segment_id for _distance, _start, segment_id in sorted(chosen, key=lambda item: item[1])]


def forced_frames_by_command(selected_frames: list[dict[str, Any]]) -> dict[str, str]:
    """command id -> frame id for the frames chat screenshots forced."""
    out: dict[str, str] = {}
    for frame in selected_frames or []:
        command_id = frame.get("command_id")
        if frame.get("forced") and command_id and frame.get("frame_id"):
            out[str(command_id)] = str(frame["frame_id"])
    return out
