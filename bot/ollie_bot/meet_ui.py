# SPDX-License-Identifier: AGPL-3.0-only
"""Google Meet page driver: page state, pre-join form, join, captions, leave.

`bot.py` owns the flow (warm-up, retries, monitor loop, alone timer). This
module answers "what is the page showing" and performs single UI actions.
Every selector and text probe comes from `meet_selectors`, and every text
match is a case-insensitive substring match.

In the container (headed Chromium on Xvfb) clicks and the name entry use real
X11 input through XTEST, with human-looking pointer paths, because Google's
guest risk check rejected joins driven by Selenium or CDP input. Anywhere else,
or if X11 input cannot start, ordinary Selenium clicks are used.
"""

from __future__ import annotations

import datetime as dt
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path

from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

from . import meet_selectors as S

STATES = ("joined", "removed", "ended", "denied", "blocked", "not_found",
          "lobby", "prejoin_guest_choice", "prejoin_name", "prejoin_join",
          "unexpected", "unknown")

_RECT_JS = """
const r = arguments[0].getBoundingClientRect();
return {left: r.left, top: r.top, right: r.right, bottom: r.bottom,
        sx: window.screenX || 0, sy: window.screenY || 0,
        dpr: window.devicePixelRatio || 1};
"""

_SET_VALUE_JS = """
const el = arguments[0], value = arguments[1];
const proto = Object.getPrototypeOf(el);
const desc = Object.getOwnPropertyDescriptor(proto, 'value') ||
             Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
if (desc && desc.set) { desc.set.call(el, value); } else { el.value = value; }
el.dispatchEvent(new Event('input', {bubbles: true}));
el.dispatchEvent(new Event('change', {bubbles: true}));
return el.value;
"""

_END_SCREEN_TEXT_JS = """
const out = [];
for (const selector of arguments[0]) {
  for (const el of document.querySelectorAll(selector)) {
    out.push(el.innerText || el.textContent || '');
  }
}
return out.join('\\n');
"""

_CAPTIONS_KEY_JS = """
const target = document.body || document.documentElement;
target.dispatchEvent(new KeyboardEvent('keydown', {
  key: 'c', code: 'KeyC', keyCode: 67, which: 67, bubbles: true, cancelable: true}));
return true;
"""


def log(message: str) -> None:
    stamp = dt.datetime.now().strftime("%H:%M:%S")
    sys.stderr.write(f"[{stamp}] {message}\n")
    sys.stderr.flush()


def _contains_any(text: str, needles) -> bool:
    haystack = (text or "").lower()
    return any(needle.lower() in haystack for needle in needles)


