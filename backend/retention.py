"""Raw recording retention.

Policy: keep raw audio, frames and events for 7 days, then delete
them. Processed artifacts (manifest, transcript, transliteration, notes,
selected frames under processed/, and thumbnails) are kept permanently.

The cleanup is dry-run by default. Nothing real is deleted during tests or
development unless the caller passes apply=True. AppleDouble files are ignored
when scanning recordings.
"""

from __future__ import annotations

import datetime as dt
import shutil
from pathlib import Path
from typing import Any

from . import config
from .pipeline import io

RAW_PATHS = ("audio", "frames", "events.jsonl", "meta.json", "debug")

# A call that is joining, recording or being processed is never swept, even
# when its files are older than the retention window. Imported meetings are
# kept forever because their artifacts live in the app's own data folder.
PROTECTED_STATUSES = {"joining", "recording", "queued", "processing"}


def _resolved(path: Path | str) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def _under(path: Path | str, root: Path | str) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (OSError, ValueError):
        return False


def _parse_iso_ms(value: str | None) -> int | None:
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


def _recording_time(recording: Path) -> int:
    meta = io.read_json(recording / "meta.json", default={}) or {}
    started = _parse_iso_ms(meta.get("started_at"))
    if started is not None:
        return started
    try:
        return int(recording.stat().st_mtime * 1000)
    except OSError:
        return int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)


def _size(path: Path) -> int:
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for child in path.rglob("*"):
        if child.is_file():
            try:
                total += child.stat().st_size
            except OSError:
                pass
    return total


def cleanup_expired_raw(
    meetings_root: Path | str | None = None,
    *,
    days: int | None = None,
    now_ms: int | None = None,
    apply: bool = False,
    require_processed: bool = True,
    skip_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Delete raw artifacts older than `days`. Returns one action per recording.

    ``days`` of zero (or less) disables the sweep: the Settings UI uses 0 for
    "Never". ``skip_paths`` holds resolved recording paths that must never be
    touched, such as a call that is still recording or processing.
    """
    root = Path(meetings_root or config.MEETINGS_ROOT)
    days = config.RAW_RETENTION_DAYS if days is None else int(days)
    if days <= 0:
        return []
    now_ms = now_ms or int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
    cutoff = now_ms - days * 24 * 3600 * 1000
    actions: list[dict[str, Any]] = []
    skipped = {_resolved(path) for path in (skip_paths or set())}

    if not root.is_dir():
        return actions

    for recording in io.visible_entries(root):
        if not recording.is_dir():
            continue
        if io.is_ignored_name(recording.name):
            continue
        if _resolved(recording) in skipped:
            continue
        if _under(recording, config.IMPORTED_DIR):
            continue
        started = _recording_time(recording)
        if started >= cutoff:
            continue
        processed = recording / "processed"
        if require_processed and not processed.is_dir():
            actions.append(
                {
                    "recording": str(recording),
                    "age_days": round((now_ms - started) / (24 * 3600 * 1000), 1),
                    "action": "skipped_no_processed_artifacts",
                    "bytes": 0,
                }
            )
            continue
        targets = [recording / name for name in RAW_PATHS if (recording / name).exists()]
        total = sum(_size(target) for target in targets)
        if not apply:
            actions.append(
                {
                    "recording": str(recording),
                    "age_days": round((now_ms - started) / (24 * 3600 * 1000), 1),
                    "action": "would_delete_raw",
                    "bytes": total,
                    "targets": [str(target) for target in targets],
                    "kept": [str(processed)],
                }
            )
            continue
        for target in targets:
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            else:
                try:
                    target.unlink()
                except OSError:
                    pass
        actions.append(
            {
                "recording": str(recording),
                "age_days": round((now_ms - started) / (24 * 3600 * 1000), 1),
                "action": "deleted_raw",
                "bytes": total,
                "kept": [str(processed)],
            }
        )
    return actions


def retention_roots(
    settings: dict[str, Any] | None,
    meetings: list[dict[str, Any]] | None = None,
) -> list[Path]:
    """Every folder that may hold raw recordings, de-duplicated.

    The stored storage_path is the folder the bot uses for new calls. The
    environment default and the parent of each known recording are included so
    a folder change does not hide older meetings from the sweep.
    """
    settings = settings or {}
    candidates: list[Path | str | None] = [
        settings.get("storage_path"),
        config.MEETINGS_ROOT,
    ]
    for meeting in meetings or []:
        path = meeting.get("recording_path")
        if path:
            candidates.append(Path(path).parent)
    roots: dict[str, Path] = {}
    for candidate in candidates:
        if not candidate:
            continue
        root = Path(candidate)
        if _under(root, config.IMPORTED_DIR):
            continue
        roots.setdefault(_resolved(root), root)
    return list(roots.values())


def protected_paths(meetings: list[dict[str, Any]] | None) -> set[str]:
    """Recordings the sweep must never touch.

    A joining, recording or processing call is protected by status. A shared
    (`.mtg` imported) meeting and anything under the imported data folder are
    protected as well.
    """
    protected: set[str] = set()
    for meeting in meetings or []:
        path = meeting.get("recording_path")
        if not path:
            continue
        if (meeting.get("status") in PROTECTED_STATUSES
                or meeting.get("source") == "shared"
                or _under(path, config.IMPORTED_DIR)):
            protected.add(_resolved(path))
    return protected


def run_retention(
    settings: dict[str, Any] | None,
    meetings: list[dict[str, Any]] | None = None,
    *,
    now_ms: int | None = None,
    apply: bool = False,
) -> list[dict[str, Any]]:
    """Apply the configured raw-retention window across every known folder."""
    settings = settings or {}
    days = settings.get("retention_days")
    days = config.RAW_RETENTION_DAYS if days is None else int(days)
    if days <= 0:
        return []
    skip = protected_paths(meetings)
    actions: list[dict[str, Any]] = []
    for root in retention_roots(settings, meetings):
        actions.extend(
            cleanup_expired_raw(
                root, days=days, now_ms=now_ms, apply=apply, skip_paths=skip,
            )
        )
    return actions


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Delete raw recordings older than N days")
    parser.add_argument("--root", default=str(config.MEETINGS_ROOT))
    parser.add_argument("--days", type=int, default=config.RAW_RETENTION_DAYS)
    parser.add_argument("--apply", action="store_true", help="actually delete (default is dry run)")
    args = parser.parse_args(argv)
    actions = cleanup_expired_raw(args.root, days=args.days, apply=args.apply)
    print(json.dumps(actions, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
