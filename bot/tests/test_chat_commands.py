# SPDX-License-Identifier: AGPL-3.0-only
"""Chat command parsing, dedupe, replies and forced-frame tagging. No browser."""

from __future__ import annotations

import json
import struct
import tempfile
import unittest
from pathlib import Path

from ollie_bot.capture import MeetingStore, read_jsonl
from ollie_bot.chat_commands import (HELLO_TEXT, HELP_TEXT, NOT_SHARING,
                                     ChatController, ParsedCommand, ReplyLimiter,
                                     format_mmss, parse_command, reply_for)
from ollie_bot.meet_ui import MeetUI
from ollie_bot import meet_selectors as S


class ParseTests(unittest.TestCase):
    def test_commands_and_arguments(self) -> None:
        cases = {
            "ollie bookmark": ParsedCommand("bookmark", ""),
            "Ollie bookmark launch plan": ParsedCommand("bookmark", "launch plan"),
            "@ollie: bookmark - pricing slide": ParsedCommand("bookmark", "pricing slide"),
            "OLLIE, BOOKMARK!": ParsedCommand("bookmark", ""),
            "ollie action: Send the deck to Priya by Friday":
                ParsedCommand("action", "Send the deck to Priya by Friday"),
            "@Ollie action item: book the room": ParsedCommand("action", "book the room"),
            "ollie action": ParsedCommand("action", ""),
            "ollie screenshot": ParsedCommand("screenshot", ""),
            "ollie, screen shot please": ParsedCommand("screenshot", ""),
            "ollie help": ParsedCommand("help", ""),
            "  @ollie   help?  ": ParsedCommand("help", ""),
            "ollie: action \u2014 ship v2": ParsedCommand("action", "ship v2"),
            "/bookmark": ParsedCommand("bookmark", ""),
            "/BOOKMARK launch plan": ParsedCommand("bookmark", "launch plan"),
            "/action send the deck": ParsedCommand("action", "send the deck"),
            "/action: send the deck": ParsedCommand("action", "send the deck"),
            "/screenshot": ParsedCommand("screenshot", ""),
            "/help": ParsedCommand("help", ""),
            "@ollie /bookmark": ParsedCommand("bookmark", ""),
            "ollie /action: ship it": ParsedCommand("action", "ship it"),
            "ollie, /screenshot": ParsedCommand("screenshot", ""),
        }
        for text, expected in cases.items():
            self.assertEqual(parse_command(text), expected, text)

    def test_hello_for_mentions_and_unknown_slash(self) -> None:
        for text in ("hi ollie", "is ollie recording?", "ollie",
                     "Ollie's notes were great", "ollie bookmarked that already",
                     "ollie please summarise", "ollie screenshots are cool",
                     "/", "/nope", "/bookmarking", "ollie /nope",
                     "bookmark this ollie",
                     "hey @Ollie, can you hear me?"):
            self.assertEqual(parse_command(text), ParsedCommand("hello"), text)

    def test_ordinary_chat_is_not_a_command(self) -> None:
        for text in ("", "hello everyone",
                     "hollie bookmark", "bookmark this", "action: x"):
            self.assertIsNone(parse_command(text), text)

    def test_action_text_is_verbatim(self) -> None:
        text = "ollie action: Email Q3 numbers (v2.1) to finance@example.com"
        self.assertEqual(parse_command(text).args,
                         "Email Q3 numbers (v2.1) to finance@example.com")

    def test_configured_bot_name(self) -> None:
        cases = {
            "hi alice": ParsedCommand("hello"),
            "alice, bookmark": ParsedCommand("bookmark", ""),
            "@Alice action send deck": ParsedCommand("action", "send deck"),
            "alice help": ParsedCommand("help", ""),
            "/bookmark": ParsedCommand("bookmark", ""),
            "/nope": ParsedCommand("hello"),
            "hi ollie": None,
            "ollie bookmark": None,
        }
        for text, expected in cases.items():
            self.assertEqual(parse_command(text, "Alice"), expected, text)

    def test_multi_word_and_empty_names(self) -> None:
        self.assertEqual(parse_command("meeting scribe bookmark", "Meeting Scribe"),
                         ParsedCommand("bookmark", ""))
        self.assertEqual(parse_command("hi meeting scribe", "Meeting Scribe"),
                         ParsedCommand("hello"))
        self.assertIsNone(parse_command("hi scribe", "Meeting Scribe"))
        self.assertEqual(parse_command("hi ollie", ""), ParsedCommand("hello"))
        self.assertEqual(parse_command("hi ollie", "   "), ParsedCommand("hello"))


