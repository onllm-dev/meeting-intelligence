"""Filesystem and browser locations for Ollie.

Everything that is not meeting output lives on the internal disk under
~/Library/Application Support/ollie. The exFAT data volume is used only for
meeting artifacts (WAV, JPEG, JSONL), which are written atomically.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import time
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# OLLIE_APP_DIR lets the container keep mutable state off the bind mount.
APP_DIR = Path(os.environ.get("OLLIE_APP_DIR")
               or (Path.home() / "Library" / "Application Support" / "ollie"))
# Short-lived profiles for the prejoin and selftest tools.
GUEST_PROFILES_DIR = Path(os.environ.get("OLLIE_GUEST_PROFILES_DIR")
                          or (APP_DIR / "guest-profiles"))
# The guest bot keeps one Chromium profile across joins, so the ordinary Google
# cookies survive and the warm-up visit is usually unnecessary. The container
# mounts the host folder here and sets OLLIE_BOT_PROFILE.
DEFAULT_BOT_PROFILE = Path.home() / "MeetingIntelligence" / "bot-profile"
WARMUP_STAMP = "ollie-warmup.json"
WARMUP_MAX_AGE_S = 7 * 24 * 60 * 60
COOKIE_FILES = ("Default/Network/Cookies", "Default/Cookies")
LOG_DIR = APP_DIR / "logs"
SELFTEST_DIR = APP_DIR / "selftest"
BROWSER_DIR = APP_DIR / "browsers"
PIDFILE = APP_DIR / "pidfile.json"
LATEST_LOG = APP_DIR / "latest-log.txt"

# Pinned Google Chrome for Testing release for the native macOS path.
# scripts/fetch_browsers.sh resolves the download URLs from the official JSON
# endpoints for this exact version. The container uses Debian Chromium
# 134.0.6998.88 instead (see Dockerfile); the version actually running is read
# from Chrome at launch and written to meta.json.
CHROME_VERSION = os.environ.get("OLLIE_CHROME_VERSION", "156.0.8078.73")
CONTAINER_CHROMIUM_VERSION = "134.0.6998.88"

CHROME_ROOT = BROWSER_DIR / "chrome-mac-arm64"
VENDOR_CHROME_APP = CHROME_ROOT / "Google Chrome for Testing.app"
VENDOR_CHROME_BIN = Path(os.environ.get("OLLIE_CHROME_BIN")
                         or (VENDOR_CHROME_APP / "Contents" / "MacOS"
                             / "Google Chrome for Testing"))
CHROMEDRIVER = Path(os.environ.get("OLLIE_CHROMEDRIVER")
                    or (BROWSER_DIR / "chromedriver-mac-arm64" / "chromedriver"))

CHROME_BUNDLE_ID = "com.google.chrome.for.testing"
CHROME_PROCESS_NAME = "Google Chrome for Testing"
AGENT_SHIM_SOURCE = PROJECT_ROOT / "ollie_bot" / "agent_shim" / "ollie_agent.m"
AGENT_SHIM = BROWSER_DIR / "ollie_agent.dylib"

# Fresh installs record under the user's home, so no external drive is needed.
# Set OLLIE_MEETINGS_ROOT to keep recordings elsewhere (an external SSD, for
# example). The backend reads the same variable.
DEFAULT_MEETINGS_ROOT = Path.home() / "MeetingIntelligence" / "meetings"
DEFAULT_MODE = "agent"

# Leave the call after this many seconds with no other participant once one has
# been seen. 0 disables. A rejoin cancels the timer.
ALONE_TIMEOUT_S = 60.0

# Keep the camera on so participants see the Ollie tile. The microphone stays
# off either way. Set OLLIE_CAMERA_ON=0 (or --no-camera) to turn it off.
CAMERA_ON = os.environ.get("OLLIE_CAMERA_ON", "1").strip().lower() not in (
    "0", "false", "no", "off")

# Screenshare change detection defaults. They are passed into the payload with
# window.ollieConfig.videoDetection and can be overridden per run.
VIDEO_PIXEL_DELTA = 10
VIDEO_MIN_CHANGED_RATIO = 0.0015
VIDEO_FORCE_KEYFRAME_S = 20.0

# Payload source files, injected in this order after window.ollieConfig.
# protobufjs (its Reader) and pako (zlib inflate) decode Meet's collections,
# roster and caption messages.
PAYLOAD_DIR = PROJECT_ROOT / "ollie_bot" / "payload"
LIBRARY_FILES = [
    PAYLOAD_DIR / "js_libs" / "protobufjs" / "7.4.0" / "protobuf.min.js",
    PAYLOAD_DIR / "js_libs" / "pako" / "2.1.0" / "pako.min.js",
]
PAYLOAD_FILES = [
    *LIBRARY_FILES,
    # The animated camera tile. Must load before virtual_devices.js, which
    # builds the fake camera from window.createTile.
    PAYLOAD_DIR / "ollie_tile.js",
    # The virtual camera and microphone getUserMedia returns to Meet.
    PAYLOAD_DIR / "virtual_devices.js",
    # Capture of remote audio, screenshare, roster, speech and captions.
    PAYLOAD_DIR / "meet_capture.js",
    # Chat reader for chat commands (window.ollieCapture.chat).
    PAYLOAD_DIR / "meet_chat.js",
]

SELFTEST_PAGE_DIR = PROJECT_ROOT / "ollie_bot" / "selftest_page"
ARTIFACTS_DIR = PROJECT_ROOT / "artifacts"


def ensure_app_dirs() -> None:
    for path in (APP_DIR, LOG_DIR, SELFTEST_DIR, BROWSER_DIR, ARTIFACTS_DIR,
                 GUEST_PROFILES_DIR, bot_profile_dir()):
        path.mkdir(parents=True, exist_ok=True)


def bot_profile_dir() -> Path:
    """The persistent guest profile used by real joins.

    OLLIE_BOT_PROFILE wins so the container can point at its mount. Native
    runs use ~/MeetingIntelligence/bot-profile, the same folder the container
    mounts.
    """
    return Path(os.environ.get("OLLIE_BOT_PROFILE") or DEFAULT_BOT_PROFILE)


def profile_for() -> Path:
    """Return a new short-lived profile for prejoin and selftest runs."""
    return GUEST_PROFILES_DIR / f"guest-{uuid.uuid4().hex[:12]}"


def profile_has_cookies(profile: Path) -> bool:
    return any((profile / name).is_file() for name in COOKIE_FILES)


def profile_needs_warmup(profile: Path, now: float | None = None,
                         max_age_s: float = WARMUP_MAX_AGE_S) -> bool:
    """True when the profile has no cookies or the last warm-up is old."""
    if not profile_has_cookies(profile):
        return True
    try:
        data = json.loads((profile / WARMUP_STAMP).read_text(encoding="utf-8"))
        warmed_at = float(data["warmed_at_epoch_s"])
    except (OSError, ValueError, KeyError, TypeError):
        return True
    now = time.time() if now is None else now
    return now - warmed_at > max_age_s


def record_profile_warmup(profile: Path, now: float | None = None) -> None:
    """Remember when the profile last received its Google cookies."""
    now = time.time() if now is None else now
    try:
        profile.mkdir(parents=True, exist_ok=True)
        (profile / WARMUP_STAMP).write_text(json.dumps({
            "warmed_at_epoch_s": round(now, 3),
            "warmed_at": dt.datetime.fromtimestamp(
                now, dt.timezone.utc).isoformat(timespec="seconds"),
        }, indent=2), encoding="utf-8")
    except OSError:
        pass


def meetings_root() -> Path:
    return Path(os.environ.get("OLLIE_MEETINGS_ROOT") or DEFAULT_MEETINGS_ROOT)


def browser_present() -> bool:
    return VENDOR_CHROME_BIN.exists() and CHROMEDRIVER.exists()


def missing_browser_message() -> str:
    return (
        "Chrome for Testing is not installed under "
        f"{BROWSER_DIR}.\n"
        "Run: bot/scripts/fetch_browsers.sh"
    )
