from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend import ollie


class Result:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def make_adapter(tmp_path: Path, status_stdout: str = "not running (no pidfile)\n"):
    cli = tmp_path / "ollie"
    cli.write_text("#!/bin/sh\n", encoding="utf-8")
    calls = []
    popen_kwargs: list[dict] = []

    def run(command, **kwargs):
        calls.append(command)
        return Result(stdout=status_stdout)

    def popen(command, **kwargs):
        calls.append(command)
        popen_kwargs.append(kwargs)
        return object()

    adapter = ollie.OllieAdapter(cli=cli, meetings_root=tmp_path / "meetings",
                                 run=run, popen=popen)
    adapter.popen_kwargs = popen_kwargs
    return adapter, calls


def test_parse_meeting_url():
    assert ollie.parse_meeting_url("https://meet.google.com/abc-defg-hij") == "abc-defg-hij"
    assert ollie.parse_meeting_url("https://meet.google.com/abc-defg-hij?authuser=0") == "abc-defg-hij"
    with pytest.raises(ollie.OllieError) as exc:
        ollie.parse_meeting_url("https://zoom.us/j/123")
    assert exc.value.code == "invalid_meeting_url"


def test_join_launches_detached(tmp_path: Path):
    adapter, calls = make_adapter(tmp_path)
    result = adapter.join("https://meet.google.com/abc-defg-hij", "Ollie")
    assert result["meeting_code"] == "abc-defg-hij"
    join_calls = [call for call in calls if "join" in call]
    assert join_calls
    assert join_calls[0] == [
        str(adapter.cli), "join", "https://meet.google.com/abc-defg-hij", "--name", "Ollie"
    ]


def test_join_passes_the_configured_name_as_one_argv_element(tmp_path: Path):
    adapter, calls = make_adapter(tmp_path)
    result = adapter.join("https://meet.google.com/abc-defg-hij", "Meeting Scribe")
    assert result["display_name"] == "Meeting Scribe"
    join_calls = [call for call in calls if "join" in call]
    assert join_calls[0] == [
        str(adapter.cli), "join", "https://meet.google.com/abc-defg-hij",
        "--name", "Meeting Scribe",
    ]
    assert isinstance(join_calls[0], list)
    assert not adapter.popen_kwargs[0].get("shell")


def test_duplicate_join_is_rejected(tmp_path: Path):
    adapter, _ = make_adapter(tmp_path, status_stdout="running: container ollie-abc\n")
    with pytest.raises(ollie.OllieError) as exc:
        adapter.join("https://meet.google.com/abc-defg-hij")
    assert exc.value.status == 409
    assert exc.value.code == "bot_active"


def test_leave_calls_cli(tmp_path: Path):
    adapter, calls = make_adapter(tmp_path)
    result = adapter.leave()
    assert result["returncode"] == 0
    assert any("leave" in call for call in calls)


def test_derive_status_mapping():
    assert ollie.derive_status({"state": "left"})["status"] == "recorded"
    assert ollie.derive_status(
        {"state": "left", "bot_name": "Scribe"})["agent_name"] == "Scribe"
    assert ollie.derive_status({"state": "leave_requested"})["status"] == "recorded"
    failed = ollie.derive_status({"state": "blocked_by_google_guest_check"})
    assert failed["status"] == "failed"
    assert failed["error"] == "blocked_by_google_guest_check"
    assert ollie.derive_status({"state": "starting"})["status"] == "joining"
    assert ollie.derive_status({"state": "in_call"})["status"] == "recording"


def _write_recording(root: Path, name: str, code: str, started_at: str, state: str = "left"):
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(json.dumps({
        "meeting_code": code,
        "meeting_url": f"https://meet.google.com/{code}",
        "started_at": started_at,
        "state": state,
        "participants": {"p1": "Tushar"},
        "counts": {"frames": 1},
        "joined_duration_s": 90.0,
        "ended_at": started_at,
    }), encoding="utf-8")
    (directory / "events.jsonl").write_text(
        json.dumps({"type": "meeting_joined", "ts_ms": 1000}) + "\n", encoding="utf-8")
    return directory


def test_discover_ignores_apple_double_and_other_codes(tmp_path: Path):
    root = tmp_path / "meetings"
    root.mkdir()
    _write_recording(root, "abc-defg-hij_20261030T000000Z", "abc-defg-hij",
                     "2026-10-30T00:00:00+00:00")
    latest = _write_recording(root, "abc-defg-hij_20261030T010000Z", "abc-defg-hij",
                             "2026-10-30T01:00:00+00:00")
    _write_recording(root, "xyz-abcd-efg_20261030T020000Z", "xyz-abcd-efg",
                     "2026-10-30T02:00:00+00:00")
    (root / "._abc-defg-hij_20261030T030000Z").mkdir()
    adapter = ollie.OllieAdapter(cli=tmp_path / "ollie", meetings_root=root,
                                 run=lambda *a, **k: Result(), popen=lambda *a, **k: None)
    assert adapter.discover("abc-defg-hij") == latest
    since = ollie._parse_iso_ms("2026-10-30T00:30:00Z")
    assert adapter.discover("abc-defg-hij", since_ms=since).name.endswith("T010000Z")


def test_refresh_meeting_reads_meta(tmp_path: Path):
    root = tmp_path / "meetings"
    root.mkdir()
    recording = _write_recording(root, "abc-defg-hij_20261030T000000Z", "abc-defg-hij",
                                 "2026-10-30T00:00:00+00:00")
    adapter = ollie.OllieAdapter(cli=tmp_path / "ollie", meetings_root=root,
                                 run=lambda *a, **k: Result(), popen=lambda *a, **k: None)
    meeting = {"meeting_code": "abc-defg-hij", "created_at": "2026-10-30T00:00:00Z"}
    updates = adapter.refresh_meeting(meeting)
    assert updates["recording_path"] == str(recording)
    assert updates["status"] == "recorded"
    assert updates["participants"] == {"p1": "Tushar"}
    assert updates["duration_ms"] == 90000
