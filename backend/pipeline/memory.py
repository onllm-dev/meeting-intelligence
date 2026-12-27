"""Free-memory guard for local model stages.

ASR, local vision and local notes each load several gigabytes into the same
16 GB machine. Before one of those stages starts, the runner checks available
memory, waits briefly, and then fails with a readable, retryable error instead
of letting macOS swap or the process be killed.

Cloud stages never call this module. Free memory is read with psutil when it is
installed, otherwise with `vm_stat` on macOS. A reader that returns None means
the platform could not be measured; the guard does not block in that case.
"""

from __future__ import annotations

import re
import subprocess
import time
from typing import Callable

from .. import config


class MemoryGuardError(RuntimeError):
    """Raised when a local model stage cannot start for lack of free memory."""


def _psutil_free_gb() -> float | None:
    try:
        import psutil
    except ImportError:
        return None
    try:
        return float(psutil.virtual_memory().available) / 1_000_000_000
    except Exception:
        return None


_VM_STAT_PAGE = re.compile(r"page size of (\d+) bytes")
_VM_STAT_PAGES = re.compile(r"^(Pages (?:free|inactive|speculative)):\s+(\d+)\.", re.MULTILINE)


def _vm_stat_free_gb() -> float | None:
    try:
        result = subprocess.run(
            ["vm_stat"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    page_match = _VM_STAT_PAGE.search(result.stdout)
    if not page_match:
        return None
    page_size = int(page_match.group(1))
    pages = {name.lower(): int(count) for name, count in _VM_STAT_PAGES.findall(result.stdout)}
    # Free plus reclaimable pages mirrors what psutil reports as available.
    available_pages = (
        pages.get("pages free", 0)
        + pages.get("pages inactive", 0)
        + pages.get("pages speculative", 0)
    )
    return available_pages * page_size / 1_000_000_000


def free_memory_gb() -> float | None:
    """Approximate available memory in GB, or None when it cannot be read."""
    value = _psutil_free_gb()
    if value is not None:
        return value
    return _vm_stat_free_gb()


def ensure_free_memory(
    stage_label: str,
    *,
    required_gb: float | None = None,
    attempts: int | None = None,
    delay_s: float | None = None,
    reader: Callable[[], float | None] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> float | None:
    """Wait briefly for memory, then raise MemoryGuardError with a clear text.

    Returns the last reading, or None when memory could not be measured.
    """
    required = config.MIN_FREE_MEMORY_GB if required_gb is None else required_gb
    tries = max(1, config.MEMORY_GUARD_ATTEMPTS if attempts is None else attempts)
    delay = config.MEMORY_GUARD_DELAY_S if delay_s is None else delay_s
    read = reader or free_memory_gb
    pause = sleep or time.sleep
    reading: float | None = None
    for attempt in range(tries):
        reading = read()
        if reading is None or reading >= required:
            return reading
        if attempt + 1 < tries and delay > 0:
            pause(delay)
    raise MemoryGuardError(
        f"Not enough free memory for {stage_label}: {reading:.1f} GB free, "
        f"{required:.1f} GB required. Close other applications and press "
        "Reprocess."
    )
