"""P5: deterministic cue detection from ASR text and frame changes.

Audio is primary. Cue phrases are matched on the original text and on the
romanized copy, so Devanagari, Latin and Hinglish spellings all hit the same
pattern list. Topic shifts are only kept when the lexical similarity of the
previous and next 60 s windows actually drops; there is no embedding model.

Slide changes come from dhash differences between consecutive screenshare
frames and are a lower-priority signal than anything spoken.

Output: processed/cues.jsonl.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .. import config
from . import io
from .alignment import load_alignment, screenshare_intervals
from .frames import load_frame_rows
from .recording import Recording, load_recording

CUE_TIME_OFFSET_MS = config.CUE_TIME_OFFSET_MS
CUES_DEDUPE_WINDOW_MS = config.CUES_DEDUPE_WINDOW_MS
TOPIC_SHIFT_WINDOW_MS = config.TOPIC_SHIFT_WINDOW_MS
TOPIC_SHIFT_JACCARD = config.TOPIC_SHIFT_JACCARD
SLIDE_CHANGE_STRENGTH = 0.4

CUE_STRENGTH = {
    "visual_deixis": 1.0,
    "content_reference": 0.8,
    "question_about_screen": 0.6,
    "topic_shift": 0.5,
    "slide_change": SLIDE_CHANGE_STRENGTH,
}

CUE_PATTERNS: dict[str, list[str]] = {
    "visual_deixis": [
        "look at this", "look at that", "look at these", "look here", "look there",
        "look at the screen", "look at my screen", "as you can see",
        "as you all can see", "you can see", "let me show you", "let me show my screen",
        "let me share my screen", "let me share the screen", "sharing my screen",
        "sharing the screen", "share my screen", "i am sharing", "i'm sharing",
        "can you see this", "can you all see", "can you see", "can you read this",
        "can you read that", "can you look at this", "can you look at that",
        "this slide", "this screen", "this chart", "this graph", "on the screen",
        "on screen", "over here", "right here", "here it is", "this is my",
        "these are the", "these are my", "this is the", "here you can see",
        "you see here", "screen par", "screen pe", "ye dekho", "yeh dekho", "ye dekh",
        "yeh dekh", "isko dekhiye", "ise dekhiye", "yahan dekho", "yaha dekho",
        "yahan dekhiye", "is slide mein", "is slide me", "is screen mein",
        "is screen me", "yeh wala", "ye wala", "yeh wali", "ye wali",
        "dikha raha hoon", "dikha rahi hoon", "dikhata hoon", "dikhati hoon",
        "ye screen", "yeh screen", "is screen", "ye slide", "yeh slide",
        "luk at dis", "luk at this", "look at dis", "dekho yahan", "yahan par",
        "screen ko", "ये देखो", "यह देखो", "इसे देखिए", "इसको देखिए", "यहाँ देखो",
        "यहाँ देखिए", "स्क्रीन पर", "इस स्लाइड में", "इस स्क्रीन में", "ये वाला",
        "यह वाला", "ये स्क्रीन", "यह स्क्रीन", "स्क्रीन को",
    ],
    "content_reference": [
        "this number", "that number", "the number", "this figure", "the figure",
        "this table", "the table", "this section", "the section", "this column",
        "the column", "this row", "the row", "this page", "the page",
        "this document", "the document", "this chart", "the chart", "this graph",
        "the graph", "this list", "the list", "ye graph", "ye chart", "ye table",
        "ye number", "ye page", "is page par", "is page pe", "is table mein",
        "is table me", "is column mein", "column", "row", "ये ग्राफ", "यह ग्राफ",
        "ये चार्ट", "यह चार्ट", "ये टेबल", "यह टेबल", "इस पेज पर", "इस पेज पे",
        "इस टेबल में", "कॉलम", "रो",
    ],
    "question_about_screen": [
        "what is this", "what's this", "what is that", "what's that", "why is this",
        "why is that", "what does this mean", "what does that mean",
        "how does this work", "how does that work", "how do i read this",
        "ye kya hai", "yeh kya hai", "ye kya hua", "kaise kaam karta", "kaise",
        "kitna", "kaisa", "kaun sa", "kaun si", "ye kaise", "ये क्या है", "यह क्या है",
        "ये क्या हुआ", "कैसे", "कितना", "कैसा", "कौन सा", "कौन सी",
    ],
    "topic_shift": [
        "next", "moving on", "move on", "let's talk about", "lets talk about",
        "let us talk about", "second point", "third point", "another thing",
        "another point", "next slide", "next point", "next topic", "next section",
        "to the next", "now let's", "now let us", "turn to", "going back",
        "going forward", "ab", "toh", "aage", "agla", "agle", "ab dekho", "toh ab",
        "next wala", "अब", "तो", "आगे", "अगला", "अगले",
    ],
}

TEXT_STOPWORDS = {
    "the", "and", "that", "this", "these", "those", "with", "have", "has", "had",
    "for", "from", "you", "your", "our", "are", "was", "were", "will", "would",
    "can", "could", "should", "there", "their", "them", "then", "than", "but",
    "not", "all", "any", "one", "two", "also", "just", "like", "its", "it's",
    "into", "about", "what", "when", "where", "which", "who", "how", "why",
    "yeah", "okay", "good", "nice", "sort", "well",
    "hai", "hain", "kya", "yar", "bhi", "mein", "main", "hum", "aap", "tum",
    "kuch", "sab", "bahut", "accha", "theek", "raha", "rahi", "gaya", "gayi",
    "wala", "wali", "matlab", "nahi", "nahin", "aur", "lekin",
}


def _compile(phrases: list[str]) -> list[tuple[str, re.Pattern[str]]]:
    return [
        (phrase, re.compile(rf"(?<![\w]){re.escape(phrase)}(?![\w])"))
        for phrase in phrases
    ]


COMPILED = {kind: _compile(phrases) for kind, phrases in CUE_PATTERNS.items()}


def normalize_text(text: str) -> str:
    text = (text or "").lower()
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", text).strip()


def match_patterns(search_text: str) -> dict[str, list[str]]:
    """Return matched phrases per cue type. Search text must already be normalized."""
    out: dict[str, list[str]] = {}
    for kind, patterns in COMPILED.items():
        phrases = [phrase for phrase, pattern in patterns if pattern.search(search_text)]
        if phrases:
            out[kind] = sorted(set(phrases))
    return out


def content_words(text: str) -> set[str]:
    words = re.findall(r"[a-z]{3,}", normalize_text(text))
    return {word for word in words if word not in TEXT_STOPWORDS}


def lexical_similarity(previous: str, following: str) -> float | None:
    left = content_words(previous)
    right = content_words(following)
    if len(left) < 3 or len(right) < 3:
        return None
    union = left | right
    if not union:
        return None
    return len(left & right) / len(union)


def _segment_text(row: dict[str, Any], roman_by_id: dict[str, str]) -> str:
    text = str(row.get("text") or "")
    roman = roman_by_id.get(str(row.get("segment_id"))) or ""
    return f"{text} {roman}"


def _search_text(row: dict[str, Any], roman_by_id: dict[str, str]) -> str:
    text = normalize_text(str(row.get("text") or ""))
    roman = normalize_text(roman_by_id.get(str(row.get("segment_id"))) or "")
    return f"{text} {roman}".strip()


def detect_text_cues(
    transcript_rows: list[dict[str, Any]],
    roman_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Cue candidates from transcript text. No files are read here."""
    roman_by_id = {str(row.get("segment_id")): str(row.get("text_roman") or "")
                   for row in (roman_rows or [])}
    rows = sorted(transcript_rows, key=lambda item: (int(item.get("start_ms") or 0),
                                                     int(item.get("end_ms") or 0)))
    cues: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        search = _search_text(row, roman_by_id)
        if not search:
            continue
        matches = match_patterns(search)
        if not matches:
            continue
        start_ms = int(row.get("start_ms") or 0)
        end_ms = int(row.get("end_ms") or 0)
        meeting_ms = end_ms + CUE_TIME_OFFSET_MS
        for kind, phrases in matches.items():
            if kind == "topic_shift":
                previous_rows = [
                    item for item in rows
                    if start_ms - TOPIC_SHIFT_WINDOW_MS <= int(item.get("start_ms") or 0) < start_ms
                ]
                following_rows = [
                    item for item in rows
                    if end_ms <= int(item.get("start_ms") or 0) <= end_ms + TOPIC_SHIFT_WINDOW_MS
                ]
                if len(previous_rows) < 2 or len(following_rows) < 2:
                    continue
                previous = " ".join(_segment_text(item, roman_by_id) for item in previous_rows)
                following = " ".join(_segment_text(item, roman_by_id) for item in following_rows)
                similarity = lexical_similarity(previous, following)
                if similarity is None or similarity >= TOPIC_SHIFT_JACCARD:
                    continue
                reason = (f"topic shift marker {phrases[0]!r}; lexical similarity "
                          f"{similarity:.3f} below {TOPIC_SHIFT_JACCARD:.2f}")
            else:
                reason = f"matched {' / '.join(repr(phrase) for phrase in phrases)}"
            cues.append(
                {
                    "type": kind,
                    "strength": CUE_STRENGTH[kind],
                    "meeting_ms": meeting_ms,
                    "segment_ids": [row.get("segment_id")],
                    "matched_terms": phrases,
                    "reason": reason,
                    "source": "asr_text",
                    "text": str(row.get("text") or "")[:400],
                }
            )
    return cues


