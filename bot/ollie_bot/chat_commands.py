# SPDX-License-Identifier: AGPL-3.0-only
"""Meet chat commands: parsing, dedupe, self filtering and reply text.

Participants address the bot in the meeting chat:

  /bookmark [note]         mark this moment
  /action: <text>          pin an action item, verbatim
  /screenshot              capture the shared screen now
  /help                    list the commands

The leading name is the configured bot name ("Ollie" by default),
case-insensitive, may carry an @, and may be followed by punctuation
("Ollie, bookmark", "@ollie: action - send the deck"). Slash commands work the
same way. Any other message that mentions the bot's name or starts with a
slash gets a short hello reply. Anything else is ordinary conversation and is
only logged.

Nothing here touches the browser. `bot.py` feeds the page's ChatMessage
reports through `ChatCommandProcessor.accept` and performs the returned
commands, so every rule in this module is unit tested without Meet.
"""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache

KINDS = ("bookmark", "action", "screenshot", "help", "hello")
DEFAULT_BOT_NAME = "Ollie"

HELP_TEXT = ("Commands: /bookmark [note], /action <text>, "
             "/screenshot, /help")
HELLO_TEXT = "Hi! Try /bookmark, /action <text>, /screenshot"
ACTION_USAGE = "Add the action after a colon, e.g. /action: send the deck"
NOT_SHARING = "Nothing is being shared"
SCREENSHOT_FAILED = "Could not capture the screen, try again"

# Punctuation allowed between the name, the command and its text. Hyphens
# and both curly and straight quotes are common on phones.
_SEP = r"[\s,.:;!?\-\u2013\u2014'\"\u2018\u2019\u201c\u201d]"
_SLASH_RE = re.compile(r"^\s*/\s*")


@lru_cache(maxsize=32)
def _name_patterns(bot_name: str) -> tuple[re.Pattern, re.Pattern]:
    name = " ".join(str(bot_name or "").split()) or DEFAULT_BOT_NAME
    escaped = r"\s+".join(re.escape(part) for part in name.split(" "))
    return (
        re.compile(r"^\s*@?\s*" + escaped + r"\b" + _SEP + r"*", re.IGNORECASE),
        re.compile(r"\b" + escaped + r"\b", re.IGNORECASE),
    )
_COMMAND_RES = (
    ("bookmark", re.compile(r"^(?:bookmark|book\s*mark|mark)\b", re.IGNORECASE)),
    ("action", re.compile(r"^(?:action\s*items?|action|todo|to\s*do)\b", re.IGNORECASE)),
    ("screenshot", re.compile(r"^(?:screen\s*shot|screen\s*grab|snap(?:shot)?)\b",
                              re.IGNORECASE)),
    ("help", re.compile(r"^(?:help|commands)\b", re.IGNORECASE)),
)
_LEAD_PUNCT_RE = re.compile(r"^" + _SEP + r"+")
_TRAIL_SPACE_RE = re.compile(r"\s+$")
# Meet renders the bot's own messages under this sender label.
SELF_SENDER_LABELS = ("you",)


@dataclass(frozen=True)
class ParsedCommand:
    kind: str
    args: str = ""


def _match_command(rest: str) -> ParsedCommand | None:
    for kind, pattern in _COMMAND_RES:
        found = pattern.match(rest)
        if found is None:
            continue
        args = _LEAD_PUNCT_RE.sub("", rest[found.end():])
        args = _TRAIL_SPACE_RE.sub("", args)
        if kind in ("screenshot", "help"):
            args = ""
        return ParsedCommand(kind=kind, args=args)
    return None


def parse_command(text: str, bot_name: str = DEFAULT_BOT_NAME) -> ParsedCommand | None:
    """The command in a chat message, or None for ordinary chat."""
    if not text:
        return None
    raw = str(text)
    name_re, mention_re = _name_patterns(bot_name)
    match = name_re.match(raw)
    if match:
        rest = raw[match.end():].lstrip()
        if rest.startswith("/"):
            rest = rest[1:].lstrip()
        return _match_command(rest) or ParsedCommand("hello")
    slash = _SLASH_RE.match(raw)
    if slash:
        return _match_command(raw[slash.end():]) or ParsedCommand("hello")
    if mention_re.search(raw):
        return ParsedCommand("hello")
    return None


