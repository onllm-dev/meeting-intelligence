# SPDX-License-Identifier: AGPL-3.0-only
"""Pure-Python checks for the rewritten capture pieces. No browser, no X."""

from __future__ import annotations

import json
import math
import random
import re
import unittest

from ollie_bot import browser, config, meet_selectors
from ollie_bot.meet_ui import MeetUI
from ollie_bot.pointer_path import PointerPathGenerator, fitts_duration, minimum_jerk
from ollie_bot.x11_input import keysym_name

SCREEN = (1920, 1080)


def landing(path) -> tuple[int, int]:
    x, y = path.start
    for _delay, dx, dy in path.steps:
        x += dx
        y += dy
    return x, y


class PointerPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gen = PointerPathGenerator(SCREEN, rng=random.Random(1234))

    def test_steps_sum_to_a_point_inside_the_target(self) -> None:
        rect = (900, 500, 1019, 547)
        for _ in range(200):
            start = (random.randint(0, 1919), random.randint(0, 1079))
            path = self.gen.path(start, rect)
            self.assertIsNotNone(path)
            x, y = landing(path)
            self.assertEqual((x, y), path.end)
            self.assertTrue(rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3])

    def test_landing_is_biased_to_the_centre_and_off_the_edges(self) -> None:
        rect = (100, 100, 299, 179)
        points = [self.gen.path((1500, 900), rect).end for _ in range(400)]
        mean_x = sum(p[0] for p in points) / len(points)
        mean_y = sum(p[1] for p in points) / len(points)
        self.assertAlmostEqual(mean_x, 199.5, delta=8)
        self.assertAlmostEqual(mean_y, 139.5, delta=5)
        self.assertTrue(all(130 <= p[0] <= 270 and 112 <= p[1] <= 168 for p in points))
        self.assertGreater(len(set(points)), 50)

    def test_a_tiny_target_is_still_hit(self) -> None:
        rect = (500, 500, 502, 501)
        for _ in range(50):
            x, y = landing(self.gen.path((10, 10), rect))
            self.assertTrue(500 <= x <= 502 and 500 <= y <= 501)

    def test_duration_follows_fitts_law(self) -> None:
        self.assertLess(fitts_duration(100, 100), fitts_duration(1500, 20))
        self.assertGreaterEqual(fitts_duration(1, 500), 0.15)
        self.assertLessEqual(fitts_duration(5000, 1), 1.3)
        near = self.gen.path((950, 520), (900, 500, 1019, 547)).duration
        far = self.gen.path((10, 1070), (1880, 10, 1890, 20)).duration
        self.assertLess(near, far)
        self.assertTrue(0.13 <= near <= 0.8)
        self.assertLessEqual(far, 1.3)

    def test_speed_is_bell_shaped(self) -> None:
        for _ in range(20):
            path = self.gen.path((100, 900), (1700, 100, 1760, 140))
            speeds = [math.hypot(dx, dy) / delay for delay, dx, dy in path.steps]
            peak_index = speeds.index(max(speeds))
            self.assertTrue(0.2 * len(speeds) <= peak_index <= 0.8 * len(speeds))
            self.assertLess(speeds[0], 0.35 * max(speeds))
            self.assertLess(speeds[-1], 0.35 * max(speeds))

    def test_minimum_jerk_endpoints(self) -> None:
        self.assertEqual(minimum_jerk(0.0), 0.0)
        self.assertEqual(minimum_jerk(1.0), 1.0)
        self.assertAlmostEqual(minimum_jerk(0.5), 0.5)

    def test_paths_curve_and_vary(self) -> None:
        start, rect = (200, 540), (1700, 520, 1740, 560)
        deviations = []
        for _ in range(10):
            path = self.gen.path(start, rect)
            x, y = start
            worst = 0.0
            for _delay, dx, dy in path.steps:
                x += dx
                y += dy
                worst = max(worst, abs(y - 540))
            deviations.append(round(worst))
        self.assertTrue(any(d >= 5 for d in deviations))
        self.assertGreater(len(set(deviations)), 3)

    def test_steps_are_timed_like_a_mouse_and_never_empty(self) -> None:
        for _ in range(50):
            start = (random.randint(0, 1919), random.randint(0, 1079))
            path = self.gen.path(start, (800, 400, 900, 450))
            x, y = start
            for delay, dx, dy in path.steps:
                self.assertTrue(dx != 0 or dy != 0)
                self.assertGreaterEqual(delay, 0.0)
                x += dx
                y += dy
                self.assertTrue(0 <= x < 1920 and 0 <= y < 1080)
            inner = [step[0] for step in path.steps[1:-1]]
            if inner:
                self.assertGreaterEqual(min(inner), 0.004)
            self.assertTrue(0.03 <= path.pause_before_press <= 0.15)
            self.assertTrue(0.04 <= path.press_hold <= 0.12)

    def test_start_position_is_lower_middle(self) -> None:
        for _ in range(100):
            x, y = self.gen.start_position()
            self.assertTrue(0.3 * 1920 <= x <= 0.7 * 1920)
            self.assertTrue(0.6 * 1080 <= y <= 0.9 * 1080)
        self.assertIsNone(PointerPathGenerator((0, 0)).start_position())

    def test_an_offscreen_target_has_no_path(self) -> None:
        self.assertIsNone(self.gen.path((10, 10), (3000, 3000, 3100, 3100)))