class MeetUI:
    def __init__(self, driver, event=None, humanized: bool = False,
                 screen_size: tuple[int, int] = (1920, 1080)):
        self.driver = driver
        self._event = event
        self.humanized = bool(humanized)
        self.screen_size = screen_size
        self._x11 = None
        self._paths = None

    # ------------------------------------------------------------ basics
    def _emit(self, event_type: str, **fields) -> None:
        if self._event is not None:
            try:
                self._event(event_type, **fields)
            except Exception:
                pass

    def _script(self, source: str, *args, default=None):
        try:
            return self.driver.execute_script(source, *args)
        except WebDriverException:
            return default

    def _find(self, selector: str):
        """First displayed element for a CSS or XPath selector, or None."""
        by = By.XPATH if selector.startswith(("/", "(")) else By.CSS_SELECTOR
        try:
            elements = self.driver.find_elements(by, selector)
        except WebDriverException:
            return None
        for element in elements:
            try:
                if element.is_displayed():
                    return element
            except WebDriverException:
                continue
        return None

    def _present(self, selector: str) -> bool:
        return self._find(selector) is not None

    def url(self) -> str:
        return str(self._script(S.PAGE_URL_JS, default="") or "")

    def page_text(self) -> str:
        return str(self._script(S.PAGE_TEXT_JS, default="") or "").strip()

    def has_name_input(self) -> bool:
        return self._present(S.NAME_INPUT)

    def has_join_button(self) -> bool:
        return self._present(S.JOIN_BUTTON_TEXT)

    def has_guest_choice(self) -> bool:
        return self._present(S.GUEST_CHOICE_BUTTON)

    def is_guest_page(self) -> bool:
        """True when the page is the signed-out guest pre-join flow."""
        return (self.has_guest_choice()
                or _contains_any(self.page_text(), S.GUEST_PAGE_TEXTS))

    def wait_for_name_input(self, timeout: float = 5.0, poll: float = 0.25) -> bool:
        deadline = time.time() + timeout
        while True:
            if self.has_name_input():
                return True
            if time.time() >= deadline:
                return False
            time.sleep(poll)

    def _end_screen_text(self) -> str:
        return str(self._script(_END_SCREEN_TEXT_JS, list(S.END_SCREEN_ELEMENTS),
                                default="") or "")

    # ------------------------------------------------------------- state
    def check_removed_or_ended(self) -> str | None:
        text = self._end_screen_text()
        if _contains_any(text, S.REMOVED_TEXTS):
            return "removed"
        if _contains_any(text, S.ENDED_TEXTS):
            return "ended"
        return None

    def _in_waiting_room(self) -> bool:
        return bool(self._script(S.IN_WAITING_ROOM_JS, default=False))

    def classify(self) -> str:
        # The Leave control decides "joined": captions and chat can contain
        # any text, so body text must not override it. Meet already shows the
        # Leave control in the waiting room, though, so the bot's own roster
        # status (waiting room) keeps it at "lobby" until it is admitted.
        if self._present(S.LEAVE_BUTTON):
            return "lobby" if self._in_waiting_room() else "joined"
        ended = self.check_removed_or_ended()
        if ended:
            return ended
        text = self.page_text()
        if _contains_any(text, S.DENIED_TEXTS):
            return "denied"
        if _contains_any(text, S.BLOCKED_TEXTS):
            return "blocked"
        if _contains_any(text, S.NOT_FOUND_TEXTS):
            return "not_found"
        if self._in_waiting_room() or _contains_any(text, S.LOBBY_TEXTS):
            return "lobby"
        if self.has_name_input():
            return "prejoin_name"
        if self.has_guest_choice():
            return "prejoin_guest_choice"
        if self.has_join_button():
            return "prejoin_join"
        if _contains_any(text, S.UNEXPECTED_TEXTS):
            return "unexpected"
        return "unknown"

    def wait_for_state(self, wanted: set[str], timeout: float, poll: float = 0.5,
                       on_poll=None) -> str:
        deadline = time.time() + timeout
        state = "unknown"
        while True:
            state = self.classify()
            if state in wanted:
                return state
            if on_poll is not None:
                try:
                    on_poll(state)
                except Exception:
                    pass
            if time.time() >= deadline:
                return state
            time.sleep(poll)

    def is_risk_block(self) -> bool:
        return _contains_any(self.page_text(), S.RISK_TEXTS)

    def is_not_started_text(self) -> bool:
        return _contains_any(self.page_text(), S.NOT_STARTED_ONLY_TEXTS)

    def self_status(self) -> int:
        """The bot's roster status: 1 in meeting, 3 waiting room, 0 unknown."""
        try:
            return int(self.driver.execute_script(S.SELF_STATUS_JS) or 0)
        except (WebDriverException, TypeError, ValueError):
            return 0

    def participant_count(self) -> int:
        try:
            return int(self.driver.execute_script(S.PARTICIPANT_COUNT_JS))
        except (WebDriverException, TypeError, ValueError):
            return -1

    def participant_peak(self) -> int:
        try:
            return int(self.driver.execute_script(S.PARTICIPANT_PEAK_JS))
        except (WebDriverException, TypeError, ValueError):
            return -1

    def media_status(self) -> dict:
        try:
            result = self.driver.execute_script(S.MEDIA_SENDING_JS)
        except WebDriverException:
            return {}
        return dict(result) if isinstance(result, dict) else {}

    def ws_state(self) -> int:
        try:
            return int(self.driver.execute_script(S.WS_STATE_JS))
        except (WebDriverException, TypeError, ValueError):
            return -3

    # ---------------------------------------------------- humanized input
    def _input_ready(self) -> bool:
        """Create the X11 input and path generator on first use."""
        if not self.humanized:
            return False
        if self._x11 is not None and self._paths is not None:
            return True
        try:
            from .pointer_path import PointerPathGenerator
            from .x11_input import X11Input
            self._x11 = X11Input()
            self._paths = PointerPathGenerator(self.screen_size)
            return True
        except Exception as exc:
            log(f"humanized input unavailable, using Selenium input: {exc}")
            self._emit("humanized_input_unavailable", error=repr(exc))
            self.humanized = False
            self._x11 = None
            self._paths = None
            return False

    def _disable_humanized(self, exc: Exception) -> None:
        log(f"humanized input failed, falling back for this session: {exc}")
        self._emit("humanized_input_failed", error=repr(exc))
        self.humanized = False

    def position_mouse(self) -> None:
        if not self._input_ready():
            return
        try:
            start = self._paths.start_position()
            if start is not None:
                self._x11.move_to(*start)
        except Exception as exc:
            self._disable_humanized(exc)

    def _screen_rect(self, element) -> tuple[int, int, int, int] | None:
        box = self._script(_RECT_JS, element, default=None)
        if not isinstance(box, dict):
            return None
        width = float(box["right"]) - float(box["left"])
        height = float(box["bottom"]) - float(box["top"])
        if width <= 0 or height <= 0:
            return None
        dpr = float(box.get("dpr") or 1.0)
        sx, sy = float(box.get("sx") or 0), float(box.get("sy") or 0)
        left = int(round((sx + float(box["left"])) * dpr))
        top = int(round((sy + float(box["top"])) * dpr))
        right = int(round((sx + float(box["right"])) * dpr)) - 1
        bottom = int(round((sy + float(box["bottom"])) * dpr)) - 1
        return left, top, max(left, right), max(top, bottom)

    def _human_click(self, element) -> bool:
        if not self._input_ready():
            return False
        rect = self._screen_rect(element)
        if rect is None:
            return False
        left, top, right, bottom = rect
        centre = ((left + right) // 2, (top + bottom) // 2)
        width, height = self.screen_size
        if not (0 <= centre[0] < width and 0 <= centre[1] < height):
            return False
        try:
            current = self._x11.position()
            path = None
            for _ in range(10):
                path = self._paths.path(current, rect)
                if path is not None:
                    break
            if path is not None:
                for delay, dx, dy in path.steps:
                    time.sleep(delay)
                    self._x11.move_by(dx, dy)
                time.sleep(path.pause_before_press)
                hold = path.press_hold
            else:
                self._x11.move_to(*centre)
                time.sleep(random.uniform(0.05, 0.15))
                hold = random.uniform(0.04, 0.12)
            self._x11.button_down("left")
            time.sleep(hold)
            self._x11.button_up("left")
            return True
        except Exception as exc:
            self._disable_humanized(exc)
            return False

    def click(self, element) -> bool:
        if self.humanized and self._human_click(element):
            return True
        try:
            element.click()
            return True
        except WebDriverException:
            pass
        try:
            self.driver.execute_script("arguments[0].click();", element)
            return True
        except WebDriverException:
            return False

    def _paste_text(self, text: str) -> bool:
        """Put text on the X clipboard and paste it with Ctrl+A, Ctrl+V."""
        if not self._input_ready() or not shutil.which("xclip"):
            return False
        try:
            # xclip stays in the background to own the selection, so its
            # output must not be captured or the call would wait for it.
            subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode("utf-8"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5, check=True)
            time.sleep(random.uniform(0.15, 0.35))
            for letter in ("a", "v"):
                self._x11.key_down("Control")
                time.sleep(random.uniform(0.03, 0.08))
                self._x11.tap(letter)
                time.sleep(random.uniform(0.03, 0.08))
                self._x11.key_up("Control")
                time.sleep(random.uniform(0.08, 0.2))
            return True
        except Exception as exc:
            log(f"clipboard paste failed: {exc}")
            return False

    # ----------------------------------------------------------- pre-join
    def _input_value(self, element) -> str:
        try:
            return element.get_attribute("value") or ""
        except WebDriverException:
            return ""

    def _set_value(self, element, value: str) -> None:
        self._script(_SET_VALUE_JS, element, value)

    def _wait_value(self, element, value: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while True:
            if self._input_value(element) == value:
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.1)

    def _focus(self, element) -> None:
        try:
            element.click()
        except WebDriverException:
            self._script("arguments[0].focus();", element)

    def _type_name(self, element, name: str) -> None:
        if self.humanized:
            if not self._human_click(element):
                self._focus(element)
            if self._paste_text(name):
                return
        else:
            self._focus(element)
        try:
            element.clear()
            element.send_keys(name)
        except WebDriverException:
            self._set_value(element, name)

    def fill_name(self, name: str, timeout: float = 30.0) -> bool:
        deadline = time.time() + timeout
        typed = False
        while time.time() < deadline:
            element = self._find(S.NAME_INPUT)
            if element is None:
                time.sleep(0.4)
                continue
            if not typed:
                self._type_name(element, name)
                typed = True
            if self._wait_value(element, name, 1.5):
                return True
            self._set_value(element, name)
            if self._wait_value(element, name, 0.4):
                return True
        return False

    def _turn_off(self, on_selector: str, off_selector: str, label: str,
                  attempts: int) -> bool:
        for _ in range(max(1, attempts)):
            if self._present(off_selector):
                return True
            control = self._find(on_selector)
            if control is None:
                time.sleep(0.5)
                continue
            self.click(control)
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if self._present(off_selector):
                    return True
                time.sleep(0.2)
        if self._present(off_selector):
            return True
        log(f"warning: could not confirm the {label} is off")
        return False

    def turn_off_media_inputs(self, attempts: int = 6, camera: bool = True) -> bool:
        """Turn the microphone off, and the camera too unless camera is False.

        The camera stays on when the bot shows its tile, so only the mic is
        turned off then.
        """
        mic = self._turn_off(S.MICROPHONE_ON_SELECTOR, S.MICROPHONE_OFF_SELECTOR,
                             "microphone", attempts)
        if not camera:
            return mic
        camera_off = self._turn_off(S.CAMERA_ON_SELECTOR, S.CAMERA_OFF_SELECTOR,
                                    "camera", attempts)
        return mic and camera_off

    def handle_recording_dialogs(self) -> None:
        for selector in (S.RECORDING_DIALOG_JOIN, S.RECORDING_DIALOG_OK, S.GOT_IT_BUTTON):
            element = self._find(selector)
            if element is not None and self.click(element):
                self._emit("dialog_accepted", selector=selector)

    def click_guest_choice(self) -> bool:
        element = self._find(S.GUEST_CHOICE_BUTTON)
        if element is None:
            return False
        return self.click(element)

    def click_join(self, timeout: float = 60.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.handle_recording_dialogs()
            button = self._find(S.JOIN_BUTTON_TEXT)
            if button is not None:
                # Never click Ask to join with an empty name. On a guest page
                # the name input can still be animating in, and a signed-in
                # profile has no name input at all.
                name_input = self._find(S.NAME_INPUT)
                if name_input is not None:
                    if not self._input_value(name_input).strip():
                        time.sleep(0.25)
                        continue
                elif self.is_guest_page():
                    time.sleep(0.25)
                    continue
                if self.click(button):
                    return True
            time.sleep(0.5)
        return False

    # ------------------------------------------------------------ in call
    def _captions_on(self) -> bool:
        return (self._present(S.CAPTIONS_ON_BUTTON)
                or self._present(S.CAPTIONS_AND_TRANSLATION_ON))

    def enable_captions(self, timeout: float = 45.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            # Checked every round: the "Captions and translation" control is
            # a toggle, so pressing it while already on would turn it off.
            if self._captions_on():
                return True
            button = self._find(S.CAPTIONS_BUTTON)
            if button is not None:
                try:
                    label = (button.get_attribute("aria-label") or "").lower()
                except WebDriverException:
                    label = ""
                if "captions and translation" in label:
                    self._script(_CAPTIONS_KEY_JS)
                else:
                    self.click(button)
                settle = time.time() + 5.0
                while time.time() < settle:
                    if self._captions_on():
                        return True
                    time.sleep(0.5)
            else:
                time.sleep(0.5)
        return self._captions_on()

    def click_leave(self) -> bool:
        deadline = time.time() + 20.0
        while time.time() < deadline:
            button = self._find(S.LEAVE_BUTTON)
            if button is not None:
                return self.click(button)
            time.sleep(0.5)
        return False

    # --------------------------------------------------------------- chat
    def open_chat(self, timeout: float = 8.0) -> bool:
        """Open the chat side panel unless its input is already showing.

        Other participants never see the bot's own layout, so keeping the
        panel open for the whole call is harmless.
        """
        if self._present(S.CHAT_INPUT):
            return True
        button = self._find(S.CHAT_BUTTON)
        if button is None:
            return False
        self.click(button)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._present(S.CHAT_INPUT):
                return True
            time.sleep(0.25)
        return False

    def attach_chat(self) -> dict:
        """Start the page's chat observer on the open panel."""
        result = self._script(S.CHAT_ATTACH_JS, dict(S.CHAT_PAGE_SELECTORS), default=None)
        return dict(result) if isinstance(result, dict) else {"ok": False,
                                                               "reason": "script_failed"}

    def chat_attached(self) -> bool:
        return bool(self._script(S.CHAT_ATTACHED_JS, default=False))

    def send_chat(self, text: str, timeout: float = 3.0) -> bool:
        """Type one message into the chat input and send it with Enter.

        Uses the same input path as the pre-join name: real X11 input with a
        clipboard paste in the container, Selenium keys elsewhere. True once
        the input has emptied, which is Meet accepting the message.
        """
        text = (text or "").strip()
        if not text:
            return False
        element = self._find(S.CHAT_INPUT)
        if element is None and self.open_chat():
            element = self._find(S.CHAT_INPUT)
        if element is None:
            return False
        sent = False
        if self.humanized:
            if not self._human_click(element):
                self._focus(element)
            if self._paste_text(text):
                try:
                    time.sleep(random.uniform(0.1, 0.25))
                    self._x11.tap("Return")
                    sent = True
                except Exception as exc:
                    self._disable_humanized(exc)
        if not sent:
            try:
                self._focus(element)
                element.send_keys(text)
                element.send_keys(Keys.ENTER)
            except WebDriverException:
                return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self._input_value(element).strip():
                return True
            time.sleep(0.1)
        return False

    def force_screenshot(self, command_id: str, timeout_ms: int = 5000) -> dict:
        """Ask the page to encode the next screenshare frame now."""
        try:
            self.driver.set_script_timeout(timeout_ms / 1000.0 + 3.0)
            result = self.driver.execute_async_script(S.FORCE_SCREENSHOT_JS,
                                                      command_id, timeout_ms)
        except WebDriverException as exc:
            return {"ok": False, "reason": f"script_failed: {str(exc)[:120]}"}
        return dict(result) if isinstance(result, dict) else {"ok": False,
                                                               "reason": "no_result"}

    def set_tile_state(self, state: dict) -> dict | None:
        result = self._script(S.TILE_STATE_JS, dict(state), default=None)
        return dict(result) if isinstance(result, dict) else None

    def tick_tile(self, elapsed_seconds: float, counts: dict | None = None) -> None:
        """Advance the tile clock and running command counts."""
        self._script(S.TILE_TICK_JS, float(elapsed_seconds), dict(counts or {}))

    # -------------------------------------------------------------- debug
    def save_debug(self, debug_dir: Path, tag: str) -> dict:
        debug_dir = Path(debug_dir)
        stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
        base = debug_dir / f"{tag}-{stamp}"
        result = {"tag": tag, "screenshot": None, "html": None, "text": None,
                  "url": None}
        try:
            debug_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            result["screenshot_error"] = repr(exc)
            result["html_error"] = repr(exc)
            return result
        try:
            shot = base.with_suffix(".png")
            if self.driver.save_screenshot(str(shot)):
                result["screenshot"] = str(shot)
            else:
                result["screenshot_error"] = "save_screenshot returned False"
        except Exception as exc:
            result["screenshot_error"] = repr(exc)
        try:
            html = base.with_suffix(".html")
            html.write_text(self.driver.page_source or "", encoding="utf-8")
            result["html"] = str(html)
        except Exception as exc:
            result["html_error"] = repr(exc)
        try:
            text = base.with_suffix(".txt")
            text.write_text(self.page_text(), encoding="utf-8")
            result["text"] = str(text)
        except Exception:
            pass
        result["url"] = self.url() or None
        return result
