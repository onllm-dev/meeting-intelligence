"""Stage runner skeleton for M0 to M2.

Stages:
  p0  ingest and validate (manifest, normalized events)
  p1  segmentation (Silero VAD, attribution)
  p2  ASR (Qwen3-ASR subprocess, one model at a time)
  p3  transliteration and search text
  p4  alignment with captions, events and screenshare intervals
  p5  cue detection from text and frame changes
  p6  frame candidate scoring, budget and near-duplicate dedupe
  p7  vision pass over selected frames (cloud by default, local fallback)
  p8  hierarchical grounded notes with evidence ids
  p9  deterministic citation validation
  publish  transcript, frame, vision, note rows and FTS into SQLite

Stages are resumable: each one writes processed/stage/<stage>.done with input
hashes, counts, the model id and timings. A stage is skipped when its done file
is fresh. The model stage runs in its own process so memory is returned to the
OS before the next stage starts.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

from .. import config, store
from . import alignment as alignment_stage
from . import asr as asr_stage
from . import cues as cue_stage
from . import frames as frame_stage
from . import io
from . import memory
from . import notes as notes_stage
from . import recording as recording_stage
from . import segments as segment_stage
from . import stage
from . import translit
from . import validate as validate_stage
from . import vision as vision_stage

STAGE_ORDER = ("p0", "p1", "p2", "p3", "p4", "p5", "p6", "p7", "p8", "p9",
               "publish")

# Outputs whose presence is part of a fresh stage. The done marker is written
# last, so a crash mid-stage leaves no marker. Checking the outputs too means a
# deleted or replaced artifact is never mistaken for a finished stage.
STAGE_OUTPUTS: dict[str, list[str]] = {
    "p0": ["processed/manifest.json", "processed/events.normalized.jsonl"],
    "p1": ["processed/segments_speaker.jsonl"],
    "p2": ["processed/transcript.jsonl"],
    "p3": ["processed/transcript_roman.jsonl"],
    "p4": ["processed/alignment.json"],
    "p5": ["processed/cues.jsonl"],
    "p6": ["processed/frame_candidates.jsonl", "processed/selected_frames.json"],
    "p7": ["processed/vision.jsonl"],
    "p8": ["processed/notes.json"],
    "p9": ["processed/notes.validated.json", "processed/validation.json"],
    "publish": [],
}


class PipelineBusy(RuntimeError):
    pass


class StageError(RuntimeError):
    pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_lock_pid(handle: Any) -> int | None:
    try:
        handle.seek(0)
        text = handle.read().strip()
    except (OSError, ValueError):
        return None
    try:
        return int(text.split()[0])
    except (IndexError, ValueError):
        return None


def _write_lock_pid(handle: Any, pid: int) -> None:
    handle.seek(0)
    handle.truncate()
    handle.write(f"{pid}\n")
    handle.flush()


def live_lock_owner() -> int | None:
    """PID holding the pipeline lock, or None when no live run holds it.

    Read-only probe for startup recovery: it opens the lock file only when it
    exists and never writes it, so asking "is a run active?" cannot disturb a
    real run or create a stray lock file.
    """
    try:
        handle = open(config.LOCK_PATH, "r+")
    except OSError:
        return None
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            owner = _read_lock_pid(handle)
            return owner if owner and _pid_alive(owner) else None
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return None
    except OSError:
        return None
    finally:
        handle.close()


@contextlib.contextmanager
def pipeline_lock() -> Iterator[None]:
    """One pipeline run at a time, recovering a stale lock from a dead PID.

    `flock` is the real mutex and the kernel releases it when its owner dies.
    The lock file also carries the owner PID so a stale file can be identified
    and overwritten, and so the busy message can name the live owner.
    """
    config.ensure_dirs()
    handle = open(config.LOCK_PATH, "a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            owner = _read_lock_pid(handle)
            if owner and not _pid_alive(owner):
                # The holder is gone but another process raced us for the
                # kernel lock. Report it as busy rather than unlinking an
                # inode that a live process may be about to use.
                raise PipelineBusy(
                    f"another pipeline run is active (stale pid {owner}?)"
                ) from exc
            raise PipelineBusy("another pipeline run is active") from exc
        # The kernel lock is ours, so any PID in the file belongs to a run
        # that is gone. Overwrite it with this process, which is the stale
        # lock recovery path.
        _write_lock_pid(handle, os.getpid())
        yield
    finally:
        try:
            if _read_lock_pid(handle) == os.getpid():
                handle.seek(0)
                handle.truncate()
                handle.flush()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _p0_hashes(root: Path) -> dict[str, str]:
    paths = [root / name for name in (
        "meta.json", "events.jsonl", "audio/index.jsonl", "frames/index.jsonl"
    )]
    # Relative paths, not basenames. Both index files are called index.jsonl,
    # so a basename map silently dropped one input hash from the freshness
    # check.
    return {str(path.relative_to(root)): io.sha256_file(path) for path in paths}


def _p1_hashes(root: Path) -> dict[str, str]:
    processed = config.processed_dir(root)
    paths = [processed / "manifest.json", root / "audio" / "index.jsonl"]
    for track_dir in io.visible_entries(root / "audio"):
        if track_dir.is_dir():
            paths.extend([track_dir / "attribution.jsonl", track_dir / "timestamps.jsonl"])
    return {str(path.relative_to(root)): io.sha256_file(path) for path in paths}


def _p2_hashes(root: Path) -> dict[str, str]:
    processed = config.processed_dir(root)
    return {"segments_speaker.jsonl": io.sha256_file(processed / "segments_speaker.jsonl")}


def _p3_hashes(root: Path) -> dict[str, str]:
    processed = config.processed_dir(root)
    return {"transcript.jsonl": io.sha256_file(processed / "transcript.jsonl")}


def _p3_extra() -> dict[str, Any]:
    return {
        "translit_method": config.TRANSLIT_METHOD,
        "translit_version": config.TRANSLIT_VERSION,
    }


def _p4_hashes(root: Path) -> dict[str, str]:
    processed = config.processed_dir(root)
    return {
        name: io.sha256_file(processed / name)
        for name in ("transcript.jsonl", "transcript_roman.jsonl",
                     "events.normalized.jsonl")
    } | {"frames/index.jsonl": io.sha256_file(root / "frames" / "index.jsonl")}


def _p5_hashes(root: Path) -> dict[str, str]:
    processed = config.processed_dir(root)
    return {
        name: io.sha256_file(processed / name)
        for name in ("transcript.jsonl", "transcript_roman.jsonl", "alignment.json")
    } | {"frames/index.jsonl": io.sha256_file(root / "frames" / "index.jsonl")}


def _p6_hashes(root: Path) -> dict[str, str]:
    processed = config.processed_dir(root)
    return {
        name: io.sha256_file(processed / name)
        for name in ("cues.jsonl", "alignment.json")
    } | {"frames/index.jsonl": io.sha256_file(root / "frames" / "index.jsonl")}


def _p7_hashes(root: Path) -> dict[str, str]:
    processed = config.processed_dir(root)
    return {"selected_frames.json": io.sha256_file(processed / "selected_frames.json")}


def _p8_hashes(root: Path) -> dict[str, str]:
    processed = config.processed_dir(root)
    return {
        name: io.sha256_file(processed / name)
        for name in ("transcript.jsonl", "transcript_roman.jsonl",
                     "vision.jsonl", "selected_frames.json", "cues.jsonl",
                     "events.normalized.jsonl")
    }


def _p9_hashes(root: Path) -> dict[str, str]:
    processed = config.processed_dir(root)
    return {
        name: io.sha256_file(processed / name)
        for name in ("notes.json", "transcript.jsonl", "selected_frames.json",
                     "vision.jsonl", "cues.jsonl", "events.normalized.jsonl")
    }


def _frame_settings() -> dict[str, Any]:
    settings = store.get_settings()
    return {
        "frames_per_hour": settings.get("frames_per_hour"),
        "min_frames": settings.get("min_frames"),
        "max_frames": settings.get("max_frames"),
    }


SOURCE_PRIORITY = {
    "attribution": 0,
    "caption_overlap": 1,
    "inferred_single_track": 2,
    "unattributed": 3,
}


def _is_agent_name(name: Any, agent_name: str | None) -> bool:
    """True only for the name recorded for this recording, never a global."""
    if not agent_name:
        return False
    return str(name or "").strip().casefold() == str(agent_name).strip().casefold()


def build_speaker_rows(
    segments: list[dict[str, Any]],
    participants: dict[str, str],
    agent_name: str | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    for segment in segments:
        speaker_id = segment.get("speaker_id")
        if not speaker_id:
            continue
        source = segment.get("speaker_source") or "unattributed"
        track_id = segment.get("track_id")
        entry = seen.get(speaker_id)
        if entry is None:
            entry = {
                "id": speaker_id,
                "participant_id": segment.get("participant_id"),
                "display_name": segment.get("speaker_name") or "Unknown",
                "_tracks": set(),
                "is_bot": 1 if _is_agent_name(segment.get("speaker_name"), agent_name) else 0,
                "source": source,
            }
            seen[speaker_id] = entry
            rows.append(entry)
        else:
            if SOURCE_PRIORITY.get(source, 9) < SOURCE_PRIORITY.get(entry["source"], 9):
                entry["source"] = source
        if track_id:
            entry["_tracks"].add(track_id)
    for row in rows:
        row["track_ids"] = sorted(row.pop("_tracks"))
    used_participants = {row.get("participant_id") for row in rows if row.get("participant_id")}
    index = 1
    for participant_id, name in sorted(participants.items()):
        if participant_id in used_participants:
            continue
        rows.append(
            {
                "id": f"sp_roster_{index:04d}",
                "participant_id": participant_id,
                "display_name": name,
                "track_ids": [],
                "is_bot": 1 if _is_agent_name(name, agent_name) else 0,
                "source": "roster",
            }
        )
        index += 1
    return rows


def publish_artifacts(meeting_id: str, root: Path) -> dict[str, Any]:
    """Publish processed artifacts into SQLite without running any stage.

    Used by the pipeline publish stage and by the import path when a recording
    already has processed output (fixtures, recovery, development). The raw
    recording is never modified.
    """
    processed = config.processed_dir(root)
    transcript = io.read_jsonl(processed / "transcript.jsonl")
    roman = io.read_jsonl(processed / "transcript_roman.jsonl")
    speaker_segments = io.read_jsonl(processed / "segments_speaker.jsonl")
    current = store.get_meeting(meeting_id) or {}
    meta = io.read_json(root / "meta.json", default=None) or {}
    # The name the bot used at join time lives with the recording, so renaming
    # the agent later never reclassifies an older recording.
    agent_name = meta.get("bot_name") or current.get("agent_name")
    speaker_rows = build_speaker_rows(
        speaker_segments, current.get("participants") or {}, agent_name=agent_name)
    segment_count = store.replace_transcript(
        meeting_id, transcript, roman, speaker_rows)
    candidates = io.read_jsonl(processed / "frame_candidates.jsonl")
    selected_payload = io.read_json(processed / "selected_frames.json", default=None) or {}
    frame_counts = store.replace_frames(
        meeting_id, candidates, selected_payload.get("frames") or [])
    vision_rows = io.read_jsonl(processed / "vision.jsonl")
    vision_count = store.replace_vision(meeting_id, vision_rows)
    validation = io.read_json(processed / "validation.json", default=None)
    notes = io.read_json(processed / "notes.validated.json", default=None)
    note_items = 0
    if notes:
        store.replace_notes(meeting_id, notes)
        note_items = store.replace_note_items(meeting_id, notes)
    final_status = "ready" if notes else "processing"
    final_stage = "p9" if notes else "p6"
    store.update_meeting(
        meeting_id, stage=final_stage, status=final_status, error=None,
        counts={**(current.get("counts") or {}), "segments": segment_count,
                "frames": frame_counts["selected"],
                "vision": vision_count, "note_items": note_items},
    )
    return {
        "segments": segment_count, **frame_counts,
        "vision": vision_count, "note_items": note_items,
        "status": final_status,
        "validation": validation or {},
    }


def _run_asr(
    meeting_id: str,
    root: Path,
    *,
    asr_backend: asr_stage.AsrBackend | None = None,
    asr_python: str | None = None,
) -> dict[str, Any]:
    if asr_backend is not None:
        return asr_stage.transcribe_recording(root, meeting_id, backend=asr_backend)
    # One app-owned environment by default: the runner's own interpreter has
    # the ASR runtime. OLLIE_ASR_PYTHON is an optional override.
    python = asr_python or os.environ.get("OLLIE_ASR_PYTHON") or sys.executable
    env = dict(os.environ)
    env.setdefault("HF_HOME", str(config.HF_CACHE_DIR))
    env.setdefault("TORCH_HOME", str(config.HF_CACHE_DIR / "torch"))
    repo_root = str(config.REPO_ROOT)
    result = subprocess.run(
        [python, "-m", "backend.pipeline.asr", meeting_id],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise StageError(
            f"ASR subprocess failed ({result.returncode}): "
            f"{(result.stderr or result.stdout or '')[-2000:]}"
        )
    transcript = io.read_jsonl(config.processed_dir(root) / "transcript.jsonl")
    done = stage.read_done(root, "p2") or {}
    timings = done.get("timings") or {}
    return {
        "segments_out": len(transcript),
        "rtf": timings.get("rtf"),
        "elapsed_s": timings.get("elapsed_s"),
        "audio_seconds": timings.get("audio_seconds"),
        "peak_rss_bytes": done.get("peak_rss_bytes"),
    }


def _run_model_stage(root: Path, stage_name: str, module: str,
                     meeting_id: str) -> dict[str, Any]:
    """Run a vision or notes provider in its own process.

    Process exit guarantees local MLX weights are returned to the OS before the
    next stage starts. Cloud providers are cheap but use the same path for one
    consistent resume and memory story.
    """
    python = os.environ.get("OLLIE_MODEL_PYTHON") or sys.executable
    env = dict(os.environ)
    env.setdefault("HF_HOME", str(config.HF_CACHE_DIR))
    env.setdefault("TORCH_HOME", str(config.HF_CACHE_DIR / "torch"))
    result = subprocess.run(
        [python, "-m", module, meeting_id],
        cwd=str(config.REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise StageError(
            f"{stage_name} subprocess failed ({result.returncode}): "
            f"{(result.stderr or result.stdout or '')[-2000:]}"
        )
    done = stage.read_done(root, stage_name) or {}
    return {
        "counts": done.get("counts") or {},
        "usage": done.get("usage") or {},
        "errors": done.get("errors") or [],
        "model_id": done.get("model_id"),
        "timings": done.get("timings") or {},
        "provider": done.get("vision_provider") or done.get("notes_provider"),
        "prompt_version": done.get("prompt_version"),
    }


def run_pipeline(
    meeting_id: str,
    *,
    from_stage: str | None = None,
    asr_backend: asr_stage.AsrBackend | None = None,
    asr_python: str | None = None,
    vad: segment_stage.VadBackend | None = None,
    vision_provider: vision_stage.VisionProvider | None = None,
    notes_provider: notes_stage.NotesProvider | None = None,
    force: bool = False,
) -> dict[str, Any]:
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        raise StageError(f"meeting not found: {meeting_id}")
    recording_path = meeting.get("recording_path")
    if not recording_path:
        raise StageError("meeting has no recording_path; import or discover it first")
    root = Path(recording_path)
    if not root.is_dir():
        raise StageError(f"recording directory missing: {root}")

    start_index = STAGE_ORDER.index(from_stage) if from_stage in STAGE_ORDER else 0
    summary: dict[str, Any] = {"meeting_id": meeting_id, "stages": {}}
    started_all = time.perf_counter()
    # Once a stage runs, every stage after it runs too. A config or model bump
    # therefore invalidates exactly the affected stage and its downstream
    # stages, even when the regenerated artifact happens to be byte-identical.
    dirty = False

    with pipeline_lock():
        for stage_name in STAGE_ORDER[start_index:]:
            started = time.perf_counter()
            store.update_meeting(meeting_id, stage=stage_name, status="processing")
            store.upsert_job(meeting_id, stage_name, status="running", started_at=stage.timestamp())
            try:
                if stage_name == "p0":
                    config_values: dict[str, Any] = {}
                    fresh = not dirty and stage.is_fresh(
                        root, "p0", input_hashes=_p0_hashes(root),
                        config_values=config_values,
                        outputs=STAGE_OUTPUTS["p0"])
                    if force or not fresh:
                        stage.clear_done(root, "p0")
                        manifest = recording_stage.ingest(root)
                        stage.write_done(
                            root, "p0", input_hashes=_p0_hashes(root),
                            counts=manifest.get("counts") or {},
                            timings={"elapsed_s": round(time.perf_counter() - started, 3)},
                            errors=manifest.get("errors") or [],
                            config_values=config_values,
                            outputs=STAGE_OUTPUTS["p0"],
                        )
                        p0_updates: dict[str, Any] = {
                            "recording_path": str(root),
                            "participants": manifest.get("participants") or {},
                            "counts": manifest.get("counts") or {},
                        }
                        if manifest.get("agent_name"):
                            p0_updates["agent_name"] = manifest["agent_name"]
                        store.update_meeting(meeting_id, **p0_updates)
                        store.replace_raw_events(meeting_id, recording_stage.normalize_events(
                            recording_stage.load_recording(root)))
                        if not manifest.get("valid"):
                            store.update_meeting(meeting_id, status="needs_review",
                                                 error="; ".join(manifest.get("errors") or [])[:2000])
                            store.upsert_job(meeting_id, stage_name, status="failed",
                                             error="validation failed")
                            raise StageError("recording validation failed: "
                                             + "; ".join(manifest.get("errors") or [])[:500])
                        dirty = True
                    summary["stages"]["p0"] = {"ok": True}

                elif stage_name == "p1":
                    config_values = {}
                    fresh = not dirty and stage.is_fresh(
                        root, "p1", input_hashes=_p1_hashes(root),
                        config_values=config_values,
                        outputs=STAGE_OUTPUTS["p1"])
                    if force or not fresh:
                        stage.clear_done(root, "p1")
                        result = segment_stage.run_segmentation(root, meeting_id, vad=vad)
                        stage.write_done(
                            root, "p1", input_hashes=_p1_hashes(root),
                            counts={"segments": result["segments"], "speakers": result["speakers"]},
                            extra={"legacy_offsets_repaired_tracks": result["legacy_offsets_repaired_tracks"]},
                            timings={"elapsed_s": round(time.perf_counter() - started, 3)},
                            config_values=config_values,
                            outputs=STAGE_OUTPUTS["p1"],
                        )
                        summary["stages"]["p1"] = result
                        dirty = True
                    else:
                        summary["stages"]["p1"] = {"skipped": True}

                elif stage_name == "p2":
                    config_values = {
                        "model": config.ASR_MODEL_ID,
                        "sample_rate": config.ASR_SAMPLE_RATE,
                        "vocabulary_hash": asr_stage.vocabulary_hash(
                            asr_stage.load_vocabulary()),
                    }
                    fresh = not dirty and stage.is_fresh(
                        root, "p2", input_hashes=_p2_hashes(root),
                        model_id=config.ASR_MODEL_ID, config_values=config_values,
                        outputs=STAGE_OUTPUTS["p2"])
                    if force or not fresh:
                        stage.clear_done(root, "p2")
                        # ASR is always a local model. An injected test backend
                        # does not load weights, so it skips the guard.
                        if asr_backend is None:
                            memory.ensure_free_memory("the local ASR model")
                        result = _run_asr(meeting_id, root, asr_backend=asr_backend,
                                          asr_python=asr_python)
                        # Subprocess paths may already write this; make it authoritative.
                        stage.write_done(
                            root, "p2", input_hashes=_p2_hashes(root),
                            counts={"segments": result.get("segments_out", 0)},
                            model_id=config.ASR_MODEL_ID,
                            timings={"elapsed_s": result.get("elapsed_s") or round(time.perf_counter() - started, 3),
                                     "rtf": result.get("rtf"),
                                     "audio_seconds": result.get("audio_seconds")},
                            extra={"peak_rss_bytes": result.get("peak_rss_bytes")},
                            config_values=config_values,
                            outputs=STAGE_OUTPUTS["p2"],
                        )
                        summary["stages"]["p2"] = result
                        dirty = True
                    else:
                        summary["stages"]["p2"] = {"skipped": True}

                elif stage_name == "p3":
                    extra = _p3_extra()
                    config_values = {"method": config.TRANSLIT_METHOD,
                                     "version": config.TRANSLIT_VERSION}
                    fresh = not dirty and stage.is_fresh(
                        root, "p3", input_hashes=_p3_hashes(root),
                        config_values=config_values,
                        outputs=STAGE_OUTPUTS["p3"])
                    if force or not fresh:
                        stage.clear_done(root, "p3")
                        result = translit.run_transliteration(root)
                        stage.write_done(
                            root, "p3", input_hashes=_p3_hashes(root),
                            counts={"segments": result["segments"]},
                            timings={"elapsed_s": round(time.perf_counter() - started, 3)},
                            extra=extra,
                            config_values=config_values,
                            outputs=STAGE_OUTPUTS["p3"],
                        )
                        summary["stages"]["p3"] = result
                        dirty = True
                    else:
                        summary["stages"]["p3"] = {"skipped": True}

                elif stage_name == "p4":
                    config_values = {}
                    fresh = not dirty and stage.is_fresh(
                        root, "p4", input_hashes=_p4_hashes(root),
                        config_values=config_values,
                        outputs=STAGE_OUTPUTS["p4"])
                    if force or not fresh:
                        stage.clear_done(root, "p4")
                        result = alignment_stage.run_alignment(root)
                        stage.write_done(
                            root, "p4", input_hashes=_p4_hashes(root),
                            counts={"segments": result["segments"],
                                    "captions_matched": result["captions_matched"],
                                    "screenshare_intervals": result["screenshare_intervals"]},
                            timings={"elapsed_s": round(time.perf_counter() - started, 3)},
                            config_values=config_values,
                            outputs=STAGE_OUTPUTS["p4"],
                        )
                        summary["stages"]["p4"] = result
                        dirty = True
                    else:
                        summary["stages"]["p4"] = {"skipped": True}

                elif stage_name == "p5":
                    config_values = {}
                    fresh = not dirty and stage.is_fresh(
                        root, "p5", input_hashes=_p5_hashes(root),
                        config_values=config_values,
                        outputs=STAGE_OUTPUTS["p5"])
                    if force or not fresh:
                        stage.clear_done(root, "p5")
                        result = cue_stage.run_cue_detection(root)
                        stage.write_done(
                            root, "p5", input_hashes=_p5_hashes(root),
                            counts={"cues": result["cues"], **result.get("by_type", {})},
                            timings={"elapsed_s": round(time.perf_counter() - started, 3)},
                            config_values=config_values,
                            outputs=STAGE_OUTPUTS["p5"],
                        )
                        summary["stages"]["p5"] = result
                        dirty = True
                    else:
                        summary["stages"]["p5"] = {"skipped": True}

                elif stage_name == "p6":
                    extra = {"frame_settings": _frame_settings()}
                    config_values = {"frame_settings": extra["frame_settings"]}
                    fresh = not dirty and stage.is_fresh(
                        root, "p6", input_hashes=_p6_hashes(root),
                        config_values=config_values,
                        outputs=STAGE_OUTPUTS["p6"])
                    if force or not fresh:
                        stage.clear_done(root, "p6")
                        result = frame_stage.run_frame_selection(
                            root, settings=extra["frame_settings"])
                        stage.write_done(
                            root, "p6", input_hashes=_p6_hashes(root),
                            counts={key: result[key] for key in
                                    ("candidates", "selected", "duplicates_dropped", "budget")},
                            timings={"elapsed_s": round(time.perf_counter() - started, 3)},
                            extra=extra,
                            config_values=config_values,
                            outputs=STAGE_OUTPUTS["p6"],
                        )
                        summary["stages"]["p6"] = result
                        dirty = True
                    else:
                        summary["stages"]["p6"] = {"skipped": True}

                elif stage_name == "p7":
                    if vision_provider is not None:
                        model_identity = (f"{vision_provider.provider}:"
                                          f"{vision_provider.model_id}")
                        provider_name = vision_provider.provider
                    else:
                        provider_name = config.VISION_PROVIDER
                        model_identity = vision_stage.configured_model_id()
                    config_values = {
                        "provider": provider_name,
                        "model": model_identity,
                        "prompt_version": vision_stage.PROMPT_VERSION,
                    }
                    extra = {
                        "vision_provider": provider_name,
                        "vision_model_id": model_identity,
                        "prompt_version": vision_stage.PROMPT_VERSION,
                    }
                    fresh = not dirty and stage.is_fresh(
                        root, "p7", input_hashes=_p7_hashes(root),
                        model_id=model_identity, config_values=config_values,
                        outputs=STAGE_OUTPUTS["p7"])
                    if force or not fresh:
                        stage.clear_done(root, "p7")
                        if vision_provider is None:
                            vision_stage.require_credentials(provider_name)
                        if provider_name == "local":
                            memory.ensure_free_memory("the local vision model")
                        if vision_provider is not None:
                            result = vision_stage.run_vision(
                                root, meeting_id, provider=vision_provider)
                            stage.write_done(
                                root, "p7", input_hashes=_p7_hashes(root),
                                counts={"frames": result["frames"],
                                        "described": result["described"],
                                        "skipped": result["skipped"],
                                        "failed": result["failed"]},
                                model_id=result["model_id"],
                                timings={"elapsed_s": round(
                                    time.perf_counter() - started, 3),
                                    "model_s": (result.get("usage") or {}).get("seconds")},
                                errors=[f"vision failed for {result['failed']} frame(s)"]
                                if result["failed"] else [],
                                extra={"vision_provider": provider_name,
                                       "vision_model_id": model_identity,
                                       "prompt_version": vision_stage.PROMPT_VERSION,
                                       "usage": result.get("usage") or {},
                                       "failed_frames": result.get("failed_frames") or []},
                                config_values=config_values,
                                outputs=STAGE_OUTPUTS["p7"],
                            )
                        else:
                            result = _run_model_stage(
                                root, "p7", "backend.pipeline.vision", meeting_id)
                        summary["stages"]["p7"] = result
                        dirty = True
                    else:
                        summary["stages"]["p7"] = {"skipped": True}

                elif stage_name == "p8":
                    if notes_provider is not None:
                        model_identity = (f"{notes_provider.provider}:"
                                          f"{notes_provider.model_id}")
                        notes_provider_name = notes_provider.provider
                    else:
                        notes_provider_name = config.NOTES_PROVIDER
                        model_identity = notes_stage.configured_model_id()
                    config_values = {
                        "provider": notes_provider_name,
                        "model": model_identity,
                        "prompt_version": notes_stage.PROMPT_VERSION,
                        "block_chars": config.NOTES_BLOCK_CHARS,
                    }
                    extra = {
                        "notes_provider": notes_provider_name,
                        "notes_model_id": model_identity,
                        "prompt_version": notes_stage.PROMPT_VERSION,
                        "block_chars": config.NOTES_BLOCK_CHARS,
                    }
                    fresh = not dirty and stage.is_fresh(
                        root, "p8", input_hashes=_p8_hashes(root),
                        model_id=model_identity, config_values=config_values,
                        outputs=STAGE_OUTPUTS["p8"])
                    if force or not fresh:
                        stage.clear_done(root, "p8")
                        if notes_provider is None:
                            notes_stage.require_credentials(notes_provider_name)
                        if notes_provider_name == "local":
                            memory.ensure_free_memory("the local notes model")
                        if notes_provider is not None:
                            result = notes_stage.run_notes(
                                root, meeting_id, provider=notes_provider)
                            stage.write_done(
                                root, "p8", input_hashes=_p8_hashes(root),
                                counts={"blocks": result["blocks"],
                                        "claims": result["claims"],
                                        "topics": result["topics"],
                                        "screen_insights": result["screen_insights"]},
                                model_id=result["model_id"],
                                timings={"elapsed_s": round(
                                    time.perf_counter() - started, 3),
                                    "model_s": (result.get("usage") or {}).get("seconds")},
                                errors=result.get("errors") or [],
                                extra={"notes_provider": notes_provider_name,
                                       "notes_model_id": model_identity,
                                       "prompt_version": notes_stage.PROMPT_VERSION,
                                       "block_chars": config.NOTES_BLOCK_CHARS,
                                       "merged": result.get("merged"),
                                       "usage": result.get("usage") or {}},
                                config_values=config_values,
                                outputs=STAGE_OUTPUTS["p8"],
                            )
                        else:
                            result = _run_model_stage(
                                root, "p8", "backend.pipeline.notes", meeting_id)
                        summary["stages"]["p8"] = result
                        dirty = True
                    else:
                        summary["stages"]["p8"] = {"skipped": True}

                elif stage_name == "p9":
                    config_values = {}
                    fresh = not dirty and stage.is_fresh(
                        root, "p9", input_hashes=_p9_hashes(root),
                        config_values=config_values,
                        outputs=STAGE_OUTPUTS["p9"])
                    if force or not fresh:
                        stage.clear_done(root, "p9")
                        result = validate_stage.run_validation(root)
                        stage.write_done(
                            root, "p9", input_hashes=_p9_hashes(root),
                            counts={"claims": result["claims_published"],
                                    "dropped": result["claims_dropped"],
                                    "citations": result["citations_valid"]},
                            timings={"elapsed_s": round(
                                time.perf_counter() - started, 3)},
                            extra={"validation": result},
                            config_values=config_values,
                            outputs=STAGE_OUTPUTS["p9"],
                        )
                        summary["stages"]["p9"] = result
                        dirty = True
                    else:
                        summary["stages"]["p9"] = {"skipped": True}

                elif stage_name == "publish":
                    result = publish_artifacts(meeting_id, root)
                    stage.write_done(
                        root, "publish",
                        counts={"segments": result["segments"], **{
                            key: result[key] for key in
                            ("candidates", "selected") if key in result},
                            "vision": result["vision"],
                            "note_items": result["note_items"]},
                        timings={"elapsed_s": round(time.perf_counter() - started, 3)},
                        extra={"validation": result.get("validation") or {}},
                        config_values={}, outputs=[],
                    )
                    summary["stages"]["publish"] = result

                store.upsert_job(
                    meeting_id, stage_name, status="done", ended_at=stage.timestamp(),
                    checkpoint=summary["stages"].get(stage_name) or {},
                )
            except Exception as exc:
                store.upsert_job(meeting_id, stage_name, status="failed", error=str(exc)[:2000],
                                 ended_at=stage.timestamp())
                store.update_meeting(meeting_id, status="failed", error=str(exc)[:2000])
                raise

    summary["elapsed_s"] = round(time.perf_counter() - started_all, 2)
    return summary


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Run the Ollie pipeline")
    parser.add_argument("meeting_id")
    parser.add_argument("--from-stage", choices=STAGE_ORDER, default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--asr-python", default=None)
    args = parser.parse_args(argv)
    result = run_pipeline(args.meeting_id, from_stage=args.from_stage,
                          asr_python=args.asr_python, force=args.force)
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
