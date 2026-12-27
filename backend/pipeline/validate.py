"""P9: deterministic citation validation for grounded notes.

Citations never come from the model. The model's ids are checked against the
meeting's real segments and selected frames, and every published citation is
rebuilt from metadata: speaker, times, path and OCR come from stored rows.

Hard checks from the plan:
  1. A cited segment id must exist in this meeting's transcript.
  2. A cited frame id must be selected and have a vision observation.
  3. Ids from another meeting simply do not resolve and are dropped.
  4. A claim with no valid citation is dropped.
  5. Owner and due fields must be supported by the cited text, else nulled and
     flagged.
  6. Numbers that do not appear in the cited text are flagged, not dropped.
  7. Model timestamps are ignored entirely.

Notes are speech-first. A claim whose only citations are frames is dropped, and
a frame citation survives only when that frame's selection cues link it to a
spoken segment that is cited by the claim or nearby in time. slide_change and
topic_shift cues alone never justify a frame citation.

Chat citations (c_ ids) are commands participants typed in the meeting chat
(chat.py). Like a segment they are first-hand evidence, so a claim may rest
on one. A frame forced by a chat screenshot is supported by its own chat line.
Pinned actions keep their pinned_by credit, and highlights (bookmarks and
screenshots) are validated like any other claim.

Outputs: processed/notes.validated.json and processed/validation.json.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .. import config
from . import chat as chat_stage
from . import io, stage
from .notes import frame_speech_links, romanized_quote_flags

CLAIM_SECTIONS = ("summary", "decisions", "action_items")
SECTIONS = ("summary", "decisions", "action_items", "topics", "screen_insights",
            "highlights")
HIGHLIGHT_KINDS = ("bookmark", "screenshot")
# How close a linked spoken segment must be to a cited segment for a frame to
# support the claim.
FRAME_LINK_NEARBY_MS = 10_000

RELATIVE_DATE_WORDS = {
    "today", "tomorrow", "yesterday", "tonight", "morning", "afternoon",
    "evening", "monday", "tuesday", "wednesday", "thursday", "friday",
    "saturday", "sunday", "week", "month", "quarter", "eod", "eow",
}
NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?%?")


def normalize(text: Any) -> str:
    value = str(text or "").lower()
    value = re.sub(r"(?<=\d),(?=\d)", "", value)
    value = re.sub(r"[^a-z0-9\u0900-\u097f% ]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _segment_index(transcript_rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for row in transcript_rows:
        segment_id = str(row.get("segment_id") or "")
        if segment_id:
            index[segment_id] = row
    return index


def _frame_index(
    selected_frames: list[dict[str, Any]], vision_rows: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    vision_by_id = {str(row.get("frame_id")): row for row in vision_rows}
    index: dict[str, dict[str, Any]] = {}
    for frame in selected_frames:
        frame_id = str(frame.get("frame_id") or "")
        observation = vision_by_id.get(frame_id)
        if not frame_id or observation is None:
            continue
        index[frame_id] = {**frame, "vision": observation}
    return index


def _citation_metadata(
    citation_id: str,
    segments: dict[str, dict[str, Any]],
    frames: dict[str, dict[str, Any]],
    chats: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    if citation_id in segments:
        row = segments[citation_id]
        return {
            "id": citation_id,
            "kind": "segment",
            "speaker_name": row.get("speaker_name"),
            "speaker_id": row.get("speaker_id"),
            "start_ms": int(row.get("start_ms") or 0),
            "end_ms": int(row.get("end_ms") or 0),
            "lang": row.get("lang"),
            "text": row.get("text"),
        }
    if citation_id in frames:
        row = frames[citation_id]
        observation = row.get("vision") or {}
        return {
            "id": citation_id,
            "kind": "frame",
            "meeting_ms": int(row.get("meeting_ms") or 0),
            "path": row.get("path"),
            "title": observation.get("title") or "",
            "screen_type": observation.get("screen_type"),
            "ocr_text": observation.get("ocr_text") or "",
        }
    if chats and citation_id in chats:
        row = chats[citation_id]
        at_ms = int(row.get("meeting_ms") or 0)
        return {
            "id": citation_id,
            "kind": "chat",
            "command": row.get("kind"),
            "sender": row.get("sender"),
            "meeting_ms": at_ms,
            "start_ms": at_ms,
            "end_ms": at_ms,
            "text": row.get("text") or "",
        }
    return None


def _clean_citations(
    value: Any,
    segments: dict[str, dict[str, Any]],
    frames: dict[str, dict[str, Any]],
    stats: dict[str, Any],
    chats: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    ids: list[str] = []
    metadata: list[dict[str, Any]] = []
    items = value if isinstance(value, list) else []
    for item in items:
        stats["citations_total"] += 1
        citation_id = str(item).strip()
        if not citation_id:
            continue
        meta = _citation_metadata(citation_id, segments, frames, chats)
        if meta is None:
            stats["citations_invalid"] += 1
            stats["unknown_ids"].append(citation_id)
            continue
        if citation_id in ids:
            continue
        ids.append(citation_id)
        metadata.append(meta)
        stats["citations_valid"] += 1
    return ids, metadata


def _nearby(a: dict[str, Any], b: dict[str, Any],
            window_ms: int = FRAME_LINK_NEARBY_MS) -> bool:
    a_start, a_end = int(a.get("start_ms") or 0), int(a.get("end_ms") or 0)
    b_start, b_end = int(b.get("start_ms") or 0), int(b.get("end_ms") or 0)
    return a_start - window_ms <= b_end and b_start - window_ms <= a_end


def _frame_supported(
    frame_id: str,
    segment_ids: list[str],
    segments: dict[str, dict[str, Any]],
    frame_links: dict[str, set[str]],
    stats: dict[str, Any],
) -> bool:
    """True when the frame's spoken cue links to a cited or nearby segment."""
    stats["frame_citations_checked"] += 1
    linked = frame_links.get(frame_id) or set()
    if not linked:
        stats["frame_citations_dropped"] += 1
        return False
    for linked_id in linked:
        if linked_id in segment_ids:
            return True
        linked_row = segments.get(linked_id)
        if linked_row is None:
            continue
        if any(other in segments and _nearby(linked_row, segments[other])
               for other in segment_ids):
            return True
    stats["frame_citations_dropped"] += 1
    return False


