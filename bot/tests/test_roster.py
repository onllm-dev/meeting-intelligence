"""Roster presence tests for the page payload, run in node.

roster_harness.js loads the real meet_capture.js with fake WebRTC, fetch and
WebSocket objects and replays roster RPC responses and collections updates.
Skipped when node is not installed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from ollie_bot import config

HARNESS = Path(__file__).with_name("roster_harness.js")
NODE = shutil.which("node")

BOT = {"id": "spaces/s/devices/479", "name": "Ollievera", "status": 3, "self": True}
HOST = {"id": "spaces/s/devices/480", "name": "Tushar", "status": 1, "host": True}
SHARE = {"id": "spaces/s/devices/483", "name": "Tushar", "status": 1,
         "parent": HOST["id"]}


def run(steps: list[dict]) -> list[dict]:
    payload_dir = config.PAYLOAD_DIR
    done = subprocess.run([NODE, str(HARNESS), str(payload_dir)],
                          input=json.dumps(steps), capture_output=True,
                          text=True, timeout=30, check=False)
    if done.returncode != 0:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def users(step: dict, key: str) -> list[tuple[str, int]]:
    out = []
    for message in step["sent"]:
        if message["type"] == "UsersUpdate":
            out += [(u["deviceId"], u["status"]) for u in message[key]]
    return out


def of(entry: dict, **changes) -> dict:
    return {**entry, **changes}


@unittest.skipUnless(NODE, "node is not installed")
class RosterPresenceTests(unittest.TestCase):
    def test_live_sequence_from_2026_11_15(self) -> None:
        # The bot waits, RPC responses that do not list it arrive, the host
        # admits it, then leaves with status 6 over collections.
        result = run([
            {"collections": [BOT]},
            {"rpc": []},
            {"rpc": [HOST]},
            {"collections": [of(BOT, status=1, self=False), HOST]},
            {"rpc": []},
            {"rpc": [HOST]},
            {"collections": [of(HOST, status=6)]},
            {"rpc": []},
        ])
        self.assertEqual(users(result[0], "newUsers"), [(BOT["id"], 3)])
        self.assertTrue(result[0]["waiting"])
        for index in (1, 4, 5, 7):
            self.assertEqual(users(result[index], "removedUsers"), [], index)
            self.assertEqual(users(result[index], "newUsers"), [], index)
        # Entries from an RPC response are applied, so the host appears.
        self.assertEqual(users(result[2], "newUsers"), [(HOST["id"], 1)])
        self.assertEqual(result[3]["count"], 2)
        self.assertFalse(result[3]["waiting"])
        self.assertEqual(result[5]["count"], 2)
        self.assertEqual(users(result[6], "removedUsers"), [(HOST["id"], 6)])
        self.assertEqual(result[6]["count"], 1)
        self.assertEqual(result[7]["count"], 1)
        self.assertEqual(result[7]["peak"], 2)

    def test_first_sight_as_not_in_meeting_is_not_a_join(self) -> None:
        result = run([
            {"collections": [of(BOT, status=1)]},
            {"collections": [of(HOST, status=6)]},
        ])
        self.assertEqual(users(result[1], "newUsers"), [])
        self.assertEqual(users(result[1], "removedUsers"), [])
        self.assertEqual(result[1]["count"], 1)

    def test_rejoin_after_leaving_is_a_join(self) -> None:
        result = run([
            {"collections": [of(BOT, status=1), HOST]},
            {"collections": [of(HOST, status=6)]},
            {"collections": [HOST]},
        ])
        self.assertEqual(users(result[2], "newUsers"), [(HOST["id"], 1)])
        self.assertEqual(result[2]["count"], 2)

    def test_full_roster_prunes_after_two_misses(self) -> None:
        bot = of(BOT, status=1)
        result = run([
            {"collections": [bot, HOST]},
            {"rpc": [bot]},
            {"rpc": [bot]},
        ])
        self.assertEqual(users(result[1], "removedUsers"), [])
        self.assertEqual(result[1]["count"], 2)
        self.assertEqual(users(result[2], "removedUsers"), [(HOST["id"], 1)])
        self.assertEqual(result[2]["count"], 1)

    def test_a_listing_between_misses_resets_the_count(self) -> None:
        bot = of(BOT, status=1)
        result = run([
            {"collections": [bot, HOST]},
            {"rpc": [bot]},
            {"collections": [HOST]},
            {"rpc": [bot]},
        ])
        self.assertEqual(users(result[3], "removedUsers"), [])
        self.assertEqual(result[3]["count"], 2)

    def test_partial_update_keeps_status_and_name(self) -> None:
        result = run([
            {"collections": [of(BOT, status=1), HOST]},
            {"collections": [{"id": HOST["id"], "host": True}]},
        ])
        self.assertEqual(users(result[1], "removedUsers"), [])
        self.assertEqual(users(result[1], "updatedUsers"), [])
        self.assertEqual(result[1]["count"], 2)

    def test_screenshare_follows_the_pseudo_device_status(self) -> None:
        result = run([
            {"collections": [of(BOT, status=1), HOST]},
            {"collections": [SHARE]},
            {"collections": [of(SHARE, status=6)]},
        ])

        def shares(step: dict) -> list[tuple[str, bool]]:
            return [(m["participantId"], m["isScreenshareStart"]) for m in step["sent"]
                    if m["type"] == "ScreenshareStartStopEvent"]

        self.assertEqual(shares(result[1]), [(HOST["id"], True)])
        self.assertEqual(users(result[1], "newUsers"), [])
        self.assertEqual(result[1]["count"], 2)
        self.assertEqual(shares(result[2]), [(HOST["id"], False)])


if __name__ == "__main__":
    unittest.main()