class ReplyTests(unittest.TestCase):
    def test_times_are_meeting_relative_mm_ss(self) -> None:
        self.assertEqual(format_mmss(0), "00:00")
        self.assertEqual(format_mmss(754_900), "12:34")
        self.assertEqual(format_mmss(4_503_000), "75:03")
        self.assertEqual(format_mmss(None), "00:00")
        self.assertEqual(format_mmss(-5), "00:00")

    def test_reply_text(self) -> None:
        self.assertEqual(reply_for("bookmark", meeting_ms=754_000), "Bookmarked 12:34")
        self.assertEqual(reply_for("action"), "Action saved")
        self.assertEqual(reply_for("screenshot", meeting_ms=1_865_000), "Screenshot saved 31:05")
        self.assertEqual(reply_for("screenshot", ok=False, reason="not_sharing"), NOT_SHARING)
        self.assertEqual(reply_for("help"), HELP_TEXT)
        self.assertEqual(reply_for("hello"), HELLO_TEXT)
        self.assertIn("/bookmark", HELP_TEXT)
        for text in (reply_for("help"), reply_for("hello"), reply_for("action", ok=False)):
            self.assertNotIn("\u2014", text)
            self.assertNotIn("\u2013", text)
            self.assertIsNone(parse_command(text))

    def test_limiter(self) -> None:
        now = [0.0]
        limiter = ReplyLimiter(min_gap_s=2.0, burst=3, window_s=60.0, clock=lambda: now[0])
        self.assertTrue(limiter.allow())
        now[0] = 1.0
        self.assertFalse(limiter.allow())  # too soon
        now[0] = 3.0
        self.assertTrue(limiter.allow())
        now[0] = 6.0
        self.assertTrue(limiter.allow())
        now[0] = 9.0
        self.assertFalse(limiter.allow())  # burst used up in the window
        now[0] = 61.0
        self.assertTrue(limiter.allow())


class FakeChatUI:
    def __init__(self, sharing: bool = True, frame_wall_ms: int = 0):
        self.sharing = sharing
        self.frame_wall_ms = frame_wall_ms
        self.sent: list[str] = []
        self.tiles: list[dict] = []
        self.forced: list[str] = []

    def send_chat(self, text: str) -> bool:
        self.sent.append(text)
        return True

    def force_screenshot(self, command_id: str) -> dict:
        self.forced.append(command_id)
        if not self.sharing:
            return {"ok": False, "reason": "not_sharing"}
        return {"ok": True, "wallMs": self.frame_wall_ms}

    def set_tile_state(self, state: dict) -> dict:
        self.tiles.append(state)
        return state


EPOCH = 1_700_000_000_000


def msg(text: str, sender: str = "Priya", at_ms: int = 754_000, message_id: str = "m1",
        **extra) -> dict:
    return {"type": "ChatMessage", "messageId": message_id, "sender": sender,
            "text": text, "timestamp": EPOCH + at_ms, **extra}


class ControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.ui = FakeChatUI(frame_wall_ms=EPOCH + 1_865_000)
        self.now = [0.0]
        self.ctl = ChatController(
            self.ui, lambda event_type, **fields: self.events.append((event_type, fields)),
            lambda: EPOCH, bot_name="Ollie",
            limiter=ReplyLimiter(min_gap_s=0.0, burst=100, clock=lambda: self.now[0]))

    def kinds(self, kind: str) -> list[dict]:
        return [fields for name, fields in self.events if name == kind]

    def test_bookmark(self) -> None:
        record = self.ctl.handle_payload(msg("ollie bookmark pricing"))
        self.assertEqual(record["kind"], "bookmark")
        self.assertEqual(record["args"], "pricing")
        self.assertEqual(record["at_meeting_ms"], 754_000)
        self.assertTrue(record["reply_sent"])
        self.assertEqual(self.ui.sent, ["Bookmarked 12:34"])
        self.assertEqual(self.ui.tiles[-1]["kind"], "bookmark")
        self.assertEqual(self.ui.tiles[-1]["time"], "12:34")
        self.assertEqual(self.ui.tiles[-1]["by"], "Priya")
        self.assertEqual(len(self.kinds("chat_message")), 1)
        self.assertEqual(len(self.kinds("chat_command")), 1)
        command = self.kinds("chat_command")[0]
        for key in ("kind", "args", "sender", "ts", "reply_sent"):
            self.assertIn(key, command)

    def test_action_tile_carries_the_text(self) -> None:
        self.ctl.handle_payload(msg("ollie action: send the deck", message_id="a"))
        tile = self.ui.tiles[-1]
        self.assertEqual(tile["kind"], "action")
        self.assertEqual(tile["text"], "send the deck")
        self.assertEqual(tile["by"], "Priya")

    def test_on_command_sees_each_handled_command(self) -> None:
        seen: list[dict] = []
        ctl = ChatController(self.ui, lambda event_type, **f: None, lambda: EPOCH,
                             on_command=seen.append)
        ctl.handle_payload(msg("ollie bookmark", message_id="b1"))
        ctl.handle_payload(msg("hello", message_id="b2"))
        self.assertEqual([r["kind"] for r in seen], ["bookmark"])

    def test_action_and_empty_action(self) -> None:
        self.ctl.handle_payload(msg("ollie action: send the deck", message_id="a"))
        self.ctl.handle_payload(msg("ollie action:", message_id="b"))
        commands = self.kinds("chat_command")
        self.assertEqual([c["ok"] for c in commands], [True, False])
        self.assertEqual(self.ui.sent[0], "Action saved")
        self.assertIn("/action:", self.ui.sent[1])

    def test_screenshot_uses_the_frame_time(self) -> None:
        record = self.ctl.handle_payload(msg("ollie screenshot", message_id="s"))
        self.assertTrue(record["ok"])
        self.assertEqual(record["frame_meeting_ms"], 1_865_000)
        self.assertEqual(self.ui.forced, [record["command_id"]])
        self.assertEqual(self.ui.sent, ["Screenshot saved 31:05"])

    def test_screenshot_without_a_share(self) -> None:
        self.ui.sharing = False
        record = self.ctl.handle_payload(msg("ollie screenshot", message_id="s"))
        self.assertFalse(record["ok"])
        self.assertEqual(record["reason"], "not_sharing")
        self.assertEqual(self.ui.sent, ["Nothing is being shared"])

    def test_help_and_ordinary_chat(self) -> None:
        self.assertIsNone(self.ctl.handle_payload(msg("hello all", message_id="h0")))
        self.ctl.handle_payload(msg("ollie help", message_id="h1"))
        self.assertEqual(self.ui.sent, [HELP_TEXT])
        self.assertEqual(len(self.kinds("chat_message")), 2)
        self.assertEqual(self.ui.tiles, [])

    def test_one_message_triggers_once(self) -> None:
        payload = msg("ollie bookmark")
        self.ctl.handle_payload(payload)
        self.ctl.handle_payload(dict(payload))
        self.ctl.handle_payload(dict(payload, backlog=True))
        self.assertEqual(len(self.kinds("chat_command")), 1)
        self.assertEqual(len(self.kinds("chat_message")), 1)
        # Without a message id the sender, second and text identify it.
        self.ctl.handle_payload(msg("ollie action: x", message_id=""))
        self.ctl.handle_payload(msg("ollie action: x", message_id=""))
        self.assertEqual(len(self.kinds("chat_command")), 2)

    def test_own_messages_are_ignored(self) -> None:
        self.assertIsNone(self.ctl.handle_payload(msg("ollie bookmark", sender="You")))
        self.assertIsNone(self.ctl.handle_payload(msg("ollie bookmark", sender="Ollie",
                                                      message_id="m2")))
        self.ctl.handle_payload(msg("ollie action: a", message_id="m3"))
        # The reply's echo, whatever sender label Meet gives it.
        self.assertIsNone(self.ctl.handle_payload(msg("Action saved", sender="",
                                                      message_id="m4")))
        own = [fields["own"] for fields in self.kinds("chat_message")]
        self.assertEqual(own, [True, True, False, True])
        self.assertEqual(len(self.kinds("chat_command")), 1)

    def test_replies_are_rate_limited(self) -> None:
        ctl = ChatController(self.ui, lambda event_type, **f: self.events.append((event_type, f)),
                             lambda: EPOCH,
                             limiter=ReplyLimiter(min_gap_s=5.0, clock=lambda: self.now[0]))
        ctl.handle_payload(msg("ollie bookmark", message_id="r1"))
        ctl.handle_payload(msg("ollie bookmark", message_id="r2"))
        commands = self.kinds("chat_command")
        self.assertEqual([c["reply_sent"] for c in commands], [True, False])
        self.assertEqual(commands[1]["reply_skipped"], "rate_limited")
        self.assertEqual(len(self.ui.sent), 1)

    def test_hello_replies_once_per_thirty_seconds(self) -> None:
        ctl = ChatController(self.ui, lambda event_type, **f: self.events.append((event_type, f)),
                             lambda: EPOCH,
                             limiter=ReplyLimiter(min_gap_s=0.0, burst=100,
                                                  clock=lambda: self.now[0]),
                             hello_limiter=ReplyLimiter(min_gap_s=30.0, burst=1,
                                                        window_s=30.0,
                                                        clock=lambda: self.now[0]))
        ctl.handle_payload(msg("hi ollie", message_id="g1"))
        ctl.handle_payload(msg("/nope", message_id="g2"))
        self.assertEqual(self.ui.sent, [HELLO_TEXT])
        commands = self.kinds("chat_command")
        self.assertEqual([c["kind"] for c in commands], ["hello", "hello"])
        self.assertEqual(commands[1]["reply_skipped"], "rate_limited")
        self.assertEqual(self.ui.tiles, [])
        self.now[0] = 31.0
        ctl.handle_payload(msg("ollie?", message_id="g3"))
        self.assertEqual(self.ui.sent, [HELLO_TEXT, HELLO_TEXT])

    def test_slash_commands_work(self) -> None:
        record = self.ctl.handle_payload(msg("/bookmark pricing", message_id="sl1"))
        self.assertEqual(record["kind"], "bookmark")
        self.assertEqual(record["args"], "pricing")
        self.assertEqual(self.ui.sent, ["Bookmarked 12:34"])
        self.ctl.handle_payload(msg("/action: send the deck", message_id="sl2"))
        self.assertEqual(self.ui.tiles[-1]["text"], "send the deck")

    def test_shutdown_logs_without_running(self) -> None:
        record = self.ctl.handle_payload(msg("ollie screenshot", message_id="z"),
                                         execute=False)
        self.assertFalse(record["ok"])
        self.assertEqual(record["reason"], "bot_leaving")
        self.assertEqual(self.ui.sent, [])
        self.assertEqual(self.ui.forced, [])

    def test_controller_uses_configured_bot_name(self) -> None:
        ctl = ChatController(self.ui, lambda event_type, **f: None, lambda: EPOCH,
                             bot_name="Alice",
                             limiter=ReplyLimiter(min_gap_s=0.0, burst=100,
                                                  clock=lambda: self.now[0]))
        self.assertIsNone(ctl.handle_payload(msg("hi ollie", message_id="n1")))
        self.assertIsNone(ctl.handle_payload(msg("ollie bookmark", message_id="n2")))
        self.assertEqual(self.ui.sent, [])
        record = ctl.handle_payload(msg("alice, bookmark pricing", message_id="n3"))
        self.assertEqual(record["kind"], "bookmark")
        self.assertEqual(record["args"], "pricing")
        self.assertEqual(ctl.handle_payload(msg("@Alice action send deck",
                                                message_id="n4"))["kind"], "action")
        self.assertEqual(ctl.handle_payload(msg("hi alice", message_id="n5"))["kind"],
                         "hello")
        self.assertEqual(self.ui.sent, ["Bookmarked 12:34", "Action saved", HELLO_TEXT])


