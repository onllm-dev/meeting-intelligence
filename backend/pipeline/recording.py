"""Recording reader, validation and timeline math (stage P0).

The recording directory is immutable. This module only reads it and writes the
normalized manifest under <recording>/processed/. AppleDouble `._*` files and
`.DS_Store` are ignored in every directory scan and every referenced path.

Timeline rules (plan section 4.3):
  meeting_epoch_ms = meeting_joined.ts_ms when present, else the earliest track
                     start_wall_ms.
  track_epoch_ms   = min(chunk.start_wall_ms for the track)
  media_ms         = sample_offset / 16000 * 1000
  meeting_ms       = track_epoch_ms - meeting_epoch_ms + media_ms

Placement uses sample offsets, never wall clock. Wall clock is only used to map
events and frames.
"""

from __future__ import annotations

import datetime as dt
import json
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import config
from . import io

SAMPLE_RATE = config.ASR_SAMPLE_RATE

# Audio is mandatory: every meeting must have speech to transcribe. Frames are
# optional. A call with no camera on and no screen share still deserves notes,
# because notes are built from speech first; it simply has zero frames.
REQUIRED_FILES = ("meta.json", "events.jsonl", "audio/index.jsonl")
OPTIONAL_FILES = ("frames/index.jsonl",)


class RecordingError(Exception):
    """Raised when a recording cannot be read or fails hard validation."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.errors = errors or []


def parse_iso_ms(value: str | None) -> int | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp() * 1000)


@dataclass
class Chunk:
    track_id: str
    seq: int
    sample_offset: int
    samples: int
    sample_rate: int
    start_wall_ms: int
    end_wall_ms: int
    duration_ms: float
    file: str
    absolute_path: Path
    silence: bool
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class Track:
    track_id: str
    chunks: list[Chunk]
    epoch_ms: int
    recording: "Recording"

    @property
    def samples(self) -> int:
        return sum(chunk.samples for chunk in self.chunks)

    @property
    def duration_ms(self) -> float:
        return self.samples / SAMPLE_RATE * 1000.0

    @property
    def directory(self) -> Path:
        return self.recording.root / "audio" / self.track_id

    @property
    def silence_chunks(self) -> int:
        return sum(1 for chunk in self.chunks if chunk.silence)


@dataclass
class Recording:
    root: Path
    meta: dict[str, Any]
    events: list[dict[str, Any]]
    audio_index: list[dict[str, Any]]
    frames_index: list[dict[str, Any]]
    tracks: dict[str, Track]
    meeting_code: str
    meeting_epoch_ms: int
    started_at_ms: int | None
    ignored_files: int
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def state(self) -> str:
        return str(self.meta.get("state") or "")

    @property
    def processed_dir(self) -> Path:
        return config.processed_dir(self.root)

    @property
    def valid(self) -> bool:
        return not self.errors

    @property
    def participants(self) -> dict[str, str]:
        roster = dict(self.meta.get("participants") or {})
        for event in self.events:
            kind = event.get("type")
            if kind in ("participant_join", "participant_update"):
                pid = event.get("participant_id")
                name = event.get("name")
                if pid and name:
                    roster[pid] = name
        return roster


def _read_required_json(path: Path, errors: list[str]) -> Any:
    if not path.exists():
        errors.append(f"missing {path.name}")
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"cannot parse {path.name}: {exc}")
        return None


def _read_required_jsonl(path: Path, errors: list[str]) -> list[dict[str, Any]]:
    if not path.exists():
        errors.append(f"missing {path.name}")
        return []
    rows = io.read_jsonl(path)
    if not rows and path.stat().st_size > 0:
        errors.append(f"cannot parse {path.name}")
    return rows


def _count_ignored(root: Path) -> int:
    count = 0
    for dirpath, dirnames, filenames in _walk(root):
        for name in list(dirnames) + list(filenames):
            if io.is_ignored_name(name):
                count += 1
    return count


def _walk(root: Path) -> Any:
    import os

    for dirpath, dirnames, filenames in os.walk(root):
        rel = Path(dirpath).relative_to(root)
        if rel == Path("."):
            dirnames[:] = [d for d in dirnames if d != "processed"]
        else:
            dirnames[:] = [d for d in dirnames if d != "processed"]
        yield dirpath, dirnames, filenames


def _first_event_ms(events: list[dict[str, Any]], kind: str) -> int | None:
    for event in events:
        if event.get("type") == kind:
            value = event.get("ts_ms")
            if isinstance(value, (int, float)):
                return int(value)
    return None


def load_recording(root: Path | str, *, validate: bool = True) -> Recording:
    root = Path(root)
    errors: list[str] = []
    warnings: list[str] = []

    if not root.is_dir():
        raise RecordingError(f"recording directory not found: {root}", [str(root)])

    meta = _read_required_json(root / "meta.json", errors) or {}
    events = _read_required_jsonl(root / "events.jsonl", errors)
    audio_index = _read_required_jsonl(root / "audio" / "index.jsonl", errors)
    # A bot recording is written lazily: frames/index.jsonl only exists once a
    # frame has been written. Treat a missing frame index as an audio-only
    # recording instead of a validation failure.
    frames_path = root / "frames" / "index.jsonl"
    if frames_path.exists():
        frames_index = _read_required_jsonl(frames_path, errors)
    else:
        frames_index = []
        warnings.append("no frames/index.jsonl: audio-only recording, zero frames")

    meeting_code = str(meta.get("meeting_code") or "")
    if not meeting_code:
        errors.append("meta.json has no meeting_code")
    state = meta.get("state")
    if not state:
        errors.append("meta.json has no final state")

    started_at_ms = parse_iso_ms(meta.get("started_at"))
    joined_ms = _first_event_ms(events, "meeting_joined")

    chunks_by_track: dict[str, list[Chunk]] = {}
    for row in audio_index:
        track_id = str(row.get("track_id") or "")
        rel = str(row.get("file") or "")
        if not track_id or not rel:
            errors.append("audio/index.jsonl row missing track_id or file")
            continue
        if io.is_ignored_name(Path(rel).name):
            errors.append(f"ignored metadata file referenced as audio: {rel}")
            continue
        path = root / rel
        if not path.exists() or path.stat().st_size == 0:
            errors.append(f"missing or empty audio chunk: {rel}")
        chunk = Chunk(
            track_id=track_id,
            seq=int(row.get("seq") or 0),
            sample_offset=int(row.get("sample_offset") or 0),
            samples=int(row.get("samples") or 0),
            sample_rate=int(row.get("sample_rate") or SAMPLE_RATE),
            start_wall_ms=int(row.get("start_wall_ms") or 0),
            end_wall_ms=int(row.get("end_wall_ms") or 0),
            duration_ms=float(row.get("duration_ms") or 0.0),
            file=rel,
            absolute_path=path,
            silence=bool(row.get("silence")),
            raw=row,
        )
        chunks_by_track.setdefault(track_id, []).append(chunk)

    tracks: dict[str, Track] = {}
    for track_id, chunks in chunks_by_track.items():
        chunks.sort(key=lambda chunk: (chunk.seq, chunk.start_wall_ms))
        epoch = min((chunk.start_wall_ms for chunk in chunks), default=0)
        tracks[track_id] = Track(track_id=track_id, chunks=chunks, epoch_ms=epoch, recording=None)  # type: ignore[arg-type]

    if not tracks:
        errors.append("no audio tracks found")

    if joined_ms is not None:
        meeting_epoch_ms = joined_ms
    elif tracks:
        meeting_epoch_ms = min(track.epoch_ms for track in tracks.values())
    elif started_at_ms is not None:
        meeting_epoch_ms = started_at_ms
    else:
        meeting_epoch_ms = 0
        errors.append("cannot determine meeting epoch")

    recording = Recording(
        root=root,
        meta=meta,
        events=events,
        audio_index=audio_index,
        frames_index=frames_index,
        tracks=tracks,
        meeting_code=meeting_code,
        meeting_epoch_ms=meeting_epoch_ms,
        started_at_ms=started_at_ms,
        ignored_files=_count_ignored(root),
        warnings=warnings,
        errors=errors,
    )
    for track in tracks.values():
        track.recording = recording

    if validate:
        _validate_recording(recording)
    return recording


def _validate_recording(recording: Recording) -> None:
    errors = recording.errors
    warnings = recording.warnings

    for name in REQUIRED_FILES:
        if not (recording.root / name).exists():
            message = f"missing {name}"
            if message not in errors:
                errors.append(message)

    # WAV headers must be 16 kHz mono 16-bit PCM.
    for track in recording.tracks.values():
        for chunk in track.chunks:
            if not chunk.absolute_path.exists():
                continue
            try:
                with wave.open(str(chunk.absolute_path), "rb") as handle:
                    channels = handle.getnchannels()
                    width = handle.getsampwidth()
                    rate = handle.getframerate()
            except (wave.Error, OSError):
                errors.append(f"not a readable WAV: {chunk.file}")
                continue
            if rate != SAMPLE_RATE or channels != 1 or width != 2:
                errors.append(
                    f"unsupported WAV format {rate}Hz/{channels}ch/{width * 8}bit: {chunk.file}"
                )

    roster = recording.participants
    unknown_ids: set[str] = set()

    round_trip = 0
    for track in recording.tracks.values():
        rows, repaired = load_attribution(track, recording)
        if repaired:
            round_trip += 1
        for row in rows:
            pid = row.get("participant_id") or ""
            if pid and pid not in roster:
                unknown_ids.add(pid)

    for event in recording.events:
        pid = event.get("participant_id") or ""
        if pid and pid not in roster:
            unknown_ids.add(pid)
    for frame in recording.frames_index:
        pid = frame.get("participant_id") or ""
        if pid and pid not in roster:
            unknown_ids.add(pid)
    if unknown_ids:
        warnings.append(f"unresolved participant ids: {sorted(unknown_ids)}")

    # Count reconciliation. A mismatch is a warning unless the index is empty.
    counts = recording.meta.get("counts") or {}
    if counts:
        audio_chunks = counts.get("audio_chunks")
        if isinstance(audio_chunks, int) and audio_chunks != len(recording.audio_index):
            warnings.append(
                f"chunk count mismatch: index {len(recording.audio_index)} vs meta {audio_chunks}"
            )
        frames = counts.get("frames")
        if isinstance(frames, int) and frames != len(recording.frames_index):
            warnings.append(
                f"frame count mismatch: index {len(recording.frames_index)} vs meta {frames}"
            )
    if recording.ignored_files:
        warnings.append(f"ignored {recording.ignored_files} AppleDouble/metadata files")

    # Frames must point at real, non-empty JPEGs and never at AppleDouble files.
    for frame in recording.frames_index:
        rel = str(frame.get("file") or "")
        if not rel:
            errors.append("frames/index.jsonl row missing file")
            continue
        if io.is_ignored_name(Path(rel).name):
            errors.append(f"ignored metadata file referenced as frame: {rel}")
            continue
        path = recording.root / rel
        if not path.exists() or path.stat().st_size == 0:
            errors.append(f"missing or empty frame: {rel}")


def load_attribution(track: Track, recording: Recording | None = None) -> tuple[list[dict[str, Any]], bool]:
    """Read a track attribution sidecar and repair legacy repeated offsets.

    Recordings before 2026-10-29 repeat the chunk start offset for every batch
    inside a chunk. The true offset is rebuilt from the running sample count.
    The raw sidecar is never modified.
    """
    path = track.directory / "attribution.jsonl"
    rows = io.read_jsonl(path)
    if not rows:
        return [], False
    return repair_attribution_offsets(rows)


def _looks_like_repeated_offsets(rows: list[dict[str, Any]]) -> bool:
    if len(rows) < 4:
        return False
    repeats = 0
    decreases = 0
    for previous, current in zip(rows, rows[1:]):
        a = previous.get("sample_offset")
        b = current.get("sample_offset")
        if not isinstance(a, int) or not isinstance(b, int):
            continue
        if a == b:
            repeats += 1
        elif b < a:
            decreases += 1
    return repeats >= max(3, int(len(rows) * 0.05)) or decreases > 0


def repair_attribution_offsets(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    if not _looks_like_repeated_offsets(rows):
        return rows, False
    running = 0
    repaired: list[dict[str, Any]] = []
    for row in rows:
        fixed = dict(row)
        original = row.get("sample_offset")
        fixed["sample_offset_original"] = original
        fixed["sample_offset"] = running
        fixed["legacy_offsets_repaired"] = True
        count = int(row.get("sample_count") or 0)
        running += max(0, count)
        repaired.append(fixed)
    return repaired, True


def effective_batch_offset(row: dict[str, Any], fallback: int = 0) -> int:
    """Offset for a batch on the track's concatenated timeline.

    Newer recordings may carry batch_media_ms. sample_offset is authoritative;
    batch_media_ms is only used when sample_offset is absent.
    """
    value = row.get("sample_offset")
    if isinstance(value, int) and value >= 0:
        return value
    media = row.get("batch_media_ms")
    if isinstance(media, (int, float)):
        return int(round(float(media) * SAMPLE_RATE / 1000.0))
    return fallback


def track_meeting_ms(recording: Recording, track: Track, sample_offset: int) -> int:
    return int(round(track.epoch_ms - recording.meeting_epoch_ms + sample_offset / SAMPLE_RATE * 1000.0))


def event_meeting_ms(recording: Recording, event: dict[str, Any]) -> tuple[int, bool]:
    """Map an event to meeting time. Returns (meeting_ms, clamped)."""
    value = event.get("ts_ms")
    if not isinstance(value, (int, float)):
        media = event.get("media_offset_ms")
        if isinstance(media, (int, float)):
            return max(0, int(round(media))), False
        return 0, True
    meeting_ms = int(round(float(value) - recording.meeting_epoch_ms))
    if meeting_ms < 0:
        return 0, True
    if meeting_ms > 24 * 3600 * 1000:
        return meeting_ms, True
    return meeting_ms, False


def normalize_events(recording: Recording) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for event in recording.events:
        row = dict(event)
        meeting_ms, clamped = event_meeting_ms(recording, event)
        row["meeting_ms"] = meeting_ms
        if clamped:
            row["meeting_ms_clamped"] = True
        normalized.append(row)
    return normalized


def _track_attribution_stats(track: Track, recording: Recording) -> dict[str, Any]:
    rows, repaired = load_attribution(track, recording)
    attributed = 0
    attributed_ms = 0.0
    unattributed_ms = 0.0
    unattributed_audible_ms = 0.0
    gaps_ms = 0.0
    for row in rows:
        duration = float(row.get("duration_ms") or 0.0)
        pid = row.get("participant_id") or ""
        level = float(row.get("audio_level") or 0.0)
        gaps_ms += float(row.get("gap_ms") or 0.0)
        if pid:
            attributed += 1
            attributed_ms += duration
        else:
            unattributed_ms += duration
            if level > 1e-5:
                unattributed_audible_ms += duration
    duration_ms = track.duration_ms
    return {
        "samples": track.samples,
        "duration_ms": round(duration_ms, 1),
        "chunks": len(track.chunks),
        "silence_chunks": track.silence_chunks,
        "gaps_ms": round(gaps_ms, 1),
        "batches": len(rows),
        "attributed_batches": attributed,
        "attributed_ms": round(attributed_ms, 1),
        "unattributed_ms": round(unattributed_ms, 1),
        "unattributed_audible_ms": round(unattributed_audible_ms, 1),
        "speech_coverage": round(attributed_ms / duration_ms, 4) if duration_ms else 0.0,
        "legacy_offsets_repaired": repaired,
    }


def build_manifest(recording: Recording) -> dict[str, Any]:
    tracks_manifest = []
    for track in sorted(recording.tracks.values(), key=lambda item: item.track_id):
        stats = _track_attribution_stats(track, recording)
        participants = sorted(
            {
                row.get("participant_id")
                for row in load_attribution(track, recording)[0]
                if row.get("participant_id")
            }
        )
        tracks_manifest.append(
            {
                "track_id": track.track_id,
                "epoch_ms": track.epoch_ms,
                "meeting_epoch_ms": recording.meeting_epoch_ms,
                "media_start_ms": track_meeting_ms(recording, track, 0),
                "participants": participants,
                **stats,
            }
        )

    inputs: dict[str, Any] = {}
    for rel in ("meta.json", "events.jsonl", "audio/index.jsonl", "frames/index.jsonl"):
        path = recording.root / rel
        if path.exists():
            stat = path.stat()
            inputs[rel] = {
                "size": stat.st_size,
                "mtime_ms": int(stat.st_mtime * 1000),
                "sha256": io.sha256_file(path),
            }
        else:
            inputs[rel] = None

    captions = [event for event in recording.events if event.get("type") == "caption"]
    speech_starts = [event for event in recording.events if event.get("type") == "speech_start"]
    speech_stops = [event for event in recording.events if event.get("type") == "speech_stop"]

    return {
        "schema_version": 1,
        "pipeline_version": config.PIPELINE_VERSION,
        "recording_path": str(recording.root),
        "meeting_code": recording.meeting_code,
        "meeting_url": recording.meta.get("meeting_url"),
        "meeting_epoch_ms": recording.meeting_epoch_ms,
        "started_at": recording.meta.get("started_at"),
        "started_at_ms": recording.started_at_ms,
        "ended_at": recording.meta.get("ended_at"),
        "state": recording.meta.get("state"),
        "leave_reason": recording.meta.get("leave_reason"),
        "agent_name": recording.meta.get("bot_name"),
        "participants": recording.participants,
        "tracks": tracks_manifest,
        "counts": {
            "tracks": len(recording.tracks),
            "chunks": len(recording.audio_index),
            "frames": len(recording.frames_index),
            "events": len(recording.events),
            "captions": len(captions),
            "speech_starts": len(speech_starts),
            "speech_stops": len(speech_stops),
        },
        "inputs": inputs,
        "ignored_files": recording.ignored_files,
        "warnings": recording.warnings,
        "errors": recording.errors,
        "valid": not recording.errors,
    }


def ingest(root: Path | str) -> dict[str, Any]:
    """P0: read, validate and write manifest.json plus events.normalized.jsonl."""
    recording = load_recording(root)
    manifest = build_manifest(recording)
    processed = recording.processed_dir
    io.ensure_dir(processed)
    io.atomic_write_json(processed / "manifest.json", manifest)
    io.atomic_write_jsonl(processed / "events.normalized.jsonl", normalize_events(recording))
    return manifest


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Validate an Ollie recording (P0)")
    parser.add_argument("recording")
    args = parser.parse_args(argv)
    manifest = ingest(args.recording)
    print(json.dumps(
        {
            "valid": manifest["valid"],
            "meeting_code": manifest["meeting_code"],
            "tracks": manifest["counts"]["tracks"],
            "chunks": manifest["counts"]["chunks"],
            "frames": manifest["counts"]["frames"],
            "warnings": manifest["warnings"],
            "errors": manifest["errors"],
        },
        ensure_ascii=False,
        indent=1,
    ))
    return 0 if manifest["valid"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
