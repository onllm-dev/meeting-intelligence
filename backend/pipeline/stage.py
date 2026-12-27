"""Stage checkpoint files: <recording>/processed/stage/<stage>.done.

A stage is fresh when its done file exists, the pipeline version matches, the
input hashes match, the stage config (prompt version, model, translit version
and similar) matches, every declared output still exists, and the model id
matches. The done marker is always written last, after the stage output has
been atomically renamed, so a crash leaves no marker and the stage is re-run.
Downstream stages are additionally invalidated by the runner when an upstream
stage runs.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from .. import config
from . import io


def done_path(recording_root: Path | str, stage: str) -> Path:
    return config.stage_dir(Path(recording_root)) / f"{stage}.done"


def timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def write_done(
    recording_root: Path | str,
    stage: str,
    *,
    input_hashes: dict[str, str] | None = None,
    counts: dict[str, Any] | None = None,
    model_id: str | None = None,
    timings: dict[str, Any] | None = None,
    errors: list[str] | None = None,
    extra: dict[str, Any] | None = None,
    config_values: dict[str, Any] | None = None,
    outputs: list[str] | None = None,
) -> dict[str, Any]:
    payload = {
        "stage": stage,
        "pipeline_version": config.PIPELINE_VERSION,
        "input_hashes": input_hashes or {},
        "config": config_values or {},
        "outputs": outputs or [],
        "counts": counts or {},
        "model_id": model_id,
        "timings": timings or {},
        "errors": errors or [],
        "finished_at": timestamp(),
    }
    if extra:
        payload.update(extra)
    path = done_path(recording_root, stage)
    io.atomic_write_json(path, payload)
    return payload


def read_done(recording_root: Path | str, stage: str) -> dict[str, Any] | None:
    return io.read_json(done_path(recording_root, stage), default=None)


def clear_done(recording_root: Path | str, stage: str) -> None:
    """Remove a stale done marker before a stage starts running again.

    A crash or a missing credential then leaves the stage un-done, so the next
    Reprocess retries it instead of trusting a marker from an older run.
    """
    try:
        io.guard_write(done_path(recording_root, stage)).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def is_fresh(
    recording_root: Path | str,
    stage: str,
    *,
    input_hashes: dict[str, str] | None = None,
    model_id: str | None = None,
    config_values: dict[str, Any] | None = None,
    outputs: list[str] | None = None,
) -> bool:
    done = read_done(recording_root, stage)
    if not done:
        return False
    if done.get("pipeline_version") != config.PIPELINE_VERSION:
        return False
    if model_id is not None and done.get("model_id") != model_id:
        return False
    if input_hashes is not None and done.get("input_hashes") != input_hashes:
        return False
    if config_values is not None and (done.get("config") or {}) != config_values:
        return False
    root = Path(recording_root)
    if outputs is not None:
        for name in outputs:
            if not (root / name).is_file():
                return False
    return not done.get("errors")
