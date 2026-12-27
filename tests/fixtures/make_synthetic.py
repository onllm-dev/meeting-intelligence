"""Generate the committed synthetic recording fixture.

Two speaking tracks plus one silent bot track, correct attribution offsets on
track A and the legacy repeated-chunk offsets on track B. No PII, tiny WAVs.

Run from the repo root:
  python tests/fixtures/make_synthetic.py
"""

from __future__ import annotations

import base64
import json
import math
import struct
import wave
from pathlib import Path

ROOT = Path(__file__).parent / "recordings" / "synthetic_small"
SR = 16000
CHUNK_SAMPLES = 8000  # 0.5 s
BATCH_SAMPLES = 2400  # 150 ms
TRACK_A = "11111111-1111-4111-8111-111111111111"
TRACK_B = "22222222-2222-4222-8222-222222222222"
TRACK_C = "33333333-3333-4333-8333-333333333333"
TUSHAR = "spaces/synthetic/devices/101"
SAKSHI = "spaces/synthetic/devices/102"
OLLIE = "spaces/synthetic/devices/100"
JOINED_MS = 1_000_000

JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRof"
    "Hh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAAB"
    "AAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="
)


def wav_bytes(samples: int, *, silent: bool = False, freq: float = 220.0) -> bytes:
    import io

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        frames = bytearray()
        for index in range(samples):
            value = 0.0 if silent else 0.05 * math.sin(2 * math.pi * freq * index / SR)
            frames += struct.pack("<h", int(max(-1.0, min(1.0, value)) * 32767))
        handle.writeframes(bytes(frames))
    return buffer.getvalue()


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
                    encoding="utf-8")


