# SPDX-License-Identifier: AGPL-3.0-only
"""Real pointer and keyboard events through the X server's XTEST extension.

Events injected with XTEST are indistinguishable from a physical mouse and
keyboard to the browser, unlike Selenium or CDP input. Only the container uses
this (headed Chromium on Xvfb). Every call flushes the request queue and waits
for the server, so the event has been delivered when the call returns.
"""

from __future__ import annotations

import os
import sys

BUTTONS = {"left": 1, "middle": 2, "right": 3}

# Browser-style key names mapped to X keysym names. Single characters map to
# themselves, so "a" and "v" need no entry.
KEY_NAMES = {
    "control": "Control_L",
    "ctrl": "Control_L",
    "shift": "Shift_L",
    "alt": "Alt_L",
    "meta": "Super_L",
    "enter": "Return",
    "return": "Return",
    "tab": "Tab",
    "escape": "Escape",
    "esc": "Escape",
    "backspace": "BackSpace",
    "delete": "Delete",
    "space": "space",
    " ": "space",
    "arrowup": "Up",
    "arrowdown": "Down",
    "arrowleft": "Left",
    "arrowright": "Right",
    "home": "Home",
    "end": "End",
}


def keysym_name(name: str) -> str | None:
    """The X keysym name for a browser-style key name, or None."""
    if not name:
        return None
    mapped = KEY_NAMES.get(name.lower())
    if mapped:
        return mapped
    if len(name) == 1 and name.isprintable():
        return name.lower() if name.isalpha() else name
    return None


def _warn(message: str) -> None:
    sys.stderr.write(f"[x11] {message}\n")
    sys.stderr.flush()


class X11Input:
    def __init__(self, display_name: str | None = None):
        # Imported here so modules that only import the name work without
        # python-xlib installed (the native macOS path).
        from Xlib import X, XK, display as xdisplay
        from Xlib.ext import xtest

        name = display_name or os.environ.get("DISPLAY")
        if not name:
            raise RuntimeError("DISPLAY is not set")
        self._X = X
        self._XK = XK
        self._xtest = xtest
        self._display = xdisplay.Display(name)
        if not self._display.has_extension("XTEST"):
            self._display.close()
            raise RuntimeError(f"display {name} has no XTEST extension")
        self._root = self._display.screen().root

    def _sync(self) -> None:
        self._display.sync()

    def close(self) -> None:
        try:
            self._display.close()
        except Exception:
            pass

    def position(self) -> tuple[int, int]:
        pointer = self._root.query_pointer()
        return int(pointer.root_x), int(pointer.root_y)

    def move_to(self, x: int, y: int) -> None:
        self._xtest.fake_input(self._display, self._X.MotionNotify,
                               detail=False, x=int(x), y=int(y))
        self._sync()

    def move_by(self, dx: int, dy: int) -> None:
        self._xtest.fake_input(self._display, self._X.MotionNotify,
                               detail=True, x=int(dx), y=int(dy))
        self._sync()

    def _button(self, name: str) -> int:
        button = BUTTONS.get((name or "").lower())
        if button is None:
            raise ValueError(f"unknown mouse button {name!r}")
        return button

    def button_down(self, name: str = "left") -> None:
        self._xtest.fake_input(self._display, self._X.ButtonPress, self._button(name))
        self._sync()

    def button_up(self, name: str = "left") -> None:
        self._xtest.fake_input(self._display, self._X.ButtonRelease, self._button(name))
        self._sync()

    def _keycode(self, name: str) -> int | None:
        symbol = keysym_name(name)
        keysym = self._XK.string_to_keysym(symbol) if symbol else 0
        keycode = self._display.keysym_to_keycode(keysym) if keysym else 0
        if not keycode:
            _warn(f"unknown key {name!r}, ignored")
            return None
        return keycode

    def key_down(self, name: str) -> None:
        keycode = self._keycode(name)
        if keycode is not None:
            self._xtest.fake_input(self._display, self._X.KeyPress, keycode)
            self._sync()

    def key_up(self, name: str) -> None:
        keycode = self._keycode(name)
        if keycode is not None:
            self._xtest.fake_input(self._display, self._X.KeyRelease, keycode)
            self._sync()

    def tap(self, name: str) -> None:
        keycode = self._keycode(name)
        if keycode is not None:
            self._xtest.fake_input(self._display, self._X.KeyPress, keycode)
            self._xtest.fake_input(self._display, self._X.KeyRelease, keycode)
            self._sync()