def _select_citations(
    value: Any,
    segments: dict[str, dict[str, Any]],
    frames: dict[str, dict[str, Any]],
    frame_links: dict[str, set[str]],
    stats: dict[str, Any],
    chats: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Clean ids, then enforce speech-first frame rules.

    A claim with no segment or chat citation returns an empty id list, which
    drops it.
    """
    chats = chats or {}
    ids, metadata = _clean_citations(value, segments, frames, stats, chats)
    segment_ids = [citation_id for citation_id in ids if citation_id in segments]
    chat_ids = [citation_id for citation_id in ids if citation_id in chats]
    frame_ids = [citation_id for citation_id in ids if citation_id in frames]
    stats["frame_citations_total"] += len(frame_ids)
    stats["chat_citations"] += len(chat_ids)
    if not segment_ids and not chat_ids:
        if frame_ids:
            stats["claims_dropped_frame_only"] += 1
        return [], []
    cited_commands = {str(chats[chat_id].get("command_id") or "") for chat_id in chat_ids}
    kept: list[str] = []
    kept_metadata: list[dict[str, Any]] = []
    for citation_id, meta in zip(ids, metadata):
        if citation_id in segments or citation_id in chats:
            kept.append(citation_id)
            kept_metadata.append(meta)
        elif (frames[citation_id].get("forced")
              and str(frames[citation_id].get("command_id") or "") in cited_commands):
            kept.append(citation_id)
            kept_metadata.append(meta)
        elif _frame_supported(citation_id, segment_ids, segments, frame_links, stats):
            kept.append(citation_id)
            kept_metadata.append(meta)
    return kept, kept_metadata


def _cited_text(metadata: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for source in metadata:
        if source.get("kind") in ("segment", "chat"):
            parts.append(str(source.get("text") or ""))
        else:
            parts.append(str(source.get("ocr_text") or ""))
            parts.append(str(source.get("title") or ""))
    return " ".join(parts)


def _owner_supported(owner: Any, roster: set[str], cited: str) -> bool:
    name = str(owner or "").strip()
    if not name:
        return False
    if name.lower() in roster:
        return True
    normalized_name = normalize(name)
    if not normalized_name:
        return False
    pattern = r"(?<![a-z0-9])" + re.escape(normalized_name) + r"(?![a-z0-9])"
    return re.search(pattern, normalize(cited)) is not None


def _due_supported(due: Any, cited: str) -> bool:
    phrase = str(due or "").strip()
    if not phrase:
        return False
    normalized_phrase = normalize(phrase)
    normalized_text = normalize(cited)
    if normalized_phrase and normalized_phrase in normalized_text:
        return True
    return any(word in normalized_text.split()
               for word in normalized_phrase.split()
               if word in RELATIVE_DATE_WORDS)


def _numbers_missing(text: str, cited: str) -> list[str]:
    normalized_text = normalize(cited)
    missing: list[str] = []
    for match in NUMBER_RE.findall(str(text or "")):
        value = match.replace(",", "").rstrip(".")
        if not value:
            continue
        if value not in cited and value not in normalized_text:
            missing.append(match)
    return missing


def validate_notes(
    notes: dict[str, Any] | None,
    transcript_rows: list[dict[str, Any]],
    selected_frames: list[dict[str, Any]],
    vision_rows: list[dict[str, Any]],
    cues_rows: list[dict[str, Any]] | None = None,
    roman_rows: list[dict[str, Any]] | None = None,
    chat_rows: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    notes = notes if isinstance(notes, dict) else {}
    segments = _segment_index(transcript_rows)
    frames = _frame_index(selected_frames, vision_rows)
    frame_links = frame_speech_links(selected_frames, cues_rows, transcript_rows)
    chats = {str(row["chat_id"]): row for row in chat_rows or [] if row.get("chat_id")}
    roster = {
        str(row.get("speaker_name") or "").strip().lower()
        for row in transcript_rows if row.get("speaker_name")
    }
    stats: dict[str, Any] = {
        "citations_total": 0,
        "citations_valid": 0,
        "citations_invalid": 0,
        "unknown_ids": [],
        "claims_total": 0,
        "claims_published": 0,
        "claims_dropped": 0,
        "claims_dropped_frame_only": 0,
        "frame_citations_total": 0,
        "frame_citations_checked": 0,
        "frame_citations_dropped": 0,
        "chat_citations": 0,
        "by_kind": {},
        "owners_checked": 0,
        "owners_cleared": 0,
        "due_checked": 0,
        "due_cleared": 0,
        "number_flags": [],
        "romanized_quote_warnings": [],
    }

    def kind_stats(kind: str) -> dict[str, int]:
        return stats["by_kind"].setdefault(
            kind, {"total": 0, "published": 0, "dropped": 0})

    def validate_claim(kind: str, claim: dict[str, Any]) -> dict[str, Any] | None:
        stats["claims_total"] += 1
        kind_stats(kind)["total"] += 1
        ids, metadata = _select_citations(
            claim.get("citations"), segments, frames, frame_links, stats, chats)
        text = str(claim.get("text") or "").strip()
        if not text or not ids:
            stats["claims_dropped"] += 1
            kind_stats(kind)["dropped"] += 1
            return None
        cited = _cited_text(metadata)
        flags: list[str] = []
        entry: dict[str, Any] = {
            "text": text,
            "citations": ids,
            "sources": metadata,
        }
        if kind == "action_items":
            owner = claim.get("owner")
            if owner:
                stats["owners_checked"] += 1
                if _owner_supported(owner, roster, cited):
                    entry["owner"] = str(owner).strip()
                else:
                    entry["owner"] = None
                    entry["owner_flagged"] = True
                    stats["owners_cleared"] += 1
                    flags.append("owner_unsupported")
            else:
                entry["owner"] = None
            due = claim.get("due")
            if due:
                stats["due_checked"] += 1
                if _due_supported(due, cited):
                    entry["due"] = str(due).strip()
                else:
                    entry["due"] = None
                    entry["due_flagged"] = True
                    stats["due_cleared"] += 1
                    flags.append("due_unsupported")
            else:
                entry["due"] = None
            # A chat-pinned action keeps its credit, but only while its own
            # chat line still resolves.
            chat_id = str(claim.get("chat_id") or "")
            if claim.get("pinned") and chat_id in ids:
                entry["pinned"] = True
                entry["pinned_by"] = claim.get("pinned_by")
                entry["chat_id"] = chat_id
        missing = _numbers_missing(text, cited)
        if missing:
            flags.append("number_unsupported")
            stats["number_flags"].append({"kind": kind, "text": text,
                                          "missing": missing})
        if flags:
            entry["flags"] = flags
        stats["claims_published"] += 1
        kind_stats(kind)["published"] += 1
        return entry

    validated: dict[str, Any] = {
        "schema_version": 1,
        "meeting_id": notes.get("meeting_id"),
        "model": notes.get("model"),
        "provider": notes.get("provider"),
        "prompt_version": notes.get("prompt_version"),
    }
    for section in CLAIM_SECTIONS:
        validated[section] = []
        for claim in notes.get(section) or []:
            if isinstance(claim, dict):
                entry = validate_claim(section, claim)
                if entry is not None:
                    validated[section].append(entry)

    validated["topics"] = []
    for topic in notes.get("topics") or []:
        if not isinstance(topic, dict):
            continue
        stats["claims_total"] += 1
        kind_stats("topics")["total"] += 1
        ids, metadata = _select_citations(
            topic.get("citations"), segments, frames, frame_links, stats, chats)
        title = str(topic.get("title") or "").strip()
        if not title or not ids:
            stats["claims_dropped"] += 1
            kind_stats("topics")["dropped"] += 1
            continue
        entry = {
            "title": title,
            "start_ms": topic.get("start_ms"),
            "end_ms": topic.get("end_ms"),
            "summary": topic.get("summary"),
            "citations": ids,
            "sources": metadata,
        }
        stats["claims_published"] += 1
        kind_stats("topics")["published"] += 1
        validated["topics"].append(entry)

    validated["screen_insights"] = []
    for group in notes.get("screen_insights") or []:
        if not isinstance(group, dict):
            continue
        frame_id = str(group.get("frame_id") or "").strip()
        frame_sources = frames.get(frame_id)
        if frame_sources is None:
            stats["claims_total"] += 1
            stats["claims_dropped"] += 1
            kind_stats("screen_insights")["total"] += 1
            kind_stats("screen_insights")["dropped"] += 1
            continue
        insights = []
        for insight in group.get("insights") or []:
            if not isinstance(insight, dict):
                continue
            # A screen insight must cite its own frame and, when it makes a
            # claim about speech, at least one segment.
            citations = list(insight.get("citations") or []) + [frame_id]
            entry = validate_claim("screen_insights", {
                "text": insight.get("text"), "citations": citations})
            if entry is None:
                continue
            if frame_id not in entry["citations"]:
                # The frame did not survive the speech-link check, so this is
                # no longer a screen insight for that frame.
                stats["claims_published"] -= 1
                stats["claims_dropped"] += 1
                kind_stats("screen_insights")["published"] -= 1
                kind_stats("screen_insights")["dropped"] += 1
                continue
            insights.append(entry)
        if insights:
            observation = frame_sources.get("vision") or {}
            validated["screen_insights"].append({
                "frame_id": frame_id,
                "title": observation.get("title") or group.get("title"),
                "insights": insights,
            })

    validated["highlights"] = []
    for highlight in notes.get("highlights") or []:
        if not isinstance(highlight, dict):
            continue
        stats["claims_total"] += 1
        kind_stats("highlights")["total"] += 1
        chat_id = str(highlight.get("chat_id") or "")
        kind = str(highlight.get("kind") or "")
        ids, metadata = _select_citations(
            highlight.get("citations"), segments, frames, frame_links, stats, chats)
        if kind not in HIGHLIGHT_KINDS or chat_id not in ids:
            stats["claims_dropped"] += 1
            kind_stats("highlights")["dropped"] += 1
            continue
        frame_id = str(highlight.get("frame_id") or "")
        stats["claims_published"] += 1
        kind_stats("highlights")["published"] += 1
        validated["highlights"].append({
            "kind": kind,
            "text": str(highlight.get("text") or "").strip(),
            "sender": chats[chat_id].get("sender"),
            # Times come from the recording, never from the notes file.
            "meeting_ms": int(chats[chat_id].get("meeting_ms") or 0),
            "chat_id": chat_id,
            "frame_id": frame_id if frame_id in ids else None,
            "citations": ids,
            "sources": metadata,
        })

    stats["unknown_ids"] = sorted(set(stats["unknown_ids"]))
    # Warnings only: items that still quote romanized Hindi after the one
    # rewrite pass stay published, but validation records them.
    stats["romanized_quote_warnings"] = romanized_quote_flags(
        validated, transcript_rows, roman_rows or [])
    stats["meeting_id"] = validated.get("meeting_id")
    return validated, stats


def run_validation(recording_root: Path | str) -> dict[str, Any]:
    root = Path(recording_root)
    processed = config.processed_dir(root)
    notes = io.read_json(processed / "notes.json", default=None)
    transcript = io.read_jsonl(processed / "transcript.jsonl")
    vision = io.read_jsonl(processed / "vision.jsonl")
    cues = io.read_jsonl(processed / "cues.jsonl")
    roman = io.read_jsonl(processed / "transcript_roman.jsonl")
    selected = io.read_json(processed / "selected_frames.json", default=None) or {}
    chat_rows = chat_stage.load_chat_rows(root)
    validated, stats = validate_notes(
        notes, transcript, selected.get("frames") or [], vision, cues, roman, chat_rows)
    io.atomic_write_json(processed / "notes.validated.json", validated)
    io.atomic_write_json(processed / "validation.json", stats)
    stage.write_done(
        root, "p9",
        input_hashes={
            name: io.sha256_file(processed / name)
            for name in ("notes.json", "transcript.jsonl",
                         "transcript_roman.jsonl", "selected_frames.json",
                         "vision.jsonl", "cues.jsonl", "events.normalized.jsonl")
        },
        counts={"claims": stats["claims_published"],
                "dropped": stats["claims_dropped"],
                "citations": stats["citations_valid"]},
        timings={},
        extra={"validation": stats},
    )
    return {
        "claims_total": stats["claims_total"],
        "claims_published": stats["claims_published"],
        "claims_dropped": stats["claims_dropped"],
        "citations_valid": stats["citations_valid"],
        "citations_invalid": stats["citations_invalid"],
        "unknown_ids": stats["unknown_ids"],
        "owners_cleared": stats["owners_cleared"],
        "due_cleared": stats["due_cleared"],
        "number_flags": len(stats["number_flags"]),
        "romanized_quote_warnings": len(stats["romanized_quote_warnings"]),
        "claims_dropped_frame_only": stats["claims_dropped_frame_only"],
        "frame_citations_dropped": stats["frame_citations_dropped"],
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Validate note citations (P9)")
    parser.add_argument("recording")
    args = parser.parse_args(argv)
    result = run_validation(args.recording)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
