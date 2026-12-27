from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from backend import config, retention


def _recording(root: Path, name: str, started_at: str, processed: bool = True) -> Path:
    directory = root / name
    (directory / "audio" / "track").mkdir(parents=True)
    (directory / "frames").mkdir()
    (directory / "audio" / "track" / "chunk.wav").write_bytes(b"RIFF")
    (directory / "frames" / "frame.jpg").write_bytes(b"jpeg")
    (directory / "events.jsonl").write_text("{}\n", encoding="utf-8")
    (directory / "meta.json").write_text(json.dumps({"started_at": started_at}), encoding="utf-8")
    if processed:
        (directory / "processed").mkdir()
        (directory / "processed" / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    return directory


def test_dry_run_does_not_delete(tmp_path: Path):
    root = tmp_path / "meetings"
    old = _recording(root, "abc-defg-hij_old", "2026-10-01T00:00:00+00:00")
    actions = retention.cleanup_expired_raw(root, days=7, apply=False)
    assert actions[0]["action"] == "would_delete_raw"
    assert (old / "audio").exists()
    assert (old / "processed").exists()


def test_apply_deletes_raw_and_keeps_processed(tmp_path: Path):
    root = tmp_path / "meetings"
    old = _recording(root, "abc-defg-hij_old", "2026-10-01T00:00:00+00:00")
    actions = retention.cleanup_expired_raw(root, days=7, apply=True)
    assert actions[0]["action"] == "deleted_raw"
    assert not (old / "audio").exists()
    assert not (old / "frames").exists()
    assert not (old / "events.jsonl").exists()
    assert not (old / "meta.json").exists()
    assert (old / "processed" / "transcript.jsonl").exists()


def test_recent_recording_is_kept(tmp_path: Path):
    root = tmp_path / "meetings"
    recent = _recording(root, "abc-defg-hij_new",
                        dt.datetime.now(dt.timezone.utc).isoformat())
    actions = retention.cleanup_expired_raw(root, days=7, apply=True)
    assert actions == []
    assert (recent / "audio").exists()


def test_unprocessed_recording_is_skipped(tmp_path: Path):
    root = tmp_path / "meetings"
    old = _recording(root, "abc-defg-hij_old", "2026-10-01T00:00:00+00:00", processed=False)
    actions = retention.cleanup_expired_raw(root, days=7, apply=True)
    assert actions[0]["action"] == "skipped_no_processed_artifacts"
    assert (old / "audio").exists()


def test_zero_days_disables_cleanup(tmp_path: Path):
    root = tmp_path / "meetings"
    old = _recording(root, "abc-defg-hij_old", "2026-10-01T00:00:00+00:00")
    actions = retention.cleanup_expired_raw(root, days=0, apply=True)
    assert actions == []
    assert (old / "audio").exists()


def test_skip_paths_never_delete_a_live_recording(tmp_path: Path):
    root = tmp_path / "meetings"
    old = _recording(root, "abc-defg-hij_old", "2026-10-01T00:00:00+00:00")
    actions = retention.cleanup_expired_raw(
        root, days=7, apply=True, skip_paths={str(old.resolve())})
    assert actions == []
    assert (old / "audio").exists()
    assert (old / "processed").exists()


def test_run_retention_uses_settings_folder_and_protects_active_calls(
    tmp_path: Path, monkeypatch,
):
    monkeypatch.setattr(config, "MEETINGS_ROOT", tmp_path / "default-root")
    root = tmp_path / "meetings"
    finished = _recording(root, "abc-defg-hij_finished", "2026-10-01T00:00:00+00:00")
    active = _recording(root, "abc-defg-hij_active", "2026-10-01T00:00:00+00:00")
    shared = _recording(root, "abc-defg-hij_shared", "2026-10-01T00:00:00+00:00")

    meetings = [
        {"recording_path": str(active), "status": "recording", "source": "recorded"},
        {"recording_path": str(shared), "status": "ready", "source": "shared"},
    ]
    settings = {"storage_path": str(root), "retention_days": 7}
    actions = retention.run_retention(settings, meetings, apply=True)

    deleted = {action["recording"] for action in actions
               if action.get("action") == "deleted_raw"}
    assert str(finished) in deleted
    assert not (finished / "audio").exists()
    assert (finished / "processed" / "transcript.jsonl").exists()
    assert (active / "audio").exists()
    assert (shared / "audio").exists()


def test_run_retention_ignores_the_imported_folder(tmp_path: Path, monkeypatch):
    imported = tmp_path / "imported"
    monkeypatch.setattr(config, "IMPORTED_DIR", imported)
    monkeypatch.setattr(config, "MEETINGS_ROOT", tmp_path / "default-root")
    shared = _recording(imported, "abc-defg-hij_shared", "2026-10-01T00:00:00+00:00")
    actions = retention.run_retention(
        {"storage_path": str(imported), "retention_days": 7}, [], apply=True,
    )
    assert actions == []
    assert (shared / "audio").exists()
    assert (shared / "processed").exists()


def test_run_retention_never_is_a_noop(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "MEETINGS_ROOT", tmp_path / "default-root")
    root = tmp_path / "meetings"
    old = _recording(root, "abc-defg-hij_old", "2026-10-01T00:00:00+00:00")
    actions = retention.run_retention(
        {"storage_path": str(root), "retention_days": 0},
        [{"recording_path": str(old), "status": "ready", "source": "recorded"}],
        apply=True,
    )
    assert actions == []
    assert (old / "audio").exists()
