"""Ollie bot: launch Chrome, join the Meet, capture, monitor, leave."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import queue
import random
import re
import secrets
import signal
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from selenium.common.exceptions import TimeoutException, WebDriverException

from . import browser, config, meet_selectors as S
from .capture import MeetingStore
from .chat_commands import ChatController
from .capture_server import CaptureServer
from .meet_ui import MeetUI, log
from .storage_guard import check_meetings_root, ensure_meetings_root


# How long a Leave control after a lobby may go unconfirmed by the roster
# before the bot counts itself admitted anyway.
ADMISSION_STATUS_GRACE_S = 10.0


class BotExit(Exception):
    def __init__(self, reason: str, exit_code: int = 1, detail: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.exit_code = exit_code
        self.detail = detail


# Why the call ended, in a name a caller can act on. The terminal state is
# "left" whenever the bot was in the call and clicked Leave; leave_reason
# records which condition triggered it.
LEAVE_REASON_FOR_OUTCOME = {
    "leave_requested": "manual",
    "interrupted": "interrupted",
    "alone_timeout": "alone_timeout",
    "max_duration": "max_duration",
    "ended": "meeting_ended",
    "removed": "removed",
    "denied": "denied",
    "blocked_by_google_guest_check": "blocked_by_google_guest_check",
    "lobby_timeout": "lobby_timeout",
    "meeting_not_started": "not_started",
    "meeting_not_found": "not_found",
    "lost_call": "lost_call",
    "crashed": "error",
    "unexpected_ui": "error",
    "storage_unavailable": "error",
    "name_entry_failed": "error",
    "join_button_failed": "error",
    "capture_socket_failed": "error",
}


def resolve_terminal_state(outcome: str, joined: bool, left: bool,
                           exit_code: int) -> tuple[str, str]:
    """Return (terminal state, leave_reason) for the final meta record.

    A clean or attempted leave after joining records the terminal state "left".
    A run that never joined, or died before the Leave click, keeps its outcome
    as the state so a caller can tell a block or a crash from a normal leave.
    """
    outcome = outcome or ("failed" if exit_code else "left")
    leave_reason = LEAVE_REASON_FOR_OUTCOME.get(outcome, outcome)
    if joined and left:
        return "left", leave_reason
    return outcome, leave_reason


@dataclass
class BotOptions:
    url: str
    output_dir: Path
    name: str = "Ollie"
    max_minutes: float = 180.0
    mode: str = config.DEFAULT_MODE
    lobby_timeout_minutes: float = 15.0
    not_started_timeout_minutes: float = 20.0
    alone_seconds: float = config.ALONE_TIMEOUT_S
    warmup: bool = True
    join_dwell: float = 2.5
    block_retries: int = 1
    block_backoff_s: float = 90.0
    extra_flags: list = field(default_factory=list)
    video_pixel_delta: float = config.VIDEO_PIXEL_DELTA
    video_change_ratio: float = config.VIDEO_MIN_CHANGED_RATIO
    video_keyframe_seconds: float = config.VIDEO_FORCE_KEYFRAME_S
    camera_on: bool = config.CAMERA_ON


def meeting_code(url: str) -> str:
    parsed = urlparse(url)
    if "meet.google.com" not in (parsed.netloc or ""):
        raise ValueError("not a Google Meet URL")
    match = re.search(r"/([a-z0-9]{3,}-[a-z0-9]{3,}-[a-z0-9]{3,})(?:$|[/?#])",
                      parsed.path + "/")
    if match:
        return match.group(1)
    match = re.search(r"/([a-z0-9-]{5,})", parsed.path)
    if match:
        return match.group(1)
    raise ValueError("could not find a meeting code in the URL")


def utc_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def unique_output_dir(root: Path, code: str) -> Path:
    base = root / f"{code}_{utc_stamp()}"
    candidate = base
    index = 2
    while candidate.exists():
        candidate = base.with_name(f"{base.name}-{index}")
        index += 1
    return candidate


class OllieBot:
    def __init__(self, options: BotOptions):
        self.options = options
        self.code = meeting_code(options.url)
        self.store: MeetingStore | None = None
        self.server: CaptureServer | None = None
        self.session: browser.BrowserSession | None = None
        self.ui: MeetUI | None = None
        self.driver = None
        self.stop_requested = False
        self.stop_reason = "leave_requested"
        self.finalized = False
        self.joined_at: float | None = None
        self.left = False
        self.alone_since: float | None = None
        self.last_media_off = 0.0
        self.last_tile_tick = 0.0
        self.last_captions_check = 0.0
        self.last_mount_check = 0.0
        self.last_health = 0.0
        self.last_counts = 0.0
        self.last_console_drain = 0.0
        self.last_ws_check = 0.0
        self.not_joined_polls = 0
        self.exit_code = 0
        self.block_cookie_clears = 0
        self.token = secrets.token_urlsafe(24)
        # One profile across joins so ordinary Google cookies survive and the
        # warm-up visit is only needed on first run or after seven days.
        self.profile = config.bot_profile_dir()
        self.peak_participants = 0
        self.last_dialog_check = 0.0
        self.chat: ChatController | None = None
        self.chat_retry_at = 0.0
        # Running counts for the camera tile's idle line.
        self.tile_counts = {"bookmarks": 0, "actions": 0}

    # ------------------------------------------------------------------ helpers
    def state(self, state: str, detail: str | None = None) -> None:
        log(f"state: {state}" + (f" ({detail})" if detail else ""))
        if self.store:
            self.store.event("bot_state", state=state, detail=detail)
            self.store.meta.update(state=state, state_detail=detail,
                                   counts=self.store.counts(),
                                   participants=self.store.names)

    def event(self, event_type: str, **fields) -> None:
        if self.store:
            self.store.event(event_type, **fields)

    def _epoch_ms(self) -> int | None:
        """Meeting time zero (admission), the base of chat reply times."""
        return int(self.joined_at * 1000) if self.joined_at else None

    def _signal(self, signum, _frame) -> None:
        self.stop_requested = True
        self.stop_reason = "leave_requested" if signum == signal.SIGTERM else "interrupted"
        log(f"signal {signum} received; will leave gracefully")

    def _install_signals(self) -> None:
        signal.signal(signal.SIGTERM, self._signal)
        signal.signal(signal.SIGINT, self._signal)

    def _check_mount(self, final: bool = False) -> None:
        result = check_meetings_root(str(self.options.output_dir))
        if not result.ok:
            self.event("storage_error", message=result.message)
            raise BotExit("storage_unavailable", 2, result.message)
        if final or time.time() - self.last_mount_check > 30:
            self.last_mount_check = time.time()
            for warning in result.warnings:
                log(f"storage warning: {warning}")

    # ------------------------------------------------------------------- launch
    def _launch(self) -> None:
        self.state("launching_browser")
        front_before = browser.frontmost_app()
        profile = self.profile
        log_dir = self.options.output_dir / "debug"
        leftovers = browser.cleanup_leftovers(profile)
        if leftovers["chrome"] or leftovers["chromedriver"]:
            self.event("leftovers_killed", **leftovers)
        self.session = browser.launch(self.options.mode, profile, log_dir,
                                      extra_flags=self.options.extra_flags)
        self.driver = self.session.driver
        # Guest joins use humanized input: real X11 input for the name, media
        # toggles, and Ask to join. That is only possible with a headed
        # browser on a display.
        humanized = (self.options.mode == "headed" and
                     bool(os.environ.get("DISPLAY")))
        self.ui = MeetUI(self.driver, event=self.event, humanized=humanized)
        self.chat = ChatController(self.ui, self.event, self._epoch_ms,
                                   bot_name=self.options.name,
                                   on_command=self._note_tile_command)

        try:
            self.driver.set_page_load_timeout(60)
        except WebDriverException:
            pass

        # Wait for the window to report its bounds instead of a fixed sleep.
        self._wait_for_browser_window()
        if self.session.lock_cleared:
            self.event("profile_lock_cleared", files=self.session.lock_cleared)
        front_after = browser.frontmost_app()
        app_type = browser.application_type(
            config.CHROME_BUNDLE_ID if self.options.mode == "agent"
            else config.CHROME_PROCESS_NAME)
        bounds = browser.window_bounds(self.driver)
        flags = browser.chrome_flags(profile, self.options.mode)
        try:
            capabilities = self.driver.capabilities or {}
        except WebDriverException:
            capabilities = {}
        self.store.meta.update(
            browser_mode=self.options.mode,
            chrome_binary=str(config.VENDOR_CHROME_BIN),
            chrome_version=capabilities.get("browserVersion") or config.CHROME_VERSION,
            chrome_name=capabilities.get("browserName") or "",
            chrome_flags=flags,
            lna_checks_disabled=browser.lna_checks_disabled(),
            chromedriver=str(config.CHROMEDRIVER),
            profile=str(profile),
            devtools_port=self.session.devtools_port,
            attached=self.session.attached,
            frontmost_before=front_before,
            frontmost_after_launch=front_after,
            application_type=app_type,
            window_bounds=bounds,
        )
        self.event("browser_launched", mode=self.options.mode,
                   frontmost_before=front_before, frontmost_after=front_after,
                   application_type=app_type, window_bounds=bounds,
                   lna_checks_disabled=browser.lna_checks_disabled())
        if self.options.mode == "agent" and front_after == config.CHROME_PROCESS_NAME:
            self.event("focus_warning", message="agent Chrome became the frontmost app")

    def _wait_for_browser_window(self, timeout: float = 1.0) -> None:
        """Poll for the browser window instead of sleeping a fixed second."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if browser.window_bounds(self.driver) is not None:
                return
            time.sleep(0.1)

    def _prepare_page(self) -> None:
        assert self.server and self.session
        browser.install_payload(
            self.driver, self.server.port, self.token, selftest=False,
            video_detection={
                "pixelDelta": self.options.video_pixel_delta,
                "minChangedRatio": self.options.video_change_ratio,
                "forceKeyframeMs": self.options.video_keyframe_seconds * 1000.0,
            },
        )
        try:
            self.driver.execute_cdp_cmd(
                "Browser.grantPermissions",
                {"origin": "https://meet.google.com",
                 "permissions": ["geolocation", "audioCapture", "displayCapture",
                                 "videoCapture"]},
            )
        except WebDriverException as exc:
            log(f"could not grant browser permissions: {exc}")

    # -------------------------------------------------------------------- prejoin
    def _warm_up_profile(self, force: bool = False) -> None:
        """Give the guest profile some ordinary Google cookies.

        A profile that goes straight to a Meet join request with no Google
        cookies and no browsing history is a weak signal for Google's risk
        check. Visiting google.com first, as a person following a link would,
        sets the ordinary consent and NID cookies in the same profile.

        The profile now persists between joins, so this only runs on the first
        run, when the cookie store is missing, or when the recorded warm-up is
        older than seven days.
        """
        if not self.options.warmup or self.driver is None:
            return
        if not force and not config.profile_needs_warmup(self.profile):
            self.event("warmup_skipped", reason="profile has recent Google cookies")
            log("profile warm-up skipped: profile has recent Google cookies")
            return
        try:
            self.state("warming_profile", "visiting google.com before the meeting")
            self.driver.get("https://www.google.com/")
            self._sleep(random.uniform(6.0, 10.0))
            config.record_profile_warmup(self.profile)
            self.event("profile_warmed")
        except Exception as exc:
            log(f"profile warm-up skipped: {exc}")

    def _open_prejoin(self) -> str:
        assert self.ui is not None
        deadline = time.time() + self.options.not_started_timeout_minutes * 60
        attempt = 0
        unknown_streak = 0
        if not getattr(self, "_warmed_up", False):
            self._warmed_up = True
            self._warm_up_profile()
        while not self.stop_requested:
            attempt += 1
            self.state("prejoin_loading", f"attempt {attempt}")
            try:
                self.driver.set_page_load_timeout(30)
                # Move the real pointer to a plausible resting point before
                # the page loads, as a person's pointer would be somewhere.
                self.ui.position_mouse()
                self.driver.get(self.options.url)
            except TimeoutException as exc:
                log(f"navigation load timeout, polling page anyway: {str(exc)[:120]}")
            except WebDriverException as exc:
                log(f"navigation failed: {exc}")
                if time.time() >= deadline:
                    raise BotExit("meeting_not_started", 1, str(exc))
                self._sleep(5)
                continue

            state = self.ui.wait_for_state(
                {"prejoin_guest_choice", "prejoin_name", "prejoin_join",
                 "joined", "lobby", "blocked", "not_found", "denied",
                 "removed", "ended", "unexpected"},
                timeout=30,
            )
            log(f"prejoin state: {state}")

            if state == "prejoin_guest_choice":
                # Signed-out guests now see a "Continue as guest" choice
                # before the name form. Click it in place; reloading would
                # only show the same choice page again.
                if not self.ui.click_guest_choice():
                    log("could not click Continue as guest; retrying")
                    if time.time() >= deadline:
                        debug = self.ui.save_debug(self.options.output_dir / "debug",
                                                   "prejoin-guest-choice")
                        self.event("unexpected_ui", stage="prejoin", **debug)
                        raise BotExit("meeting_not_started", 1,
                                      "could not click Continue as guest")
                    self._sleep(5)
                    continue
                self.event("guest_choice_clicked", attempt=attempt)
                if not self.ui.wait_for_name_input(timeout=15.0):
                    debug = self.ui.save_debug(self.options.output_dir / "debug",
                                               "prejoin-guest-choice")
                    self.event("unexpected_ui", stage="prejoin", **debug)
                    raise BotExit("unexpected_ui", 1,
                                  "guest choice did not open the name form")
                state = "prejoin_name"
                self.event("prejoin_ready", state=state, attempt=attempt)
                self._connect_capture_ws()
                return state
            if state in ("prejoin_name", "prejoin_join", "joined", "lobby"):
                self.event("prejoin_ready", state=state, attempt=attempt)
                self._connect_capture_ws()
                return state
            if state == "unknown":
                unknown_streak += 1
                debug = self.ui.save_debug(self.options.output_dir / "debug",
                                           "prejoin-unknown")
                self.event("prejoin_unknown", attempt=attempt, **debug)
                if unknown_streak >= 3:
                    raise BotExit("unexpected_ui", 1,
                                  "Meet's join page changed; screenshot saved in debug/")
            else:
                unknown_streak = 0
            if state == "not_found":
                self.ui.save_debug(self.options.output_dir / "debug", "prejoin-not-found")
                raise BotExit("meeting_not_found", 1, "Meet rejected the meeting code")
            if state in ("denied", "removed", "ended"):
                raise BotExit(state, 1, f"prejoin page reported {state}")
            if state == "blocked":
                if self.block_cookie_clears < 2:
                    self.block_cookie_clears += 1
                    self._clear_meet_block_cookie()
                    self.event("blocked_cookie_cleared", attempt=self.block_cookie_clears)
                    self._sleep(2)
                    continue
                self.state("meeting_not_started",
                           "Google Meet is not accepting a join yet")
                if time.time() + 30 > deadline:
                    self.ui.save_debug(self.options.output_dir / "debug",
                                       "not-started-timeout")
                    raise BotExit("meeting_not_started", 1, "retry window exhausted")
                log("meeting not started or blocked; retrying in 30 s")
                self._sleep(30)
                continue
            if state == "unexpected":
                debug = self.ui.save_debug(self.options.output_dir / "debug",
                                           "prejoin-unexpected")
                self.event("unexpected_ui", stage="prejoin", **debug)
                raise BotExit("unexpected_ui", 1, "unexpected pre-join page")

            if time.time() >= deadline:
                debug = self.ui.save_debug(self.options.output_dir / "debug",
                                           "prejoin-unknown")
                self.event("unexpected_ui", stage="prejoin", **debug)
                raise BotExit("meeting_not_started", 1,
                              "could not reach the pre-join screen")
            self._sleep(30)
        raise BotExit("interrupted", 0, "stop requested during pre-join")

    def _connect_capture_ws(self, attempts: int = 20) -> bool:
        """Open the capture websocket after the Meet document exists.

        Chrome 156 crashed its renderer when a document-start script opened the
        socket, so the payload only defines connect() and Python calls it here.
        """
        assert self.server is not None
        for index in range(attempts):
            try:
                result = self.driver.execute_script(
                    "const capture = window.ollieCapture;"
                    "if (!capture || !capture.ready) return 'not-ready';"
                    "capture.connect();"
                    "return capture.socketState() >= 0 ? 'ok' : 'connecting';"
                )
            except (TimeoutException, WebDriverException) as exc:
                log(f"websocket connect attempt {index + 1} failed: {str(exc)[:120]}")
                self._sleep(1.0)
                continue
            if result == "ok":
                deadline = time.time() + 10
                while time.time() < deadline and self.server.connections == 0:
                    time.sleep(0.2)
                connected = self.server.connections > 0
                self.event("capture_socket_connect_requested",
                           connected=connected,
                           connections=self.server.connections,
                           events=self.server.connection_events[-3:])
                if connected:
                    log("capture websocket connected from the page")
                    return True
                log("websocket opened in page but the receiver saw no connection")
            self._sleep(0.5)
        self.event("capture_socket_failed")
        log("ERROR: capture websocket could not be connected")
        return False

    def _clear_meet_block_cookie(self) -> None:
        for domain in ("meet.google.com", ".meet.google.com"):
            try:
                self.driver.execute_cdp_cmd(
                    "Network.deleteCookies", {"name": "OTZ", "domain": domain}
                )
            except WebDriverException:
                pass
        log("cleared Meet OTZ block cookie")

    def _sleep(self, seconds: float) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.stop_requested:
                raise BotExit("interrupted", 0, "stop requested")
            time.sleep(0.25)

    def _prejoin_and_join(self) -> None:
        assert self.ui is not None
        state = self._open_prejoin()
        if state == "joined":
            self._on_joined("already_joined")
            return
        self._fill_identity_and_join(state)
        self._wait_for_admission()

    def _fill_identity_and_join(self, state: str) -> None:
        """Fill the guest name if needed, turn media off, click join."""
        assert self.ui is not None
        if state == "prejoin_name":
            self._fill_name_or_fail()
        elif state == "prejoin_join":
            if self.ui.is_guest_page():
                # Ask to join can appear while the name input is still
                # animating in. Wait for it and fill it; a guest join with an
                # empty name is never valid.
                if not self.ui.wait_for_name_input(timeout=5.0):
                    debug = self.ui.save_debug(self.options.output_dir / "debug",
                                               "name-input")
                    self.event("unexpected_ui", stage="name", **debug)
                    raise BotExit("name_entry_failed", 1,
                                  "guest page has no name input")
                self._fill_name_or_fail()
            else:
                self.event("name_input_absent",
                           message="joining without entering a name")
                self.event("name_filled", input_present=False)

        self.ui.turn_off_media_inputs(camera=not self.options.camera_on)
        # A person does not finish the pre-join form and click Ask to join
        # within the same second. Dwell briefly and move the real pointer
        # before the trusted click.
        dwell = self.options.join_dwell
        if dwell > 0:
            self.ui.position_mouse()
            self._sleep(random.uniform(dwell, dwell + 2.0))
        self.state("joining")
        if not self.ui.click_join(timeout=60):
            debug = self.ui.save_debug(self.options.output_dir / "debug", "join-button")
            self.event("unexpected_ui", stage="join_button", **debug)
            raise BotExit("join_button_failed", 1)
        self.event("join_clicked", dwell_s=dwell)

    def _fill_name_or_fail(self) -> None:
        assert self.ui is not None
        if not self.ui.fill_name(self.options.name):
            debug = self.ui.save_debug(self.options.output_dir / "debug",
                                       "name-input")
            self.event("unexpected_ui", stage="name", **debug)
            raise BotExit("name_entry_failed", 1)
        self.event("name_filled", input_present=True)

    def _wait_for_admission(self) -> None:
        """Wait for admission and handle Google's guest risk block.

        Right after Ask to join, "You can't join this video call" plus "Your
        meeting is safe" is Google's guest risk check, not a host decision.
        Repeating Ask to join raises suspicion, so retry at most
        block_retries times, after a long backoff and a fresh warm-up, then
        exit with blocked_by_google_guest_check.
        A real denial uses different text and stays terminal, as do removal
        and an ended meeting.

        Meet's no-host-yet page carries the same wording as the risk block in
        a personal-Gmail meeting, so the two cannot be told apart after the
        click. They are documented as indistinguishable. A meeting whose
        pre-join page never loads is still handled by _open_prejoin, which
        retries every 30 s as meeting_not_started.
        """
        assert self.ui is not None
        deadline = time.time() + self.options.lobby_timeout_minutes * 60
        not_started_deadline = time.time() + self.options.not_started_timeout_minutes * 60
        lobby_seen = False
        block_attempts = 0
        leave_seen_at: float | None = None
        while time.time() < deadline:
            if self.stop_requested:
                raise BotExit("interrupted", 0, "stop requested in lobby")
            state = self.ui.classify()
            if state == "joined":
                # Meet shows the in-call controls in the waiting room too.
                # After a lobby, wait briefly for the roster to report the
                # bot's own status before calling it admitted.
                now = time.time()
                leave_seen_at = leave_seen_at or now
                if (lobby_seen and self.ui.self_status() == 0
                        and now - leave_seen_at < ADMISSION_STATUS_GRACE_S):
                    self._sleep(1.0)
                    continue
                self._on_joined("admitted")
                return
            leave_seen_at = None
            if state == "lobby":
                if not lobby_seen:
                    lobby_seen = True
                    self.state("lobby", "waiting to be admitted")
                self._sleep(1.0)
                continue
            if state == "blocked":
                # Only an explicit no-host phrase (without the risk wording)
                # is treated as a not-started meeting. In practice Meet shows
                # the risk wording in both cases.
                if not self.ui.is_risk_block() and self.ui.is_not_started_text():
                    self.state("meeting_not_started",
                               "Meet says the host has not started the call")
                    if time.time() >= not_started_deadline:
                        debug = self.ui.save_debug(
                            self.options.output_dir / "debug",
                            "not-started-timeout")
                        self.event("unexpected_ui", stage="not_started_timeout",
                                   **debug)
                        raise BotExit("meeting_not_started", 1,
                                      "no host joined within the retry window")
                    self._sleep(30)
                    continue

                block_attempts += 1
                if block_attempts == 1:
                    debug = self.ui.save_debug(self.options.output_dir / "debug",
                                               "admission-risk-block")
                    self.event("google_block", stage="admission",
                               attempt=block_attempts, **debug)
                else:
                    self.event("google_block", stage="admission",
                               attempt=block_attempts)
                if block_attempts > self.options.block_retries:
                    debug = self.ui.save_debug(self.options.output_dir / "debug",
                                               "admission-risk-block-final")
                    self.event("google_guest_risk_block",
                               attempts=block_attempts, **debug)
                    raise BotExit(
                        "blocked_by_google_guest_check", 1,
                        "Google's guest risk check rejected this join "
                        "(\"You can't join this video call\" / \"Your meeting "
                        "is safe\"). Google rejected the guest join; wait and "
                        "retry later or ask the host to check meeting access.")
                backoff = max(1.0, self.options.block_backoff_s)
                self.state("blocked_by_google_guest_check",
                           f"guest risk check; retrying in {backoff:.0f} s "
                           f"(attempt {block_attempts} of "
                           f"{self.options.block_retries})")
                self._sleep(backoff)
                if self.stop_requested:
                    raise BotExit("interrupted", 0, "stop requested in lobby")
                # Fresh warm-up on the same profile, then a full reload and a
                # new join. This is the pattern that got through before.
                self._warm_up_profile(force=True)
                state = self._open_prejoin()
                if state == "joined":
                    self._on_joined("admitted")
                    return
                self._fill_identity_and_join(state)
                lobby_seen = False
                continue
            if state in ("denied", "removed", "ended"):
                self.ui.save_debug(self.options.output_dir / "debug",
                                   f"admission-{state}")
                raise BotExit(state, 1, f"admission ended with {state}")
            self._sleep(1.0)

        debug = self.ui.save_debug(self.options.output_dir / "debug", "lobby-timeout")
        self.event("unexpected_ui", stage="lobby_timeout", **debug)
        raise BotExit("lobby_timeout", 1, "nobody admitted the bot in time")

    def _on_joined(self, how: str) -> None:
        assert self.ui is not None
        self.joined_at = time.time()
        self.state("joined", how)
        if self.store:
            self.store.set_epoch(int(self.joined_at * 1000))
        self.event("meeting_joined", how=how, meeting_code=self.code)
        # Accept media immediately. Waiting for enableMedia() below would drop
        # the first seconds of audio.
        try:
            self.driver.execute_script(
                "window.ollieCapture && (window.ollieCapture.mediaEnabled = true);"
                " return true;")
        except WebDriverException:
            pass
        self._sleep(2.0)
        self.ui.handle_recording_dialogs()
        self.ui.turn_off_media_inputs(camera=not self.options.camera_on)
        if not self.ui.enable_captions(timeout=60):
            self.event("captions_unavailable")
            log("warning: could not confirm that Meet captions are on")
        self._start_media_sending()
        self._check_visibility()
        if self.ui is not None:
            self.ui.set_tile_state({"kind": "idle"})
            self._tick_tile(time.time())
        self._start_chat()
        self._dump_console("joined")
        if self.store:
            self.store.emit_health()
            self.last_health = time.time()

    def _check_visibility(self) -> None:
        """Log document.visibilityState after join (visible on Xvfb)."""
        try:
            visibility = dict(self.driver.execute_script(
                "return {state: document.visibilityState,"
                " hidden: document.hidden, focus: document.hasFocus()};") or {})
        except WebDriverException as exc:
            visibility = {"error": str(exc)}
        visible = visibility.get("state") == "visible"
        self.event("page_visibility", visible=visible, **visibility)
        log(f"page visibility: {visibility}")

    def _start_media_sending(self) -> None:
        state = self.ui.media_status() if self.ui else {}
        self.event("capture_socket_state", **state)
        if state.get("ws") != 1:
            # Joining may replace the document. Reconnect once before failing.
            self.event("capture_socket_reconnect", state=state.get("ws"),
                       stage="joined")
            self._connect_capture_ws(attempts=10)
            self._sleep(1.0)
            state = self.ui.media_status() if self.ui else {}
        if state.get("ws") != 1:
            debug = self.ui.save_debug(self.options.output_dir / "debug",
                                       "socket-not-open")
            self.event("unexpected_ui", stage="capture_socket", **debug)
            raise BotExit("capture_socket_failed", 1, f"websocket state {state}")
        try:
            self.driver.set_script_timeout(20)
            result = self.driver.execute_async_script(
                """
                const done = arguments[arguments.length - 1];
                const capture = window.ollieCapture;
                if (!capture) { done('no capture'); return; }
                capture.mediaEnabled = true;
                Promise.resolve(capture.enableMedia())
                    .then(() => done('ok'))
                    .catch((error) => done('partial: ' + String(error)));
                """
            )
            log(f"media sending: {result}")
        except WebDriverException as exc:
            log(f"enableMedia failed, setting the flag directly: {exc}")
            try:
                self.driver.execute_script(
                    "window.ollieCapture && (window.ollieCapture.mediaEnabled = true);")
            except WebDriverException:
                pass
        time.sleep(1.0)
        try:
            status = self.ui.media_status()
            self.event("media_sending_status", **status)
            log(f"media sending status: {status}")
        except WebDriverException:
            pass

    # ---------------------------------------------------------------------- chat
    def _start_chat(self) -> bool:
        """Open the chat panel and attach the page's message observer."""
        assert self.ui is not None
        try:
            opened = self.ui.open_chat()
            result = (self.ui.attach_chat() if opened
                      else {"ok": False, "reason": "chat_panel_unavailable"})
        except WebDriverException as exc:
            result = {"ok": False, "reason": f"webdriver: {str(exc)[:120]}"}
        ok = bool(result.get("ok"))
        self.event("chat_attached" if ok else "chat_unavailable", **result)
        log(f"chat: {result}")
        # A failed attach is retried from the monitor's 15 s checks, at most
        # once a minute so a host-disabled chat is not clicked at constantly.
        self.chat_retry_at = 0.0 if ok else time.time() + 60.0
        return ok

    def _check_chat(self, now: float) -> None:
        assert self.ui is not None
        if now < self.chat_retry_at or self.ui.chat_attached():
            return
        self.event("chat_reattach")
        self._start_chat()

    def _note_tile_command(self, record: dict) -> None:
        """Count a handled command for the tile's idle line."""
        if record.get("ok") and record.get("kind") in ("bookmark", "action"):
            self.tile_counts[record["kind"] + "s"] += 1

    def _handle_chat(self, payload: dict, execute: bool = True) -> None:
        if self.chat is None:
            return
        try:
            record = self.chat.handle_payload(payload, execute=execute)
        except Exception as exc:  # chat must never take the call down
            self.event("chat_error", error=repr(exc)[:300])
            return
        if record:
            log(f"chat command {record.get('kind')}: ok={record.get('ok')} "
                f"reply_sent={record.get('reply_sent')}")

    def _drain_chat(self, execute: bool = True) -> None:
        if self.store is None:
            return
        while True:
            try:
                payload = self.store.chat_messages.get_nowait()
            except queue.Empty:
                return
            self._handle_chat(payload, execute=execute)

    def _wait_for_chat(self, timeout: float) -> None:
        """The monitor's pause: returns early when a chat message arrives."""
        if self.store is None:
            time.sleep(timeout)
            return
        try:
            payload = self.store.chat_messages.get(timeout=timeout)
        except queue.Empty:
            return
        self._handle_chat(payload)
        self._drain_chat()

    # ------------------------------------------------------------------- monitor
    def _monitor(self) -> None:
        assert self.ui is not None
        started = time.time()
        next_participant_check = 0.0
        while True:
            if self.stop_requested:
                raise BotExit(self.stop_reason, 0)
            elapsed = time.time() - started
            if elapsed > self.options.max_minutes * 60:
                raise BotExit("max_duration", 0)

            try:
                self._drain_status_queue()
                state = self.ui.classify()
                if state in ("ended", "removed", "denied"):
                    self.event("meeting_transition", state=state)
                    raise BotExit(state, 0)
                if state != "joined":
                    self.not_joined_polls += 1
                    if self.not_joined_polls >= 5:
                        removed = self.ui.check_removed_or_ended()
                        if removed:
                            raise BotExit(removed, 0)
                        debug = self.ui.save_debug(self.options.output_dir / "debug",
                                                   "lost-call")
                        self.event("unexpected_ui", stage="lost_call",
                                   observed=state, **debug)
                        raise BotExit("lost_call", 1,
                                      f"left the call UI while state was {state}")
                else:
                    self.not_joined_polls = 0

                now = time.time()
                if now - self.last_media_off > 15:
                    self.last_media_off = now
                    self.ui.turn_off_media_inputs(attempts=2,
                                                  camera=not self.options.camera_on)

                if now - self.last_tile_tick >= 1.0:
                    self.last_tile_tick = now
                    self._tick_tile(now)

                # Consent dialogs and end/removal notices are checked here as
                # well as on the page, so the two sides back each other up.
                if now - self.last_dialog_check > 15:
                    self.last_dialog_check = now
                    self.ui.handle_recording_dialogs()
                    removed = self.ui.check_removed_or_ended()
                    if removed:
                        raise BotExit(removed, 0)
                    self._check_chat(now)

                if now - self.last_captions_check > 30:
                    self.last_captions_check = now
                    try:
                        captions_on = bool(self.driver.execute_script(
                            S.CAPTIONS_ENABLED_JS))
                    except WebDriverException:
                        captions_on = True
                    if not captions_on:
                        self.event("captions_off", message="re-enabling captions")
                        self.ui.enable_captions(timeout=10)

                if now >= next_participant_check:
                    next_participant_check = now + 5
                    self._check_alone()

                if now - self.last_mount_check > 30:
                    self._check_mount()

                if now - self.last_health > 10 and self.store:
                    self.last_health = now
                    self.store.emit_health()

                if now - self.last_counts > 15 and self.store:
                    self.last_counts = now
                    self.store.meta.update(counts=self.store.counts(),
                                           participants=self.store.names)

                if now - self.last_console_drain > 10:
                    self.last_console_drain = now
                    self._dump_console("monitor")

                if now - self.last_ws_check > 5:
                    self.last_ws_check = now
                    ws_state = self.ui.ws_state()
                    if ws_state != 1:
                        self.event("capture_socket_reconnect", state=ws_state)
                        self._connect_capture_ws(attempts=5)

                self._check_browser_alive()
            except WebDriverException as exc:
                raise BotExit("crashed", 2, f"webdriver error: {exc}") from exc

            self._wait_for_chat(2.0)

    def _tick_tile(self, now: float) -> None:
        """Drive the tile clock and running command counts once a second."""
        if self.ui is None or self.joined_at is None:
            return
        try:
            self.ui.tick_tile(max(0.0, now - self.joined_at), dict(self.tile_counts))
        except Exception:
            pass

    def _drain_status_queue(self) -> None:
        assert self.store is not None
        while True:
            try:
                change = self.store.status_changes.get_nowait()
            except Exception:
                return
            kind = change.get("change")
            self.event("page_meeting_status", change=kind)
            if kind == "removed_from_meeting":
                raise BotExit("removed", 0)
            if kind == "meeting_ended":
                raise BotExit("ended", 0)

    def _check_alone(self, now: float | None = None) -> None:
        assert self.ui is not None
        now = time.time() if now is None else now
        if self.joined_at and now - self.joined_at < 30:
            return
        count = self.ui.participant_count()
        if count < 0:
            return
        # The page keeps its own peak, so a visit shorter than this 5 s poll
        # still arms the timer.
        self.peak_participants = max(self.peak_participants, count,
                                     self.ui.participant_peak())
        # If the roster never loads (count 0 or just the bot), an alone timer
        # would end every call immediately. Start it only after at least one
        # other participant has actually been seen.
        if self.peak_participants < 2:
            return
        if count <= 1:
            if self.alone_since is None:
                self.alone_since = now
                self.state("alone", "no other participants")
                self.event("alone_started",
                           timeout_s=self.options.alone_seconds)
            elif (self.options.alone_seconds > 0 and
                  now - self.alone_since >= self.options.alone_seconds):
                raise BotExit("alone_timeout", 0)
        else:
            if self.alone_since is not None:
                alone_for = now - self.alone_since
                self.event("alone_ended", alone_for_s=round(alone_for, 1))
                self.state("joined", "another participant rejoined")
            self.alone_since = None

    def _check_browser_alive(self) -> None:
        assert self.session is not None
        pids = browser.find_chrome_pids(self.session.profile)
        if not pids:
            raise BotExit("crashed", 2, "Chrome process disappeared")
        if self.session.mode != "agent":
            process = getattr(self.driver.service, "process", None)
            if process is None or process.poll() is not None:
                raise BotExit("crashed", 2, "chromedriver exited")

    def _dump_console(self, tag: str) -> None:
        assert self.store is not None
        try:
            entries = self.driver.get_log("browser")
        except Exception:
            return
        if not entries:
            return
        path = self.options.output_dir / "debug" / "browser.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps({"tag": tag, **entry}, default=str) + "\n")
        self.event("browser_console", count=len(entries), file=str(path))

    # -------------------------------------------------------------------- finish
    def _flush(self) -> None:
        """Flush media and JSONL before the final meta snapshot is written."""
        if self.store:
            try:
                self.store.emit_health()
                self.store.meta.update(counts=self.store.counts(),
                                       participants=self.store.names)
            except Exception:
                pass
        if self.server:
            try:
                self.server.stop()
            except Exception:
                pass
        if self.store:
            try:
                self.store.close()
            except Exception as exc:
                log(f"store close error: {exc}")

    def _close_browser(self) -> None:
        if self.session:
            try:
                self.session.close()
            except Exception as exc:
                log(f"browser close error: {exc}")

    def _finalize(self, final_state: str, exit_code: int, detail: str | None) -> int:
        if self.finalized:
            return self.exit_code
        self.finalized = True
        if self.store and self.joined_at:
            # Covers states that finalize without calling _leave (crash,
            # denial, forced stop); never let the coverage window run past it.
            self.store.mark_leave()
        self.exit_code = exit_code
        # Lifecycle event for the outcome, before the terminal record.
        try:
            self.state(final_state, detail)
        except Exception:
            pass
        # Messages still queued are logged; their commands are not run.
        self._drain_chat(execute=False)
        # Flush first, then write the final state so ended_at and the counts
        # describe a complete recording, not a partially flushed one.
        self._flush()
        terminal_state, leave_reason = resolve_terminal_state(
            final_state, bool(self.joined_at), self.left, exit_code)
        ended_at = dt.datetime.now(dt.timezone.utc).isoformat(
            timespec="milliseconds")
        if self.store:
            try:
                self.store.event(
                    "bot_finished",
                    state=terminal_state,
                    outcome=final_state,
                    leave_reason=leave_reason,
                    exit_code=exit_code,
                    detail=detail,
                )
                self.store.meta.update(
                    state=terminal_state,
                    state_detail=detail,
                    outcome=final_state,
                    leave_reason=leave_reason,
                    ended_at=ended_at,
                    exit_code=exit_code,
                    joined_duration_s=(round(time.time() - self.joined_at, 1)
                                       if self.joined_at else None),
                    counts=self.store.counts(),
                    participants=self.store.names,
                    capture_health=self.store.capture_health(),
                )
            except Exception:
                pass
        self._close_browser()
        self._remove_pidfile()
        log(f"finished: {terminal_state} (outcome {final_state}, "
            f"leave {leave_reason}, exit {exit_code})")
        return exit_code

    def _remove_pidfile(self) -> None:
        try:
            data = json.loads(config.PIDFILE.read_text())
            if int(data.get("pid", -1)) == os.getpid():
                config.PIDFILE.unlink(missing_ok=True)
        except Exception:
            pass

    def _leave(self, reason: str) -> None:
        assert self.ui is not None
        if self.store:
            self.store.mark_leave()
        self.state("leaving", reason)
        try:
            self.driver.set_script_timeout(10)
            self.driver.execute_async_script(
                """
                const done = arguments[arguments.length - 1];
                Promise.resolve(window.ollieCapture?.disableMedia?.())
                    .then(() => done(true)).catch(() => done(false));
                """
            )
        except WebDriverException:
            pass
        clicked = self.ui.click_leave()
        self.left = bool(clicked)
        self.event("leave_clicked", clicked=self.left, reason=reason)
        time.sleep(2.0)
        self._dump_console("leave")

    def run(self) -> int:
        self._install_signals()
        # Check the mount before creating anything, so a missing external
        # volume cannot leave a stub directory on the boot disk.
        result = ensure_meetings_root(str(self.options.output_dir))
        if not result.ok:
            log(f"REFUSING TO START: {result.message}")
            return 1
        for warning in result.warnings:
            log(f"storage warning: {warning}")

        self.store = MeetingStore(
            self.options.output_dir,
            {
                "meeting_url": self.options.url,
                "meeting_code": self.code,
                "bot_name": self.options.name,
                "mode": self.options.mode,
                "max_minutes": self.options.max_minutes,
                "lobby_timeout_minutes": self.options.lobby_timeout_minutes,
                "not_started_timeout_minutes": self.options.not_started_timeout_minutes,
                "alone_seconds": self.options.alone_seconds,
                "video_detection": {
                    "pixel_delta": self.options.video_pixel_delta,
                    "min_changed_ratio": self.options.video_change_ratio,
                    "force_keyframe_seconds": self.options.video_keyframe_seconds,
                },
                "lna_checks_disabled": browser.lna_checks_disabled(),
                "pid": os.getpid(),
                "started_at": dt.datetime.now(dt.timezone.utc).isoformat(
                    timespec="milliseconds"),
                "state": "starting",
                "host": os.uname().nodename,
            },
        )
        self.server = CaptureServer(self.store, self.token, serve_selftest=False)
        port = self.server.start()
        log(f"capture server on 127.0.0.1:{port}")
        self.state("starting")

        final_state = "failed"
        exit_code = 1
        detail = None
        joined = False
        try:
            self._launch()
            self._prepare_page()
            self._prejoin_and_join()
            joined = True
            self._monitor()
        except BotExit as exc:
            final_state = exc.reason
            exit_code = exc.exit_code
            detail = exc.detail
            if (joined and exc.exit_code == 0 and
                    exc.reason not in ("crashed", "storage_unavailable")):
                try:
                    self._leave(exc.reason)
                except Exception as leave_exc:
                    log(f"leave failed: {leave_exc}")
        except Exception as exc:  # noqa: BLE001 - top level bot guard
            log("unexpected failure:\n" + traceback.format_exc())
            if self.store:
                debug = {}
                if self.ui:
                    try:
                        debug = self.ui.save_debug(self.options.output_dir / "debug",
                                                   "crash")
                    except Exception:
                        pass
                self.event("bot_crash", error=repr(exc), **debug)
            final_state = "crashed"
            exit_code = 2
            detail = repr(exc)
            if joined:
                try:
                    self._leave("crashed")
                except Exception:
                    pass
        return self._finalize(final_state, exit_code, detail)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ollie Meet capture worker")
    parser.add_argument("--url", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--name", default="Ollie")
    parser.add_argument("--max-minutes", type=float, default=180.0)
    parser.add_argument("--mode", default=config.DEFAULT_MODE,
                        choices=["agent", "headless", "headed"])
    parser.add_argument("--lobby-timeout", type=float, default=15.0)
    parser.add_argument("--not-started-timeout", type=float, default=20.0)
    parser.add_argument("--alone-seconds", type=float, default=config.ALONE_TIMEOUT_S,
                        help="leave after this many seconds alone; 0 disables")
    parser.add_argument("--alone-minutes", type=float, default=None,
                        help="deprecated alias for --alone-seconds")
    parser.add_argument("--no-warmup", dest="warmup", action="store_false",
                        help="skip the google.com warm-up visit")
    parser.add_argument("--join-dwell", type=float, default=2.5,
                        help="seconds to pause and move the pointer before join")
    parser.add_argument("--block-retries", type=int, default=1,
                        help="retries after Google's guest risk block (default 1)")
    parser.add_argument("--block-backoff", type=float, default=90.0,
                        help="seconds to wait before a risk-block retry")
    parser.add_argument("--video-pixel-delta", type=float,
                        default=config.VIDEO_PIXEL_DELTA,
                        help="per-pixel luma delta for screenshare change detection")
    parser.add_argument("--video-change-ratio", type=float,
                        default=config.VIDEO_MIN_CHANGED_RATIO,
                        help="fraction of thumbnail pixels that must change")
    parser.add_argument("--video-keyframe-seconds", type=float,
                        default=config.VIDEO_FORCE_KEYFRAME_S,
                        help="force a screenshare keyframe at this interval")
    parser.add_argument("--no-camera", dest="camera_on", action="store_false",
                        default=config.CAMERA_ON,
                        help="turn the camera off instead of showing the tile")
    parser.add_argument("--extra-flag", action="append", default=[])
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config.ensure_app_dirs()
    alone_seconds = args.alone_seconds
    if args.alone_minutes is not None:
        alone_seconds = args.alone_minutes * 60.0
    options = BotOptions(
        url=args.url,
        output_dir=Path(args.output_dir),
        name=args.name,
        max_minutes=args.max_minutes,
        mode=args.mode,
        lobby_timeout_minutes=args.lobby_timeout,
        not_started_timeout_minutes=args.not_started_timeout,
        alone_seconds=alone_seconds,
        warmup=args.warmup,
        join_dwell=args.join_dwell,
        block_retries=args.block_retries,
        block_backoff_s=args.block_backoff,
        extra_flags=args.extra_flag,
        video_pixel_delta=args.video_pixel_delta,
        video_change_ratio=args.video_change_ratio,
        video_keyframe_seconds=args.video_keyframe_seconds,
        camera_on=args.camera_on,
    )
    bot = OllieBot(options)
    return bot.run()


if __name__ == "__main__":
    raise SystemExit(main())
