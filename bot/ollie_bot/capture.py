"""Crash-safe meeting writers for Ollie.

Every media file is written under a temporary dot name, fsynced, then renamed,
so a killed process never leaves a half-written WAV or JPEG in the tree. Events,
audio chunk maps, and frame indexes are append-only JSONL with a flush per line.

Audio path
----------
Audio is written per capture track, never per guessed participant. Meet
multiplexes several speakers over a few shared audio slots, so the payload
resolves the active speaker fresh for every 150 ms batch and sends the track
id, the attributed participant id, and the source audio level with the
samples.

Each batch arrives with a sample rate, a wall clock for its first sample, and
an explicit gap_ms measured from the media timestamps. Samples are resampled
to 16 kHz mono, 16-bit PCM and appended back to back. A gap over GAP_MS
(200 ms) is the only thing that produces silence: the current chunk is
finalized, a silence chunk of exactly gap_ms is written, and the next chunk
starts at the new wall clock. The explicit gap is authoritative; the wall
clock delta is not used to invent holes. Small arrival jitter is absorbed, so
chunks are contiguous by construction and can be concatenated in seq order to
get a gapless track.

Every batch also appends one line to `audio/<track>/attribution.jsonl`:

  {"sample_offset": 48000, "batch_start_wall_ms": ..., "duration_ms": 150.0,
   "participant_id": "abc123", "audio_level": 0.42, "gap_ms": 0.0}

`sample_offset` is the offset into the concatenated (silence included) track
at the first sample of the batch, so a downstream ASR pass can slice the track
by participant. participant_id is empty when no contributing source resolved;
the audio is still written.

Two clocks are recorded. `_wall_ms` fields are measured arrival times and drift
by up to a few hundred ms at chunk boundaries. `*_media_ms` fields are derived
from `sample_offset` at 16 kHz on a timeline anchored at each track's first
batch, so they are gapless and monotonic. Use media time (or `sample_offset`)
for alignment; wall time is approximate. `batch_media_ms` in attribution and
`media_offset_ms` on speech/screenshare events share that timeline.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import math
import operator
import os
import queue
import re
import struct
import threading
import wave
from dataclasses import dataclass, field
from pathlib import Path

from .protocol import AudioMessage, JsonMessage, ProtocolError, VideoMessage, decode

TARGET_RATE = 16000
GAP_MS = 200.0
MAX_SILENCE_MS = 300_000.0
MAX_CHUNK_MS = 5000.0


def media_ms_for(state: "_AudioState", sample_offset: int) -> int:
    """Media-clock time for a sample offset on a track.

    The track timeline is anchored at the wall clock of its first batch and
    advances by sample count at 16 kHz. `sample_offset` is authoritative;
    wall clocks recorded per batch and per chunk drift by up to a few hundred
    ms because of arrival jitter, so this derived clock is what speech,
    screenshare, and caption events (recorded as media_offset_ms) align to.
    """
    base = state.first_wall_ms
    if base is None:
        base = state.start_wall_ms
    return int(round(base + sample_offset * 1000.0 / TARGET_RATE))


def now_ms() -> int:
    return int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)


def iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value or "")
    return cleaned.strip("_") or "unknown"


def atomic_write(path: Path, data: bytes, fsync: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".tmp-{path.name}-{os.getpid()}")
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        if fsync:
            os.fsync(handle.fileno())
    os.replace(tmp, path)


class JsonlWriter:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False, default=str)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()


def read_jsonl(path: Path) -> list:
    records = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except FileNotFoundError:
        return []
    return records


class Resampler16k:
    """Streaming resampler to 16 kHz.

    Integer ratios (48 kHz and 32 kHz, the common Meet rates) use box averaging
    across each group, keeping a partial group between calls. Other rates use
    linear interpolation over a sliding source buffer.
    """

    def __init__(self, target_rate: int = TARGET_RATE):
        self.target_rate = target_rate
        self.source_rate = None
        self._integer_remainder: list[float] = []
        self._buf: list[float] = []
        self._base = 0
        self._next_out = 0.0

    def reset(self) -> None:
        self.source_rate = None
        self._integer_remainder = []
        self._buf = []
        self._base = 0
        self._next_out = 0.0

    def process(self, samples: list[float], sample_rate: int) -> list[int]:
        if not samples or sample_rate <= 0:
            return []
        if self.source_rate != sample_rate:
            self.reset()
            self.source_rate = sample_rate

        if sample_rate == self.target_rate:
            return [self._to_int16(value) for value in samples]

        if sample_rate % self.target_rate == 0:
            factor = sample_rate // self.target_rate
            values = self._integer_remainder + samples
            usable = (len(values) // factor) * factor
            out = []
            for start in range(0, usable, factor):
                group = values[start:start + factor]
                out.append(self._to_int16(sum(group) / factor))
            self._integer_remainder = values[usable:]
            return out

        step = sample_rate / self.target_rate
        self._buf.extend(samples)
        last_index = self._base + len(self._buf) - 1
        out = []
        while self._next_out <= last_index:
            index = int(self._next_out)
            frac = self._next_out - index
            first = self._buf[index - self._base]
            second_index = min(index + 1, last_index + 1)
            second = self._buf[second_index - self._base]
            out.append(self._to_int16(first * (1.0 - frac) + second * frac))
            self._next_out += step

        drop = int(self._next_out) - 1 - self._base
        if drop > 0:
            del self._buf[:drop]
            self._base += drop
        return out

    @staticmethod
    def _to_int16(value: float) -> int:
        if value > 1.0:
            value = 1.0
        elif value < -1.0:
            value = -1.0
        return int(round(value * 32767.0))


def wav_bytes(pcm: bytes, sample_rate: int = TARGET_RATE) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buffer.getvalue()


@dataclass
class _AudioState:
    seq: int = 0
    pcm: bytearray = field(default_factory=bytearray)
    start_wall_ms: float = 0.0
    last_end_wall_ms: float = 0.0
    chunk_start_sample: int = 0
    written_samples: int = 0
    name: str = ""
    resampler: Resampler16k = field(default_factory=Resampler16k)
    first_wall_ms: float | None = None
    messages: int = 0
    gaps: int = 0
    gap_total_ms: float = 0.0
    received_samples: int = 0
    silence_samples: int = 0
    late_ms: float = 0.0
    attributed: dict = field(default_factory=dict)
    # Decoded float samples since the last capture_health row.
    level_count: int = 0
    level_nonzero: int = 0
    level_sumsq: float = 0.0
    level_peak: float = 0.0


class AudioWriter:
    def __init__(self, root: Path):
        self.root = root
        self._dir = root / "audio"
        self._dir.mkdir(parents=True, exist_ok=True)
        self._index = JsonlWriter(self._dir / "index.jsonl")
        self._states: dict[str, _AudioState] = {}
        self._attribution: dict[str, JsonlWriter] = {}
        self._timestamps: dict[str, JsonlWriter] = {}
        self._lock = threading.Lock()
        self.chunks_written = 0
        self.bytes_written = 0
        self.frames_written = 0
        self.silence_chunks = 0
        self.attribution_batches = 0

    def _writer(self, mapping: dict, folder: Path, name: str) -> JsonlWriter:
        key = safe_name(folder.name)
        writer = mapping.get(key)
        if writer is None:
            writer = JsonlWriter(folder / name)
            mapping[key] = writer
        return writer

    def add(self, message: AudioMessage, name: str = "") -> None:
        track_id = message.track_id or "unknown-track"
        with self._lock:
            state = self._states.get(track_id)
            if state is None:
                state = _AudioState()
                self._states[track_id] = state
            if name:
                state.name = name

            samples = message.samples
            if samples:
                state.level_count += len(samples)
                state.level_nonzero += len(samples) - samples.count(0.0)
                state.level_sumsq += sum(map(operator.mul, samples, samples))
                state.level_peak = max(state.level_peak, max(samples), -min(samples))

            int_samples = state.resampler.process(message.samples, message.sample_rate)
            if not int_samples:
                return
            pcm = struct.pack(f"<{len(int_samples)}h", *int_samples)
            duration_ms = len(int_samples) * 1000.0 / TARGET_RATE
            state.messages += 1
            state.received_samples += len(int_samples)

            # gap_ms is the explicit media-timestamp gap. The wall clock is only
            # used for timestamps, never to insert silence that did not happen.
            gap = max(0.0, message.gap_ms)
            if state.received_samples > len(int_samples) and gap > GAP_MS:
                self._finalize(track_id, state)
                gap_start_ms = state.last_end_wall_ms or (message.wall_ms - gap)
                silence_ms = min(gap, MAX_SILENCE_MS)
                self._write_silence(track_id, state, gap_start_ms, silence_ms)
                state.gaps += 1
                state.gap_total_ms += gap
            delayed_ms = message.wall_ms - state.last_end_wall_ms
            if state.received_samples > len(int_samples) and delayed_ms < -20.0:
                state.late_ms += -delayed_ms

            if not state.pcm:
                state.start_wall_ms = message.wall_ms
                state.chunk_start_sample = state.written_samples
                if state.first_wall_ms is None:
                    state.first_wall_ms = message.wall_ms

            participant_id = message.participant_id or ""
            state.attributed[participant_id] = state.attributed.get(participant_id, 0) + 1
            folder = self._dir / safe_name(track_id)
            folder.mkdir(parents=True, exist_ok=True)
            sample_offset = state.written_samples + (len(state.pcm) // 2)
            self._writer(self._attribution, folder, "attribution.jsonl").append({
                # written_samples counts finalized chunks; len(state.pcm) is
                # the offset inside the chunk currently being accumulated.
                # Without the second term every batch in a 5.1 s chunk shares
                # the chunk's start offset and downstream slicing is wrong.
                "sample_offset": sample_offset,
                "sample_count": len(int_samples),
                "batch_start_wall_ms": int(round(message.wall_ms)),
                "batch_media_ms": media_ms_for(state, sample_offset),
                "duration_ms": round(duration_ms, 3),
                "participant_id": participant_id,
                "audio_level": round(float(message.audio_level or 0.0), 5),
                "gap_ms": round(gap, 3),
                "track_id": track_id,
            })
            self.attribution_batches += 1

            state.pcm.extend(pcm)
            state.last_end_wall_ms = (
                state.start_wall_ms + (len(state.pcm) / 2) * 1000.0 / TARGET_RATE
            )

            held_ms = len(state.pcm) / 2 * 1000.0 / TARGET_RATE
            if held_ms >= MAX_CHUNK_MS:
                self._finalize(track_id, state)

    def _write_silence(self, track_id: str, state: _AudioState,
                       start_wall_ms: float, duration_ms: float) -> None:
        samples = int(round(duration_ms * TARGET_RATE / 1000.0))
        if samples <= 0:
            return
        pcm = bytes(samples * 2)
        folder = self._dir / safe_name(track_id)
        folder.mkdir(parents=True, exist_ok=True)
        seq = state.seq
        state.seq += 1
        offset = state.written_samples
        state.written_samples += samples
        filename = f"chunk-{seq:06d}-{int(start_wall_ms)}-silence.wav"
        path = folder / filename
        data = wav_bytes(pcm)
        atomic_write(path, data)
        record = {
            "track_id": track_id,
            "name": state.name,
            "seq": seq,
            "sample_offset": offset,
            "file": str(path.relative_to(self.root)),
            "start_wall_ms": int(round(start_wall_ms)),
            "end_wall_ms": int(round(start_wall_ms + duration_ms)),
            "start_media_ms": media_ms_for(state, offset),
            "end_media_ms": media_ms_for(state, offset + samples),
            "duration_ms": round(duration_ms, 3),
            "samples": samples,
            "sample_rate": TARGET_RATE,
            "bytes": len(data),
            "silence": True,
        }
        self._writer(self._timestamps, folder, "timestamps.jsonl").append(record)
        self._index.append(record)
        self.chunks_written += 1
        self.bytes_written += len(data)
        self.silence_chunks += 1
        state.silence_samples += samples
        state.last_end_wall_ms = start_wall_ms + duration_ms

    def _finalize(self, track_id: str, state: _AudioState) -> None:
        if not state.pcm:
            return
        folder = self._dir / safe_name(track_id)
        folder.mkdir(parents=True, exist_ok=True)
        seq = state.seq
        state.seq += 1
        samples = len(state.pcm) // 2
        filename = f"chunk-{seq:06d}-{int(state.start_wall_ms)}.wav"
        path = folder / filename
        data = wav_bytes(bytes(state.pcm))
        atomic_write(path, data)

        duration_ms = samples * 1000.0 / TARGET_RATE
        record = {
            "track_id": track_id,
            "name": state.name,
            "seq": seq,
            "sample_offset": state.chunk_start_sample,
            "file": str(path.relative_to(self.root)),
            "start_wall_ms": int(round(state.start_wall_ms)),
            "end_wall_ms": int(round(state.start_wall_ms + duration_ms)),
            "start_media_ms": media_ms_for(state, state.chunk_start_sample),
            "end_media_ms": media_ms_for(state, state.chunk_start_sample + samples),
            "duration_ms": round(duration_ms, 3),
            "samples": samples,
            "sample_rate": TARGET_RATE,
            "bytes": len(data),
            "silence": False,
        }
        self._writer(self._timestamps, folder, "timestamps.jsonl").append(record)
        self._index.append(record)
        self.chunks_written += 1
        self.bytes_written += len(data)
        self.frames_written += samples

        state.written_samples += samples
        state.pcm = bytearray()
        state.start_wall_ms = 0.0

    def close(self) -> None:
        with self._lock:
            for track_id, state in list(self._states.items()):
                self._finalize(track_id, state)

    def stats(self) -> dict:
        with self._lock:
            result = {}
            for track_id, state in self._states.items():
                participants = {key: count for key, count in state.attributed.items()
                                if count}
                top = max(participants, key=participants.get) if participants else ""
                result[track_id] = {
                    "name": state.name,
                    "dominant_participant": top,
                    "attributed_batches": participants,
                    "first_wall_ms": state.first_wall_ms,
                    "last_wall_ms": state.last_end_wall_ms,
                    "received_s": round(state.received_samples / TARGET_RATE, 3),
                    "written_s": round(state.written_samples / TARGET_RATE, 3),
                    "received_samples": state.received_samples,
                    "written_samples": state.written_samples,
                    "messages": state.messages,
                    "gaps": state.gaps,
                    "gap_total_ms": round(state.gap_total_ms, 1),
                    "late_ms": round(state.late_ms, 1),
                }
            return result

    def take_levels(self) -> dict:
        """Peak, RMS and non-zero share of the decoded floats per track since
        the previous call, then reset. All zeros here with a non-zero page
        peak would point at the transfer or decode; zeros on both sides mean
        Chrome delivered silence."""
        with self._lock:
            result = {}
            for track_id, state in self._states.items():
                count = state.level_count
                result[track_id] = {
                    "peak": round(state.level_peak, 6),
                    "rms": round(math.sqrt(state.level_sumsq / count), 6) if count else 0.0,
                    "nonzero_ratio": round(state.level_nonzero / count, 4) if count else 0.0,
                    "samples": count,
                }
                state.level_count = 0
                state.level_nonzero = 0
                state.level_sumsq = 0.0
                state.level_peak = 0.0
            return result


class FrameWriter:
    def __init__(self, root: Path):
        self.root = root
        self.dir = root / "frames"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index = JsonlWriter(self.dir / "index.jsonl")
        # Create the index even when no frame is ever written, so an
        # audio-only recording has the same shape as one with frames.
        try:
            self.index.path.touch(exist_ok=True)
        except OSError:
            pass
        self._lock = threading.Lock()
        self._seq = 0
        self.frames_written = 0
        self.bytes_written = 0
        self.forced_written = 0
        # perf_ms of a frame a chat command forced -> that command id. The
        # page announces it on the socket right before the frame itself.
        self._forced: dict[float, str] = {}

    @staticmethod
    def _forced_key(perf_ms: float) -> float:
        return round(float(perf_ms), 3)

    def tag_forced(self, perf_ms: float, command_id: str) -> None:
        with self._lock:
            if len(self._forced) > 50:
                self._forced.clear()
            self._forced[self._forced_key(perf_ms)] = str(command_id)

    def add(self, message: VideoMessage, name: str = "") -> None:
        if not message.is_screen_share:
            return
        if len(message.jpeg) < 4 or message.jpeg[:2] != b"\xff\xd8":
            return
        with self._lock:
            command_id = self._forced.pop(self._forced_key(message.perf_ms), None)
            seq = self._seq
            self._seq += 1
            stamp = int(message.wall_ms)
            filename = f"frame-{seq:06d}-{stamp}-{safe_name(message.participant_id)}.jpg"
            path = self.dir / filename
            atomic_write(path, message.jpeg)
            record = {
                "participant_id": message.participant_id,
                "name": name,
                "seq": seq,
                "file": str(path.relative_to(self.root)),
                "timestamp_ms": stamp,
                "perf_ms": round(message.perf_ms, 3),
                "width": message.width,
                "height": message.height,
                "bytes": len(message.jpeg),
                "source": "screenshare",
            }
            if command_id:
                # Taken on a chat "screenshot" command: frame selection keeps
                # it whatever the budget.
                record.update(forced=True, command_id=command_id,
                              trigger="chat_screenshot")
                self.forced_written += 1
            self.index.append(record)
            self.frames_written += 1
            self.bytes_written += len(message.jpeg)


class EventWriter:
    def __init__(self, path: Path):
        self.path = path
        self._writer = JsonlWriter(path)

    def add(self, event_type: str, **fields) -> dict:
        record = {"ts": iso_now(), "ts_ms": now_ms(), "type": event_type}
        record.update(fields)
        self._writer.append(record)
        return record


class MetaWriter:
    def __init__(self, path: Path, initial: dict):
        self.path = path
        self._lock = threading.Lock()
        self.data = dict(initial)
        self.data.setdefault("created_at", iso_now())
        self.write()

    def update(self, **fields) -> None:
        with self._lock:
            self.data.update(fields)
            self.data["updated_at"] = iso_now()
            atomic_write(self.path,
                         json.dumps(self.data, indent=2, default=str).encode("utf-8"))

    def write(self) -> None:
        with self._lock:
            self.data["updated_at"] = iso_now()
            atomic_write(self.path,
                         json.dumps(self.data, indent=2, default=str).encode("utf-8"))


class MeetingStore:
    """Routes decoded websocket messages to writers and appends bot events."""

    def __init__(self, root: Path, initial_meta: dict, debug_audio: bool = False):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "debug").mkdir(exist_ok=True)
        self.meta = MetaWriter(self.root / "meta.json", initial_meta)
        self.events = EventWriter(self.root / "events.jsonl")
        self.audio = AudioWriter(root)
        self.frames = FrameWriter(root)
        self.debug_page = JsonlWriter(self.root / "debug" / "page.jsonl")
        self.selftest_log = JsonlWriter(self.root / "debug" / "selftest.jsonl")
        self.debug_audio = (JsonlWriter(self.root / "debug" / "audio_ingest.jsonl")
                            if debug_audio else None)
        self.names: dict[str, str] = {}
        self.known: set[str] = set()
        self.status_changes: "queue.Queue[dict]" = queue.Queue()
        # Chat messages the page reported, for the bot thread to log and run.
        self.chat_messages: "queue.Queue[dict]" = queue.Queue()
        self.lock = threading.RLock()
        self._last_audio_format = None
        self.messages = 0
        self.audio_messages = 0
        self.video_messages = 0
        self.decode_errors = 0
        self.epoch_wall_ms: int | None = None
        # Set when the bot starts leaving, so the final coverage denominator
        # stops at the leave rather than growing through shutdown.
        self.left_at_ms: int | None = None
        self.page_stats: dict = {}
        self.capture_hello: dict = {}
        self.worker_started_at = now_ms()

    # ------------------------------------------------------------------ events
    def name_for(self, participant_id: str) -> str:
        return self.names.get(participant_id, "")

    def event(self, event_type: str, **fields) -> None:
        with self.lock:
            self.events.add(event_type, **fields)

    def set_epoch(self, wall_ms: int | None = None) -> None:
        self.epoch_wall_ms = wall_ms or now_ms()

    def mark_leave(self) -> None:
        """Freeze the coverage window when the leave starts."""
        if self.left_at_ms is None:
            self.left_at_ms = now_ms()

    # ------------------------------------------------------------- ingest
    def handle_bytes(self, data: bytes, received_wall_ms: int | None = None) -> None:
        try:
            message = decode(data)
        except ProtocolError as exc:
            self.decode_errors += 1
            if self.decode_errors <= 5:
                self.event("protocol_error", message=str(exc), bytes=len(data))
            return
        if message is None:
            return
        self.messages += 1
        if isinstance(message, AudioMessage):
            self.audio_messages += 1
            if self.debug_audio is not None:
                self.debug_audio.append(
                    {
                        "track_id": message.track_id,
                        "participant_id": message.participant_id,
                        "wall_ms": round(message.wall_ms, 3),
                        "gap_ms": round(message.gap_ms, 3),
                        "received_wall_ms": received_wall_ms,
                        "sample_rate": message.sample_rate,
                        "audio_level": round(message.audio_level, 5),
                        "samples": len(message.samples),
                    }
                )
            with self.lock:
                self.audio.add(message, self.name_for(message.participant_id))
        elif isinstance(message, VideoMessage):
            self.video_messages += 1
            with self.lock:
                self.frames.add(message, self.name_for(message.participant_id))
        elif isinstance(message, JsonMessage):
            self.handle_json(message.payload)

    def handle_json(self, payload: dict) -> None:
        message_type = payload.get("type") or ""
        with self.lock:
            if message_type == "UsersUpdate":
                self._handle_users(payload)
            elif message_type == "ParticipantSpeechStartStopEvent":
                fields = self._page_event_fields(payload)
                fields.update(
                    participant_id=payload.get("participantId"),
                    name=self.name_for(payload.get("participantId") or ""),
                )
                self.event(
                    "speech_start" if payload.get("isSpeechStart") else "speech_stop",
                    **fields,
                )
            elif message_type == "CaptionUpdate":
                self._handle_caption(payload.get("caption") or {})
            elif message_type == "ScreenshareStartStopEvent":
                fields = self._page_event_fields(payload)
                fields.update(
                    participant_id=payload.get("participantId"),
                    name=self.name_for(payload.get("participantId") or ""),
                )
                self.event(
                    "screenshare_start" if payload.get("isScreenshareStart") else
                    "screenshare_stop",
                    **fields,
                )
            elif message_type == "MeetingStatusChange":
                change = payload.get("change")
                self.event("meeting_status_change", change=change)
                self.status_changes.put({"type": "meeting_status_change", "change": change})
            elif message_type == "AudioFormatUpdate":
                current = payload.get("format")
                if current != self._last_audio_format:
                    self._last_audio_format = current
                    self.event("audio_format", format=current)
            elif message_type == "AudioUnattributed":
                self.event(
                    "audio_unattributed",
                    track_id=payload.get("track_id"),
                    audio_level=payload.get("audio_level"),
                    reason=payload.get("reason") or "no_contributing_source",
                    batch_wall_ms=payload.get("batch_wall_ms"),
                    batch_index=payload.get("batch_index"),
                )
            elif message_type == "CaptureHello":
                self.capture_hello = payload
                self.event("capture_hello", **{
                    key: payload.get(key) for key in
                    ("ua", "webdriver", "secure", "origin", "href", "mstp", "mstg",
                     "worker", "offscreen", "audio_worklet", "long_tasks",
                     "incoming_video_pref_reset")
                })
            elif message_type == "CaptureStats":
                self.page_stats = payload
            elif message_type == "ChatMessage":
                self.chat_messages.put(payload)
            elif message_type == "ForcedFrame":
                perf_ms = payload.get("perfMs")
                if isinstance(perf_ms, (int, float)) and payload.get("commandId"):
                    self.frames.tag_forced(perf_ms, str(payload["commandId"]))
            elif message_type == "Error":
                self.event("page_error", message=payload.get("message"))
            elif message_type.startswith("Selftest"):
                self.selftest_log.append(payload)
            elif message_type in ("DataChannelCreate", "DeviceOutputsUpdate", "MemoryUsage",
                                  "SilenceStatus", "ChatStatusChange",
                                  "BOT_OUTPUT_PEER_CONNECTION_STATS"):
                self.debug_page.append(payload)
            elif message_type:
                self.debug_page.append(payload)

    def _page_event_fields(self, payload: dict) -> dict:
        """Clock fields that make page events comparable with audio media time.

        `ts_ms` on the event is the receipt time. `page_ts_ms` is the browser
        clock when the page decided the transition happened. `skew_ms` is the
        difference, and `media_offset_ms` places the event on the joined media
        timeline (epoch = admission) so speech and screenshare windows can be
        matched to attribution batches without wall-clock drift.
        """
        received = now_ms()
        fields = {"received_ts_ms": received}
        page_ts = payload.get("timestamp")
        if isinstance(page_ts, (int, float)):
            page_ts = int(page_ts)
            fields["page_ts_ms"] = page_ts
            fields["skew_ms"] = received - page_ts
            anchor = self.epoch_wall_ms or self.worker_started_at
            fields["media_offset_ms"] = page_ts - anchor
        return fields

    def _handle_users(self, payload: dict) -> None:
        for user in payload.get("newUsers") or []:
            self._record_user(user, "join")
        for user in payload.get("updatedUsers") or []:
            self._record_user(user, "update")
        for user in payload.get("removedUsers") or []:
            self._record_user(user, "leave")

    def _record_user(self, user: dict, action: str) -> None:
        if user.get("parentDeviceId"):
            return  # screenshare pseudo-participant
        participant_id = user.get("deviceId") or ""
        if not participant_id:
            return
        name = user.get("displayName") or user.get("fullName") or ""
        if name:
            self.names[participant_id] = name
        is_host = bool(user.get("isHost"))
        status = user.get("status")
        if action == "join":
            if participant_id in self.known:
                return
            self.known.add(participant_id)
            self.event("participant_join", participant_id=participant_id, name=name,
                       is_host=is_host, status=status)
        elif action == "leave":
            if participant_id not in self.known:
                return
            self.known.discard(participant_id)
            self.event("participant_leave", participant_id=participant_id, name=name,
                       is_host=is_host, status=status)
        else:
            if participant_id in self.known:
                self.event("participant_update", participant_id=participant_id, name=name,
                           is_host=is_host, status=status)

    def _handle_caption(self, caption: dict) -> None:
        participant_id = caption.get("deviceId") or ""
        text = caption.get("text") or ""
        if not text:
            return
        self.event(
            "caption",
            participant_id=participant_id,
            name=self.name_for(participant_id),
            text=text,
            is_final=bool(caption.get("isFinal")),
            caption_id=caption.get("captionId"),
            version=caption.get("version"),
            language=(caption.get("language") or caption.get("languageCode")
                      or caption.get("languageId")),
        )

    # --------------------------------------------------------------- health
    def capture_health(self) -> dict:
        now = now_ms()
        if self.left_at_ms is not None:
            now = min(now, self.left_at_ms)
        epoch = self.epoch_wall_ms or self.worker_started_at
        wall_s = max(1.0, (now - epoch) / 1000.0)
        with self.lock:
            audio_stats = self.audio.stats()
            levels = self.audio.take_levels()
            tracks = {}
            for track_id, state in audio_stats.items():
                received = state["received_s"]
                level = levels.get(track_id) or {}
                tracks[track_id] = {
                    "name": state["name"],
                    "dominant_participant": state["dominant_participant"],
                    "attributed_batches": state["attributed_batches"],
                    "audio_s": received,
                    "coverage": round(min(1.0, received / wall_s), 4),
                    "messages": state["messages"],
                    "gaps": state["gaps"],
                    "gap_total_ms": state["gap_total_ms"],
                    "late_ms": state["late_ms"],
                    "peak": level.get("peak", 0.0),
                    "rms": level.get("rms", 0.0),
                    "nonzero_ratio": level.get("nonzero_ratio", 0.0),
                }
            page = self.page_stats
            health = {
                "wall_s": round(wall_s, 2),
                "tracks": tracks,
                "attribution_batches": self.audio.attribution_batches,
                "frames_received": self.frames.frames_written,
                "frames_dropped": int(page.get("video_dropped") or 0),
                "frames_rate_limited": int(page.get("video_rate_limited") or 0),
                "frames_skipped_unchanged": int(page.get("video_skipped") or 0),
                "frames_errors": int(page.get("video_errors") or 0),
                "page_frames_sent": int(page.get("video_frames") or 0),
                "ws_buffered_amount": int(page.get("buffered_amount") or 0),
                "long_tasks": int(page.get("long_tasks") or 0),
                "long_task_ms": int(page.get("long_task_ms") or 0),
                "audio_worker": page.get("audio_worker") or "unknown",
                "audio_worker_stats": page.get("audio_worker_stats") or {},
                "video_worker_stats": page.get("video_worker_stats") or {},
                # Tracks the page saw, split by outcome. A call with zero
                # started tracks and zero unresolved ones simply had no video.
                "video_track_stats": page.get("video_track_stats") or {},
                # Captured audio tracks as the page sees them (muted, worker
                # peak and non-zero frames, inbound RTP packets) and the bot's
                # own sender tracks, to rule out capturing a local track.
                "page_tracks": page.get("tracks") or {},
                "audio_messages": self.audio_messages,
                "video_messages": self.video_messages,
                "decode_errors": self.decode_errors,
            }
            return health

    def emit_health(self) -> dict:
        health = self.capture_health()
        self.event("capture_health", **health)
        self.meta.update(counts=self.counts(), participants=self.names,
                         capture_health=health)
        return health

    def counts(self) -> dict:
        return {
            "messages": self.messages,
            "audio_messages": self.audio_messages,
            "video_messages": self.video_messages,
            "audio_chunks": self.audio.chunks_written,
            "audio_silence_chunks": self.audio.silence_chunks,
            "audio_attribution_batches": self.audio.attribution_batches,
            "audio_bytes": self.audio.bytes_written,
            "audio_samples_16k": self.audio.frames_written,
            "frames": self.frames.frames_written,
            "frames_forced": self.frames.forced_written,
            "frame_bytes": self.frames.bytes_written,
            "participants_joined": len(self.known),
            "decode_errors": self.decode_errors,
        }

    def close(self) -> None:
        self.audio.close()
        self.meta.update(counts=self.counts(), participants=self.names,
                         capture_health=self.capture_health())
