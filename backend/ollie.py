"""Adapter for the Ollie bot CLI and the recording directory contract.

bot/ is owned by a separate component. This module never imports bot Python
modules and never edits bot/ files. It only calls `bot/ollie join|leave|status`
and reads the documented recording output (meta.json and events.jsonl).

The recording drive is exFAT. AppleDouble `._*` files and `.DS_Store` are
ignored everywhere in this module, including the CLI path and directory scans.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from . import config
from .pipeline import io

MEET_URL_RE = re.compile(
    r"^https://meet\.google\.com/([a-z]{3}-[a-z]{4}-[a-z]{3})(?:[/?#].*)?$"
)

JOINING_STATES = {
    "starting", "launching_browser", "warming_profile", "prejoin_loading",
    "joining", "waiting_room", "lobby", "admitted",
}
RECORDING_STATES = {"in_call", "recording", "joined", "joined_call"}
RECORDED_STATES = {"left", "leave_requested", "ended", "removed", "max_duration"}
# Bot states after a normal end of call. A recording is only processed when the
# bot reached one of these; blocked, denied, timeout and crash states never
# enqueue processing.
NORMAL_LEAVE_STATES = {"left", "leave_requested", "ended", "max_duration", "removed"}
ABNORMAL_LEAVE_REASONS = {
    "blocked_by_google_guest_check", "lobby_timeout", "denied", "crashed",
    "meeting_not_started", "unexpected_ui",
}
FAILED_STATES = {
    "blocked_by_google_guest_check": "blocked_by_google_guest_check",
    "lobby_timeout": "lobby_timeout",
    "denied": "denied",
    "crashed": "crashed",
    "meeting_not_started": "meeting_not_started",
    "unexpected_ui": "unexpected_ui",
}
# A failed run that still wrote audible audio is a partial recording. It is
# offered for processing but never auto-processed, because the drop may have
# corrupted the end of the call.
PARTIAL_RECORDING_STATES = {
    "crashed", "unexpected_ui", "meeting_not_started",
    "blocked_by_google_guest_check", "lobby_timeout", "denied",
}
TERMINAL_STATES = NORMAL_LEAVE_STATES | set(FAILED_STATES)


class OllieError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def is_normal_leave(state: str | None, leave_reason: str | None = None) -> bool:
    """True when the bot left on its own after a call, not because it failed."""
    if state not in NORMAL_LEAVE_STATES:
        return False
    return (leave_reason or "") not in ABNORMAL_LEAVE_REASONS


def parse_meeting_url(url: str) -> str:
    match = MEET_URL_RE.match((url or "").strip())
    if not match:
        raise OllieError(
            "invalid_meeting_url",
            "Expected a Google Meet link like https://meet.google.com/abc-defg-hij",
            400,
        )
    return match.group(1)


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


def terminal_event_state(events: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Find the terminal state from events when meta.json is stale or absent.

    `bot_finished` is authoritative. Otherwise the last terminal `bot_state`
    wins. A crash can kill the process after the final flush but before the
    final meta rewrite, so the events file is the fallback.
    """
    found: dict[str, Any] = {"state": None, "leave_reason": None, "detail": None}
    finished = False
    for event in events or []:
        if event.get("type") == "bot_finished":
            state = str(event.get("state") or "")
            if state in TERMINAL_STATES:
                found = {
                    "state": state,
                    "leave_reason": event.get("leave_reason"),
                    "detail": event.get("detail"),
                }
                finished = True
        elif event.get("type") == "bot_state" and not finished:
            state = str(event.get("state") or "")
            if state in TERMINAL_STATES:
                found = {
                    "state": state,
                    "leave_reason": event.get("leave_reason") or found["leave_reason"],
                    "detail": event.get("detail") or found["detail"],
                }
    return found


def recording_has_audio(recording: Path | str) -> bool:
    """True when the recording contains at least one audible WAV chunk."""
    root = Path(recording)
    for row in io.read_jsonl(root / "audio" / "index.jsonl"):
        if row.get("silence"):
            continue
        path = root / str(row.get("file") or "")
        try:
            if path.is_file() and path.stat().st_size > 44:
                return True
        except OSError:
            continue
    for track in io.visible_entries(root / "audio"):
        if not track.is_dir():
            continue
        for chunk in io.visible_entries(track):
            if chunk.suffix.lower() != ".wav":
                continue
            try:
                if chunk.stat().st_size > 44:
                    return True
            except OSError:
                continue
    return False


