"""Seed an isolated database for the Playwright suite.

Run by start_e2e_backend.sh with OLLIE_* variables already pointing at a temp
data folder. It never writes to the real .env, the real data folder, or a
recording: imported artifacts are published into the temp database only.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from backend import config, main, store  # noqa: E402

PREFERRED = (
    "/Volumes/Data/meetings/frc-gohr-iyz_20261030T082129Z",
    "/Volumes/Data/meetings/xsk-nxgq-gqr_20261029T170044Z",
)


def _has_artifacts(path: Path) -> bool:
    processed = path / "processed"
    return (processed / "transcript.jsonl").is_file() and (processed / "notes.json").is_file()


def _candidates() -> list[Path]:
    chosen = [Path(item) for item in PREFERRED if _has_artifacts(Path(item))]
    if len(chosen) >= 2:
        return chosen
    roots = [Path(os.environ.get("OLLIE_MEETINGS_ROOT", "")), Path("/Volumes/Data/meetings")]
    seen = {str(path) for path in chosen}
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if child.name.startswith((".", "_")) or not child.is_dir():
                continue
            if str(child) in seen or not _has_artifacts(child):
                continue
            chosen.append(child)
            seen.add(str(child))
            if len(chosen) >= 2:
                return chosen
    return chosen


def main_seed() -> int:
    recordings = _candidates()
    if not recordings:
        print("seed: no recording with processed artifacts found", file=sys.stderr)
        return 1

    client = TestClient(main.create_app())
    for path in recordings:
        response = client.post("/api/meetings/import", json={"recording_path": str(path)})
        if response.status_code not in (200, 202):
            print(f"seed: import failed for {path}: {response.text[:400]}", file=sys.stderr)
            return 1

    # One failed join for the honest-status test. An old timestamp keeps the
    # ready recordings first in the list.
    blocked = store.create_meeting(
        meeting_code="blk-demo-join", title="Blocked join", status="joining")
    store.update_meeting(
        blocked, status="failed", error="blocked_by_google_guest_check",
        bot_state="blocked_by_google_guest_check")
    conn = sqlite3.connect(store.DB_PATH)
    try:
        conn.execute(
            "UPDATE meetings SET created_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00+00:00", blocked),
        )
        conn.commit()
    finally:
        conn.close()

    # The suite exercises the app after setup, and a zero retention window
    # makes the background sweep a no-op even though the temp server may run
    # it. Automated tests must never delete real recording artifacts.
    recordings_root = os.environ.get("OLLIE_MEETINGS_ROOT")
    fields: dict[str, object] = {"onboarded": 1, "retention_days": 0}
    if recordings_root:
        fields["storage_path"] = recordings_root
    store.update_settings(**fields)
    print(f"seed: {len(recordings)} recordings, db={config.DB_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_seed())
