"""Chrome for Testing lifecycle, flags, and the isolated agent app shim.

Default mode: "agent". Chrome for Testing is started directly (not through
LaunchServices) with DYLD_INSERT_LIBRARIES pointing at ollie_agent.dylib. The
shim turns the process into an accessory app (no Dock icon, no menu bar) and
makes activation calls no-ops, so launching or focusing Chrome cannot pull the
user out of their frontmost app. Selenium attaches over the DevTools port
instead of letting chromedriver launch Chrome, which avoids the usual
chromedriver activation path.

Modes:
  agent    headful, accessory app, hidden window, no focus steal (default)
  headless --headless=new through chromedriver, for fallback and comparison
  headed   ordinary visible Chrome through chromedriver, debugging only
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import psutil
from selenium import webdriver
from selenium.webdriver.chrome.service import Service

from . import config

# Every launch gets these, including selftest.
# The join flags below are the set the guest join was admitted with, then a
# small set of deliberate extras (keychain, mute, crash UI, background
# throttling). --enable-blink-features and --lang are not passed because they
# can alter what Google sees.
MANDATORY_FLAGS = [
    # Deliberate: never touch the macOS keychain, never play remote audio on
    # the host. Neither affects what Meet sees during a join.
    "--use-mock-keychain",
    "--password-store=basic",
    "--mute-audio",
    # Join flags.
    "--autoplay-policy=no-user-gesture-required",
    "--use-fake-device-for-media-stream",
    "--use-fake-ui-for-media-stream",
    "--start-fullscreen",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-application-cache",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    # Deliberate: deterministic first run, no browser UI noise.
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-sync",
    "--disable-default-apps",
    "--disable-session-crashed-bubble",
    "--hide-crash-restore-bubble",
    "--noerrdialogs",
    "--disable-infobars",
    "--disable-notifications",
    # Deliberate: keep the page visible and the renderer's timers and WebRTC
    # pipeline running when the window is not focused or is occluded. Without
    # these the page reports document.hidden=true and Meet can degrade
    # incoming video.
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
]

# The sandbox is on by default. Containers that cannot create the required
# user namespaces set OLLIE_NO_SANDBOX=1.
if os.environ.get("OLLIE_NO_SANDBOX", "0") == "1":
    MANDATORY_FLAGS.extend(["--no-sandbox", "--disable-setuid-sandbox"])

# Keep the renderer, timers, and WebRTC pipeline alive when the window is
# occluded, hidden, or the app is in the background.
BACKGROUND_FEATURES = [
    "CalculateNativeWinOcclusion",
    "IntensiveWakeUpThrottling",
    "Translate",
    "MediaRouter",
]

# Chrome 156 enforces Local Network Access for a public page reaching
# loopback. The feature strings below were read from this exact binary with
# `strings ... | grep LocalNetworkAccess`. Chrome honors only one
# --disable-features flag, so these are merged with BACKGROUND_FEATURES.
LNA_FEATURES = [
    "LocalNetworkAccessChecks",
    "LocalNetworkAccessChecksWebSockets",
    "LocalNetworkAccessChecksWebRTC",
    "LocalNetworkAccessChecksWarn",
    "LocalNetworkAccessRestrictionsTemporaryOptOut",
    "BlockInsecurePrivateNetworkRequests",
    "PrivateNetworkAccessRespectPreflightResults",
]


def lna_checks_disabled() -> bool:
    """Set OLLIE_LNA_CHECKS=1 to keep LNA enabled for an A/B experiment."""
    return os.environ.get("OLLIE_LNA_CHECKS", "0") != "1"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_devtools(port: int, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/json/version"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


def chrome_flags(profile: Path, mode: str, window_size=(1920, 1080),
                 window_position=(-20000, -20000), extra: list[str] | None = None) -> list[str]:
    flags = list(MANDATORY_FLAGS)
    disable = list(BACKGROUND_FEATURES)
    if lna_checks_disabled():
        disable.extend(LNA_FEATURES)
    # Chrome honors only one --disable-features flag. Merge user-supplied
    # values into ours instead of appending a second flag that would win and
    # silently re-enable LNA or occlusion handling.
    deferred_extra = []
    for flag in extra or []:
        if flag.startswith("--disable-features="):
            disable.extend(part for part in flag.split("=", 1)[1].split(",") if part)
        else:
            deferred_extra.append(flag)
    flags.append("--disable-features=" + ",".join(dict.fromkeys(disable)))
    flags.extend(
        [
            f"--user-data-dir={profile}",
            "--profile-directory=Default",
            f"--window-size={window_size[0]},{window_size[1]}",
        ]
    )
    # Only the native agent shim moves the window offscreen (it exists to avoid
    # stealing focus). The headed browser in the container leaves the window
    # on the visible Xvfb screen so the page is not hidden.
    if mode == "agent":
        flags.append(f"--window-position={window_position[0]},{window_position[1]}")
    if mode == "headless":
        flags.append("--headless=new")
    flags.extend(deferred_extra)
    return flags


def find_chrome_pids(profile: Path) -> list[int]:
    token = str(profile)
    pids = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = " ".join(proc.info.get("cmdline") or [])
        except Exception:
            continue
        if token and token in cmdline:
            pids.append(proc.info["pid"])
    return pids


def kill_profile_processes(profile: Path, grace: float = 8.0) -> list[int]:
    pids = find_chrome_pids(profile)
    for pid in pids:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    deadline = time.time() + grace
    while time.time() < deadline:
        remaining = [pid for pid in pids if psutil.pid_exists(pid)]
        if not remaining:
            return pids
        time.sleep(0.2)
    for pid in pids:
        if psutil.pid_exists(pid):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
    return pids


def find_chromedriver_pids(binary: str | None = None) -> list[int]:
    """PIDs of chromedriver processes started from our own binary."""
    token = binary or str(config.CHROMEDRIVER)
    pids = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            cmdline = " ".join(proc.info.get("cmdline") or [])
        except Exception:
            continue
        if token and token in cmdline and "chromedriver" in cmdline:
            pids.append(proc.info["pid"])
    return pids


PROFILE_LOCK_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")


def clear_profile_lock(profile: Path) -> list[str]:
    """Remove Chromium's profile lock after a crash or a forced stop.

    A persistent profile left locked by a dead browser refuses to start. This
    is called only after any live Chrome using the profile has been killed, so
    it can never split a running instance.
    """
    removed = []
    for name in PROFILE_LOCK_FILES:
        path = profile / name
        try:
            if path.is_symlink() or path.exists():
                path.unlink()
                removed.append(name)
        except OSError:
            continue
    return removed


def cleanup_leftovers(profile: Path, chromedriver: str | None = None) -> dict:
    """Kill any Chrome using this profile and any leftover chromedriver.

    Called before every join and after a forced stop so a ghost Chrome can
    never stay in the meeting or hold the profile.
    """
    chrome = kill_profile_processes(profile, grace=4.0)
    drivers = find_chromedriver_pids(chromedriver)
    for pid in drivers:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    return {"chrome": chrome, "chromedriver": drivers}


def cleanup_all_ollie(profile: Path | None = None) -> dict:
    """Kill every Chrome holding an Ollie profile plus leftover chromedriver."""
    killed = []
    tokens = [str(config.GUEST_PROFILES_DIR)]
    if profile is not None:
        tokens.append(str(profile))
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = " ".join(proc.info.get("cmdline") or [])
        except Exception:
            continue
        if any(token and token in cmdline for token in tokens):
            killed.append(proc.info["pid"])
    for pid in killed:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    deadline = time.time() + 5.0
    while time.time() < deadline and any(psutil.pid_exists(pid) for pid in killed):
        time.sleep(0.2)
    for pid in killed:
        if psutil.pid_exists(pid):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
    drivers = find_chromedriver_pids()
    for pid in drivers:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    return {"chrome": killed, "chromedriver": drivers}


def frontmost_app(timeout: float = 5.0) -> str:
    """Return the frontmost app name without AppleScript/System Events."""
    if not shutil.which("lsappinfo"):
        return "unavailable"
    try:
        front = subprocess.run(["lsappinfo", "front"], capture_output=True,
                               text=True, timeout=timeout)
        asn = (front.stdout or "").strip()
        if not asn:
            return "unknown"
        info = subprocess.run(["lsappinfo", "info", "-only", "name", asn],
                              capture_output=True, text=True, timeout=timeout)
        text = (info.stdout or "").strip()
        if '"' in text:
            return text.split('"')[-2].lstrip("\u200e") or "unknown"
        return "unknown"
    except Exception:
        return "unknown"


def application_type(app_name_or_bundle: str, timeout: float = 5.0) -> str:
    try:
        result = subprocess.run(
            ["lsappinfo", "info", "-only", "ApplicationType", "-app", app_name_or_bundle],
            capture_output=True, text=True, timeout=timeout,
        )
        return (result.stdout or "").strip().strip('"').split("=")[-1].strip('"') or "unknown"
    except Exception:
        return "unknown"


def ensure_agent_shim(force: bool = False) -> Path:
    """Compile the accessory-policy shim used by agent mode.

    Chrome 156 for Testing exits during ICU startup when its own Info.plist has
    LSUIElement=true, so the shim is injected instead of editing the bundle.
    """
    source = config.AGENT_SHIM_SOURCE
    target = config.AGENT_SHIM
    if not source.exists():
        raise RuntimeError(f"agent shim source missing at {source}")
    if target.exists() and not force and target.stat().st_mtime >= source.stat().st_mtime:
        return target
    config.BROWSER_DIR.mkdir(parents=True, exist_ok=True)
    sys.stderr.write(f"[browser] compiling agent shim at {target}\n")
    sys.stderr.flush()
    compile_result = subprocess.run(
        ["clang", "-dynamiclib", "-fobjc-arc", "-framework", "AppKit",
         "-o", str(target), str(source)],
        capture_output=True, text=True, timeout=120,
    )
    if compile_result.returncode != 0:
        raise RuntimeError(f"could not compile agent shim: {compile_result.stderr.strip()}")
    subprocess.run(["codesign", "--force", "--sign", "-", str(target)],
                   capture_output=True, text=True, timeout=60)
    return target


@dataclass
class BrowserSession:
    driver: webdriver.Chrome
    mode: str
    profile: Path
    devtools_port: int | None
    attached: bool
    log_path: Path | None
    lock_cleared: list[str] = field(default_factory=list)

    def close(self) -> None:
        try:
            self.driver.quit()
        except Exception:
            pass
        kill_profile_processes(self.profile)


def _chromedriver_service(log_path: Path | None = None) -> Service:
    service = Service(executable_path=str(config.CHROMEDRIVER))
    if log_path:
        # Keep the handle open for the life of the service.
        service.log_output = open(log_path, "a", encoding="utf-8")  # noqa: SIM115
    return service


def _selenium_options(mode: str, profile: Path,
                      extra_flags: list[str] | None = None) -> webdriver.ChromeOptions:
    if not config.browser_present():
        raise RuntimeError(config.missing_browser_message())
    options = webdriver.ChromeOptions()
    options.binary_location = str(config.VENDOR_CHROME_BIN)
    # chrome_flags merges any --disable-features value; a second flag would win
    # and silently re-enable LNA or occlusion handling.
    for flag in chrome_flags(profile, mode, extra=extra_flags):
        options.add_argument(flag)
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option(
        "prefs",
        {
            "credentials_enable_service": False,
            "profile.password_manager_enabled": False,
            "profile.default_content_setting_values.notifications": 2,
        },
    )
    options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    return options


def launch(mode: str, profile: Path, log_dir: Path,
           extra_flags: list[str] | None = None) -> BrowserSession:
    if not config.browser_present():
        raise RuntimeError(config.missing_browser_message())
    profile.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    chromedriver_log = log_dir / "chromedriver.log"
    # A previous forced stop can leave a Chrome or chromedriver behind. Clear
    # it before launching so only one Chrome ever owns the profile.
    cleanup_leftovers(profile)
    # A crash can leave SingletonLock behind; Chromium then refuses to use the
    # persistent profile. No Chrome holds it at this point.
    lock_cleared = clear_profile_lock(profile)

    if mode in ("headless", "headed"):
        options = _selenium_options(mode, profile, extra_flags)
        driver = webdriver.Chrome(
            options=options, service=_chromedriver_service(chromedriver_log)
        )
        return BrowserSession(driver=driver, mode=mode, profile=profile,
                              devtools_port=None, attached=False,
                              log_path=chromedriver_log,
                              lock_cleared=lock_cleared)

    if mode != "agent":
        raise ValueError(f"unknown browser mode: {mode}")

    shim = ensure_agent_shim()
    port = find_free_port()
    args = [str(config.VENDOR_CHROME_BIN)]
    args.extend(chrome_flags(profile, "agent", extra=extra_flags))
    args.extend([f"--remote-debugging-port={port}", "about:blank"])

    env = dict(os.environ)
    env["DYLD_INSERT_LIBRARIES"] = str(shim)
    chrome_log = open(log_dir / "chrome.log", "ab", buffering=0)  # noqa: SIM115
    subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=chrome_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=env,
    )

    if not wait_for_devtools(port, timeout=35):
        kill_profile_processes(profile, grace=3)
        raise RuntimeError(f"agent Chrome did not open a DevTools port on {port}")

    options = webdriver.ChromeOptions()
    options.debugger_address = f"127.0.0.1:{port}"
    options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    driver = webdriver.Chrome(options=options,
                              service=_chromedriver_service(chromedriver_log))
    position_offscreen(driver)
    return BrowserSession(driver=driver, mode=mode, profile=profile,
                          devtools_port=port, attached=True,
                          log_path=chromedriver_log, lock_cleared=lock_cleared)


def position_offscreen(driver: webdriver.Chrome, left: int = -20000, top: int = -20000,
                       width: int = 1600, height: int = 1000) -> dict:
    """Ask Chrome to move the window offscreen.

    macOS may clamp this, so agent mode also hides the NSWindow from inside the
    browser process. This is a best-effort extra.
    """
    try:
        info = driver.execute_cdp_cmd("Browser.getWindowForTarget", {})
        window_id = info.get("windowId")
        if window_id is None:
            return {"ok": False, "error": "no window id"}
        driver.execute_cdp_cmd(
            "Browser.setWindowBounds",
            {"windowId": window_id,
             "bounds": {"left": left, "top": top, "width": width, "height": height,
                        "windowState": "normal"}},
        )
        after = driver.execute_cdp_cmd("Browser.getWindowForTarget", {})
        return {"ok": True, "bounds": after.get("bounds") or {}}
    except Exception as exc:
        return {"ok": False, "error": repr(exc)}


def build_initial_data(websocket_port: int, token: str,
                       selftest: bool = False,
                       video_detection: dict | None = None) -> dict:
    """The page configuration published as window.ollieConfig."""
    meet = not selftest
    return {
        "websocketUrl": f"ws://127.0.0.1:{websocket_port}/ws?token={token}",
        # Opening a socket from a document-start script on meet.google.com
        # crashed the Chrome 156 renderer, so Python connects once the page
        # exists. The selftest page is local and connects immediately.
        "autoConnect": bool(selftest),
        # The selftest starts capture itself for tracks it knows. Automatic
        # capture on top would record every track twice, unattributed.
        "captureAudio": meet,
        "captureVideo": meet,
        "captureCaptions": meet,
        "speechEvents": meet,
        "audioBatchMs": 150,
        # A ceiling: smaller shares are never upscaled. Quality is 0 to 100.
        "screenshare": {"maxWidth": 1920, "maxHeight": 1080, "fps": 1.0,
                        "jpegQuality": 80},
        # Screenshare change detection. Defaults come from config.py and can
        # be overridden per run.
        "videoDetection": {
            "pixelDelta": config.VIDEO_PIXEL_DELTA,
            "minChangedRatio": config.VIDEO_MIN_CHANGED_RATIO,
            "forceKeyframeMs": config.VIDEO_FORCE_KEYFRAME_S * 1000.0,
            **(video_detection or {}),
        },
    }


def build_injection_code(websocket_port: int, token: str,
                         selftest: bool = False,
                         video_detection: dict | None = None) -> str:
    data = build_initial_data(websocket_port, token, selftest=selftest,
                              video_detection=video_detection)
    parts = [f"window.ollieConfig = {json.dumps(data)};"]
    for path in config.PAYLOAD_FILES:
        parts.append(Path(path).read_text(encoding="utf-8"))
    return "\n;\n".join(parts)


def install_payload(driver: webdriver.Chrome, websocket_port: int, token: str,
                    selftest: bool = False,
                    video_detection: dict | None = None) -> str | None:
    source = build_injection_code(websocket_port, token, selftest=selftest,
                                  video_detection=video_detection)
    try:
        driver.execute_cdp_cmd("Page.enable", {})
    except Exception:
        pass
    result = driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument",
                                    {"source": source})
    return result.get("identifier")


def window_bounds(driver: webdriver.Chrome) -> dict | None:
    try:
        result = driver.execute_cdp_cmd("Browser.getWindowForTarget", {})
        return result.get("bounds")
    except Exception:
        return None