def derive_status(meta: dict[str, Any], events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Map bot state to the app lifecycle. Never pretends a call was recorded."""
    events = events or []
    state = str(meta.get("state") or "")
    leave_reason = meta.get("leave_reason")
    detail = meta.get("state_detail")
    event_state = terminal_event_state(events)
    # A stale meta that still says recording must not hide a terminal event.
    if event_state["state"] and state not in TERMINAL_STATES:
        state = event_state["state"]
        leave_reason = leave_reason or event_state["leave_reason"]
        detail = detail or event_state["detail"]
    joined = any(event.get("type") == "meeting_joined" for event in events)
    error = None
    if state in FAILED_STATES:
        status = "failed"
        error = FAILED_STATES[state]
    elif state in RECORDED_STATES:
        status = "recorded"
    elif state in RECORDING_STATES or (not state and joined):
        status = "recording"
    elif state in JOINING_STATES:
        status = "joining"
    elif state:
        status = "recording" if joined else "joining"
    else:
        status = "joining"
    if status == "failed":
        error = str(detail or error or state or "bot_failed")
    return {
        "state": state or None,
        "status": status,
        "error": error,
        "leave_reason": leave_reason,
        "state_detail": detail,
        "counts": meta.get("counts") or {},
        "participants": meta.get("participants") or {},
        "agent_name": meta.get("bot_name"),
        "started_at": meta.get("started_at"),
        "ended_at": meta.get("ended_at"),
        "joined_duration_s": meta.get("joined_duration_s"),
    }


def partial_recording_error(state: str | None) -> str:
    reason = {
        "crashed": "the bot crashed during the call",
        "unexpected_ui": "the Meet page changed unexpectedly",
        "meeting_not_started": "the meeting never started",
        "blocked_by_google_guest_check": "Google blocked the guest join",
        "lobby_timeout": "the lobby wait timed out",
        "denied": "the join request was denied",
        "bot_process_died": "the bot process stopped without finishing",
    }.get(str(state or ""), "the bot stopped before the call ended")
    return (f"Partial recording: {reason}. The recording can still be "
            "processed; use Process when you are ready.")


def is_terminal_status(status: str | None) -> bool:
    return status in ("ready", "failed", "needs_review", "cancelled")


class OllieAdapter:
    def __init__(
        self,
        cli: Path | str | None = None,
        meetings_root: Path | str | None = None,
        *,
        run: Callable[..., Any] | None = None,
        popen: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.cli = Path(cli or config.OLLIE_CLI)
        # An explicit root (tests, CLI) wins. Otherwise the stored storage_path
        # setting is the single source of truth, falling back to the portable
        # default from the environment.
        self._meetings_root = Path(meetings_root) if meetings_root else None
        self.run = run or subprocess.run
        self.popen = popen or subprocess.Popen
        self.clock = clock or time.time
        self.timeout = timeout

    @property
    def meetings_root(self) -> Path:
        if self._meetings_root is not None:
            return self._meetings_root
        configured = None
        try:
            from . import store

            configured = store.get_settings().get("storage_path")
        except Exception:
            configured = None
        return Path(str(configured) if configured else config.MEETINGS_ROOT)

    @meetings_root.setter
    def meetings_root(self, value: Path | str) -> None:
        self._meetings_root = Path(value)

    # ------------------------------------------------------------------ CLI
    def _cli(self, args: list[str]) -> Any:
        if not self.cli.exists():
            raise OllieError("bot_unavailable", f"bot CLI not found: {self.cli}", 503)
        return self.run(
            [str(self.cli), *args],
            capture_output=True,
            text=True,
            timeout=self.timeout,
            cwd=str(self.cli.parent),
        )

    def status_text(self) -> str:
        try:
            result = self._cli(["status"])
        except (OSError, subprocess.SubprocessError, OllieError):
            # Status polling must never 500 because the bot CLI is missing or
            # the OS refused the call. The join and leave paths still report
            # the missing CLI.
            return ""
        stdout = getattr(result, "stdout", "") or ""
        return stdout

    def is_active(self) -> bool:
        first_line = self.status_text().strip().splitlines()
        if not first_line:
            return False
        return first_line[0].lower().startswith("running")

    # ----------------------------------------------------------------- join
    def join(self, meeting_url: str,
             display_name: str = config.DEFAULT_SETTINGS["agent_name"]) -> dict[str, Any]:
        meeting_code = parse_meeting_url(meeting_url)
        if self.is_active():
            raise OllieError(
                "bot_active",
                f"{display_name} is already in a meeting. Leave it before starting another.",
                409,
            )
        launched_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
        # Pass the folder explicitly so the bot and the app always agree, even
        # when the backend was started from a shell without the .env loaded.
        env = dict(os.environ)
        env["OLLIE_MEETINGS_ROOT"] = str(self.meetings_root)
        try:
            self.popen(
                [str(self.cli), "join", meeting_url, "--name", display_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                cwd=str(self.cli.parent),
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OllieError(
                "bot_launch_failed", f"Could not start {display_name}: {exc}", 503
            ) from exc
        return {
            "meeting_code": meeting_code,
            "meeting_url": meeting_url,
            "display_name": display_name,
            "launched_at": launched_at,
            "status": "joining",
        }

    def leave(self, display_name: str = "the agent") -> dict[str, Any]:
        try:
            result = self._cli(["leave"])
        except (OSError, subprocess.SubprocessError) as exc:
            raise OllieError(
                "bot_leave_failed", f"Could not ask {display_name} to leave: {exc}", 503
            ) from exc
        return {
            "returncode": int(getattr(result, "returncode", 0) or 0),
            "stdout": (getattr(result, "stdout", "") or "")[-2000:],
        }

    # ------------------------------------------------------------- discovery
    def discover(self, meeting_code: str, since_ms: int | None = None) -> Path | None:
        if not self.meetings_root.is_dir():
            return None
        candidates: list[tuple[int, Path]] = []
        for entry in io.visible_entries(self.meetings_root):
            if not entry.is_dir() or io.is_ignored_name(entry.name):
                continue
            meta = io.read_json(entry / "meta.json", default=None)
            if not isinstance(meta, dict):
                continue
            code = str(meta.get("meeting_code") or "")
            if code != meeting_code and not entry.name.startswith(f"{meeting_code}_"):
                continue
            started = _parse_iso_ms(meta.get("started_at"))
            if started is None:
                started = int(entry.stat().st_mtime * 1000)
            if since_ms is not None and started + 5000 < since_ms:
                continue
            candidates.append((started, entry))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        return candidates[-1][1]

    def read_state(self, recording: Path | str) -> dict[str, Any]:
        recording = Path(recording)
        meta = io.read_json(recording / "meta.json", default={}) or {}
        events = io.read_jsonl(recording / "events.jsonl")
        state = derive_status(meta, events)
        state["recording_path"] = str(recording)
        return state

    # --------------------------------------------------------------- meeting
    def refresh_meeting(self, meeting: dict[str, Any]) -> dict[str, Any]:
        """Return update fields for a DB meeting row from the recording output."""
        meeting_code = str(meeting.get("meeting_code") or "")
        since = _parse_iso_ms(meeting.get("created_at"))
        recording = self.discover(meeting_code, since_ms=since)
        if recording is None:
            return {}
        state = self.read_state(recording)
        updates: dict[str, Any] = {
            "recording_path": str(recording),
            "status": state["status"],
            "error": state["error"],
            "participants": state["participants"],
            "counts": state["counts"],
            "ended_at": state["ended_at"],
            "bot_state": state.get("state"),
            "leave_reason": state.get("leave_reason"),
        }
        if state.get("agent_name"):
            updates["agent_name"] = state["agent_name"]
        if state.get("started_at"):
            updates["joined_at"] = state["started_at"]
        duration = state.get("joined_duration_s")
        if isinstance(duration, (int, float)):
            updates["duration_ms"] = int(float(duration) * 1000)
        # A failed run that still captured audio is a partial recording, not a
        # dead end. Keep it out of the automatic path and offer Process.
        if (updates.get("status") == "failed"
                and state.get("state") in PARTIAL_RECORDING_STATES
                and recording_has_audio(recording)):
            updates["status"] = "recorded"
            updates["error"] = partial_recording_error(state.get("state"))
        return updates

    def find_active_recording(self, meeting_code: str, since_ms: int | None = None) -> Path | None:
        return self.discover(meeting_code, since_ms=since_ms)


def read_latest_error(meetings: list[dict[str, Any]]) -> str | None:
    """Report the newest meeting's error, or None when that run is healthy.

    Only the newest meeting counts. Scanning older rows would keep showing a
    failure from a previous call, for example bot_process_died, while a fresh
    join is running fine. A new join is always the newest row, so it clears the
    stale message immediately.
    """
    if not meetings:
        return None
    newest = meetings[0]
    if newest.get("status") == "failed" and newest.get("error"):
        return str(newest["error"])
    return None
