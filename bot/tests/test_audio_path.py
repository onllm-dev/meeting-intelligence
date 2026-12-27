"""Audio path tests: non-zero samples must survive the page batcher, the
binary frame, protocol.decode, the 16 kHz resampler and the WAV writer, and
capture_health must report their level per track.

The page part runs meet_capture.js in node through audio_harness.js and is
skipped when node is not installed. The Python part always runs.
"""

from __future__ import annotations

import base64
import json
import math
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

from ollie_bot import config
from ollie_bot.capture import MeetingStore
from ollie_bot.protocol import AudioMessage, decode

HARNESS = Path(__file__).with_name("audio_harness.js")
NODE = shutil.which("node")
SINE_RMS = 0.5 / math.sqrt(2)


def audio_frame(track: str, participant: str, samples: list[float],
                sample_rate: int = 48000, wall_ms: float = 1000.0) -> bytes:
    """Type 5 frame laid out as in protocol.py."""
    t, p = track.encode(), participant.encode()
    return (struct.pack("<i", 5) + bytes([len(t)]) + t + bytes([len(p)]) + p
            + struct.pack("<ddiif", wall_ms, 0.0, sample_rate, len(samples), 0.0)
            + struct.pack(f"<{len(samples)}f", *samples))


def sine(count: int, amplitude: float = 0.5, rate: int = 48000) -> list[float]:
    return [amplitude * math.sin(2 * math.pi * 440 * i / rate) for i in range(count)]


def wav_peak(folder: Path) -> int:
    peak = 0
    for path in sorted(folder.glob("chunk-*.wav")):
        with wave.open(str(path), "rb") as wav:
            data = wav.readframes(wav.getnframes())
        values = struct.unpack(f"<{len(data) // 2}h", data)
        peak = max([peak] + [abs(v) for v in values])
    return peak


class AudioDecodeTests(unittest.TestCase):
    def test_decode_keeps_samples_at_the_right_offset(self) -> None:
        samples = sine(7200)
        message = decode(audio_frame("track-1", "spaces/s/devices/480", samples))
        self.assertIsInstance(message, AudioMessage)
        self.assertEqual(message.track_id, "track-1")
        self.assertEqual(message.participant_id, "spaces/s/devices/480")
        self.assertEqual(message.sample_rate, 48000)
        self.assertEqual(len(message.samples), 7200)
        for got, want in zip(message.samples[:50], samples[:50]):
            self.assertAlmostEqual(got, want, places=6)

    def test_non_zero_audio_reaches_the_wav_and_capture_health(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = MeetingStore(Path(tmp), {})
            for i in range(3):
                store.handle_bytes(audio_frame("track-1", "", sine(7200), wall_ms=1000.0 + i * 150))
            store.handle_bytes(audio_frame("track-0", "", [0.0] * 7200))
            health = store.capture_health()
            store.close()
            loud, quiet = health["tracks"]["track-1"], health["tracks"]["track-0"]
            self.assertAlmostEqual(loud["peak"], 0.5, places=3)
            self.assertAlmostEqual(loud["rms"], SINE_RMS, places=2)
            self.assertGreater(loud["nonzero_ratio"], 0.99)
            self.assertEqual((quiet["peak"], quiet["rms"], quiet["nonzero_ratio"]), (0.0, 0.0, 0.0))
            # The window resets after each health row.
            self.assertEqual(store.capture_health()["tracks"]["track-1"]["peak"], 0.0)
            self.assertGreater(wav_peak(Path(tmp) / "audio" / "track-1"), 15000)
            self.assertEqual(wav_peak(Path(tmp) / "audio" / "track-0"), 0)


@unittest.skipUnless(NODE, "node is not installed")
class PageAudioPathTests(unittest.TestCase):
    def test_page_batches_a_stereo_sine_into_non_zero_frames(self) -> None:
        done = subprocess.run([NODE, str(HARNESS), str(config.PAYLOAD_DIR)],
                              capture_output=True, text=True, timeout=30, check=False)
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        result = json.loads(done.stdout)

        self.assertEqual(len(result["frames"]), 3)
        with tempfile.TemporaryDirectory() as tmp:
            store = MeetingStore(Path(tmp), {})
            for frame in result["frames"]:
                message = decode(base64.b64decode(frame))
                self.assertEqual((message.sample_rate, len(message.samples)), (48000, 7200))
                self.assertAlmostEqual(message.audio_level, SINE_RMS, places=2)
                store.handle_bytes(base64.b64decode(frame))
            level = store.capture_health()["tracks"]["remote-audio-1"]
            store.close()
            self.assertAlmostEqual(level["peak"], 0.5, places=3)
            self.assertGreater(level["nonzero_ratio"], 0.99)
            self.assertGreater(wav_peak(Path(tmp) / "audio" / "remote-audio-1"), 15000)

        captured = result["tracks"]["captured"]
        self.assertEqual(len(captured), 1)
        row = captured[0]
        self.assertEqual((row["id"], row["kind"], row["local"], row["muted"]),
                         ("remote-audio-1", "audio", False, False))
        self.assertEqual((row["framesRead"], row["nonZeroFrames"]), (45, 45))
        self.assertAlmostEqual(row["peak"], 0.5, places=3)
        self.assertEqual(row["format"], "f32-planar")
        self.assertEqual(result["tracks"]["local"],
                         [{"id": "local-mic", "kind": "audio", "enabled": True}])


if __name__ == "__main__":
    unittest.main()
