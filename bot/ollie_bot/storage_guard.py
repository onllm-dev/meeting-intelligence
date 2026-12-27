# Derived from the meeting-intelligence spike tools/storage_guard.py (Tushar Shukla).
#!/usr/bin/env python3
"""Mount safety check shared by receiver.py and fetch_results.sh.

macOS mounts external volumes under /Volumes. When the volume is NOT mounted,
/Volumes/<name> is just an ordinary directory on the internal disk, so a write
to /Volumes/Data/meetings would silently fill the boot disk instead of the USB
SSD. This module refuses a path that lives on the same device as the internal
data volume.

Rules:
  - Find the nearest existing ancestor of the requested path.
  - If that ancestor has the same st_dev as /, /System/Volumes/Data or the
    user's home, the path is on the internal disk and is refused.
  - Never create the directory before the check passes, so a missing drive
    cannot leave a stub directory behind on the internal disk.
  - Warn when free space on the external volume is low.

CLI:
  python3 tools/storage_guard.py <path> [--min-free-gb N] [--warn-free-gb N]

Exit codes:
  0  path is usable (and has been created if needed)
  1  path is unsafe or too full; nothing is written
"""

import argparse
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MIN_FREE_BYTES = 1 * 1024**3  # refuse below 1 GiB
DEFAULT_WARN_FREE_BYTES = 10 * 1024**3  # warn below 10 GiB


def human(size: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(size) < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


def nearest_existing(path: Path) -> Path:
    cur = path.expanduser()
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            return cur
        cur = parent
    return cur


def internal_device_ids() -> set:
    """Device ids that count as "the internal disk" on this Mac."""
    devs = set()
    for raw in ("/", "/System/Volumes/Data", "/Users", str(Path.home()), "/private/tmp", "/tmp"):
        try:
            devs.add(os.stat(raw).st_dev)
        except OSError:
            continue
    return devs


@dataclass
class GuardResult:
    ok: bool
    message: str
    path: Path
    anchor: Path
    device: int = -1
    free: int = 0
    warnings: list = field(default_factory=list)


def check_meetings_root(
    raw_path: str,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
    warn_free_bytes: int = DEFAULT_WARN_FREE_BYTES,
) -> GuardResult:
    path = Path(raw_path).expanduser()
    anchor = nearest_existing(path)

    try:
        st = os.stat(anchor)
    except OSError as exc:
        return GuardResult(False, f"cannot stat {anchor}: {exc}", path, anchor)

    internal = internal_device_ids()
    internal_disk = st.st_dev in internal
    # A path under /Volumes that resolves to the internal disk means the
    # external volume is not mounted, which must stay a hard refusal.
    if internal_disk and (anchor == Path("/Volumes")
                          or Path("/Volumes") in anchor.parents
                          or anchor == Path("/")):
        reason = (
            f"{path} is not on a mounted volume. Its nearest existing parent is "
            f"{anchor}, which is on the internal disk. This usually means the "
            f"external USB SSD is not mounted (or was ejected). Mount it and retry."
        )
        return GuardResult(False, reason, path, anchor, st.st_dev)

    if os.path.islink(path):
        return GuardResult(False, f"{path} is a symlink; exFAT has no symlinks, use a real path", path, anchor, st.st_dev)

    usage = shutil.disk_usage(anchor)
    warnings = []
    if internal_disk:
        warnings.append(
            f"recordings are stored on the internal disk at {anchor}; "
            "keep enough free space or set OLLIE_MEETINGS_ROOT")
    if usage.free < min_free_bytes:
        return GuardResult(
            False,
            f"only {human(usage.free)} free on {anchor}; need at least {human(min_free_bytes)}",
            path,
            anchor,
            st.st_dev,
            usage.free,
        )
    if usage.free < warn_free_bytes:
        warnings.append(f"low free space on {anchor}: {human(usage.free)} left")

    location = "the internal disk" if internal_disk else "external volume"
    return GuardResult(
        True,
        f"{path} is on {location} {anchor} ({human(usage.free)} free)",
        path,
        anchor,
        st.st_dev,
        usage.free,
        warnings,
    )


def ensure_meetings_root(
    raw_path: str,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
    warn_free_bytes: int = DEFAULT_WARN_FREE_BYTES,
) -> GuardResult:
    """Check, create, then re-check the directory is still on the same device."""
    result = check_meetings_root(raw_path, min_free_bytes, warn_free_bytes)
    if not result.ok:
        return result

    try:
        result.path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        result.ok = False
        result.message = f"cannot create {result.path}: {exc}"
        return result

    st = os.stat(result.path)
    if st.st_dev != result.device:
        result.ok = False
        result.message = (
            f"{result.path} ended up on device {st.st_dev} but {result.anchor} is "
            f"device {result.device}. The volume may have been unmounted. Refusing to write."
        )
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify MEETINGS_ROOT is on a mounted external volume.")
    ap.add_argument("path")
    ap.add_argument("--min-free-gb", type=float, default=DEFAULT_MIN_FREE_BYTES / 1024**3)
    ap.add_argument("--warn-free-gb", type=float, default=DEFAULT_WARN_FREE_BYTES / 1024**3)
    args = ap.parse_args()

    result = ensure_meetings_root(
        args.path,
        int(args.min_free_gb * 1024**3),
        int(args.warn_free_gb * 1024**3),
    )
    for warning in result.warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    if not result.ok:
        print(f"ERROR: {result.message}", file=sys.stderr)
        return 1
    print(result.message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