class KeyNameTests(unittest.TestCase):
    def test_browser_names_map_to_keysyms(self) -> None:
        self.assertEqual(keysym_name("Control"), "Control_L")
        self.assertEqual(keysym_name("Enter"), "Return")
        self.assertEqual(keysym_name("Return"), "Return")
        self.assertEqual(keysym_name("Tab"), "Tab")
        self.assertEqual(keysym_name("Escape"), "Escape")
        self.assertEqual(keysym_name("a"), "a")
        self.assertEqual(keysym_name("V"), "v")
        self.assertIsNone(keysym_name("NoSuchKey"))
        self.assertIsNone(keysym_name(""))


class PageConfigTests(unittest.TestCase):
    KEYS = {"websocketUrl", "autoConnect", "captureAudio", "captureVideo",
            "captureCaptions", "speechEvents", "audioBatchMs", "screenshare",
            "videoDetection"}

    def test_meet_run(self) -> None:
        data = browser.build_initial_data(8123, "tok")
        self.assertEqual(set(data), self.KEYS)
        self.assertEqual(data["websocketUrl"], "ws://127.0.0.1:8123/ws?token=tok")
        self.assertFalse(data["autoConnect"])
        for key in ("captureAudio", "captureVideo", "captureCaptions", "speechEvents"):
            self.assertTrue(data[key], key)
        self.assertEqual(data["audioBatchMs"], 150)
        self.assertEqual(data["screenshare"], {"maxWidth": 1920, "maxHeight": 1080,
                                               "fps": 1.0, "jpegQuality": 80})
        self.assertEqual(data["videoDetection"], {
            "pixelDelta": config.VIDEO_PIXEL_DELTA,
            "minChangedRatio": config.VIDEO_MIN_CHANGED_RATIO,
            "forceKeyframeMs": config.VIDEO_FORCE_KEYFRAME_S * 1000.0,
        })

    def test_selftest_run(self) -> None:
        data = browser.build_initial_data(8123, "tok", selftest=True)
        self.assertEqual(set(data), self.KEYS)
        self.assertTrue(data["autoConnect"])
        for key in ("captureAudio", "captureVideo", "captureCaptions", "speechEvents"):
            self.assertFalse(data[key], key)

    def test_video_detection_override(self) -> None:
        data = browser.build_initial_data(1, "t", video_detection={"pixelDelta": 4})
        self.assertEqual(data["videoDetection"]["pixelDelta"], 4)
        self.assertEqual(data["videoDetection"]["forceKeyframeMs"],
                         config.VIDEO_FORCE_KEYFRAME_S * 1000.0)

    def test_injection_order(self) -> None:
        code = browser.build_injection_code(8000, "token")
        first = code.split("\n;\n", 1)[0]
        self.assertTrue(first.startswith("window.ollieConfig = "))
        self.assertEqual(json.loads(first[len("window.ollieConfig = "):-1]),
                         browser.build_initial_data(8000, "token"))
        names = [path.name for path in config.PAYLOAD_FILES]
        self.assertEqual(names, ["protobuf.min.js", "pako.min.js",
                                 "ollie_tile.js", "virtual_devices.js",
                                 "meet_capture.js", "meet_chat.js"])
        positions = [code.index(path.read_text(encoding="utf-8")[:200])
                     for path in config.PAYLOAD_FILES]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("window.ollieCapture", code)
        self.assertNotIn("window.initialData", code)


