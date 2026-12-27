"""PCM helpers. Tracks are concatenated in seq order, never by wall clock."""

from __future__ import annotations

import wave
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:  # pragma: no cover
    from .recording import Recording, Track

SAMPLE_RATE = 16000


def read_wav_mono16(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    if channels != 1 or width != 2 or rate != SAMPLE_RATE:
        raise ValueError(f"unsupported WAV format {rate}Hz/{channels}ch/{width * 8}bit: {path}")
    return (np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0).copy()


def track_audio(recording: "Recording", track: "Track") -> np.ndarray:
    parts: list[np.ndarray] = []
    for chunk in sorted(track.chunks, key=lambda item: (item.seq, item.sample_offset)):
        parts.append(read_wav_mono16(chunk.absolute_path))
    if not parts:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(parts)


def slice_audio(audio: np.ndarray, sample_offset: int, sample_count: int) -> np.ndarray:
    start = max(0, min(int(sample_offset), len(audio)))
    end = max(start, min(start + int(sample_count), len(audio)))
    return audio[start:end]


def rms(audio: np.ndarray) -> float:
    if len(audio) == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(audio.astype(np.float64)))))


def dbfs(audio: np.ndarray) -> float:
    level = rms(audio)
    return 20.0 * float(np.log10(level + 1e-12))
