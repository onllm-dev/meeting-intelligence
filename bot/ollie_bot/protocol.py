"""Decode the binary websocket messages from the Ollie payload.

The protocol is little endian.

Types:
  1  JSON:  int32 type | UTF-8 JSON
  5  AUDIO: int32 type | uint8 track_len | track_id |
            uint8 participant_len | participant_id |
            float64 wall_ms | float64 gap_ms | int32 sample_rate |
            int32 sample_count | float32 audio_level |
            float32[] mono samples
  6  VIDEO: int32 type | uint8 id_len | id | uint8 is_screen_share |
            float64 perf_ms | float64 wall_ms | int32 width | int32 height |
            int32 byte_len | uint8[byte_len] raw JPEG

Audio is sent as binary float32, never base64 JSON. Video JPEGs are raw bytes.
The audio id is the capture track (Meet's multiplexed audio slot), never a
guessed participant. participant_id is resolved fresh for every batch from the
loudest contributing source and may be empty when no source resolves.
gap_ms is the real silence before the batch (0 when contiguous) so the Python
writer can place samples without inventing holes.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field

TYPE_JSON = 1
TYPE_AUDIO = 5
TYPE_VIDEO = 6


class ProtocolError(ValueError):
    pass


@dataclass
class AudioMessage:
    track_id: str
    participant_id: str
    wall_ms: float
    gap_ms: float
    sample_rate: int
    audio_level: float = 0.0
    samples: list = field(default_factory=list)


@dataclass
class VideoMessage:
    participant_id: str
    is_screen_share: bool
    perf_ms: float
    wall_ms: float
    width: int
    height: int
    jpeg: bytes


@dataclass
class JsonMessage:
    payload: dict


def _read_id(data: bytes, offset: int) -> tuple[str, int]:
    if len(data) < offset + 1:
        raise ProtocolError("truncated participant id length")
    id_len = data[offset]
    offset += 1
    if len(data) < offset + id_len:
        raise ProtocolError("truncated participant id")
    try:
        participant_id = data[offset:offset + id_len].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError(f"participant id is not UTF-8: {exc}") from exc
    return participant_id, offset + id_len


def decode(data: bytes):
    """Return a decoded message object, or None for unsupported types."""
    if len(data) < 4:
        raise ProtocolError("message shorter than the 4 byte header")
    (message_type,) = struct.unpack_from("<i", data, 0)

    if message_type == TYPE_JSON:
        try:
            payload = json.loads(data[4:].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolError(f"invalid JSON message: {exc}") from exc
        if not isinstance(payload, dict):
            raise ProtocolError("JSON message is not an object")
        return JsonMessage(payload)

    if message_type == TYPE_AUDIO:
        track_id, offset = _read_id(data, 4)
        participant_id, offset = _read_id(data, offset)
        header_len = offset + 8 + 8 + 4 + 4 + 4
        if len(data) < header_len:
            raise ProtocolError("truncated audio header")
        wall_ms, gap_ms = struct.unpack_from("<dd", data, offset)
        offset += 16
        (sample_rate,) = struct.unpack_from("<i", data, offset)
        offset += 4
        (sample_count,) = struct.unpack_from("<i", data, offset)
        offset += 4
        (audio_level,) = struct.unpack_from("<f", data, offset)
        offset += 4
        payload = data[offset:]
        if sample_count < 0:
            raise ProtocolError("negative audio sample count")
        if len(payload) != sample_count * 4:
            raise ProtocolError(
                f"audio payload has {len(payload)} bytes, expected {sample_count * 4}"
            )
        if not payload:
            return None
        samples = list(struct.unpack_from(f"<{sample_count}f", payload, 0))
        return AudioMessage(
            track_id=track_id,
            participant_id=participant_id,
            wall_ms=wall_ms,
            gap_ms=gap_ms,
            sample_rate=sample_rate,
            audio_level=audio_level,
            samples=samples,
        )

    if message_type == TYPE_VIDEO:
        participant_id, offset = _read_id(data, 4)
        header_len = offset + 1 + 8 + 8 + 4 + 4 + 4
        if len(data) < header_len:
            raise ProtocolError("truncated video header")
        is_screen_share = bool(data[offset])
        offset += 1
        perf_ms, wall_ms = struct.unpack_from("<dd", data, offset)
        offset += 16
        width, height, byte_len = struct.unpack_from("<iii", data, offset)
        offset += 12
        jpeg = data[offset:]
        if byte_len < 0 or len(jpeg) != byte_len:
            raise ProtocolError(
                f"video payload has {len(jpeg)} bytes, expected {byte_len}"
            )
        return VideoMessage(
            participant_id=participant_id,
            is_screen_share=is_screen_share,
            perf_ms=perf_ms,
            wall_ms=wall_ms,
            width=width,
            height=height,
            jpeg=jpeg,
        )

    return None