def format_mmss(meeting_ms: float | int | None) -> str:
    """Meeting-relative time as mm:ss. Minutes keep counting past an hour."""
    total = max(0, int((meeting_ms or 0) // 1000))
    return f"{total // 60:02d}:{total % 60:02d}"


def reply_for(kind: str, *, ok: bool = True, meeting_ms: float | None = None,
              reason: str = "") -> str:
    """The short chat confirmation for a handled command."""
    if kind == "hello":
        return HELLO_TEXT
    if kind == "help":
        return HELP_TEXT
    if kind == "bookmark":
        return f"Bookmarked {format_mmss(meeting_ms)}"
    if kind == "action":
        return "Action saved" if ok else ACTION_USAGE
    if kind == "screenshot":
        if ok:
            return f"Screenshot saved {format_mmss(meeting_ms)}"
        return NOT_SHARING if reason == "not_sharing" else SCREENSHOT_FAILED
    return ""


@dataclass
class ChatMessage:
    message_id: str
    sender: str
    text: str
    ts_ms: int
    backlog: bool = False


@dataclass
class Command:
    command_id: str
    kind: str
    args: str
    message: ChatMessage
    meeting_ms: int


class ReplyLimiter:
    """At most `burst` replies in any `window_s`, and `min_gap_s` apart.

    A reply over the limit is skipped, never queued: a flood of commands must
    not turn into a flood of bot messages minutes later.
    """

    def __init__(self, min_gap_s: float = 2.0, burst: int = 5, window_s: float = 60.0,
                 clock=time.monotonic):
        self.min_gap_s = min_gap_s
        self.burst = burst
        self.window_s = window_s
        self._clock = clock
        self._sent: deque[float] = deque()

    def allow(self) -> bool:
        now = self._clock()
        while self._sent and now - self._sent[0] >= self.window_s:
            self._sent.popleft()
        if self._sent and now - self._sent[-1] < self.min_gap_s:
            return False
        if len(self._sent) >= self.burst:
            return False
        self._sent.append(now)
        return True


@dataclass
class ChatCommandProcessor:
    """Dedupe, self filtering and parsing for reported chat messages."""

    bot_name: str = DEFAULT_BOT_NAME
    seen_limit: int = 2000
    _seen: set = field(default_factory=set)
    _seen_order: deque = field(default_factory=deque)
    _sent_texts: deque = field(default_factory=lambda: deque(maxlen=20))
    _counter: int = 0

    def note_sent(self, text: str) -> None:
        """Remember a reply so its echo in the chat list is never a command."""
        self._sent_texts.append(_norm(text))

    def is_self(self, message: ChatMessage) -> bool:
        sender = _norm(message.sender)
        if sender in SELF_SENDER_LABELS or (self.bot_name and sender == _norm(self.bot_name)):
            return True
        return bool(message.text) and _norm(message.text) in self._sent_texts

    def _key(self, message: ChatMessage) -> str:
        if message.message_id:
            return "id:" + message.message_id
        return f"text:{_norm(message.sender)}|{int(message.ts_ms) // 1000}|{_norm(message.text)}"

    def first_time(self, message: ChatMessage) -> bool:
        key = self._key(message)
        if key in self._seen:
            return False
        self._seen.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > self.seen_limit:
            self._seen.discard(self._seen_order.popleft())
        return True

    def command_for(self, message: ChatMessage, epoch_ms: int | None) -> Command | None:
        """The command to run for a new, non-self message, or None."""
        if self.is_self(message):
            return None
        parsed = parse_command(message.text, self.bot_name)
        if parsed is None:
            return None
        self._counter += 1
        meeting_ms = max(0, int(message.ts_ms) - int(epoch_ms)) if epoch_ms else 0
        return Command(command_id=f"cmd_{self._counter:04d}", kind=parsed.kind,
                       args=parsed.args, message=message, meeting_ms=meeting_ms)


TILE_HOLD_MS = 5000


class ChatController:
    """Runs chat commands against the page and records them.

    `ui` needs send_chat(text) -> bool, force_screenshot(command_id) -> dict
    and set_tile_state(dict). `event(type, **fields)` appends to events.jsonl.
    `epoch_ms()` is the admission wall clock (meeting time zero) or None.
    """

    def __init__(self, ui, event, epoch_ms, bot_name: str = DEFAULT_BOT_NAME,
                 limiter: ReplyLimiter | None = None,
                 hello_limiter: ReplyLimiter | None = None,
                 processor: ChatCommandProcessor | None = None,
                 on_command=None):
        self.ui = ui
        self.event = event
        self.epoch_ms = epoch_ms
        self.limiter = limiter or ReplyLimiter()
        self.hello_limiter = hello_limiter or ReplyLimiter(
            min_gap_s=30.0, burst=1, window_s=30.0)
        self.processor = processor or ChatCommandProcessor(bot_name=bot_name)
        self.on_command = on_command
        self.commands = 0

    def handle_payload(self, payload: dict, execute: bool = True) -> dict | None:
        """Log one reported message; run it when it is a new command.

        Returns the chat_command record, or None for ordinary chat, repeats
        and the bot's own messages. With execute False (shutdown) messages
        are logged and commands are recorded as not run.
        """
        message = message_from_payload(payload)
        if message is None or not self.processor.first_time(message):
            return None
        own = self.processor.is_self(message)
        self.event("chat_message", sender=message.sender, text=message.text,
                   ts=message.ts_ms, message_id=message.message_id or None,
                   backlog=message.backlog, own=own)
        command = self.processor.command_for(message, self.epoch_ms())
        if command is None:
            return None
        if not execute:
            return self._record(command, ok=False, reason="bot_leaving", reply="",
                                reply_sent=False)
        return self.run(command)

    def run(self, command: Command) -> dict:
        self.commands += 1
        ok, reason, at_ms, extra = True, "", command.meeting_ms, {}
        if command.kind == "action" and not command.args:
            ok, reason = False, "empty_action"
        elif command.kind == "screenshot":
            result = self._screenshot(command)
            ok = bool(result.get("ok"))
            reason = "" if ok else str(result.get("reason") or "failed")
            if ok:
                extra["frame_wall_ms"] = int(result.get("wallMs") or 0)
                epoch = self.epoch_ms()
                if epoch and extra["frame_wall_ms"]:
                    at_ms = max(0, extra["frame_wall_ms"] - int(epoch))
                    extra["frame_meeting_ms"] = at_ms
        self._tile(command, ok, at_ms)
        reply = reply_for(command.kind, ok=ok, meeting_ms=at_ms, reason=reason)
        reply_sent, skipped = False, None
        if reply:
            limiter = self.hello_limiter if command.kind == "hello" else self.limiter
            if limiter.allow():
                self.processor.note_sent(reply)
                try:
                    reply_sent = bool(self.ui.send_chat(reply))
                except Exception as exc:  # a failed reply never stops the bot
                    skipped = f"send_failed: {exc!r}"[:200]
            else:
                skipped = "rate_limited"
        return self._record(command, ok=ok, reason=reason, reply=reply,
                            reply_sent=reply_sent, reply_skipped=skipped, **extra)

    def _record(self, command: Command, **fields) -> dict:
        record = {
            "command_id": command.command_id,
            "kind": command.kind,
            "args": command.args,
            "sender": command.message.sender,
            "ts": command.message.ts_ms,
            "message_id": command.message.message_id or None,
            "text": command.message.text,
            "at_meeting_ms": command.meeting_ms,
            "backlog": command.message.backlog,
            **{key: value for key, value in fields.items() if value is not None},
        }
        self.event("chat_command", **record)
        if self.on_command is not None:
            try:
                self.on_command(record)
            except Exception:
                pass
        return record

    def _screenshot(self, command: Command) -> dict:
        try:
            result = self.ui.force_screenshot(command.command_id)
        except Exception as exc:
            return {"ok": False, "reason": f"error: {exc!r}"[:200]}
        return result if isinstance(result, dict) else {"ok": False, "reason": "no_result"}

    def _tile(self, command: Command, ok: bool, at_ms: int) -> None:
        if command.kind in ("help", "hello"):
            return
        state = {"kind": command.kind, "ok": ok, "at_ms": at_ms,
                 "by": command.message.sender, "holdMs": TILE_HOLD_MS,
                 "command_id": command.command_id}
        if command.kind == "bookmark":
            state["time"] = format_mmss(at_ms)
        elif command.kind == "action":
            state["text"] = command.args
        elif command.kind == "screenshot":
            state["time"] = format_mmss(at_ms)
        try:
            self.ui.set_tile_state(state)
        except Exception:
            pass


def message_from_payload(payload: dict) -> ChatMessage | None:
    """A ChatMessage from the page's JSON report, or None when unusable."""
    text = str(payload.get("text") or "").strip()
    if not text:
        return None
    try:
        ts_ms = int(payload.get("timestamp") or 0)
    except (TypeError, ValueError):
        ts_ms = 0
    return ChatMessage(
        message_id=str(payload.get("messageId") or ""),
        sender=str(payload.get("sender") or "").strip(),
        text=text,
        ts_ms=ts_ms or int(time.time() * 1000),
        backlog=bool(payload.get("backlog")),
    )


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()
