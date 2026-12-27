"""Tile state API and rest frame rate, run in node.

tile_harness.js loads the real ollie_tile.js and virtual_devices.js with a
fake canvas, requestAnimationFrame and captureStream, drives the state API
and counts the frames the tile produces. Skipped when node is not installed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ollie_bot import config

HARNESS = Path(__file__).with_name("tile_harness.js")
NODE = shutil.which("node")


def run(steps: list[dict]) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump({"steps": steps}, handle)
        scenario = handle.name
    try:
        done = subprocess.run([NODE, str(HARNESS), str(config.PAYLOAD_DIR), scenario],
                              capture_output=True, text=True, timeout=30, check=False)
    finally:
        Path(scenario).unlink(missing_ok=True)
    if done.returncode != 0:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


@unittest.skipUnless(NODE, "node is not installed")
class TileTests(unittest.TestCase):
    def test_state_api_and_size(self) -> None:
        result = run([
            {"set": {"kind": "bookmark", "time": "12:34", "by": "Priya"}, "wait_ms": 500},
            {"set": {"kind": "action", "text": "Send the deck", "by": "Sam"}, "wait_ms": 500},
        ])
        # The tile is authored at 640x360 and rendered at 2x for a sharp 720p
        # camera frame.
        self.assertEqual(result["size"], {"width": 1280, "height": 720})
        self.assertEqual(result["canvas"], {"width": 1280, "height": 720})
        self.assertEqual(result["content_hint"], "detail")
        self.assertEqual([s["kind"] for s in result["states"]], ["bookmark", "action"])
        self.assertEqual(result["states"][0]["time"], "12:34")
        self.assertEqual(result["states"][1]["text"], "Send the deck")
        self.assertTrue(result["virtual_devices"])
        self.assertTrue(result["has_video_track"])

    def test_rest_frame_rate_is_about_four_per_second(self) -> None:
        result = run([{"wait_ms": 10000}])
        # One redraw a second at rest, never a continuous loop.
        self.assertGreaterEqual(result["rest_frames"], 8)
        self.assertLessEqual(result["rest_frames"], 12)
        self.assertEqual(result["transition_frames"], 0)
        # Each redraw pushes a short burst of the same frame so the encoder
        # can refine it: about four frames a second, not one.
        self.assertGreaterEqual(result["rest_track_frames"], 30)
        self.assertLessEqual(result["rest_track_frames"], 50)

    def test_a_transition_draws_about_twelve_frames(self) -> None:
        result = run([{"set": {"kind": "bookmark", "time": "12:34", "by": "Priya"},
                       "wait_ms": 500}])
        self.assertGreaterEqual(result["transition_frames"], 8)
        self.assertLessEqual(result["transition_frames"], 20)
        # Each draw pushes a burst of the same frame to the camera track.
        self.assertGreaterEqual(result["track_frames_on_transition"], 4)

    def test_keepalive_pushes_at_most_one_frame_per_two_seconds(self) -> None:
        result = run([{"wait_ms": 1000}])
        # A quiet track gets one re-push after 2 s, never a faster loop.
        self.assertEqual(result["keepalive_frames"], 1)


if __name__ == "__main__":
    unittest.main()
