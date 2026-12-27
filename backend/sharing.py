"""Meeting sharing through a password-protected `.mtg` file.

A `.mtg` file is a compact, encrypted archive of one published meeting. The
recipient gets the notes (with item statuses), the transcript in both scripts,
the selected frames and one mixed Opus audio track with a time map, so a
transcript line still plays the right moment.

Container layout:

    b"MTG1" | version u16 | kdf u8 | log2_n u8 | r u32 | p u32
            | salt 32 | nonce 12 | AES-256-GCM ciphertext

The header is authenticated as associated data. The plaintext is a ZIP built
with deflate containing:

    manifest.json      format version, metadata and SHA-256 of every member
    meeting.json       meeting row fields for the UI
    notes.json         published notes plus note items and statuses
    transcript.jsonl   segments with both scripts
    transcript.vtt     human-readable captions
    frames/*.webp      selected frames, quality 75
    frames.json        frame rows with vision metadata
    audio.opus         one mono Opus track
    audio_map.json     segment id to start and end in the mixed track

Imported meetings are written under `config.IMPORTED_DIR`, never on the raw
recording drive. They are read-only: the API refuses reprocessing, note status
changes and re-sharing.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import wave
import zipfile
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import config, store
from .pipeline import io as pipeline_io
from .pipeline import runner

MAGIC = b"MTG1"
FORMAT_VERSION = 1
KDF_SCRYPT = 1
LOG2_N = 15
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 32
NONCE_BYTES = 12
KEY_BYTES = 32
AUDIO_SAMPLE_RATE = 16000
OPUS_BITRATE = "16k"

# magic, version, kdf, log2_n, r, p, salt, nonce
HEADER = struct.Struct(">4sHBBII32s12s")
HEADER_SIZE = HEADER.size

# ".mtg" container media type. It is a private binary format, so it is served
# as a generic download.
MEDIA_TYPE = "application/vnd.meeting-intelligence.mtg"


class SharingError(Exception):
    """A sharing failure with an API error code and HTTP status."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ------------------------------------------------------------------ crypto
def _derive_key(password: str, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=1 << log2_n,
        r=r,
        p=p,
        dklen=KEY_BYTES,
        maxmem=128 * 1024 * 1024,
    )


