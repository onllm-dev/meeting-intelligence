"""Atomic file helpers shared by pipeline stages.

Every stage writes to a .tmp path, fsyncs, then renames. Readers never see a
half-written artifact, which is what makes the pipeline crash-safe.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterable, Iterator

IGNORED_BASENAMES = {".DS_Store", "Thumbs.db"}

# Roots the process must never write into. The test suite sets this to the
# owner's real recording folders and the real data/ directory, so a test that
# accidentally points a stage at real data fails loudly instead of overwriting
# processed artifacts. Empty in normal runs, so production is unaffected.
_READONLY_ROOTS_ENV = "OLLIE_READONLY_ROOTS"


def _readonly_roots() -> tuple[Path, ...]:
    raw = os.environ.get(_READONLY_ROOTS_ENV, "")
    return tuple(Path(part).expanduser() for part in raw.split(os.pathsep) if part)


def guard_write(path: Path | str) -> Path:
    """Refuse to write under a protected root. Returns the path unchanged."""
    path = Path(path)
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    for root in _readonly_roots():
        try:
            root_resolved = root.resolve()
        except OSError:
            root_resolved = root
        if resolved == root_resolved or root_resolved in resolved.parents:
            raise PermissionError(
                f"refusing to write under protected root {root_resolved}: {resolved}")
    return path


def ensure_dir(path: Path | str) -> Path:
    """mkdir -p, but never under a protected root."""
    path = guard_write(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def is_ignored_name(name: str) -> bool:
    """True for macOS AppleDouble and other metadata files on the exFAT drive."""
    return name.startswith("._") or name in IGNORED_BASENAMES


def visible_entries(path: Path) -> list[Path]:
    """Sorted directory entries with AppleDouble/metadata files removed."""
    try:
        entries = list(Path(path).iterdir())
    except FileNotFoundError:
        return []
    return sorted(
        (entry for entry in entries if not is_ignored_name(entry.name)),
        key=lambda entry: entry.name,
    )


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    path = guard_write(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, obj: Any, *, indent: int = 1) -> None:
    payload = json.dumps(obj, ensure_ascii=False, indent=indent, sort_keys=False)
    atomic_write_text(path, payload + "\n")


def atomic_write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    lines = []
    for row in rows:
        lines.append(json.dumps(row, ensure_ascii=False))
    payload = "\n".join(lines)
    if payload:
        payload += "\n"
    atomic_write_text(path, payload)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    rows.append(value)
    except (FileNotFoundError, OSError):
        return []
    return rows


def tail_jsonl(path: Path, limit: int = 50) -> list[dict[str, Any]]:
    return read_jsonl(path)[-limit:]


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    yield from read_jsonl(path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except (FileNotFoundError, OSError):
        return ""
    return digest.hexdigest()


def sha256_files(paths: Iterable[Path]) -> dict[str, str]:
    return {str(path): sha256_file(Path(path)) for path in paths}
