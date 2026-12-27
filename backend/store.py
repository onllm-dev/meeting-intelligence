"""SQLite persistence for the Ollie app.

The app DB is the source of truth for UI state, notes, citations and search.
Raw artifacts stay on the recording drive and can always be re-read.

Tables follow plan section 6: meetings, speakers, segments, raw_events, frames,
vision, notes, note_items, jobs, settings, plus FTS5 tables segment_fts and
note_fts. Search is keyword FTS across all meetings; both Devanagari `text` and
Latin `text_roman` are indexed.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from . import config

DB_PATH = config.DB_PATH

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY,
    meeting_code TEXT,
    title TEXT,
    created_at TEXT NOT NULL,
    joined_at TEXT,
    ended_at TEXT,
    duration_ms INTEGER,
    recording_path TEXT,
    status TEXT NOT NULL DEFAULT 'joining',
    stage TEXT,
    pipeline_version TEXT,
    participants TEXT,
    counts TEXT,
    error TEXT,
    bot_state TEXT,
    leave_reason TEXT,
    agent_name TEXT,
    source TEXT NOT NULL DEFAULT 'recorded',
    shared_by TEXT,
    shared_key TEXT,
    imported_from TEXT
);
CREATE INDEX IF NOT EXISTS idx_meetings_shared_key ON meetings(shared_key);

CREATE TABLE IF NOT EXISTS speakers (
    id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    participant_id TEXT,
    display_name TEXT NOT NULL,
    track_ids TEXT,
    is_bot INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    PRIMARY KEY (meeting_id, id),
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_speakers_meeting ON speakers(meeting_id);

CREATE TABLE IF NOT EXISTS segments (
    id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    speaker_id TEXT,
    track_id TEXT,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    lang TEXT,
    script TEXT,
    text TEXT,
    text_roman TEXT,
    skeleton TEXT,
    speaker_source TEXT,
    asr TEXT,
    flags TEXT,
    sample_offset INTEGER,
    sample_count INTEGER,
    PRIMARY KEY (meeting_id, id),
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_segments_meeting ON segments(meeting_id, start_ms);

CREATE TABLE IF NOT EXISTS raw_events (
    meeting_id TEXT NOT NULL,
    ts_ms INTEGER,
    type TEXT,
    payload TEXT,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS frames (
    id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    seq INTEGER,
    path TEXT,
    timestamp_ms INTEGER,
    meeting_ms INTEGER,
    width INTEGER,
    height INTEGER,
    source TEXT,
    dhash TEXT,
    cluster_id TEXT,
    selected INTEGER NOT NULL DEFAULT 0,
    score REAL,
    reasons TEXT,
    PRIMARY KEY (meeting_id, id),
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_frames_meeting ON frames(meeting_id);

CREATE TABLE IF NOT EXISTS vision (
    meeting_id TEXT NOT NULL,
    frame_id TEXT NOT NULL,
    model TEXT,
    title TEXT,
    screen_type TEXT,
    ocr_text TEXT,
    description TEXT,
    structured TEXT,
    confidence REAL,
    latency_ms INTEGER,
    PRIMARY KEY (meeting_id, frame_id),
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_vision_meeting ON vision(meeting_id);

CREATE TABLE IF NOT EXISTS notes (
    meeting_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    model TEXT,
    created_at TEXT,
    json TEXT,
    published INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (meeting_id, version),
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS note_items (
    id TEXT PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    note_version INTEGER,
    kind TEXT,
    text TEXT,
    owner TEXT,
    due TEXT,
    citations TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    sort INTEGER,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_note_items_meeting ON note_items(meeting_id, kind, sort);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    stage TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    ended_at TEXT,
    error TEXT,
    checkpoint TEXT,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_jobs_meeting ON jobs(meeting_id, stage);

CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    agent_name TEXT,
    user_name TEXT,
    storage_path TEXT,
    frames_per_hour INTEGER,
    min_frames INTEGER,
    max_frames INTEGER,
    retention_days INTEGER,
    vision_model TEXT,
    notes_model TEXT,
    chat_enabled INTEGER,
    vocabulary TEXT,
    onboarded INTEGER NOT NULL DEFAULT 0
);
"""

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS segment_fts USING fts5(
    segment_id UNINDEXED,
    meeting_id UNINDEXED,
    speaker_name,
    text,
    text_roman,
    skeleton,
    tokenize='unicode61 remove_diacritics 0'
);
CREATE VIRTUAL TABLE IF NOT EXISTS note_fts USING fts5(
    item_id UNINDEXED,
    meeting_id UNINDEXED,
    kind UNINDEXED,
    text,
    owner,
    tokenize='unicode61 remove_diacritics 0'
);
"""

_FTS_AVAILABLE = True


def configure(db_path: Path | str | None = None) -> None:
    global DB_PATH
    if db_path is not None:
        DB_PATH = Path(db_path)


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    try:
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.OperationalError:
        return []
    return [row["name"] for row in info]


def _has_composite_pk(conn: sqlite3.Connection, table: str) -> bool:
    try:
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.OperationalError:
        return True
    return len([row for row in info if row["pk"]]) >= 2


def _migrate_legacy_schema(conn: sqlite3.Connection) -> None:
    """Move the old upload app's tables aside and recreate the new shapes.

    The old app used `meetings` with a different column set and single-column
    primary keys on transcript tables. Raw data is not touched. Old tables are
    renamed, never deleted, so the previous app can still be inspected.
    """
    stamp = time.strftime("%Y%m%d%H%M%S")
    tables = {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    if "meetings" in tables and "meeting_code" not in _columns(conn, "meetings"):
        conn.execute(f"ALTER TABLE meetings RENAME TO meetings_legacy_{stamp}")
        tables.discard("meetings")
    if "settings" in tables and "storage_path" not in _columns(conn, "settings"):
        conn.execute(f"ALTER TABLE settings RENAME TO settings_legacy_{stamp}")
        tables.discard("settings")
    for table in ("segments", "speakers", "frames"):
        if table in tables and not _has_composite_pk(conn, table):
            conn.execute(f"DROP TABLE {table}")
            if table == "segments":
                try:
                    conn.execute("DROP TABLE IF EXISTS segment_fts")
                except sqlite3.OperationalError:
                    pass
    # The first vision shape keyed only on frame_id, which repeats across
    # meetings. Nothing has been published from it yet, so recreate it.
    if "vision" in tables and "meeting_id" not in _columns(conn, "vision"):
        conn.execute("DROP TABLE vision")
    # Additive columns introduced after the first shapes. ALTER TABLE keeps the
    # published rows; no data is rewritten.
    for table, columns in (
        ("meetings", {"bot_state": "TEXT", "leave_reason": "TEXT",
                      "agent_name": "TEXT", "source": "TEXT NOT NULL DEFAULT 'recorded'",
                      "shared_by": "TEXT", "shared_key": "TEXT",
                      "imported_from": "TEXT"}),
        ("settings", {"agent_name": "TEXT", "user_name": "TEXT",
                      "vocabulary": "TEXT",
                      "onboarded": "INTEGER NOT NULL DEFAULT 0"}),
        ("segments", {"sample_offset": "INTEGER", "sample_count": "INTEGER"}),
    ):
        if table not in tables:
            continue
        existing = set(_columns(conn, table))
        for column, kind in columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    conn.commit()


def init_db() -> None:
    global _FTS_AVAILABLE
    conn = _connect()
    try:
        _migrate_legacy_schema(conn)
        conn.executescript(SCHEMA_SQL)
        try:
            conn.executescript(FTS_SQL)
            _FTS_AVAILABLE = True
        except sqlite3.OperationalError:
            _FTS_AVAILABLE = False
        defaults = config.DEFAULT_SETTINGS
        conn.execute(
            """INSERT OR IGNORE INTO settings
               (id, agent_name, user_name, storage_path, frames_per_hour, min_frames,
                max_frames, retention_days, vision_model, notes_model, chat_enabled,
                vocabulary)
               VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                defaults["agent_name"], defaults["user_name"],
                defaults["storage_path"], defaults["frames_per_hour"],
                defaults["min_frames"], defaults["max_frames"],
                defaults["retention_days"], defaults["vision_model"],
                defaults["notes_model"], defaults["chat_enabled"],
                json.dumps(defaults["vocabulary"]),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def fts_available() -> bool:
    return _FTS_AVAILABLE


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def create_meeting(
    *,
    meeting_code: str,
    title: str | None = None,
    recording_path: str | None = None,
    status: str = "joining",
    participants: dict[str, str] | None = None,
    counts: dict[str, Any] | None = None,
    joined_at: str | None = None,
    agent_name: str | None = None,
    source: str = "recorded",
    shared_by: str | None = None,
    shared_key: str | None = None,
    imported_from: str | None = None,
    created_at: str | None = None,
) -> str:
    meeting_id = str(uuid.uuid4())
    conn = _connect()
    try:
        conn.execute(
            """INSERT INTO meetings
               (id, meeting_code, title, created_at, joined_at, recording_path,
                status, stage, pipeline_version, participants, counts, error,
                bot_state, leave_reason, agent_name, source, shared_by, shared_key,
                imported_from)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?)""",
            (
                meeting_id, meeting_code, title or meeting_code, created_at or _now_iso(),
                joined_at, recording_path, status, "p0", config.PIPELINE_VERSION,
                json.dumps(participants or {}, ensure_ascii=False),
                json.dumps(counts or {}, ensure_ascii=False),
                agent_name, source, shared_by, shared_key, imported_from,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return meeting_id


ALLOWED_MEETING_FIELDS = {
    "meeting_code", "title", "created_at", "joined_at", "ended_at", "duration_ms",
    "recording_path", "status", "stage", "pipeline_version", "participants",
    "counts", "error", "bot_state", "leave_reason", "agent_name", "source",
    "shared_by", "shared_key", "imported_from",
}


def update_meeting(meeting_id: str, **fields: Any) -> None:
    update_fields = {key: value for key, value in fields.items() if key in ALLOWED_MEETING_FIELDS}
    if not update_fields:
        return
    for key in ("participants", "counts"):
        if key in update_fields and isinstance(update_fields[key], (dict, list)):
            update_fields[key] = json.dumps(update_fields[key], ensure_ascii=False)
    assignments = ", ".join(f"{key} = ?" for key in update_fields)
    conn = _connect()
    try:
        conn.execute(f"UPDATE meetings SET {assignments} WHERE id = ?",
                     (*update_fields.values(), meeting_id))
        conn.commit()
    finally:
        conn.close()


def _decorate_meeting(meeting: dict[str, Any]) -> dict[str, Any]:
    """Decode JSON columns and derive the read-only flag from the source."""
    meeting["participants"] = _decode_json(meeting.get("participants"), {})
    meeting["counts"] = _decode_json(meeting.get("counts"), {})
    meeting["read_only"] = meeting.get("source") == "shared"
    return meeting


def get_meeting(meeting_id: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
    finally:
        conn.close()
    meeting = _row_to_dict(row)
    return _decorate_meeting(meeting) if meeting else None


def find_meeting_by_shared_key(shared_key: str) -> dict[str, Any] | None:
    if not shared_key:
        return None
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM meetings WHERE shared_key = ? LIMIT 1", (shared_key,)
        ).fetchone()
    finally:
        conn.close()
    meeting = _row_to_dict(row)
    return _decorate_meeting(meeting) if meeting else None


def find_meeting_by_code(meeting_code: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM meetings WHERE meeting_code = ? ORDER BY created_at DESC LIMIT 1",
            (meeting_code,),
        ).fetchone()
    finally:
        conn.close()
    meeting = _row_to_dict(row)
    return _decorate_meeting(meeting) if meeting else None


def find_meeting_by_recording(recording_path: str) -> dict[str, Any] | None:
    target = str(Path(recording_path).resolve())
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM meetings WHERE recording_path IS NOT NULL").fetchall()
    finally:
        conn.close()
    for row in rows:
        if str(Path(row["recording_path"]).resolve()) == target:
            return _decorate_meeting(dict(row))
    return None


def list_meetings() -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM meetings ORDER BY created_at DESC").fetchall()
        result = []
        for row in rows:
            meeting = _decorate_meeting(dict(row))
            totals = conn.execute(
                """SELECT (SELECT COUNT(*) FROM segments WHERE meeting_id = ?) AS segments,
                          (SELECT COUNT(*) FROM speakers WHERE meeting_id = ?) AS speakers,
                          (SELECT COUNT(*) FROM frames WHERE meeting_id = ? AND selected = 1) AS frames""",
                (meeting["id"], meeting["id"], meeting["id"]),
            ).fetchone()
            meeting["counts"] = {**meeting["counts"], **dict(totals)}
            result.append(meeting)
        return result
    finally:
        conn.close()


def get_speakers(meeting_id: str) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM speakers WHERE meeting_id = ? ORDER BY display_name", (meeting_id,)
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        speaker = dict(row)
        speaker["track_ids"] = _decode_json(speaker.get("track_ids"), [])
        out.append(speaker)
    return out


def replace_speakers(meeting_id: str, speakers: list[dict[str, Any]]) -> None:
    conn = _connect()
    try:
        conn.execute("DELETE FROM speakers WHERE meeting_id = ?", (meeting_id,))
        for speaker in speakers:
            conn.execute(
                """INSERT OR REPLACE INTO speakers
                   (id, meeting_id, participant_id, display_name, track_ids, is_bot, source)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    speaker["id"], meeting_id, speaker.get("participant_id"),
                    speaker.get("display_name") or "Unknown",
                    json.dumps(speaker.get("track_ids") or [], ensure_ascii=False),
                    1 if speaker.get("is_bot") else 0,
                    speaker.get("source"),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _rebuild_segment_fts(conn: sqlite3.Connection, meeting_id: str) -> None:
    if not _FTS_AVAILABLE:
        return
    conn.execute("DELETE FROM segment_fts WHERE meeting_id = ?", (meeting_id,))
    rows = conn.execute(
        """SELECT s.id, s.meeting_id, COALESCE(sp.display_name, '') AS speaker_name,
                  COALESCE(s.text, '') AS text, COALESCE(s.text_roman, '') AS text_roman,
                  COALESCE(s.skeleton, '') AS skeleton
           FROM segments s LEFT JOIN speakers sp
             ON sp.id = s.speaker_id AND sp.meeting_id = s.meeting_id
           WHERE s.meeting_id = ?""",
        (meeting_id,),
    ).fetchall()
    conn.executemany(
        """INSERT INTO segment_fts
           (segment_id, meeting_id, speaker_name, text, text_roman, skeleton)
           VALUES (?, ?, ?, ?, ?, ?)""",
        [
            (row["id"], row["meeting_id"], row["speaker_name"], row["text"],
             row["text_roman"], row["skeleton"])
            for row in rows
        ],
    )


def replace_transcript(
    meeting_id: str,
    transcript_rows: list[dict[str, Any]],
    roman_rows: list[dict[str, Any]],
    speaker_rows: list[dict[str, Any]] | None = None,
) -> int:
    roman_by_id = {row.get("segment_id"): row for row in roman_rows}
    conn = _connect()
    try:
        if speaker_rows:
            conn.execute("DELETE FROM speakers WHERE meeting_id = ?", (meeting_id,))
            for speaker in speaker_rows:
                conn.execute(
                    """INSERT OR REPLACE INTO speakers
                       (id, meeting_id, participant_id, display_name, track_ids, is_bot, source)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        speaker["id"], meeting_id, speaker.get("participant_id"),
                        speaker.get("display_name") or "Unknown",
                        json.dumps(speaker.get("track_ids") or [], ensure_ascii=False),
                        1 if speaker.get("is_bot") else 0,
                        speaker.get("source"),
                    ),
                )
        conn.execute("DELETE FROM segments WHERE meeting_id = ?", (meeting_id,))
        count = 0
        for row in transcript_rows:
            segment_id = row.get("segment_id")
            if not segment_id:
                continue
            roman = roman_by_id.get(segment_id) or {}
            source_audio = row.get("source_audio") or {}
            conn.execute(
                """INSERT OR REPLACE INTO segments
                   (id, meeting_id, speaker_id, track_id, start_ms, end_ms, lang, script,
                    text, text_roman, skeleton, speaker_source, asr, flags,
                    sample_offset, sample_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    segment_id, meeting_id, row.get("speaker_id"),
                    source_audio.get("track_id"),
                    int(row.get("start_ms") or 0), int(row.get("end_ms") or 0),
                    row.get("lang"), row.get("script"), row.get("text"),
                    roman.get("text_roman"), roman.get("skeleton"),
                    row.get("speaker_source"),
                    json.dumps(row.get("asr") or {}, ensure_ascii=False),
                    json.dumps(row.get("flags") or [], ensure_ascii=False),
                    source_audio.get("sample_offset"),
                    source_audio.get("sample_count"),
                ),
            )
            count += 1
        _rebuild_segment_fts(conn, meeting_id)
        conn.commit()
    finally:
        conn.close()
    return count


def replace_frames(
    meeting_id: str,
    candidate_rows: list[dict[str, Any]],
    selected_rows: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Persist frame candidates, marking the selected subset.

    `candidate_rows` come from frame_candidates.jsonl. Selected records carry
    the reasons, cluster id and rank from selected_frames.json.
    """
    selected_by_id = {row.get("frame_id"): row for row in (selected_rows or [])}
    conn = _connect()
    try:
        conn.execute("DELETE FROM frames WHERE meeting_id = ?", (meeting_id,))
        count = 0
        for row in candidate_rows:
            frame_id = row.get("frame_id")
            if not frame_id:
                continue
            selected = selected_by_id.get(frame_id)
            reasons = (selected or {}).get("selection_reason") or row.get("selection_reason") or []
            conn.execute(
                """INSERT OR REPLACE INTO frames
                   (id, meeting_id, seq, path, timestamp_ms, meeting_ms, width, height,
                    source, dhash, cluster_id, selected, score, reasons)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    frame_id, meeting_id, row.get("seq"), row.get("path"),
                    row.get("timestamp_ms"), row.get("meeting_ms"),
                    row.get("width"), row.get("height"), row.get("source"),
                    row.get("dhash"), (selected or {}).get("cluster_id"),
                    1 if selected else 0,
                    (selected or {}).get("score", row.get("score")),
                    json.dumps(reasons, ensure_ascii=False),
                ),
            )
            count += 1
        conn.commit()
    finally:
        conn.close()
    return {"candidates": count, "selected": len(selected_by_id)}


def get_frames(meeting_id: str, *, selected_only: bool = True) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        sql = "SELECT * FROM frames WHERE meeting_id = ?"
        params: list[Any] = [meeting_id]
        if selected_only:
            sql += " AND selected = 1"
        sql += " ORDER BY selected DESC, score DESC, meeting_ms"
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()
    for row in rows:
        row["reasons"] = _decode_json(row.get("reasons"), [])
    return rows


def find_frame(frame_id: str, meeting_id: str | None = None) -> dict[str, Any] | None:
    """Find a frame by id, optionally scoped to one meeting.

    Frame ids repeat across meetings because they are derived from the frame
    sequence. Without a meeting hint the most recent meeting wins.
    """
    conn = _connect()
    try:
        if meeting_id:
            row = conn.execute(
                "SELECT * FROM frames WHERE meeting_id = ? AND id = ?",
                (meeting_id, frame_id),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT f.* FROM frames f
                   JOIN meetings m ON m.id = f.meeting_id
                   WHERE f.id = ? ORDER BY m.created_at DESC LIMIT 1""",
                (frame_id,),
            ).fetchone()
    finally:
        conn.close()
    frame = _row_to_dict(row)
    if frame:
        frame["reasons"] = _decode_json(frame.get("reasons"), [])
    return frame


def get_frame(meeting_id: str, frame_id: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM frames WHERE meeting_id = ? AND id = ?", (meeting_id, frame_id)
        ).fetchone()
    finally:
        conn.close()
    frame = _row_to_dict(row)
    if frame:
        frame["reasons"] = _decode_json(frame.get("reasons"), [])
    return frame


def replace_vision(meeting_id: str, rows: list[dict[str, Any]]) -> int:
    """Persist one vision observation per selected frame for this meeting."""
    conn = _connect()
    try:
        conn.execute("DELETE FROM vision WHERE meeting_id = ?", (meeting_id,))
        count = 0
        for row in rows:
            frame_id = row.get("frame_id")
            if not frame_id:
                continue
            conn.execute(
                """INSERT OR REPLACE INTO vision
                   (meeting_id, frame_id, model, title, screen_type, ocr_text,
                    description, structured, confidence, latency_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    meeting_id, frame_id, row.get("model"), row.get("title"),
                    row.get("screen_type"), row.get("ocr_text"),
                    row.get("description"),
                    json.dumps(row, ensure_ascii=False),
                    row.get("confidence"), row.get("latency_ms"),
                ),
            )
            count += 1
        conn.commit()
    finally:
        conn.close()
    return count


def get_vision(meeting_id: str, frame_id: str | None = None) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        if frame_id:
            rows = conn.execute(
                "SELECT * FROM vision WHERE meeting_id = ? AND frame_id = ?",
                (meeting_id, frame_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT v.* FROM vision v
                   LEFT JOIN frames f ON f.id = v.frame_id AND f.meeting_id = v.meeting_id
                   WHERE v.meeting_id = ?
                   ORDER BY COALESCE(f.meeting_ms, 0), v.frame_id""",
                (meeting_id,),
            ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        item = dict(row)
        item["structured"] = _decode_json(item.get("structured"), {})
        out.append(item)
    return out


def note_item_id(meeting_id: str, kind: str, text: str) -> str:
    """Stable key of kind plus normalized text, scoped to the meeting.

    A re-run keeps confirmed and dismissed statuses because the id does not
    depend on ordering or on model wording other than the claim text.
    """
    normalized = re.sub(r"\s+", " ", str(text or "").strip().lower())
    digest = hashlib.sha1(
        f"{meeting_id}|{kind}|{normalized}".encode("utf-8")).hexdigest()[:20]
    return f"ni_{digest}"


def _note_items_from_notes(meeting_id: str, notes: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []

    def add(kind: str, text: str, *, owner: str | None = None,
            due: str | None = None, citations: Any = None) -> None:
        text = str(text or "").strip()
        if not text:
            return
        items.append({
            "id": note_item_id(meeting_id, kind, text),
            "kind": kind, "text": text, "owner": owner, "due": due,
            "citations": citations or [], "sort": len(items),
        })

    for section, kind in (("summary", "summary"), ("decisions", "decision"),
                          ("action_items", "action_item")):
        for claim in notes.get(section) or []:
            if not isinstance(claim, dict):
                continue
            add(kind, claim.get("text"), owner=claim.get("owner"),
                due=claim.get("due"),
                citations={"ids": claim.get("citations") or [],
                           "sources": claim.get("sources") or []})
    for topic in notes.get("topics") or []:
        if not isinstance(topic, dict):
            continue
        summary = str(topic.get("summary") or "").strip()
        text = str(topic.get("title") or "").strip()
        if summary:
            text = f"{text}: {summary}" if text else summary
        add("topic", text,
            citations={"ids": topic.get("citations") or [],
                       "sources": topic.get("sources") or []})
    for group in notes.get("screen_insights") or []:
        if not isinstance(group, dict):
            continue
        for insight in group.get("insights") or []:
            if not isinstance(insight, dict):
                continue
            add("screen_insight", insight.get("text"),
                citations={"ids": insight.get("citations") or [],
                           "sources": insight.get("sources") or []})
    # Chat bookmarks and screenshots. The time is part of the text, so two
    # bookmarks without a note never share an id.
    for highlight in notes.get("highlights") or []:
        if not isinstance(highlight, dict):
            continue
        label = "Screenshot" if highlight.get("kind") == "screenshot" else "Bookmark"
        seconds = max(0, int(highlight.get("meeting_ms") or 0) // 1000)
        text = f"{label} at {seconds // 60:02d}:{seconds % 60:02d}"
        if str(highlight.get("text") or "").strip():
            text += f": {str(highlight['text']).strip()}"
        add("highlight", text, owner=highlight.get("sender"),
            citations={"ids": highlight.get("citations") or [],
                       "sources": highlight.get("sources") or []})
    return items


def replace_notes(meeting_id: str, notes: dict[str, Any]) -> None:
    conn = _connect()
    try:
        conn.execute("DELETE FROM notes WHERE meeting_id = ?", (meeting_id,))
        conn.execute(
            """INSERT INTO notes (meeting_id, version, model, created_at, json, published)
               VALUES (?, 1, ?, ?, ?, 1)""",
            (meeting_id, notes.get("model"), _now_iso(),
             json.dumps(notes, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()


def get_notes(meeting_id: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute(
            """SELECT * FROM notes WHERE meeting_id = ? AND published = 1
               ORDER BY version DESC LIMIT 1""",
            (meeting_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    notes = dict(row)
    notes["json"] = _decode_json(notes.get("json"), {})
    return notes


def _rebuild_note_fts(conn: sqlite3.Connection, meeting_id: str) -> None:
    if not _FTS_AVAILABLE:
        return
    conn.execute("DELETE FROM note_fts WHERE meeting_id = ?", (meeting_id,))
    rows = conn.execute(
        """SELECT id, kind, text, COALESCE(owner, '') AS owner
           FROM note_items WHERE meeting_id = ? ORDER BY sort""",
        (meeting_id,),
    ).fetchall()
    conn.executemany(
        """INSERT INTO note_fts (item_id, meeting_id, kind, text, owner)
           VALUES (?, ?, ?, ?, ?)""",
        [(row["id"], meeting_id, row["kind"], row["text"], row["owner"])
         for row in rows],
    )


def replace_note_items(meeting_id: str, notes: dict[str, Any]) -> int:
    """Persist note items, preserving confirm/dismiss status across re-runs."""
    items = _note_items_from_notes(meeting_id, notes)
    conn = _connect()
    try:
        statuses = {
            row["id"]: row["status"]
            for row in conn.execute(
                "SELECT id, status FROM note_items WHERE meeting_id = ?", (meeting_id,)
            ).fetchall()
        }
        conn.execute("DELETE FROM note_items WHERE meeting_id = ?", (meeting_id,))
        for item in items:
            conn.execute(
                """INSERT OR REPLACE INTO note_items
                   (id, meeting_id, note_version, kind, text, owner, due, citations,
                    status, sort)
                   VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    item["id"], meeting_id, item["kind"], item["text"],
                    item["owner"], item["due"],
                    json.dumps(item["citations"], ensure_ascii=False),
                    statuses.get(item["id"], "pending"), item["sort"],
                ),
            )
        _rebuild_note_fts(conn, meeting_id)
        conn.commit()
    finally:
        conn.close()
    return len(items)


def get_note_items(meeting_id: str, kind: str | None = None) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        sql = "SELECT * FROM note_items WHERE meeting_id = ?"
        params: list[Any] = [meeting_id]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY sort"
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()
    for row in rows:
        row["citations"] = _decode_json(row.get("citations"), {})
    return rows


def get_note_item(item_id: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM note_items WHERE id = ?", (item_id,)).fetchone()
    finally:
        conn.close()
    item = _row_to_dict(row)
    if item:
        item["citations"] = _decode_json(item.get("citations"), {})
    return item


def apply_note_statuses(meeting_id: str, statuses: list[dict[str, Any]]) -> int:
    """Restore imported note statuses by kind plus text.

    Item ids are derived from the meeting id, so a shared meeting gets new ids
    on import. Matching on the stable kind plus text keeps a confirmed or
    dismissed state attached to the same claim.
    """
    updated = 0
    conn = _connect()
    try:
        for entry in statuses:
            status = entry.get("status")
            if status not in ("pending", "confirmed", "dismissed", "edited"):
                continue
            kind = entry.get("kind")
            text = str(entry.get("text") or "").strip()
            if not kind or not text:
                continue
            cursor = conn.execute(
                "UPDATE note_items SET status = ? WHERE meeting_id = ? AND kind = ? AND text = ?",
                (status, meeting_id, kind, text),
            )
            updated += cursor.rowcount
        conn.commit()
    finally:
        conn.close()
    return updated


def update_note_item_status(item_id: str, status: str) -> bool:
    if status not in ("pending", "confirmed", "dismissed", "edited"):
        raise ValueError(f"invalid note item status: {status}")
    conn = _connect()
    try:
        cursor = conn.execute(
            "UPDATE note_items SET status = ? WHERE id = ?", (status, item_id))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def _fts_tokens(query: str) -> list[str]:
    tokens = []
    for token in re.split(r"\s+", (query or "").strip()):
        cleaned = re.sub(r'["*:()^\-]', "", token).strip()
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _like_search(query: str, meeting_id: str | None, limit: int) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        tokens = [token for token in re.split(r"\s+", query.strip()) if token]
        if not tokens:
            return []
        conditions = " AND ".join("(s.text LIKE ? OR s.text_roman LIKE ?)" for _ in tokens)
        params: list[Any] = []
        for token in tokens:
            params.extend([f"%{token}%", f"%{token}%"])
        sql = f"""SELECT s.*, COALESCE(sp.display_name, '') AS speaker_name,
                         m.title AS meeting_title
                  FROM segments s
                  LEFT JOIN speakers sp ON sp.id = s.speaker_id AND sp.meeting_id = s.meeting_id
                  LEFT JOIN meetings m ON m.id = s.meeting_id
                  WHERE {conditions}"""
        if meeting_id:
            sql += " AND s.meeting_id = ?"
            params.append(meeting_id)
        sql += " ORDER BY s.start_ms LIMIT ?"
        params.append(limit)
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
        if rows:
            return rows
        # Skeleton fallback for spelling variants and cross-script matches.
        try:
            from .pipeline.translit import DEFAULT_TRANSLITERATOR

            skeleton = DEFAULT_TRANSLITERATOR.skeleton(query)
        except Exception:
            skeleton = ""
        # Very short skeletons (two letters) match too much, so only longer
        # keys participate in the fuzzy fallback.
        keys = [key for key in skeleton.split() if len(key) >= 3]
        if not keys:
            return []
        conditions = " AND ".join("s.skeleton LIKE ?" for _ in keys)
        sql = f"""SELECT s.*, COALESCE(sp.display_name, '') AS speaker_name,
                         m.title AS meeting_title
                  FROM segments s
                  LEFT JOIN speakers sp ON sp.id = s.speaker_id AND sp.meeting_id = s.meeting_id
                  LEFT JOIN meetings m ON m.id = s.meeting_id
                  WHERE {conditions}"""
        params = [f"%{key}%" for key in keys]
        if meeting_id:
            sql += " AND s.meeting_id = ?"
            params.append(meeting_id)
        sql += " ORDER BY s.start_ms LIMIT ?"
        params.append(limit)
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")


def search_segments(query: str, meeting_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    query = (query or "").strip()
    if not query:
        return []
    # FTS5's unicode61 tokenizer treats Devanagari combining marks as
    # separators, which makes different words share tokens. Devanagari queries
    # therefore use exact substring matching; Latin queries use FTS.
    if DEVANAGARI_RE.search(query):
        return _like_search(query, meeting_id, limit)
    tokens = _fts_tokens(query)
    if _FTS_AVAILABLE and tokens:
        match = " AND ".join(f'"{token}"' for token in tokens)
        conn = _connect()
        try:
            sql = """SELECT s.*, COALESCE(sp.display_name, '') AS speaker_name,
                            m.title AS meeting_title
                     FROM segment_fts f
                     JOIN segments s ON s.id = f.segment_id AND s.meeting_id = f.meeting_id
                     LEFT JOIN speakers sp ON sp.id = s.speaker_id AND sp.meeting_id = s.meeting_id
                     LEFT JOIN meetings m ON m.id = s.meeting_id
                     WHERE segment_fts MATCH ?"""
            params: list[Any] = [match]
            if meeting_id:
                sql += " AND s.meeting_id = ?"
                params.append(meeting_id)
            sql += " ORDER BY bm25(segment_fts) LIMIT ?"
            params.append(limit)
            rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
        except sqlite3.OperationalError:
            rows = []
        finally:
            conn.close()
        if rows:
            return rows
    return _like_search(query, meeting_id, limit)


def _snippet(row: dict[str, Any], query: str) -> tuple[str, str]:
    text = row.get("text") or ""
    roman = row.get("text_roman") or ""
    lowered = query.lower()
    if lowered and lowered in (roman or "").lower():
        matched_in = "text_roman"
    elif lowered and lowered in (text or "").lower():
        matched_in = "text"
    elif roman:
        matched_in = "text_roman"
    else:
        matched_in = "text"
    material = roman if matched_in == "text_roman" else text
    if len(material) > 280:
        index = max(0, material.lower().find(lowered)) if lowered else 0
        start = max(0, index - 100)
        material = ("..." if start else "") + material[start:start + 280] + "..."
    return material, matched_in


def search(query: str, meeting_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    rows = search_segments(query, meeting_id=meeting_id, limit=limit)
    results = []
    for row in rows:
        snippet, matched_in = _snippet(row, query.strip())
        results.append(
            {
                "segment_id": row["id"],
                "meeting_id": row["meeting_id"],
                "meeting_title": row.get("meeting_title"),
                "speaker_name": row.get("speaker_name"),
                "start_ms": row.get("start_ms"),
                "end_ms": row.get("end_ms"),
                "lang": row.get("lang"),
                "script": row.get("script"),
                "text": row.get("text"),
                "text_roman": row.get("text_roman"),
                "snippet": snippet,
                "matched_in": matched_in,
            }
        )
    return results


def list_segments(
    meeting_id: str,
    *,
    query: str | None = None,
    speaker: str | None = None,
    script: str = "both",
    offset: int = 0,
    limit: int = 100,
) -> tuple[list[dict[str, Any]], int]:
    conn = _connect()
    try:
        where = ["s.meeting_id = ?"]
        params: list[Any] = [meeting_id]
        if query:
            where.append("(s.text LIKE ? OR s.text_roman LIKE ?)")
            params.extend([f"%{query}%", f"%{query}%"])
        if speaker:
            where.append("(sp.display_name = ? OR s.speaker_id = ?)")
            params.extend([speaker, speaker])
        clause = " AND ".join(where)
        total = conn.execute(
            f"""SELECT COUNT(*) AS n FROM segments s
                LEFT JOIN speakers sp ON sp.id = s.speaker_id AND sp.meeting_id = s.meeting_id
                WHERE {clause}""",
            params,
        ).fetchone()["n"]
        rows = conn.execute(
            f"""SELECT s.*, COALESCE(sp.display_name, '') AS speaker_name
                FROM segments s
                LEFT JOIN speakers sp ON sp.id = s.speaker_id AND sp.meeting_id = s.meeting_id
                WHERE {clause}
                ORDER BY s.start_ms LIMIT ? OFFSET ?""",
            (*params, limit, offset),
        ).fetchall()
    finally:
        conn.close()
    results = []
    for row in rows:
        item = dict(row)
        if script == "original":
            item.pop("text_roman", None)
            item.pop("skeleton", None)
        elif script == "roman":
            item.pop("text", None)
            item.pop("skeleton", None)
        else:
            item.pop("skeleton", None)
        item["flags"] = _decode_json(item.get("flags"), [])
        item["asr"] = _decode_json(item.get("asr"), {})
        results.append(item)
    return results, int(total)


def meeting_summary(meeting_id: str) -> dict[str, Any] | None:
    meeting = get_meeting(meeting_id)
    if not meeting:
        return None
    meeting["speakers"] = get_speakers(meeting_id)
    conn = _connect()
    try:
        counts = conn.execute(
            """SELECT (SELECT COUNT(*) FROM segments WHERE meeting_id = ?) AS segments,
                      (SELECT COUNT(*) FROM frames WHERE meeting_id = ? AND selected = 1) AS frames,
                      (SELECT COUNT(*) FROM notes WHERE meeting_id = ? AND published = 1) AS notes""",
            (meeting_id, meeting_id, meeting_id),
        ).fetchone()
    finally:
        conn.close()
    meeting["counts"] = {**meeting.get("counts", {}), **dict(counts)}
    return meeting


def delete_meeting(meeting_id: str) -> None:
    conn = _connect()
    try:
        conn.execute("DELETE FROM segment_fts WHERE meeting_id = ?", (meeting_id,))
        conn.execute("DELETE FROM note_fts WHERE meeting_id = ?", (meeting_id,))
        conn.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))
        conn.commit()
    finally:
        conn.close()


def upsert_job(
    meeting_id: str,
    stage_name: str,
    *,
    status: str,
    error: str | None = None,
    checkpoint: dict[str, Any] | None = None,
    started_at: str | None = None,
    ended_at: str | None = None,
) -> None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT id FROM jobs WHERE meeting_id = ? AND stage = ?", (meeting_id, stage_name)
        ).fetchone()
        if row:
            conn.execute(
                """UPDATE jobs SET status = ?, error = ?, checkpoint = ?,
                   started_at = COALESCE(?, started_at),
                   ended_at = COALESCE(?, ended_at),
                   attempts = attempts + 1
                   WHERE id = ?""",
                (
                    status, error,
                    json.dumps(checkpoint or {}, ensure_ascii=False),
                    started_at, ended_at, row["id"],
                ),
            )
        else:
            conn.execute(
                """INSERT INTO jobs (id, meeting_id, stage, status, attempts, started_at,
                                     ended_at, error, checkpoint)
                   VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), meeting_id, stage_name, status, started_at,
                    ended_at, error, json.dumps(checkpoint or {}, ensure_ascii=False),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def list_jobs(meeting_id: str) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE meeting_id = ? ORDER BY started_at, stage", (meeting_id,)
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        job = dict(row)
        job["checkpoint"] = _decode_json(job.get("checkpoint"), {})
        out.append(job)
    return out


def get_settings() -> dict[str, Any]:
    init_db()
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
    finally:
        conn.close()
    settings = dict(row) if row else {}
    vocabulary = settings.get("vocabulary")
    if isinstance(vocabulary, str):
        try:
            decoded = json.loads(vocabulary)
        except (TypeError, ValueError):
            decoded = None
        settings["vocabulary"] = (
            [str(term) for term in decoded if str(term).strip()]
            if isinstance(decoded, list) else list(config.DEFAULT_SETTINGS["vocabulary"]))
    for key, value in config.DEFAULT_SETTINGS.items():
        if settings.get(key) is None:
            settings[key] = value
    return settings


SETTINGS_FIELDS = {
    "agent_name", "user_name", "storage_path", "frames_per_hour", "min_frames",
    "max_frames", "retention_days", "vision_model", "notes_model", "chat_enabled",
    "vocabulary", "onboarded",
}


def update_settings(**fields: Any) -> dict[str, Any]:
    updates = {key: value for key, value in fields.items() if key in SETTINGS_FIELDS}
    if "vocabulary" in updates:
        terms = updates["vocabulary"]
        updates["vocabulary"] = json.dumps(
            [str(term).strip() for term in terms if str(term).strip()])
    if updates:
        assignments = ", ".join(f"{key} = ?" for key in updates)
        conn = _connect()
        try:
            conn.execute(f"UPDATE settings SET {assignments} WHERE id = 1", tuple(updates.values()))
            conn.commit()
        finally:
            conn.close()
    return get_settings()


def replace_raw_events(meeting_id: str, rows: list[dict[str, Any]]) -> None:
    conn = _connect()
    try:
        conn.execute("DELETE FROM raw_events WHERE meeting_id = ?", (meeting_id,))
        conn.executemany(
            "INSERT INTO raw_events (meeting_id, ts_ms, type, payload) VALUES (?, ?, ?, ?)",
            [
                (
                    meeting_id, int(row.get("ts_ms") or 0), str(row.get("type") or ""),
                    json.dumps(row, ensure_ascii=False),
                )
                for row in rows
            ],
        )
        conn.commit()
    finally:
        conn.close()


def get_segment(meeting_id: str, segment_id: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM segments WHERE meeting_id = ? AND id = ?", (meeting_id, segment_id)
        ).fetchone()
    finally:
        conn.close()
    return _row_to_dict(row)
