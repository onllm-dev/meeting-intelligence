"""P2: Qwen3-ASR-1.7B per speaker segment.

This is the only transcript source. It is loaded from the local Hugging Face
cache and runs on MPS when available.

The model backend is an interface so tests can run without the model. The real
backend is `QwenAsrBackend`, mirroring the working setup from the ASR
benchmark (transformers-native -hf checkpoint, fp16 on MPS, one call per
segment, automatic language ID).
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from .. import config
from . import audio as audio_io
from . import io
from . import stage
from . import translit
from .recording import load_recording

MAX_SEGMENT_S = 25.0
SHORT_FILLER_S = 1.2

STOCK_PHRASES = {
    "thank you for watching",
    "thanks for watching",
    "please subscribe",
    "subscribe to my channel",
    "thank you.",
    "thanks.",
    "you",
}

CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
ARABIC_RE = re.compile(r"[\u0600-\u06ff]")


class AsrBackend(Protocol):
    model_id: str

    def transcribe(self, audio: np.ndarray, language: str | None = None,
                   context: str | None = None) -> dict[str, Any]: ...

    def close(self) -> None: ...


def vocab_terms(vocabulary: list[str] | None) -> list[str]:
    """Normalize a vocabulary list, dropping blanks and case duplicates."""
    terms: list[str] = []
    seen: set[str] = set()
    for value in vocabulary or []:
        text = str(value).strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            terms.append(text)
    return terms


def vocabulary_hash(vocabulary: list[str] | None) -> str:
    """Stable hash of the vocabulary, recorded in the P2 done marker.

    Order and case do not matter, so reordering the same terms does not
    invalidate ASR, but adding or removing a term does.
    """
    joined = "|".join(sorted(term.casefold() for term in vocab_terms(vocabulary)))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def load_vocabulary() -> list[str]:
    """Read the vocabulary setting, falling back to the configured default."""
    try:
        from .. import store

        return vocab_terms(store.get_settings().get("vocabulary"))
    except Exception:
        return vocab_terms(config.DEFAULT_SETTINGS["vocabulary"])


def build_context(vocabulary: list[str] | None,
                  participants: list[str] | None = None) -> str | None:
    """Build the Qwen3-ASR system prompt from the vocabulary and roster.

    The processor takes free-form context as a system message; the model card
    uses the form "Vocabulary: Quilter, apostle, gospel.".
    """
    terms = vocab_terms(list(vocabulary or []) + list(participants or []))
    if not terms:
        return None
    return "Vocabulary: " + ", ".join(terms) + "."


class QwenAsrBackend:
    """Local Qwen3-ASR-1.7B, one call per segment, fp16 on MPS."""

    def __init__(self, repo_id: str | None = None, device: str | None = None) -> None:
        self.model_id = repo_id or config.ASR_MODEL_ID
        self.device = device
        self.processor = None
        self.model = None
        self._torch = None

    def load(self) -> None:
        if self.model is not None:
            return
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor

        if self.device is None:
            self.device = "mps" if torch.backends.mps.is_available() else "cpu"
        self.processor = AutoProcessor.from_pretrained(self.model_id)
        self.model = AutoModelForMultimodalLM.from_pretrained(
            self.model_id, dtype=torch.float16
        ).to(self.device).eval()
        self._torch = torch

    def transcribe(self, audio: np.ndarray, language: str | None = None,
                   context: str | None = None) -> dict[str, Any]:
        self.load()
        torch = self._torch
        inputs = self.processor.apply_transcription_request(
            audio=audio, language=language, prompt=context)
        inputs = inputs.to(self.device, torch.float16)
        with torch.inference_mode():
            ids = self.model.generate(**inputs, max_new_tokens=320, do_sample=False)
        generated = ids[:, inputs["input_ids"].shape[1]:]
        parsed = self.processor.decode(generated, return_format="parsed")[0]
        if isinstance(parsed, dict):
            text = (parsed.get("transcription") or "").strip()
            returned_language = parsed.get("language") or language
        else:
            text = str(parsed).strip()
            returned_language = language
        return {"text": text, "language": returned_language}

    def close(self) -> None:
        try:
            del self.model
            del self.processor
            if self._torch is not None and self._torch.backends.mps.is_available():
                self._torch.mps.empty_cache()
        finally:
            self.model = None
            self.processor = None
            gc.collect()


def _normalize_language(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip().lower()
    mapping = {
        "english": "en", "en": "en", "en-us": "en", "en-gb": "en",
        "hindi": "hi", "hi": "hi", "hi-in": "hi",
    }
    return mapping.get(text, text)


def _script_family(text: str) -> str:
    if CJK_RE.search(text):
        return "cjk"
    if CYRILLIC_RE.search(text):
        return "cyrillic"
    if ARABIC_RE.search(text):
        return "arabic"
    return translit.script_of(text)


def _normalize_for_compare(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s\u0900-\u097F]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _looks_repetitive(text: str) -> bool:
    words = _normalize_for_compare(text).split()
    if len(words) < 6:
        return False
    for size in (1, 2, 3):
        chunks = [tuple(words[index:index + size]) for index in range(0, len(words) - size + 1, size)]
        if len(chunks) >= 3 and len(set(chunks)) == 1:
            return True
    return False


def filter_text(text: str) -> str | None:
    """Post-filters from the ASR benchmark. Returns None to drop the segment."""
    if not text:
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    if cleaned.lower() == "nan":
        return None
    if _normalize_for_compare(cleaned) in STOCK_PHRASES:
        return None
    if _looks_repetitive(cleaned):
        return None
    return cleaned


def _lowest_energy_split(audio: np.ndarray) -> int:
    """Split point near the quietest interior 500 ms window."""
    if len(audio) < 2:
        return len(audio) // 2
    frame = int(0.5 * config.ASR_SAMPLE_RATE)
    if len(audio) <= frame * 3:
        return len(audio) // 2
    best_index = len(audio) // 2
    best_level = float("inf")
    for start in range(frame, len(audio) - frame, frame):
        level = float(np.mean(np.square(audio[start:start + frame].astype(np.float64))))
        if level < best_level:
            best_level = level
            best_index = start + frame // 2
    return best_index


def _transcribe_audio(backend: AsrBackend, audio: np.ndarray,
                      context: str | None = None) -> tuple[str, list[dict[str, Any]]]:
    """Transcribe one segment, splitting very long audio at quiet points."""
    if len(audio) / config.ASR_SAMPLE_RATE <= MAX_SEGMENT_S:
        result = backend.transcribe(audio, language=None, context=context)
        return str(result.get("text") or "").strip(), [result]
    split = _lowest_energy_split(audio)
    parts = [audio[:split], audio[split:]]
    texts: list[str] = []
    outputs: list[dict[str, Any]] = []
    for part in parts:
        result = backend.transcribe(part, language=None, context=context)
        outputs.append(result)
        text = str(result.get("text") or "").strip()
        if text:
            texts.append(text)
    return " ".join(texts), outputs


def transcribe_segment(backend: AsrBackend, segment: dict[str, Any], audio: np.ndarray,
                       model_id: str | None = None,
                       context: str | None = None) -> dict[str, Any] | None:
    text, first_outputs = _transcribe_audio(backend, audio, context)
    cleaned = filter_text(text)
    if cleaned is None:
        return None
    language = _normalize_language(first_outputs[0].get("language")) if first_outputs else ""
    script_family = _script_family(cleaned)
    route = "auto"
    redecoded = False
    outputs = {"auto": first_outputs}

    duration_s = len(audio) / config.ASR_SAMPLE_RATE
    unsupported = script_family in ("cjk", "cyrillic", "arabic")
    if unsupported and duration_s <= SHORT_FILLER_S:
        return None
    if unsupported:
        forced = backend.transcribe(audio, language="hi", context=context)
        route = "forced_hi"
        redecoded = True
        outputs["forced_hi"] = forced
        forced_text = filter_text(str(forced.get("text") or ""))
        if forced_text:
            cleaned = forced_text
            language = _normalize_language(forced.get("language") or "hi")
            script_family = _script_family(cleaned)
    elif language == "en" and translit.looks_hinglish(cleaned):
        forced = backend.transcribe(audio, language="hi", context=context)
        route = "forced_hi"
        redecoded = True
        outputs["forced_hi"] = forced
        forced_text = filter_text(str(forced.get("text") or ""))
        if forced_text:
            cleaned = forced_text
            language = _normalize_language(forced.get("language") or "hi")
            script_family = _script_family(cleaned)

    if script_family == "devanagari-latin-mixed":
        lang = "hi-en"
        script = "devanagari-latin-mixed"
    elif script_family == "devanagari":
        lang = "hi"
        script = "devanagari"
    elif script_family == "latin":
        # Qwen auto writes Hindi in Devanagari, so Latin output is English or
        # romanized Hinglish. Keep the model's raw language in the audit field.
        lang = "hi-en" if translit.looks_hinglish(cleaned) else "en"
        script = "latin"
    else:
        # Other scripts on a segment that survived filtering.
        lang = language or "unknown"
        script = script_family

    return {
        "segment_id": segment["segment_id"],
        "speaker_id": segment.get("speaker_id"),
        "speaker_name": segment.get("speaker_name"),
        "start_ms": segment["start_ms"],
        "end_ms": segment["end_ms"],
        "lang": lang,
        "script": script,
        "text": cleaned,
        "asr": {
            "model": model_id or getattr(backend, "model_id", config.ASR_MODEL_ID),
            "route": route,
            "redecoded": redecoded,
            "language_returned": _normalize_language(
                first_outputs[0].get("language")) if first_outputs else None,
            "parts": len(first_outputs),
            "outputs": outputs if redecoded else {"auto": first_outputs},
        },
        "source_audio": {
            "track_id": segment.get("track_id"),
            "sample_offset": (segment.get("audio") or {}).get("sample_offset"),
            "sample_count": (segment.get("audio") or {}).get("sample_count"),
        },
    }


def peak_rss_bytes() -> int:
    import resource

    value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return value if sys.platform == "darwin" else value * 1024


def transcribe_recording(
    recording_root: Path | str,
    meeting_id: str,
    backend: AsrBackend | None = None,
    *,
    segments: list[dict[str, Any]] | None = None,
    vocabulary: list[str] | None = None,
    write: bool = True,
) -> dict[str, Any]:
    started = time.perf_counter()
    recording = load_recording(recording_root)
    segments = segments if segments is not None else io.read_jsonl(
        config.processed_dir(recording.root) / "segments_speaker.jsonl"
    )
    if not segments:
        raise RuntimeError("segments_speaker.jsonl is missing or empty; run P1 first")

    vocabulary = vocab_terms(
        vocabulary if vocabulary is not None else load_vocabulary())
    participants = sorted({
        str(name).strip() for name in recording.participants.values()
        if str(name or "").strip()
    })
    context = build_context(vocabulary, participants)

    owns_backend = backend is None
    backend = backend or QwenAsrBackend()
    tracks_audio: dict[str, np.ndarray] = {}
    rows: list[dict[str, Any]] = []
    dropped = 0
    audio_seconds = 0.0
    try:
        for segment in sorted(segments, key=lambda item: (item["start_ms"], item["track_id"])):
            track_id = segment.get("track_id") or ""
            if track_id not in tracks_audio:
                track = recording.tracks.get(track_id)
                tracks_audio[track_id] = audio_io.track_audio(recording, track) if track else np.zeros(0, dtype=np.float32)
            slice_info = segment.get("audio") or {}
            clip = audio_io.slice_audio(
                tracks_audio[track_id],
                int(slice_info.get("sample_offset") or 0),
                int(slice_info.get("sample_count") or 0),
            )
            if len(clip) == 0:
                dropped += 1
                continue
            audio_seconds += len(clip) / config.ASR_SAMPLE_RATE
            row = transcribe_segment(backend, segment, clip,
                                     context=context)
            if row is None:
                dropped += 1
                continue
            rows.append(row)
    finally:
        if owns_backend:
            backend.close()

    elapsed = time.perf_counter() - started
    result = {
        "segments_in": len(segments),
        "segments_out": len(rows),
        "dropped": dropped,
        "audio_seconds": round(audio_seconds, 2),
        "elapsed_s": round(elapsed, 2),
        "rtf": round(elapsed / audio_seconds, 3) if audio_seconds else None,
        "peak_rss_bytes": peak_rss_bytes(),
        "model_id": getattr(backend, "model_id", config.ASR_MODEL_ID),
        "context": context,
        "vocabulary_hash": vocabulary_hash(vocabulary),
    }
    if write:
        processed = config.processed_dir(recording.root)
        io.ensure_dir(processed)
        io.atomic_write_jsonl(processed / "transcript.jsonl", rows)
        segments_path = processed / "segments_speaker.jsonl"
        stage.write_done(
            recording.root,
            "p2",
            input_hashes={"segments_speaker.jsonl": io.sha256_file(segments_path)},
            counts={"segments": len(rows), "dropped": dropped},
            model_id=str(result["model_id"]),
            timings={"elapsed_s": result["elapsed_s"], "rtf": result["rtf"],
                     "audio_seconds": result["audio_seconds"]},
            extra={"peak_rss_bytes": result["peak_rss_bytes"]},
            config_values={"model": str(result["model_id"]),
                           "sample_rate": config.ASR_SAMPLE_RATE,
                           "vocabulary_hash": result["vocabulary_hash"]},
            outputs=["processed/transcript.jsonl"],
        )
    result["rows"] = rows
    return result


def _resolve_recording(arg: str) -> tuple[Path, str]:
    path = Path(arg)
    if path.is_dir():
        return path, path.name
    from .. import store

    meeting = store.get_meeting(arg)
    if not meeting or not meeting.get("recording_path"):
        raise SystemExit(f"no recording for meeting {arg}")
    return Path(meeting["recording_path"]), arg


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Transcribe a recording with Qwen3-ASR (P2)")
    parser.add_argument("meeting", help="meeting id or recording directory")
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)

    os.environ.setdefault("HF_HOME", str(config.HF_CACHE_DIR))
    os.environ.setdefault("TORCH_HOME", str(config.HF_CACHE_DIR / "torch"))

    recording_root, meeting_id = _resolve_recording(args.meeting)
    result = transcribe_recording(recording_root, meeting_id, write=not args.no_write)
    summary = {key: value for key, value in result.items() if key != "rows"}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
