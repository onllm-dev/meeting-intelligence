"""Persistent profile warm-up and lock cleanup. No browser runs here."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ollie_bot import browser, capture, config
from ollie_bot.bot import BotOptions


def add_cookie_store(profile: Path) -> Path:
    cookies = profile / "Default" / "Network" / "Cookies"
    cookies.parent.mkdir(parents=True, exist_ok=True)
    cookies.write_bytes(b"sqlite")
    return cookies


class WarmupDecisionTests(unittest.TestCase):
    def test_a_profile_without_cookies_needs_a_warmup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(config.profile_needs_warmup(Path(tmp)))

    def test_recent_cookies_skip_the_warmup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            add_cookie_store(profile)
            now = 1_800_000_000.0
            config.record_profile_warmup(profile, now=now)
            self.assertFalse(config.profile_needs_warmup(profile, now=now + 60))
            self.assertTrue(config.profile_needs_warmup(
                profile, now=now + config.WARMUP_MAX_AGE_S + 1))

    def test_a_stamp_without_a_cookie_store_still_warms_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            now = 1_800_000_000.0
            config.record_profile_warmup(profile, now=now)
            self.assertTrue(config.profile_needs_warmup(profile, now=now + 60))

    def test_a_missing_or_broken_stamp_warms_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            add_cookie_store(profile)
            self.assertTrue(config.profile_needs_warmup(profile))
            (profile / config.WARMUP_STAMP).write_text("not json", encoding="utf-8")
            self.assertTrue(config.profile_needs_warmup(profile))

    def test_the_stamp_records_the_warmup_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            now = 1_800_000_000.0
            config.record_profile_warmup(profile, now=now)
            text = (profile / config.WARMUP_STAMP).read_text(encoding="utf-8")
            self.assertIn("warmed_at_epoch_s", text)
            self.assertIn("warmed_at", text)


class ProfileLockTests(unittest.TestCase):
    def test_stale_lock_files_are_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            for name in browser.PROFILE_LOCK_FILES:
                (profile / name).write_text("stale", encoding="utf-8")
            (profile / "Preferences").write_text("{}", encoding="utf-8")

            removed = browser.clear_profile_lock(profile)

            self.assertCountEqual(removed, browser.PROFILE_LOCK_FILES)
            for name in browser.PROFILE_LOCK_FILES:
                self.assertFalse((profile / name).exists())
            self.assertTrue((profile / "Preferences").exists())

    def test_a_clean_profile_removes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(browser.clear_profile_lock(Path(tmp)), [])


class DwellDefaultTests(unittest.TestCase):
    def test_default_join_dwell_is_short(self) -> None:
        options = BotOptions(url="https://meet.google.com/abc-defg-hij",
                             output_dir=Path("/tmp/out"))
        self.assertEqual(options.join_dwell, 2.5)


class VideoCaptureGuardTests(unittest.TestCase):
    """The persistent profile must not be able to turn video off silently."""

    def test_payload_re_enables_a_persisted_incoming_video_preference(self) -> None:
        code = browser.build_injection_code(8000, "token")
        self.assertIn("enableIncomingVideoPreference", code)
        self.assertIn("incoming_video_pref_reset", code)
        self.assertIn("Re-enabled incoming video", code)

    def test_payload_retries_an_unmapped_video_track(self) -> None:
        code = browser.build_injection_code(8000, "token")
        self.assertIn("pendingVideoTracks", code)
        self.assertIn("ollieRetryPendingVideoTracks", code)
        self.assertIn("VIDEO_TRACK_RESOLVE_MS", code)
        self.assertIn("video_track_stats", code)

    def test_capture_health_reports_video_track_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = capture.MeetingStore(Path(tmp), {"meeting_code": "abc-defg-hij"})
            store.page_stats = {
                "video_track_stats": {"seen": 2, "started": 1, "unresolved": 1}
            }
            health = store.capture_health()
            self.assertEqual(health["video_track_stats"]["seen"], 2)
            self.assertEqual(health["video_track_stats"]["unresolved"], 1)

    def test_frame_index_exists_even_when_no_frame_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            capture.MeetingStore(Path(tmp), {"meeting_code": "abc-defg-hij"})
            self.assertTrue((Path(tmp) / "frames" / "index.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
