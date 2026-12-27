"""Simulated lifecycle tests: alone timeout and terminal state.

No browser or Meet join is involved. The alone timer is driven with explicit
timestamps, and the final meta record is written through a real MeetingStore.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from ollie_bot.bot import (BotExit, BotOptions, OllieBot, resolve_terminal_state)
from ollie_bot.capture import MeetingStore


class FakeUI:
    def __init__(self, count: int, peak: int = -1):
        self.count = count
        self.peak = peak

    def participant_count(self) -> int:
        return self.count

    def participant_peak(self) -> int:
        return self.peak


def make_bot(tmp: str, alone_seconds: float = 60.0) -> OllieBot:
    return OllieBot(BotOptions(
        url="https://meet.google.com/abc-defg-hij",
        output_dir=Path(tmp),
        alone_seconds=alone_seconds,
    ))


class AloneTimeoutTests(unittest.TestCase):
    def test_default_is_sixty_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            self.assertEqual(bot.options.alone_seconds, 60.0)

    def test_leaves_after_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            bot.joined_at = 100.0
            bot.peak_participants = 2
            bot.ui = FakeUI(1)

            bot._check_alone(now=200.0)
            self.assertEqual(bot.alone_since, 200.0)
            bot._check_alone(now=259.9)
            self.assertEqual(bot.alone_since, 200.0)

            with self.assertRaises(BotExit) as raised:
                bot._check_alone(now=260.0)
            self.assertEqual(raised.exception.reason, "alone_timeout")
            self.assertEqual(raised.exception.exit_code, 0)

    def test_rejoin_cancels_timer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            bot.joined_at = 100.0
            bot.peak_participants = 2
            bot.ui = FakeUI(1)
            bot._check_alone(now=200.0)
            self.assertEqual(bot.alone_since, 200.0)

            bot.ui.count = 2
            bot._check_alone(now=240.0)
            self.assertIsNone(bot.alone_since)
            bot._check_alone(now=300.0)
            self.assertIsNone(bot.alone_since)

            # Leaving again starts a fresh window, not the old deadline.
            bot.ui.count = 1
            bot._check_alone(now=400.0)
            self.assertEqual(bot.alone_since, 400.0)
            bot._check_alone(now=459.9)
            with self.assertRaises(BotExit):
                bot._check_alone(now=460.0)

    def test_zero_disables_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp, alone_seconds=0.0)
            bot.joined_at = 0.0
            bot.peak_participants = 2
            bot.ui = FakeUI(1)
            bot._check_alone(now=1000.0)
            bot._check_alone(now=100000.0)
            self.assertEqual(bot.alone_since, 1000.0)

    def test_waits_for_a_second_participant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            bot.joined_at = 0.0
            bot.ui = FakeUI(1)
            bot._check_alone(now=1000.0)
            self.assertIsNone(bot.alone_since)
            self.assertEqual(bot.peak_participants, 1)

    def test_page_peak_arms_the_timer(self) -> None:
        # Live 2026-11-15: the host was present for a moment between two
        # 5 s polls, so the poll never saw a count of 2.
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            bot.joined_at = 0.0
            bot.ui = FakeUI(1, peak=2)
            bot._check_alone(now=1000.0)
            self.assertEqual(bot.peak_participants, 2)
            self.assertEqual(bot.alone_since, 1000.0)
            with self.assertRaises(BotExit):
                bot._check_alone(now=1060.0)

    def test_grace_period_after_join(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            bot.joined_at = 1000.0
            bot.peak_participants = 2
            bot.ui = FakeUI(1)
            bot._check_alone(now=1010.0)
            self.assertIsNone(bot.alone_since)


class TerminalStateTests(unittest.TestCase):
    def test_clean_manual_leave_is_left(self) -> None:
        self.assertEqual(
            resolve_terminal_state("leave_requested", True, True, 0),
            ("left", "manual"))

    def test_alone_timeout_reason(self) -> None:
        self.assertEqual(
            resolve_terminal_state("alone_timeout", True, True, 0),
            ("left", "alone_timeout"))

    def test_meeting_ended_and_removed(self) -> None:
        self.assertEqual(resolve_terminal_state("ended", True, True, 0),
                         ("left", "meeting_ended"))
        self.assertEqual(resolve_terminal_state("removed", True, True, 0),
                         ("left", "removed"))
        self.assertEqual(resolve_terminal_state("max_duration", True, True, 0),
                         ("left", "max_duration"))

    def test_blocked_before_join_keeps_outcome(self) -> None:
        self.assertEqual(
            resolve_terminal_state("blocked_by_google_guest_check",
                                   False, False, 1),
            ("blocked_by_google_guest_check", "blocked_by_google_guest_check"))

    def test_crash_without_leave_keeps_outcome(self) -> None:
        self.assertEqual(resolve_terminal_state("crashed", True, False, 2),
                         ("crashed", "error"))

    def test_final_meta_records_left_after_flush(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            bot.store = MeetingStore(Path(tmp), {"state": "starting"})
            bot.joined_at = time.time() - 5.0
            bot.left = True
            bot._remove_pidfile = lambda: None  # type: ignore[method-assign]

            code = bot._finalize("leave_requested", 0, None)
            self.assertEqual(code, 0)

            meta = json.loads((Path(tmp) / "meta.json").read_text())
            self.assertEqual(meta["state"], "left")
            self.assertEqual(meta["leave_reason"], "manual")
            self.assertEqual(meta["outcome"], "leave_requested")
            self.assertEqual(meta["exit_code"], 0)
            self.assertIsNotNone(meta.get("ended_at"))
            self.assertIsNotNone(meta.get("joined_duration_s"))

            events = [json.loads(line) for line in
                      (Path(tmp) / "events.jsonl").read_text().splitlines() if line]
            finished = [e for e in events if e.get("type") == "bot_finished"]
            self.assertEqual(len(finished), 1)
            self.assertEqual(finished[0]["state"], "left")
            self.assertEqual(finished[0]["leave_reason"], "manual")

    def test_final_meta_without_join_is_not_left(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = make_bot(tmp)
            bot.store = MeetingStore(Path(tmp), {"state": "starting"})
            bot.joined_at = None
            bot.left = False
            bot._remove_pidfile = lambda: None  # type: ignore[method-assign]

            code = bot._finalize("blocked_by_google_guest_check", 1, "risk check")

            meta = json.loads((Path(tmp) / "meta.json").read_text())
            self.assertEqual(code, 1)
            self.assertEqual(meta["state"], "blocked_by_google_guest_check")
            self.assertEqual(meta["leave_reason"],
                             "blocked_by_google_guest_check")
            self.assertIsNotNone(meta.get("ended_at"))


class FakePrejoinUI:
    """Records the pre-join calls in order for the guest flow tests."""

    def __init__(self, state: str, guest_page: bool = False,
                 name_input_after_choice: bool = True,
                 name_input_after_join: bool = True):
        self.state = state
        self.guest_page = guest_page
        self.name_input_after_choice = name_input_after_choice
        self.name_input_after_join = name_input_after_join
        self.calls: list[str] = []
        self.filled_name: str | None = None

    def wait_for_state(self, wanted, timeout, poll=0.5, on_poll=None) -> str:
        self.calls.append("wait_for_state")
        return self.state

    def click_guest_choice(self) -> bool:
        self.calls.append("click_guest_choice")
        return True

    def wait_for_name_input(self, timeout: float = 5.0, poll: float = 0.25) -> bool:
        self.calls.append("wait_for_name_input")
        if "click_guest_choice" in self.calls:
            return self.name_input_after_choice
        return self.name_input_after_join

    def is_guest_page(self) -> bool:
        return self.guest_page

    def fill_name(self, name: str, timeout: float = 30.0) -> bool:
        self.calls.append("fill_name")
        self.filled_name = name
        return True

    def turn_off_media_inputs(self, attempts: int = 6, camera: bool = True) -> bool:
        self.calls.append("turn_off_media_inputs")
        return True

    def position_mouse(self) -> None:
        self.calls.append("position_mouse")

    def click_join(self, timeout: float = 60.0) -> bool:
        self.calls.append("click_join")
        return True

    def save_debug(self, debug_dir, tag: str) -> dict:
        self.calls.append(f"save_debug:{tag}")
        return {"tag": tag}

    def _connect_capture_ws(self, attempts: int = 20) -> bool:
        return True


class GuestPrejoinFlowTests(unittest.TestCase):
    def make_bot(self, tmp: str, ui: FakePrejoinUI) -> OllieBot:
        bot = make_bot(tmp)
        bot.ui = ui
        bot.options.join_dwell = 0.0
        bot.options.warmup = False
        bot._warmed_up = True
        bot._connect_capture_ws = lambda attempts=20: True  # type: ignore[method-assign]
        return bot

    def test_guest_choice_clicks_in_place_without_reloading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ui = FakePrejoinUI("prejoin_guest_choice")
            bot = self.make_bot(tmp, ui)
            loads = []
            bot.driver = type("Driver", (), {
                "get": lambda self, url: loads.append(url),
                "set_page_load_timeout": lambda self, seconds: None,
            })()
            state = bot._open_prejoin()
            self.assertEqual(state, "prejoin_name")
            # One initial load, no reload after the guest choice click.
            self.assertEqual(len(loads), 1)
            self.assertEqual(ui.calls[:4], ["position_mouse", "wait_for_state",
                                            "click_guest_choice",
                                            "wait_for_name_input"])

    def test_guest_choice_without_name_form_fails_with_debug(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ui = FakePrejoinUI("prejoin_guest_choice",
                               name_input_after_choice=False)
            bot = self.make_bot(tmp, ui)
            bot.driver = type("Driver", (), {
                "get": lambda self, url: None,
                "set_page_load_timeout": lambda self, seconds: None,
            })()
            with self.assertRaises(BotExit) as raised:
                bot._open_prejoin()
            self.assertEqual(raised.exception.reason, "unexpected_ui")
            self.assertIn("save_debug:prejoin-guest-choice", ui.calls)

    def test_unknown_state_saves_debug(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ui = FakePrejoinUI("unknown")
            bot = self.make_bot(tmp, ui)
            bot.options.not_started_timeout_minutes = 0.0
            bot.driver = type("Driver", (), {
                "get": lambda self, url: None,
                "set_page_load_timeout": lambda self, seconds: None,
            })()
            with self.assertRaises(BotExit):
                bot._open_prejoin()
            self.assertIn("save_debug:prejoin-unknown", ui.calls)

    def test_three_unknown_states_stop_retrying(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ui = FakePrejoinUI("unknown")
            bot = self.make_bot(tmp, ui)
            bot.options.not_started_timeout_minutes = 30.0
            bot._sleep = lambda seconds: None  # type: ignore[method-assign]
            bot.driver = type("Driver", (), {
                "get": lambda self, url: None,
                "set_page_load_timeout": lambda self, seconds: None,
            })()
            with self.assertRaises(BotExit) as raised:
                bot._open_prejoin()
            self.assertEqual(raised.exception.detail,
                             "Meet's join page changed; screenshot saved in debug/")
            self.assertEqual(ui.calls.count("wait_for_state"), 3)
            self.assertEqual(ui.calls.count("save_debug:prejoin-unknown"), 3)

    def test_guest_join_waits_for_name_input_before_join(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ui = FakePrejoinUI("prejoin_join", guest_page=True)
            bot = self.make_bot(tmp, ui)
            bot._fill_identity_and_join("prejoin_join")
            self.assertEqual(ui.filled_name, "Ollie")
            self.assertLess(ui.calls.index("wait_for_name_input"),
                            ui.calls.index("fill_name"))
            self.assertLess(ui.calls.index("fill_name"),
                            ui.calls.index("click_join"))

    def test_guest_join_without_name_input_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ui = FakePrejoinUI("prejoin_join", guest_page=True,
                               name_input_after_join=False)
            bot = self.make_bot(tmp, ui)
            with self.assertRaises(BotExit) as raised:
                bot._fill_identity_and_join("prejoin_join")
            self.assertEqual(raised.exception.reason, "name_entry_failed")
            self.assertNotIn("click_join", ui.calls)

    def test_signed_in_join_skips_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ui = FakePrejoinUI("prejoin_join", guest_page=False)
            bot = self.make_bot(tmp, ui)
            bot._fill_identity_and_join("prejoin_join")
            self.assertNotIn("fill_name", ui.calls)
            self.assertNotIn("wait_for_name_input", ui.calls)
            self.assertIn("click_join", ui.calls)


if __name__ == "__main__":
    unittest.main()