class SelectorProbeTests(unittest.TestCase):
    def test_probes_use_only_the_capture_handle(self) -> None:
        probes = {name: value for name, value in vars(meet_selectors).items()
                  if name.endswith("_JS") and isinstance(value, str)}
        self.assertIn("PARTICIPANT_COUNT_JS", probes)
        for name, source in probes.items():
            globals_used = set(re.findall(r"window\.(\w+)", source))
            self.assertLessEqual(globals_used, {"ollieCapture"}, name)
        for name in ("PARTICIPANT_COUNT_JS", "IN_WAITING_ROOM_JS", "MEDIA_SENDING_JS",
                     "WS_STATE_JS", "CAPTURE_HELLO_JS"):
            self.assertIn("ollieCapture", probes[name], name)


class PayloadSourceTests(unittest.TestCase):
    """The rewritten payload must keep emitting what the backend reads."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = (config.PAYLOAD_DIR / "meet_capture.js").read_text(encoding="utf-8")

    def test_speech_sampling_falls_back_to_the_last_sources(self) -> None:
        # A live getContributingSources() can come back empty while the
        # receiver still carries audio. sampleSpeech must use the recorded
        # result then, exactly as loudestSource does, or speech events vanish.
        start = self.source.index("function sampleSpeech()")
        body = self.source[start:start + 1200]
        self.assertIn("lastSources.get(receiver)", body)

    def test_captions_are_decoded_on_both_channels(self) -> None:
        self.assertIn('label === "captions"', self.source)
        self.assertIn('label === "captions_v2"', self.source)
        self.assertIn("function handleCaptions(", self.source)
        self.assertIn("function handleCaptionsV2(", self.source)

    def test_speech_events_are_sent(self) -> None:
        self.assertIn('type: "ParticipantSpeechStartStopEvent"', self.source)
        self.assertIn("isSpeechStart: true", self.source)
        self.assertIn("isSpeechStart: false", self.source)


class FakeElement:
    def __init__(self, label: str = ""):
        self.label = label
        self.clicked = False

    def is_displayed(self) -> bool:
        return True

    def click(self) -> None:
        self.clicked = True

    def get_attribute(self, name: str):
        return self.label if name == "aria-label" else None


class FakeDriver:
    """Answers find_elements by selector and execute_script by source."""

    def __init__(self, present=(), text="", end_text="", waiting=False):
        self.present = set(present)
        self.text = text
        self.end_text = end_text
        self.waiting = waiting

    def find_elements(self, _by, selector):
        return [FakeElement()] if selector in self.present else []

    def execute_script(self, source, *args):
        if source == meet_selectors.PAGE_TEXT_JS:
            return self.text
        if source == meet_selectors.IN_WAITING_ROOM_JS:
            return self.waiting
        if args and isinstance(args[0], list):
            return self.end_text
        return None


class ClassifyTests(unittest.TestCase):
    def classify(self, **kwargs) -> str:
        return MeetUI(FakeDriver(**kwargs)).classify()

    def test_leave_button_wins_over_any_text(self) -> None:
        self.assertEqual(self.classify(present={meet_selectors.LEAVE_BUTTON},
                                       text="You can't join this video call",
                                       end_text="The call ended because everyone left"),
                         "joined")

    def test_end_screen_only_counts_inside_its_elements(self) -> None:
        self.assertEqual(self.classify(end_text="You\u2019ve been removed from the meeting"),
                         "removed")
        self.assertEqual(self.classify(end_text="Your host ended the meeting for everyone"),
                         "ended")
        self.assertEqual(self.classify(text="the call ended because everyone left"),
                         "unknown")

    def test_text_states_in_order(self) -> None:
        self.assertEqual(self.classify(text="Someone in the call denied your request to join"),
                         "denied")
        self.assertEqual(self.classify(text="YOU CAN'T JOIN THIS VIDEO CALL"), "blocked")
        self.assertEqual(self.classify(text="Check your meeting code"), "not_found")
        self.assertEqual(self.classify(text="Asking to be let in"), "lobby")
        self.assertEqual(self.classify(waiting=True), "lobby")
        self.assertEqual(self.classify(present={meet_selectors.NAME_INPUT}), "prejoin_name")
        self.assertEqual(self.classify(present={meet_selectors.GUEST_CHOICE_BUTTON}),
                         "prejoin_guest_choice")
        self.assertEqual(self.classify(present={meet_selectors.JOIN_BUTTON_TEXT}),
                         "prejoin_join")
        self.assertEqual(self.classify(text="Something went wrong"), "unexpected")
        self.assertEqual(self.classify(), "unknown")

    def test_guest_choice_page_is_recognised(self) -> None:
        # The signed-out guest page: Continue as guest plus sign-in wording,
        # no name field yet. The state comes from the button element.
        text = "Continue as guest\nOr sign in to join\nSign in with Google"
        self.assertEqual(
            self.classify(present={meet_selectors.GUEST_CHOICE_BUTTON}, text=text),
            "prejoin_guest_choice")
        self.assertEqual(self.classify(text=text), "unknown")

    def test_name_input_wins_over_guest_choice(self) -> None:
        # After the click the name form is showing; the guest wording may
        # still be in the page text.
        self.assertEqual(
            self.classify(present={meet_selectors.NAME_INPUT,
                                   meet_selectors.GUEST_CHOICE_BUTTON},
                          text="Enter your name to join"),
            "prejoin_name")

    def test_guest_page_detection(self) -> None:
        self.assertTrue(MeetUI(FakeDriver(text="Enter your name to join")).is_guest_page())
        self.assertTrue(MeetUI(FakeDriver(
            present={meet_selectors.GUEST_CHOICE_BUTTON})).is_guest_page())
        self.assertFalse(MeetUI(FakeDriver(text="Ask to join")).is_guest_page())

    def test_probe_errors_have_safe_defaults(self) -> None:
        from selenium.common.exceptions import WebDriverException

        class Broken(FakeDriver):
            def execute_script(self, source, *args):
                raise WebDriverException("gone")

        ui = MeetUI(Broken())
        self.assertEqual(ui.participant_count(), -1)


class MediaInputTests(unittest.TestCase):
    def test_camera_stays_on_when_asked(self) -> None:
        # The mic is off already; the camera is on and must not be clicked.
        driver = FakeDriver(present={meet_selectors.MICROPHONE_OFF_SELECTOR,
                                     meet_selectors.CAMERA_ON_SELECTOR})
        ui = MeetUI(driver)
        self.assertTrue(ui.turn_off_media_inputs(camera=False))
        self.assertNotIn(meet_selectors.CAMERA_OFF_SELECTOR, driver.present)

    def test_camera_is_turned_off_by_default(self) -> None:
        driver = FakeDriver(present={meet_selectors.MICROPHONE_OFF_SELECTOR,
                                     meet_selectors.CAMERA_OFF_SELECTOR})
        ui = MeetUI(driver)
        self.assertTrue(ui.turn_off_media_inputs())
        self.assertEqual(ui.ws_state(), -3)
        self.assertEqual(ui.media_status(), {})
        self.assertEqual(ui.page_text(), "")

    def test_position_mouse_is_a_no_op_without_humanized_input(self) -> None:
        MeetUI(FakeDriver()).position_mouse()


class ClickJoinTests(unittest.TestCase):
    def test_guest_page_without_name_input_does_not_click_join(self) -> None:
        # Ask to join is visible while the name input is still animating in.
        # The click must wait, not join with an empty name.
        driver = FakeDriver(present={meet_selectors.JOIN_BUTTON_TEXT},
                            text="Enter your name to join")
        ui = MeetUI(driver)
        self.assertFalse(ui.click_join(timeout=0.3))

    def test_empty_name_input_blocks_join(self) -> None:
        driver = FakeDriver(present={meet_selectors.JOIN_BUTTON_TEXT,
                                     meet_selectors.NAME_INPUT})
        ui = MeetUI(driver)
        self.assertFalse(ui.click_join(timeout=0.3))

    def test_signed_in_page_without_name_input_clicks_join(self) -> None:
        driver = FakeDriver(present={meet_selectors.JOIN_BUTTON_TEXT})
        ui = MeetUI(driver)
        self.assertTrue(ui.click_join(timeout=0.3))

    def test_guest_choice_click_uses_the_button(self) -> None:
        driver = FakeDriver(present={meet_selectors.GUEST_CHOICE_BUTTON})
        ui = MeetUI(driver)
        self.assertTrue(ui.click_guest_choice())
        self.assertFalse(MeetUI(FakeDriver()).click_guest_choice())


if __name__ == "__main__":
    unittest.main()