def build_container(zip_bytes: bytes, password: str) -> bytes:
    """Encrypt a ZIP payload into a `.mtg` byte string."""
    if not password:
        raise SharingError("password_required", "A password is required.", 400)
    salt = os.urandom(SALT_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    header = HEADER.pack(
        MAGIC, FORMAT_VERSION, KDF_SCRYPT, LOG2_N, SCRYPT_R, SCRYPT_P, salt, nonce
    )
    key = _derive_key(password, salt, LOG2_N, SCRYPT_R, SCRYPT_P)
    ciphertext = AESGCM(key).encrypt(nonce, zip_bytes, header)
    return header + ciphertext


def _parse_header(data: bytes) -> tuple[dict[str, Any], bytes]:
    if len(data) < HEADER_SIZE:
        raise SharingError("invalid_file", "This is not a Meeting Intelligence .mtg file.", 400)
    fields = HEADER.unpack_from(data)
    magic, version, kdf, log2_n, r, p, salt, nonce = fields
    if magic != MAGIC:
        raise SharingError("invalid_file", "This is not a Meeting Intelligence .mtg file.", 400)
    if version != FORMAT_VERSION:
        raise SharingError(
            "unsupported_version",
            f"This .mtg file uses format version {version}; this app supports version {FORMAT_VERSION}.",
            400,
        )
    if kdf != KDF_SCRYPT:
        raise SharingError("unsupported_version", "Unsupported key derivation in this file.", 400)
    if log2_n < 10 or log2_n > 20 or r < 1 or p < 1:
        raise SharingError("invalid_file", "The .mtg header has invalid key parameters.", 400)
    header = data[:HEADER_SIZE]
    return {
        "version": version,
        "log2_n": log2_n,
        "r": r,
        "p": p,
        "salt": salt,
        "nonce": nonce,
    }, header


def open_container(data: bytes, password: str) -> bytes:
    """Authenticate and decrypt a `.mtg` byte string."""
    if not password:
        raise SharingError("password_required", "A password is required.", 400)
    header_fields, header = _parse_header(data)
    key = _derive_key(
        password, header_fields["salt"], header_fields["log2_n"],
        header_fields["r"], header_fields["p"],
    )
    try:
        return AESGCM(key).decrypt(
            header_fields["nonce"], data[HEADER_SIZE:], header)
    except InvalidTag:
        raise SharingError(
            "wrong_password",
            "The password is wrong, or the file was damaged. Nothing was imported.",
            400,
        ) from None


# ------------------------------------------------------------------ helpers
def _now_iso() -> str:
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


def _jsonl_bytes(rows: list[dict[str, Any]]) -> bytes:
    payload = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
    return (payload + "\n" if payload else "").encode("utf-8")


def _ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def cleanup_export(path: Path) -> None:
    """Remove a temporary export file after the response is sent."""
    try:
        Path(path).unlink()
    except OSError:
        pass


def _sanitize_filename(title: str) -> str:
    text = re.sub(r"[^A-Za-z0-9 _-]+", "", title or "meeting")
    text = re.sub(r"\s+", "-", text.strip().lower())
    text = text.strip("-")
    return (text or "meeting")[:80]


def export_filename(meeting: dict[str, Any]) -> str:
    date = str(meeting.get("joined_at") or meeting.get("created_at") or "")[:10]
    title = _sanitize_filename(str(meeting.get("title") or meeting.get("meeting_code") or "meeting"))
    return f"{date or 'undated'}-{title}.mtg"


def _sharer_name() -> str:
    settings = store.get_settings()
    name = str(settings.get("user_name") or "").strip()
    if not name:
        raise SharingError(
            "sharer_name_required",
            "Set your name in Settings before sharing a meeting.",
            400,
        )
    return name


# ------------------------------------------------------- export artifacts
def _meeting_epochs(root: Path, index_rows: list[dict[str, Any]]) -> tuple[int, dict[str, int]]:
    """Return (meeting epoch ms, track epoch ms) from alignment or the index."""
    alignment = pipeline_io.read_json(config.processed_dir(root) / "alignment.json", default=None)
    meeting_epoch = None
    track_epochs: dict[str, int] = {}
    if isinstance(alignment, dict):
        value = alignment.get("meeting_epoch_ms")
        if isinstance(value, (int, float)):
            meeting_epoch = int(value)
        for track in alignment.get("tracks") or []:
            track_id = str(track.get("track_id") or "")
            epoch = track.get("epoch_ms")
            if track_id and isinstance(epoch, (int, float)):
                track_epochs[track_id] = int(epoch)
    for row in index_rows:
        track_id = str(row.get("track_id") or "")
        start = row.get("start_wall_ms")
        if track_id and isinstance(start, (int, float)):
            track_epochs.setdefault(track_id, int(start))
    if meeting_epoch is None and track_epochs:
        meeting_epoch = min(track_epochs.values())
    return int(meeting_epoch or 0), track_epochs


def _write_silence(handle: wave.Wave_write, samples: int) -> None:
    remaining = max(0, int(samples))
    block = b"\x00" * (AUDIO_SAMPLE_RATE * 2)  # one second of 16-bit mono
    while remaining > 0:
        take = min(remaining, AUDIO_SAMPLE_RATE)
        handle.writeframes(block[: take * 2])
        remaining -= take


def _build_track_wav(
    root: Path,
    index_rows: list[dict[str, Any]],
    track_id: str,
    offset_samples: int,
    out_path: Path,
) -> bool:
    from . import media

    chunks = sorted(
        (row for row in index_rows if str(row.get("track_id")) == track_id),
        key=lambda row: (int(row.get("seq") or 0), int(row.get("sample_offset") or 0)),
    )
    wrote = False
    with wave.open(str(out_path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(AUDIO_SAMPLE_RATE)
        cursor = int(offset_samples)
        _write_silence(handle, cursor)
        for row in chunks:
            chunk_samples = int(row.get("samples") or 0)
            if chunk_samples <= 0:
                continue
            path = None
            relative = row.get("file")
            if relative:
                path = media.safe_recording_file(root, relative)
            if path is None or not path.is_file():
                continue
            try:
                with wave.open(str(path), "rb") as source:
                    if source.getnchannels() != 1 or source.getsampwidth() != 2:
                        continue
                    frames = source.readframes(source.getnframes())
            except (wave.Error, OSError):
                continue
            target = int(offset_samples) + int(row.get("sample_offset") or 0)
            if target < cursor:
                skip = cursor - target
                if skip * 2 >= len(frames):
                    continue
                frames = frames[skip * 2:]
                target = cursor
            if target > cursor:
                _write_silence(handle, target - cursor)
            handle.writeframes(frames)
            cursor = target + len(frames) // 2
            wrote = True
    return wrote


def _mix_audio(root: Path, index_rows: list[dict[str, Any]], out_path: Path) -> None:
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        raise SharingError(
            "ffmpeg_unavailable",
            "ffmpeg is required to build the shared audio track.",
            500,
        )
    meeting_epoch, track_epochs = _meeting_epochs(root, index_rows)
    track_ids = sorted({str(row.get("track_id")) for row in index_rows
                        if row.get("track_id")})
    if not track_ids:
        raise SharingError("export_unavailable", "This meeting has no audio to share.", 409)

    with tempfile.TemporaryDirectory(prefix="ollie-mix-") as tmp:
        track_paths: list[Path] = []
        for track_id in track_ids:
            offset_ms = max(0, track_epochs.get(track_id, meeting_epoch) - meeting_epoch)
            path = Path(tmp) / f"{track_id}.wav"
            if _build_track_wav(
                root, index_rows, track_id, round(offset_ms * AUDIO_SAMPLE_RATE / 1000), path
            ):
                track_paths.append(path)
        if not track_paths:
            raise SharingError("export_unavailable", "This meeting has no usable audio.", 409)

        command = [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error"]
        for path in track_paths:
            command += ["-i", str(path)]
        if len(track_paths) == 1:
            filter_graph = None
        else:
            inputs = "".join(f"[{index}:a]" for index in range(len(track_paths)))
            filter_graph = (
                f"{inputs}amix=inputs={len(track_paths)}:duration=longest:"
                "normalize=0,alimiter=limit=0.95[a]"
            )
            command += ["-filter_complex", filter_graph, "-map", "[a]"]
        command += [
            "-ac", "1", "-ar", str(AUDIO_SAMPLE_RATE),
            "-c:a", "libopus", "-b:a", OPUS_BITRATE, "-application", "voip",
            "-vbr", "on", "-f", "opus", str(out_path),
        ]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            raise SharingError(
                "audio_mix_failed",
                f"Could not mix the meeting audio: {(result.stderr or 'ffmpeg failed')[-300:]}",
                500,
            )


def _frames_webp(root: Path, selected: list[dict[str, Any]],
                 candidates: dict[str, dict[str, Any]]) -> tuple[dict[str, bytes], list[dict[str, Any]]]:
    from PIL import Image

    from . import media

    member_bytes: dict[str, bytes] = {}
    rows: list[dict[str, Any]] = []
    for selected_row in selected:
        frame_id = selected_row.get("frame_id")
        if not frame_id:
            continue
        candidate = candidates.get(frame_id) or {}
        raw_path = media.safe_recording_file(root, selected_row.get("path") or candidate.get("path"))
        if raw_path is None or not raw_path.is_file():
            continue
        try:
            with Image.open(raw_path) as image:
                converted = image.convert("RGB")
                buffer = io.BytesIO()
                converted.save(buffer, format="WEBP", quality=75, method=4)
                width, height = converted.size
        except Exception:
            continue
        member_name = f"frames/{frame_id}.webp"
        member_bytes[member_name] = buffer.getvalue()
        vision = selected_row.get("vision") or {}
        rows.append({
            "frame_id": frame_id,
            "seq": candidate.get("seq", selected_row.get("seq")),
            "meeting_ms": candidate.get("meeting_ms", selected_row.get("meeting_ms")),
            "timestamp_ms": candidate.get("timestamp_ms", selected_row.get("timestamp_ms")),
            "path": member_name,
            "width": candidate.get("width") or width,
            "height": candidate.get("height") or height,
            "source": candidate.get("source") or selected_row.get("source"),
            "dhash": candidate.get("dhash", selected_row.get("dhash")),
            "score": selected_row.get("score", candidate.get("score")),
            "selection_reason": selected_row.get("selection_reason")
            or candidate.get("selection_reason") or [],
            "cluster_id": selected_row.get("cluster_id"),
            "rank": selected_row.get("rank"),
            "vision": vision or None,
        })
    return member_bytes, rows


def _vtt_timestamp(ms: int | float) -> str:
    total = max(0, int(ms))
    hours, rest = divmod(total, 3600 * 1000)
    minutes, rest = divmod(rest, 60 * 1000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _transcript_vtt(rows: list[dict[str, Any]]) -> str:
    lines = ["WEBVTT", ""]
    for index, row in enumerate(rows, start=1):
        start = int(row.get("start_ms") or 0)
        end = max(start, int(row.get("end_ms") or start))
        text = str(row.get("text") or "").replace("\n", " ").strip()
        if not text:
            continue
        speaker = str(row.get("speaker_name") or "").strip()
        cue = f"{speaker}: {text}" if speaker else text
        lines += [str(index), f"{_vtt_timestamp(start)} --> {_vtt_timestamp(end)}", cue, ""]
    return "\n".join(lines)


def _build_zip(meeting: dict[str, Any], root: Path, sharer: str) -> tuple[bytes, dict[str, Any]]:
    processed = config.processed_dir(root)
    transcript = pipeline_io.read_jsonl(processed / "transcript.jsonl")
    roman = {row.get("segment_id"): row
             for row in pipeline_io.read_jsonl(processed / "transcript_roman.jsonl")}
    transcript_rows = []
    for row in transcript:
        entry = dict(row)
        roman_row = roman.get(row.get("segment_id")) or {}
        entry["text_roman"] = roman_row.get("text_roman")
        entry["skeleton"] = roman_row.get("skeleton")
        transcript_rows.append(entry)

    published = store.get_notes(meeting["id"]) or {}
    notes_json = published.get("json") or {}
    note_items = []
    for item in store.get_note_items(meeting["id"]):
        note_items.append({
            "kind": item.get("kind"),
            "text": item.get("text"),
            "owner": item.get("owner"),
            "due": item.get("due"),
            "citations": item.get("citations") or {},
            "status": item.get("status") or "pending",
            "sort": item.get("sort"),
        })

    selected_payload = pipeline_io.read_json(processed / "selected_frames.json", default=None) or {}
    candidates = {
        row.get("frame_id"): row
        for row in pipeline_io.read_jsonl(processed / "frame_candidates.jsonl")
    }
    vision_by_frame = {
        row.get("frame_id"): row
        for row in pipeline_io.read_jsonl(processed / "vision.jsonl")
    }
    selected = []
    for row in selected_payload.get("frames") or []:
        entry = dict(row)
        entry["vision"] = vision_by_frame.get(row.get("frame_id"))
        selected.append(entry)
    frame_members, frame_rows = _frames_webp(root, selected, candidates)

    index_rows = pipeline_io.read_jsonl(root / "audio" / "index.jsonl")
    with tempfile.TemporaryDirectory(prefix="ollie-export-") as tmp:
        audio_path = Path(tmp) / "audio.opus"
        _mix_audio(root, index_rows, audio_path)
        audio_bytes = audio_path.read_bytes()

    audio_map = {
        "version": 1,
        "audio": "audio.opus",
        "sample_rate": AUDIO_SAMPLE_RATE,
        "segments": {
            row.get("segment_id"): {
                "start_ms": int(row.get("start_ms") or 0),
                "end_ms": max(int(row.get("start_ms") or 0), int(row.get("end_ms") or 0)),
            }
            for row in transcript_rows
            if row.get("segment_id")
        },
    }

    meeting_payload = {
        key: meeting.get(key)
        for key in (
            "id", "meeting_code", "title", "created_at", "joined_at", "ended_at",
            "duration_ms", "pipeline_version", "agent_name",
        )
    }
    if not meeting_payload.get("duration_ms"):
        meeting_payload["duration_ms"] = max(
            (int(row.get("end_ms") or 0) for row in transcript_rows), default=0) or None
    meeting_payload["participants"] = meeting.get("participants") or {}
    meeting_payload["counts"] = meeting.get("counts") or {}

    members: dict[str, bytes] = {
        "meeting.json": _json_bytes(meeting_payload),
        "notes.json": _json_bytes({
            "meeting_id": meeting["id"],
            "notes": notes_json,
            "items": note_items,
        }),
        "transcript.jsonl": _jsonl_bytes(transcript_rows),
        "transcript.vtt": _transcript_vtt(transcript_rows).encode("utf-8"),
        "frames.json": _json_bytes({"frames": frame_rows}),
        "audio.opus": audio_bytes,
        "audio_map.json": _json_bytes(audio_map),
    }
    members.update(frame_members)

    manifest = {
        "format_version": {"major": FORMAT_VERSION, "minor": 0},
        "app_version": config.PIPELINE_VERSION,
        "title": meeting.get("title"),
        "meeting_code": meeting.get("meeting_code"),
        "date": meeting.get("joined_at") or meeting.get("created_at"),
        "duration_ms": meeting_payload.get("duration_ms"),
        "shared_by": sharer,
        "created_at": _now_iso(),
        "members": sorted(members),
        "checksums": {name: _sha256(payload) for name, payload in members.items()},
    }

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.writestr("manifest.json", _json_bytes(manifest))
        for name, payload in members.items():
            archive.writestr(name, payload)
    return buffer.getvalue(), manifest


def export_meeting(meeting_id: str, password: str) -> tuple[Path, str]:
    """Build the `.mtg` file and return its temp path and download name."""
    if not password or not password.strip():
        raise SharingError("password_required", "A password is required to share a meeting.", 400)
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        raise SharingError("not_found", "meeting not found", 404)
    if meeting.get("source") == "shared":
        raise SharingError("read_only", "A shared meeting cannot be shared again.", 403)
    root = Path(meeting.get("recording_path") or "")
    if not meeting.get("recording_path") or not root.is_dir():
        raise SharingError("export_unavailable", "This meeting has no recording to share.", 409)
    if not (config.processed_dir(root) / "transcript.jsonl").is_file():
        raise SharingError(
            "export_unavailable",
            "This meeting has no published transcript yet. Process it before sharing.",
            409,
        )
    sharer = _sharer_name()
    zip_bytes, _manifest = _build_zip(meeting, root, sharer)
    container = build_container(zip_bytes, password)

    tmp_dir = Path(tempfile.mkdtemp(prefix="ollie-share-"))
    out_path = tmp_dir / export_filename(meeting)
    out_path.write_bytes(container)
    return out_path, out_path.name


# ------------------------------------------------------------------ import
def _validate_members(archive: zipfile.ZipFile, manifest: dict[str, Any]) -> None:
    names = {name for name in archive.namelist() if not name.endswith("/")}
    for name in names:
        if name.startswith("/") or ".." in Path(name).parts or "\\" in name:
            raise SharingError("invalid_file", "This .mtg file contains an unsafe path.", 400)
    checksums = manifest.get("checksums") or {}
    if not isinstance(checksums, dict) or not checksums:
        raise SharingError("invalid_file", "This .mtg file has no member checksums.", 400)
    payload_names = names - {"manifest.json"}
    missing = payload_names - set(checksums)
    if missing:
        raise SharingError(
            "checksum_mismatch",
            "This .mtg file is missing checksums for some members. Nothing was imported.",
            400,
        )
    for name, expected in checksums.items():
        if name not in names:
            raise SharingError(
                "checksum_mismatch",
                f"A checked file is missing from the .mtg archive: {name}",
                400,
            )
        if _sha256(archive.read(name)) != expected:
            raise SharingError(
                "checksum_mismatch",
                f"Checksum verification failed for {name}. The file was changed or damaged.",
                400,
            )


def _format_major(value: Any) -> int | None:
    if isinstance(value, dict):
        value = value.get("major")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _read_zip_payload(data: bytes, password: str) -> dict[str, bytes]:
    plaintext = open_container(data, password)
    try:
        archive = zipfile.ZipFile(io.BytesIO(plaintext))
    except zipfile.BadZipFile:
        raise SharingError(
            "invalid_file", "The .mtg archive is not a readable archive.", 400) from None
    with archive:
        try:
            manifest = json.loads(archive.read("manifest.json"))
        except (KeyError, json.JSONDecodeError):
            raise SharingError(
                "invalid_file", "The .mtg manifest is missing or unreadable.", 400) from None
        if not isinstance(manifest, dict):
            raise SharingError("invalid_file", "The .mtg manifest is invalid.", 400)
        major = _format_major(manifest.get("format_version"))
        if major != FORMAT_VERSION:
            raise SharingError(
                "unsupported_version",
                f"This .mtg file uses format version {major}; this app supports version {FORMAT_VERSION}.",
                400,
            )
        _validate_members(archive, manifest)
        members = {name: archive.read(name) for name in archive.namelist()
                   if not name.endswith("/")}
    members["manifest.json"] = json.dumps(manifest).encode("utf-8")
    members["__manifest__"] = manifest  # type: ignore[assignment]
    return members


def _decode_json_member(members: dict[str, Any], name: str) -> Any:
    payload = members.get(name)
    if payload is None:
        raise SharingError("invalid_file", f"The .mtg archive is missing {name}.", 400)
    if isinstance(payload, dict):
        return payload
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SharingError("invalid_file", f"The .mtg archive has an unreadable {name}.", 400) from None


def _decode_jsonl_member(members: dict[str, Any], name: str) -> list[dict[str, Any]]:
    payload = members.get(name)
    if payload is None:
        raise SharingError("invalid_file", f"The .mtg archive is missing {name}.", 400)
    rows = []
    for line in payload.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            raise SharingError("invalid_file", f"The .mtg archive has an invalid {name}.", 400) from None
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _within_imported(path: Path) -> bool:
    try:
        path.resolve().relative_to(config.IMPORTED_DIR.resolve())
        return True
    except ValueError:
        return False


def remove_imported_meeting(meeting: dict[str, Any]) -> None:
    path = meeting.get("recording_path")
    if not path:
        return
    candidate = Path(path)
    if _within_imported(candidate) and candidate.is_dir():
        shutil.rmtree(candidate, ignore_errors=True)


def _write_imported_artifacts(
    meeting_dir: Path,
    meeting_payload: dict[str, Any],
    notes_payload: dict[str, Any],
    transcript_rows: list[dict[str, Any]],
    frames_payload: dict[str, Any],
    members: dict[str, Any],
) -> None:
    processed = config.processed_dir(meeting_dir)
    processed.mkdir(parents=True, exist_ok=True)

    pipeline_io.atomic_write_json(meeting_dir / "meta.json", {
        "bot_name": meeting_payload.get("agent_name"),
        "meeting_code": meeting_payload.get("meeting_code"),
        "participants": meeting_payload.get("participants") or {},
        "started_at": meeting_payload.get("joined_at"),
    })

    audio_map = _decode_json_member(members, "audio_map.json")
    pipeline_io.atomic_write_json(meeting_dir / "audio_map.json", audio_map)
    audio = members.get("audio.opus")
    if audio:
        pipeline_io.atomic_write_bytes(meeting_dir / "audio.opus", audio)

    for name, payload in members.items():
        if name.startswith("frames/") and isinstance(payload, bytes):
            pipeline_io.atomic_write_bytes(meeting_dir / name, payload)
    pipeline_io.atomic_write_json(meeting_dir / "frames.json", frames_payload)

    pipeline_io.atomic_write_bytes(
        processed / "transcript.jsonl", _jsonl_bytes(transcript_rows))
    pipeline_io.atomic_write_bytes(
        processed / "transcript_roman.jsonl",
        _jsonl_bytes([
            {
                "segment_id": row.get("segment_id"),
                "text_roman": row.get("text_roman"),
                "skeleton": row.get("skeleton"),
            }
            for row in transcript_rows
        ]),
    )

    frames = frames_payload.get("frames") or []
    pipeline_io.atomic_write_bytes(
        processed / "frame_candidates.jsonl",
        _jsonl_bytes([
            {
                "frame_id": frame.get("frame_id"),
                "seq": frame.get("seq"),
                "meeting_ms": frame.get("meeting_ms"),
                "timestamp_ms": frame.get("timestamp_ms"),
                "path": frame.get("path"),
                "width": frame.get("width"),
                "height": frame.get("height"),
                "source": frame.get("source"),
                "dhash": frame.get("dhash"),
                "score": frame.get("score"),
                "selection_reason": frame.get("selection_reason") or [],
                "selected": True,
            }
            for frame in frames
        ]),
    )
    pipeline_io.atomic_write_json(processed / "selected_frames.json", {
        "frames": [
            {
                "frame_id": frame.get("frame_id"),
                "seq": frame.get("seq"),
                "meeting_ms": frame.get("meeting_ms"),
                "timestamp_ms": frame.get("timestamp_ms"),
                "path": frame.get("path"),
                "score": frame.get("score"),
                "selection_reason": frame.get("selection_reason") or [],
                "cluster_id": frame.get("cluster_id"),
                "rank": frame.get("rank"),
            }
            for frame in frames
        ],
    })
    pipeline_io.atomic_write_bytes(
        processed / "vision.jsonl",
        _jsonl_bytes([
            {**(frame.get("vision") or {}), "frame_id": frame.get("frame_id")}
            for frame in frames if frame.get("vision")
        ]),
    )
    pipeline_io.atomic_write_json(
        processed / "notes.validated.json", notes_payload.get("notes") or {})

    speaker_rows: dict[str, dict[str, Any]] = {}
    for row in transcript_rows:
        speaker_id = row.get("speaker_id") or row.get("speaker_name")
        if not speaker_id or speaker_id in speaker_rows:
            continue
        speaker_rows[speaker_id] = {
            "segment_id": row.get("segment_id"),
            "track_id": (row.get("source_audio") or {}).get("track_id"),
            "speaker_id": speaker_id,
            "speaker_name": row.get("speaker_name") or "Unknown",
            "speaker_source": "shared",
            "participant_id": None,
        }
    pipeline_io.atomic_write_bytes(
        processed / "segments_speaker.jsonl", _jsonl_bytes(list(speaker_rows.values())))


def import_mtg(data: bytes, password: str, *, replace: bool = False) -> dict[str, Any]:
    """Import a `.mtg` file. Returns the new meeting id and duplicate info."""
    if not password or not password.strip():
        raise SharingError("password_required", "Enter the password that came with the file.", 400)
    members = _read_zip_payload(data, password)
    manifest = members.get("__manifest__") or {}
    if not isinstance(manifest, dict):
        manifest = {}

    payload = _decode_json_member(members, "meeting.json")
    if not isinstance(payload, dict) or not payload.get("id"):
        raise SharingError("invalid_file", "The .mtg archive has no meeting record.", 400)
    notes_payload = _decode_json_member(members, "notes.json")
    if not isinstance(notes_payload, dict):
        notes_payload = {}
    transcript_rows = _decode_jsonl_member(members, "transcript.jsonl")
    frames_payload = _decode_json_member(members, "frames.json")
    if not isinstance(frames_payload, dict):
        frames_payload = {"frames": []}

    shared_by = str(manifest.get("shared_by") or "").strip()
    if not shared_by:
        raise SharingError("invalid_file", "The .mtg manifest does not name the sharer.", 400)
    original_id = str(payload.get("id"))
    shared_key = f"{original_id}|{shared_by}"

    existing = store.find_meeting_by_shared_key(shared_key)
    if existing and not replace:
        raise SharingError(
            "already_imported",
            "This meeting was already imported. Choose replace to overwrite the copy.",
            409,
        )
    if existing:
        remove_imported_meeting(existing)
        store.delete_meeting(existing["id"])

    config.IMPORTED_DIR.mkdir(parents=True, exist_ok=True)
    meeting_id = store.create_meeting(
        meeting_code=str(payload.get("meeting_code") or ""),
        title=payload.get("title"),
        status="processing",
        participants=payload.get("participants") or {},
        counts=payload.get("counts") or {},
        joined_at=payload.get("joined_at"),
        agent_name=payload.get("agent_name"),
        source="shared",
        shared_by=shared_by,
        shared_key=shared_key,
        imported_from=original_id,
        created_at=payload.get("created_at"),
    )
    meeting_dir = config.IMPORTED_DIR / meeting_id
    try:
        meeting_dir.mkdir(parents=True, exist_ok=False)
        store.update_meeting(
            meeting_id,
            recording_path=str(meeting_dir),
            duration_ms=payload.get("duration_ms"),
            ended_at=payload.get("ended_at"),
            pipeline_version=payload.get("pipeline_version"),
        )
        _write_imported_artifacts(
            meeting_dir, payload, notes_payload, transcript_rows, frames_payload, members)
        runner.publish_artifacts(meeting_id, meeting_dir)
        statuses = notes_payload.get("items") or []
        if isinstance(statuses, list):
            store.apply_note_statuses(meeting_id, statuses)
        store.update_meeting(meeting_id, stage="p9", status="ready", error=None)
    except SharingError:
        store.delete_meeting(meeting_id)
        shutil.rmtree(meeting_dir, ignore_errors=True)
        raise
    except Exception:
        store.delete_meeting(meeting_id)
        shutil.rmtree(meeting_dir, ignore_errors=True)
        raise
    return {
        "meeting_id": meeting_id,
        "replaced": bool(existing),
        "shared_by": shared_by,
        "original_meeting_id": original_id,
    }