def build_track(track_id: str, epoch_ms: int, *, silent: bool, legacy: bool,
                batches: list[dict]) -> dict:
    track_dir = ROOT / "audio" / track_id
    track_dir.mkdir(parents=True, exist_ok=True)
    index_rows = []
    timestamps = []
    for seq in range(4):
        start_wall = epoch_ms + seq * 500
        filename = f"chunk-{seq:06d}-{start_wall}.wav"
        (track_dir / filename).write_bytes(wav_bytes(CHUNK_SAMPLES, silent=silent))
        row = {
            "track_id": track_id,
            "name": "",
            "seq": seq,
            "sample_offset": seq * CHUNK_SAMPLES,
            "file": f"audio/{track_id}/{filename}",
            "start_wall_ms": start_wall,
            "end_wall_ms": start_wall + 500,
            "duration_ms": 500.0,
            "samples": CHUNK_SAMPLES,
            "sample_rate": SR,
            "silence": silent,
        }
        index_rows.append(row)
        stake = dict(row)
        stake["name"] = "Sakshi" if track_id == TRACK_A and seq == 1 else ""
        timestamps.append(stake)

    attribution = []
    for index, batch in enumerate(batches):
        offset = batch.get("sample_offset", index * BATCH_SAMPLES)
        if legacy:
            offset = (index // 3) * CHUNK_SAMPLES
        attribution.append(
            {
                "sample_offset": offset,
                "sample_count": BATCH_SAMPLES,
                "batch_start_wall_ms": epoch_ms + index * 150,
                "duration_ms": 150.0,
                "participant_id": batch.get("participant_id", ""),
                "audio_level": batch.get("audio_level", 0.0),
                "gap_ms": 0.0,
                "track_id": track_id,
            }
        )
    write_jsonl(track_dir / "timestamps.jsonl", timestamps)
    write_jsonl(track_dir / "attribution.jsonl", attribution)
    return {"index": index_rows, "timestamps": timestamps, "attribution": attribution}


def main() -> None:
    if ROOT.exists():
        import shutil

        shutil.rmtree(ROOT)
    (ROOT / "frames").mkdir(parents=True, exist_ok=True)
    (ROOT / "debug").mkdir(parents=True, exist_ok=True)

    track_a_batches = [
        {"participant_id": SAKSHI, "audio_level": 0.05},
        {"participant_id": SAKSHI, "audio_level": 0.05},
        {"participant_id": SAKSHI, "audio_level": 0.05},
        {"participant_id": "", "audio_level": 0.02},
        {"participant_id": TUSHAR, "audio_level": 0.05},
        {"participant_id": TUSHAR, "audio_level": 0.05},
        {"participant_id": TUSHAR, "audio_level": 0.05},
        {"participant_id": "", "audio_level": 0.02},
        {"participant_id": SAKSHI, "audio_level": 0.05},
        {"participant_id": SAKSHI, "audio_level": 0.05},
        {"participant_id": SAKSHI, "audio_level": 0.05},
        {"participant_id": TUSHAR, "audio_level": 0.05},
    ]
    track_b_batches = []
    for index in range(12):
        participant = "" if index in (1, 7) else TUSHAR
        track_b_batches.append({"participant_id": participant,
                                "audio_level": 0.02 if participant == "" else 0.05})
    track_c_batches = [{"participant_id": "", "audio_level": 0.0} for _ in range(12)]

    a = build_track(TRACK_A, JOINED_MS + 100, silent=False, legacy=False, batches=track_a_batches)
    b = build_track(TRACK_B, JOINED_MS + 200, silent=False, legacy=True, batches=track_b_batches)
    c = build_track(TRACK_C, JOINED_MS + 300, silent=True, legacy=False, batches=track_c_batches)
    write_jsonl(ROOT / "audio" / "index.jsonl", a["index"] + b["index"] + c["index"])

    frames = []
    for seq in range(3):
        name = f"frame-{seq:06d}-{JOINED_MS + 1200 + seq * 400}-{TUSHAR.replace('/', '_')}.jpg"
        (ROOT / "frames" / name).write_bytes(JPEG)
        frames.append({
            "participant_id": TUSHAR,
            "name": "Tushar",
            "seq": seq,
            "file": f"frames/{name}",
            "timestamp_ms": JOINED_MS + 1200 + seq * 400,
            "perf_ms": 1000.0 + seq * 400,
            "width": 1,
            "height": 1,
            "bytes": len(JPEG),
            "source": "screenshare",
        })
    write_jsonl(ROOT / "frames" / "index.jsonl", frames)

    events = [
        {"ts": "2026-10-30T00:00:00.000Z", "ts_ms": JOINED_MS, "type": "meeting_joined",
         "meeting_code": "abc-defg-hij"},
        {"ts": "2026-10-30T00:00:01.000Z", "ts_ms": JOINED_MS + 100,
         "type": "participant_join", "participant_id": TUSHAR, "name": "Tushar"},
        {"ts": "2026-10-30T00:00:01.100Z", "ts_ms": JOINED_MS + 200,
         "type": "participant_join", "participant_id": SAKSHI, "name": "Sakshi"},
        {"ts": "2026-10-30T00:00:01.200Z", "ts_ms": JOINED_MS + 300,
         "type": "participant_join", "participant_id": OLLIE, "name": "Ollie"},
        {"ts": "2026-10-30T00:00:01.500Z", "ts_ms": JOINED_MS + 900,
         "type": "speech_start", "participant_id": TUSHAR},
        {"ts": "2026-10-30T00:00:02.000Z", "ts_ms": JOINED_MS + 1350,
         "type": "speech_stop", "participant_id": TUSHAR},
        {"ts": "2026-10-30T00:00:02.100Z", "ts_ms": JOINED_MS + 1500,
         "type": "speech_start", "participant_id": SAKSHI},
        {"ts": "2026-10-30T00:00:02.800Z", "ts_ms": JOINED_MS + 1950,
         "type": "speech_stop", "participant_id": SAKSHI},
        {"ts": "2026-10-30T00:00:01.400Z", "ts_ms": JOINED_MS + 1400,
         "type": "caption", "participant_id": SAKSHI, "name": "Sakshi",
         "text": "hello", "is_final": False, "caption_id": 1, "version": 1,
         "language": "en-US"},
        {"ts": "2026-10-30T00:00:01.500Z", "ts_ms": JOINED_MS + 1500,
         "type": "caption", "participant_id": SAKSHI, "name": "Sakshi",
         "text": "hello there", "is_final": True, "caption_id": 1, "version": 2,
         "language": "en-US"},
        {"ts": "2026-10-30T00:00:01.000Z", "ts_ms": JOINED_MS + 950,
         "type": "caption", "participant_id": TUSHAR, "name": "Tushar",
         "text": "namaste", "is_final": True, "caption_id": 2, "version": 1,
         "language": "hi-IN"},
        {"ts": "2026-10-30T00:00:01.200Z", "ts_ms": JOINED_MS + 1200,
         "type": "screenshare_start", "participant_id": TUSHAR, "name": "Tushar"},
        {"ts": "2026-10-30T00:00:02.200Z", "ts_ms": JOINED_MS + 2200,
         "type": "screenshare_stop", "participant_id": TUSHAR, "name": "Tushar"},
        {"ts": "2026-10-30T00:00:03.000Z", "ts_ms": JOINED_MS + 3000,
         "type": "bot_state", "state": "leave_requested", "detail": None},
    ]
    write_jsonl(ROOT / "events.jsonl", events)

    meta = {
        "meeting_url": "https://meet.google.com/abc-defg-hij",
        "meeting_code": "abc-defg-hij",
        "bot_name": "Ollie",
        "started_at": "2026-10-30T00:00:00+00:00",
        "state": "leave_requested",
        "leave_reason": "meeting_ended",
        "ended_at": "2026-10-30T00:00:03+00:00",
        "joined_duration_s": 3.0,
        "participants": {OLLIE: "Ollie", TUSHAR: "Tushar", SAKSHI: "Sakshi"},
        "counts": {
            "audio_chunks": len(a["index"] + b["index"] + c["index"]),
            "audio_attribution_batches": 36,
            "frames": 3,
            "participants_joined": 3,
        },
    }
    (ROOT / "meta.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    # An AppleDouble file that every reader must ignore.
    (ROOT / "._meta.json").write_bytes(b"\x00\x05\x16\x07apple double")
    (ROOT / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
    print(f"wrote {ROOT}")


if __name__ == "__main__":
    main()