def video_frame(perf_ms: float, wall_ms: float, participant: str = "dev/1") -> bytes:
    jpeg = b"\xff\xd8" + b"\x00" * 30 + b"\xff\xd9"
    pid = participant.encode()
    return (struct.pack("<i", 6) + bytes([len(pid)]) + pid + bytes([1])
            + struct.pack("<dd", perf_ms, wall_ms) + struct.pack("<iii", 640, 360, len(jpeg))
            + jpeg)


def json_frame(payload: dict) -> bytes:
    return struct.pack("<i", 1) + json.dumps(payload).encode()


class ForcedFrameTests(unittest.TestCase):
    def test_forced_frame_is_flagged_in_the_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MeetingStore(Path(tmp), {"state": "starting"})
            store.handle_bytes(video_frame(1000.5, EPOCH + 10_000))
            store.handle_bytes(json_frame({"type": "ForcedFrame", "commandId": "cmd_0001",
                                           "perfMs": 2000.123, "wallMs": EPOCH + 11_000}))
            store.handle_bytes(video_frame(2000.123, EPOCH + 11_000))
            store.handle_bytes(video_frame(3000.0, EPOCH + 12_000))
            rows = read_jsonl(Path(tmp) / "frames" / "index.jsonl")
            self.assertEqual([row.get("forced", False) for row in rows], [False, True, False])
            self.assertEqual(rows[1]["command_id"], "cmd_0001")
            self.assertEqual(rows[1]["trigger"], "chat_screenshot")
            self.assertEqual(store.counts()["frames_forced"], 1)

    def test_chat_messages_are_queued_for_the_bot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MeetingStore(Path(tmp), {"state": "starting"})
            store.handle_bytes(json_frame(msg("ollie bookmark")))
            self.assertEqual(store.chat_messages.get_nowait()["text"], "ollie bookmark")


class FakeElement:
    def is_displayed(self) -> bool:
        return True

    def get_attribute(self, _name):
        return None


class LobbyDriver:
    def __init__(self, waiting: bool):
        self.waiting = waiting

    def find_elements(self, _by, selector):
        return [FakeElement()] if selector == S.LEAVE_BUTTON else []

    def execute_script(self, source, *args):
        if source == S.IN_WAITING_ROOM_JS:
            return self.waiting
        if source == S.SELF_STATUS_JS:
            return 3 if self.waiting else 1
        return ""


class LobbyStateTests(unittest.TestCase):
    def test_leave_control_in_the_waiting_room_is_still_lobby(self) -> None:
        self.assertEqual(MeetUI(LobbyDriver(waiting=True)).classify(), "lobby")
        self.assertEqual(MeetUI(LobbyDriver(waiting=False)).classify(), "joined")
        self.assertEqual(MeetUI(LobbyDriver(waiting=True)).self_status(), 3)


if __name__ == "__main__":
    unittest.main()