def slide_change_cues(
    recording: Recording,
    root: Path,
    intervals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    frames = load_frame_rows(recording, root, intervals)
    cues: list[dict[str, Any]] = []
    previous: dict[int, dict[str, Any]] = {}
    for frame in frames:
        interval_index = next(
            (idx for idx, interval in enumerate(intervals)
             if interval["start_ms"] <= frame["meeting_ms"] <= interval["end_ms"]),
            -1,
        )
        prior = previous.get(interval_index)
        if (prior is not None and frame.get("change_distance") is not None
                and frame["change_distance"] >= config.SLIDE_CHANGE_DHASH):
            cues.append(
                {
                    "type": "slide_change",
                    "strength": SLIDE_CHANGE_STRENGTH,
                    "meeting_ms": frame["meeting_ms"],
                    "segment_ids": [],
                    "matched_terms": [],
                    "reason": (f"dhash hamming {frame['change_distance']} from "
                               f"{prior['frame_id']}"),
                    "source": "frames_dhash",
                    "text": None,
                    "frame_id": frame["frame_id"],
                }
            )
        previous[interval_index] = frame
    return cues


def dedupe_cues(cues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse cues of the same type within 8 s, keeping the strongest.

    Different types are kept separate so a frame can record both an audio cue
    and a slide change, which is what selected_frames metadata expects.
    """
    by_type: dict[str, list[dict[str, Any]]] = {}
    for cue in cues:
        by_type.setdefault(str(cue.get("type")), []).append(cue)
    kept: list[dict[str, Any]] = []
    for kind, rows in by_type.items():
        rows.sort(key=lambda item: (int(item.get("meeting_ms") or 0),
                                    -(float(item.get("strength") or 0.0))))
        chosen: list[dict[str, Any]] = []
        for cue in rows:
            if chosen and int(cue["meeting_ms"]) - int(chosen[-1]["meeting_ms"]) < CUES_DEDUPE_WINDOW_MS:
                if float(cue.get("strength") or 0) > float(chosen[-1].get("strength") or 0):
                    cue = dict(cue)
                    cue["segment_ids"] = sorted(
                        set(chosen[-1].get("segment_ids") or []) | set(cue.get("segment_ids") or []))
                    chosen[-1] = cue
                else:
                    chosen[-1] = dict(chosen[-1])
                    chosen[-1]["segment_ids"] = sorted(
                        set(chosen[-1].get("segment_ids") or []) | set(cue.get("segment_ids") or []))
            else:
                chosen.append(dict(cue))
        kept.extend(chosen)
    kept.sort(key=lambda item: (int(item.get("meeting_ms") or 0),
                                list(CUE_STRENGTH).index(item.get("type"))
                                if item.get("type") in CUE_STRENGTH else 99))
    for index, cue in enumerate(kept, start=1):
        cue["cue_id"] = f"cue_{index:06d}"
    return kept


def run_cue_detection(recording_root: Path | str) -> dict[str, Any]:
    root = Path(recording_root)
    processed = config.processed_dir(root)
    transcript = io.read_jsonl(processed / "transcript.jsonl")
    roman = io.read_jsonl(processed / "transcript_roman.jsonl")
    recording = load_recording(root)
    alignment = load_alignment(root)
    if alignment is not None:
        intervals = alignment.get("screenshare", {}).get("intervals") or []
    else:
        intervals = screenshare_intervals(recording)

    text_cues = detect_text_cues(transcript, roman)
    slide_cues = slide_change_cues(recording, root, intervals)
    cues = dedupe_cues(text_cues + slide_cues)
    io.atomic_write_jsonl(processed / "cues.jsonl", cues)
    counts: dict[str, int] = {}
    for cue in cues:
        kind = str(cue.get("type"))
        counts[kind] = counts.get(kind, 0) + 1
    return {
        "cues": len(cues),
        "text_cues": len(text_cues),
        "slide_change_cues": len(slide_cues),
        "by_type": counts,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Detect visual and topic cues (P5)")
    parser.add_argument("recording")
    args = parser.parse_args(argv)
    result = run_cue_detection(args.recording)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
