"""Serve raw recording media to the browser.

Audio is read from the per-track WAV chunks the bot already wrote. A transcript
segment carries a track id plus a sample offset and count, so playback reads
only the overlapping chunk region and wraps it in a fresh WAV container. No
mixed track is synthesized and no raw file is modified.

AppleDouble `._*` files and `.DS_Store` are ignored when resolving paths.
"""

from __future__ import annotations

import io as stdio
import re
import shutil
import subprocess
import wave
from pathlib import Path

from .pipeline import io

SAMPLE_RATE = 16000
_IMPORTED_SAFE_ID = re.compile(r"[^A-Za-z0-9_-]+")


def safe_recording_file(root: Path | str, relative: str | None) -> Path | None:
    """Resolve a path inside the recording directory, or None."""
    if not relative:
        return None
    root = Path(root).resolve()
    candidate = Path(relative)
    if candidate.is_absolute():
        return None
    if io.is_ignored_name(candidate.name):
        return None
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return None
    return resolved


def _wav_bytes(pcm: bytes, channels: int = 1, width: int = 2) -> bytes:
    buffer = stdio.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(pcm)
    return buffer.getvalue()


def segment_wav(
    root: Path | str,
    track_id: str | None,
    sample_offset: int | None,
    sample_count: int | None,
) -> bytes | None:
    """Return a WAV containing the segment's own track audio.

    Returns None when the track, offset or chunk files are unavailable. Partial
    audio is returned when the requested range crosses a missing chunk.
    """
    if not track_id or sample_offset is None or not sample_count:
        return None
    start = max(0, int(sample_offset))
    end = start + max(0, int(sample_count))
    if end <= start:
        return None
    root = Path(root)
    index = io.read_jsonl(root / "audio" / "index.jsonl")
    chunks = sorted(
        (row for row in index if str(row.get("track_id")) == str(track_id)),
        key=lambda row: (int(row.get("seq") or 0), int(row.get("sample_offset") or 0)),
    )
    pcm = bytearray()
    for row in chunks:
        chunk_start = int(row.get("sample_offset") or 0)
        chunk_samples = int(row.get("samples") or 0)
        if chunk_samples <= 0:
            continue
        chunk_end = chunk_start + chunk_samples
        if chunk_end <= start or chunk_start >= end:
            continue
        path = safe_recording_file(root, row.get("file"))
        if path is None or not path.is_file():
            continue
        try:
            with wave.open(str(path), "rb") as handle:
                if handle.getnchannels() != 1 or handle.getsampwidth() != 2:
                    continue
                frames = handle.readframes(handle.getnframes())
        except (wave.Error, OSError):
            continue
        local_start = max(0, start - chunk_start)
        local_end = min(chunk_samples, end - chunk_start)
        pcm += frames[local_start * 2:local_end * 2]
    if not pcm:
        return None
    return _wav_bytes(bytes(pcm))


def imported_segment_audio(root: Path | str, segment_id: str) -> bytes | None:
    """Slice a segment out of an imported meeting's mixed Opus track.

    The `.mtg` time map names the start and end in the mixed track. ffmpeg
    extracts that window to a mono 16 kHz WAV, which is cached next to the
    imported artifacts. The raw mixed file is never modified.
    """
    root = Path(root)
    safe_id = _IMPORTED_SAFE_ID.sub("_", str(segment_id or ""))
    if not safe_id:
        return None
    audio_map = io.read_json(root / "audio_map.json", default=None) or {}
    entry = (audio_map.get("segments") or {}).get(segment_id)
    if not isinstance(entry, dict):
        return None
    audio_path = root / str(audio_map.get("audio") or "audio.opus")
    if not audio_path.is_file():
        return None
    cache = root / "segments" / f"{safe_id}.wav"
    if cache.is_file() and cache.stat().st_size > 0:
        try:
            return cache.read_bytes()
        except OSError:
            return None
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        start_s = max(0.0, float(entry.get("start_ms") or 0) / 1000.0)
        end_s = max(start_s, float(entry.get("end_ms") or 0) / 1000.0)
    except (TypeError, ValueError):
        return None
    duration_s = max(0.05, end_s - start_s)
    result = subprocess.run(
        [
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-ss", f"{start_s:.3f}", "-t", f"{duration_s:.3f}",
            "-i", str(audio_path),
            "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "wav", "pipe:1",
        ],
        capture_output=True,
    )
    if result.returncode != 0 or not result.stdout:
        return None
    cache.parent.mkdir(parents=True, exist_ok=True)
    try:
        io.atomic_write_bytes(cache, result.stdout)
    except OSError:
        pass
    return result.stdout
