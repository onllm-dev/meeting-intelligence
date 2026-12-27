// SPDX-License-Identifier: AGPL-3.0-only
//
// Ollie page capture for Google Meet.
//
// Injected at document start (CDP Page.addScriptToEvaluateOnNewDocument) after
// window.ollieConfig, the bundled protobufjs and pako builds, and
// virtual_devices.js. It hooks WebRTC and fetch before Meet's own scripts run,
// captures remote audio per receive track, screenshare video as JPEG, the
// roster, speech activity and captions, and streams everything as binary
// frames to the local capture server (ollie_bot/capture_server.py). The frame
// layouts are decoded by ollie_bot/protocol.py, which is authoritative.
//
// Python drives it through one global, window.ollieCapture.
(() => {
  "use strict";
  if (window.ollieCapture) return;

  // ------------------------------------------------------------- constants
  const ROSTER_RPC_URL = "https://meet.google.com/$rpc/" +
    "google.rtc.meetings.v1.MeetingSpaceService/SyncMeetingSpaceCollections";
  const VIDEO_TRACK_RESOLVE_MS = 60000;
  const VIDEO_RETRY_MS = 1000;
  const AUDIO_QUEUE_LIMIT = 4000;
  const CONTROL_QUEUE_LIMIT = 1000;
  const SOCKET_PRESSURE_BYTES = 2 * 1024 * 1024;
  const UNATTRIBUTED_LEVEL = 0.0005;
  const SPEECH_LEVEL = 0.01;
  const SPEECH_POLL_MS = 250;
  const SPEECH_SILENT_POLLS = 4;
  const STATS_MS = 5000;
  const PAGE_TASK_MS = 5000;
  const AUDIO_WORKER_READY_MS = 4000;
  const VIDEO_BUSY_RESET_MS = 10000;
  const MAX_ERRORS = 50;
  const MAX_ERRORS_SENT = 200;
  const MSG_JSON = 1;
  const MSG_AUDIO = 5;
  const MSG_VIDEO = 6;
  const STATUS_IN_MEETING = 1;
  const STATUS_WAITING_ROOM = 3;
  const SNAPSHOT_PRUNE_MISSES = 2;
  const ATTRIBUTION_DEBUG_EVERY = 6;  // stats ticks, so every 30 s

  const CONSENT_TEXTS = [
    "This video call is being recorded",
    "Others may see your video differently",
    "This video call is being transcribed",
    "Gemini is taking notes",
    "This meeting is being captured",
  ];
  const REMOVED_TEXTS = [
    "You've been removed from the meeting",
    "You\u2019ve been removed from the meeting",
  ];
  const ENDED_TEXTS = [
    "The call ended because everyone left",
    "Your host ended the meeting for everyone",
  ];

  // ---------------------------------------------------------------- config
  function finite(value, fallback) {
    return typeof value === "number" && Number.isFinite(value) ? value : fallback;
  }

  function sourceConfig(raw) {
    const source = raw && typeof raw === "object" ? raw : {};
    return {
      maxWidth: Math.max(1, finite(source.maxWidth, 1920)),
      maxHeight: Math.max(1, finite(source.maxHeight, 1080)),
      fps: Math.max(0.01, finite(source.fps, 1)),
      jpegQuality: Math.min(100, Math.max(1, finite(source.jpegQuality, 80))),
    };
  }

  const config = (() => {
    const raw = window.ollieConfig && typeof window.ollieConfig === "object"
      ? window.ollieConfig : {};
    const detection = raw.videoDetection || {};
    return {
      websocketUrl: String(raw.websocketUrl || ""),
      autoConnect: !!raw.autoConnect,
      captureAudio: !!raw.captureAudio,
      captureVideo: !!raw.captureVideo,
      captureCaptions: !!raw.captureCaptions,
      speechEvents: !!raw.speechEvents,
      audioBatchMs: Math.max(10, finite(raw.audioBatchMs, 150)),
      screenshare: sourceConfig(raw.screenshare),
      videoDetection: {
        pixelDelta: finite(detection.pixelDelta, 10),
        minChangedRatio: finite(detection.minChangedRatio, 0.0015),
        forceKeyframeMs: finite(detection.forceKeyframeMs, 20000),
      },
    };
  })();

  // ----------------------------------------------------------------- state
  const stats = {
    audioWorker: "none",
    audioWorkerError: "",
    errors: [],
    audioBatches: 0,
    audioSamples: 0,
    audioBytes: 0,
    videoFrames: 0,
    videoBytes: 0,
    videoDropped: 0,
    videoRateLimited: 0,
    videoSkipped: 0,
    videoErrors: 0,
    videoForced: 0,
    audioQueueDropped: 0,
    controlQueueDropped: 0,
    longTasks: 0,
    longTaskMs: 0,
  };
  const videoTrackStats = {seen: 0, started: 0, unresolved: 0, config_disabled: 0, no_stream: 0};

  const api = {
    ready: false,
    url: config.websocketUrl,
    mediaEnabled: false,
    stats,
  };

  let errorsSent = 0;

  function errorText(where, error) {
    const detail = error && error.message ? error.message : String(error);
    return where + ": " + detail;
  }

  // Records an error locally only. Used where reporting over the socket could
  // recurse (inside the socket send path).
  function logError(where, error) {
    const text = errorText(where, error);
    stats.errors.push(text);
    if (stats.errors.length > MAX_ERRORS) stats.errors.splice(0, stats.errors.length - MAX_ERRORS);
    try { console.warn("[ollie] " + text); } catch (e) { /* ignore */ }
    return text;
  }

  function noteError(where, error) {
    const text = logError(where, error);
    if (errorsSent < MAX_ERRORS_SENT) {
      errorsSent += 1;
      sendJson({type: "Error", message: text});
    }
  }

  // ------------------------------------------------- persisted preference
  // Meet stores "do not receive incoming video" at [8][5] of a double-encoded
  // JSON array in localStorage. With it set, no remote video track ever
  // arrives and nothing reports why. The bot keeps one profile across calls,
  // so one old session would make every later recording audio-only.
  function enableIncomingVideoPreference() {
    try {
      if (location.hostname !== "meet.google.com") return false;
      const storage = window.localStorage;
      const stored = storage.getItem("meet-preferences");
      if (!stored) return false;
      const inner = JSON.parse(stored);
      if (typeof inner !== "string") return false;
      const prefs = JSON.parse(inner);
      if (!Array.isArray(prefs) || !Array.isArray(prefs[8]) || prefs[8][5] !== 1) return false;
      prefs[8][5] = null;
      storage.setItem("meet-preferences", JSON.stringify(JSON.stringify(prefs)));
      console.log("[ollie] Re-enabled incoming video in meet-preferences");
      return true;
    } catch (error) {
      return false;
    }
  }
  const incomingVideoPrefReset = enableIncomingVideoPreference();

  // -------------------------------------------- Workers and Trusted Types
  // meet.google.com requires Trusted Types for script URLs, so a Worker can
  // only be built from a blob URL that went through a policy. The policy only
  // passes blob URLs this payload minted itself.
  const ownBlobUrls = new Set();
  let workerPolicy = null;
  try {
    if (window.trustedTypes && typeof window.trustedTypes.createPolicy === "function") {
      workerPolicy = window.trustedTypes.createPolicy("ollie-capture", {
        createScriptURL: (value) => {
          if (ownBlobUrls.has(value)) return value;
          throw new TypeError("ollie-capture policy only allows its own blob URLs");
        },
      });
    }
  } catch (error) {
    logError("trusted-types", error);
  }

  function createWorker(source, name) {
    const blob = new Blob([String(source)], {type: "text/javascript"});
    const url = URL.createObjectURL(blob);
    ownBlobUrls.add(url);
    // The Worker fetches its script asynchronously, so the URL stays valid
    // for a while before it is revoked.
    setTimeout(() => {
      ownBlobUrls.delete(url);
      URL.revokeObjectURL(url);
    }, 30000);
    const scriptUrl = workerPolicy ? workerPolicy.createScriptURL(url) : url;
    return new Worker(scriptUrl, {name: "ollie-" + String(name || "worker")});
  }

  // ------------------------------------------------------- binary frames
  const textEncoder = new TextEncoder();
  const textDecoder = new TextDecoder("utf-8");
  const littleEndian = new Uint8Array(new Uint16Array([1]).buffer)[0] === 1;

  function encodeJson(obj) {
    const body = textEncoder.encode(JSON.stringify(obj));
    const out = new Uint8Array(4 + body.length);
    new DataView(out.buffer).setInt32(0, MSG_JSON, true);
    out.set(body, 4);
    return out.buffer;
  }

  function copyFloats(bytes, offset, view, samples) {
    if (littleEndian) {
      bytes.set(new Uint8Array(samples.buffer, samples.byteOffset, samples.length * 4), offset);
    } else {
      for (let i = 0; i < samples.length; i++) view.setFloat32(offset + i * 4, samples[i], true);
    }
  }

  // Type 5: see protocol.py. Returns null when an id does not fit in a byte.
  function encodeAudio(trackId, participantId, wallMs, gapMs, sampleRate, level, samples) {
    const track = textEncoder.encode(trackId || "unknown-track");
    const participant = textEncoder.encode(participantId || "");
    if (track.length < 1 || track.length > 255 || participant.length > 255) return null;
    const count = samples.length;
    const buffer = new ArrayBuffer(34 + track.length + participant.length + count * 4);
    const view = new DataView(buffer);
    const bytes = new Uint8Array(buffer);
    let at = 0;
    view.setInt32(at, MSG_AUDIO, true); at += 4;
    bytes[at] = track.length; at += 1;
    bytes.set(track, at); at += track.length;
    bytes[at] = participant.length; at += 1;
    bytes.set(participant, at); at += participant.length;
    view.setFloat64(at, wallMs, true); at += 8;
    view.setFloat64(at, gapMs, true); at += 8;
    view.setInt32(at, sampleRate, true); at += 4;
    view.setInt32(at, count, true); at += 4;
    view.setFloat32(at, level, true); at += 4;
    copyFloats(bytes, at, view, samples);
    return buffer;
  }

  // Type 6: see protocol.py.
  function encodeVideo(participantId, isScreenShare, perfMs, wallMs, width, height, jpeg) {
    const participant = textEncoder.encode(participantId || "");
    if (participant.length > 255) return null;
    const buffer = new ArrayBuffer(34 + participant.length + jpeg.length);
    const view = new DataView(buffer);
    const bytes = new Uint8Array(buffer);
    let at = 0;
    view.setInt32(at, MSG_VIDEO, true); at += 4;
    bytes[at] = participant.length; at += 1;
    bytes.set(participant, at); at += participant.length;
    bytes[at] = isScreenShare ? 1 : 0; at += 1;
    view.setFloat64(at, perfMs, true); at += 8;
    view.setFloat64(at, wallMs, true); at += 8;
    view.setInt32(at, width, true); at += 4;
    view.setInt32(at, height, true); at += 4;
    view.setInt32(at, jpeg.length, true); at += 4;
    bytes.set(jpeg, at);
    return buffer;
  }

  // -------------------------------------------------------- socket client
  let socket = null;
  let queue = [];
  let queuedAudio = 0;
  let queuedControl = 0;
  let droppedAudioSinceOpen = 0;
  let droppedControlSinceOpen = 0;

  function socketIsOpen() {
    return !!socket && socket.readyState === 1;
  }

  function socketState() {
    return socket ? socket.readyState : -1;
  }

  function bufferedAmount() {
    return socketIsOpen() ? socket.bufferedAmount : 0;
  }

  function underPressure() {
    return bufferedAmount() > SOCKET_PRESSURE_BYTES;
  }

  // kind is "audio", "video" or "control". Returns true once handed to the
  // socket. Video is never queued; audio and control wait for a reconnect.
  function send(kind, data) {
    if (socketIsOpen()) {
      try {
        socket.send(data);
        return true;
      } catch (error) {
        logError("socket-send", error);
      }
    }
    if (kind === "video") {
      stats.videoDropped += 1;
      return false;
    }
    if (kind === "audio") {
      if (queuedAudio >= AUDIO_QUEUE_LIMIT) {
        stats.audioQueueDropped += 1;
        droppedAudioSinceOpen += 1;
        return false;
      }
      queuedAudio += 1;
    } else {
      if (queuedControl >= CONTROL_QUEUE_LIMIT) {
        stats.controlQueueDropped += 1;
        droppedControlSinceOpen += 1;
        return false;
      }
      queuedControl += 1;
    }
    queue.push({kind, data});
    return false;
  }

  function sendJson(obj) {
    try {
      return send("control", encodeJson(obj));
    } catch (error) {
      logError("send-json", error);
      return false;
    }
  }

  function helloMessage() {
    return {
      type: "CaptureHello",
      wall_ms: Date.now(),
      ua: navigator.userAgent,
      webdriver: navigator.webdriver,
      secure: window.isSecureContext,
      origin: location.origin,
      href: location.href,
      mstp: typeof window.MediaStreamTrackProcessor,
      mstg: typeof window.MediaStreamTrackGenerator,
      worker: typeof window.Worker,
      offscreen: typeof window.OffscreenCanvas,
      audio_worklet: typeof window.AudioWorkletNode !== "undefined",
      long_tasks: stats.longTasks,
      incoming_video_pref_reset: incomingVideoPrefReset,
    };
  }

  function onSocketOpen(ws) {
    if (ws !== socket) return;
    try {
      ws.send(encodeJson(helloMessage()));
      if (droppedAudioSinceOpen || droppedControlSinceOpen) {
        ws.send(encodeJson({
          type: "Error",
          message: "reconnect queue overflow",
          audio_dropped: droppedAudioSinceOpen,
          control_dropped: droppedControlSinceOpen,
        }));
        droppedAudioSinceOpen = 0;
        droppedControlSinceOpen = 0;
      }
      const items = queue;
      queue = [];
      queuedAudio = 0;
      queuedControl = 0;
      for (const item of items) send(item.kind, item.data);
    } catch (error) {
      logError("socket-open", error);
    }
  }

  function connect() {
    try {
      if (socket && (socket.readyState === 0 || socket.readyState === 1)) return true;
      if (!config.websocketUrl) {
        logError("socket", "no websocket URL configured");
        return false;
      }
      const ws = new WebSocket(config.websocketUrl);
      ws.binaryType = "arraybuffer";
      ws.addEventListener("open", () => onSocketOpen(ws));
      ws.addEventListener("error", () => logError("socket", "websocket error"));
      ws.addEventListener("close", (event) => {
        if (ws === socket) logError("socket", "websocket closed with code " + event.code);
      });
      socket = ws;
      return true;
    } catch (error) {
      logError("socket-connect", error);
      return false;
    }
  }

  function waitForDrain(timeoutMs) {
    const deadline = performance.now() + timeoutMs;
    return new Promise((resolve) => {
      const check = () => {
        const drained = !socketIsOpen() || (socket.bufferedAmount === 0 && queue.length === 0);
        if (drained || performance.now() >= deadline) {
          resolve(drained);
          return;
        }
        setTimeout(check, 50);
      };
      check();
    });
  }

  // ------------------------------------------------------ protobuf decoding
  // Minimal field access on top of the bundled protobufjs Reader. A message
  // becomes a Map of field number to the list of raw values: numbers for
  // varint and fixed fields, Uint8Array for length-delimited ones.
  const protobufLib = window.protobuf;
  const pakoLib = window.pako;

  function toNumber(value) {
    if (typeof value === "number") return value;
    if (value && typeof value.toNumber === "function") return value.toNumber();
    return Number(value) || 0;
  }

  function fieldsOf(bytes) {
    const fields = new Map();
    if (!bytes || !bytes.length) return fields;
    const reader = protobufLib.Reader.create(bytes);
    while (reader.pos < reader.len) {
      const tag = reader.uint32();
      const field = tag >>> 3;
      const wire = tag & 7;
      let value;
      if (wire === 0) value = toNumber(reader.int64());
      else if (wire === 1) value = toNumber(reader.fixed64());
      else if (wire === 2) value = reader.bytes();
      else if (wire === 5) value = reader.fixed32();
      else {
        reader.skipType(wire);
        continue;
      }
      if (!fields.has(field)) fields.set(field, []);
      fields.get(field).push(value);
    }
    return fields;
  }

  function firstValue(fields, number) {
    const values = fields.get(number);
    return values ? values[0] : undefined;
  }
  function str(fields, number) {
    const value = firstValue(fields, number);
    return value instanceof Uint8Array ? textDecoder.decode(value) : "";
  }
  function num(fields, number) {
    const value = firstValue(fields, number);
    return typeof value === "number" ? value : 0;
  }
  function sub(fields, number) {
    const value = firstValue(fields, number);
    return value instanceof Uint8Array ? fieldsOf(value) : new Map();
  }
  function subs(fields, number) {
    return (fields.get(number) || []).filter((v) => v instanceof Uint8Array).map(fieldsOf);
  }

  function base64Bytes(text) {
    const clean = String(text).replace(/\s+/g, "").replace(/-/g, "+").replace(/_/g, "/");
    const binary = atob(clean);
    const out = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
    return out;
  }

  async function inflate(bytes) {
    if (pakoLib && typeof pakoLib.inflate === "function") return pakoLib.inflate(bytes);
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("deflate"));
    return new Uint8Array(await new Response(stream).arrayBuffer());
  }

  async function asBytes(data) {
    if (data instanceof ArrayBuffer) return new Uint8Array(data);
    if (ArrayBuffer.isView(data)) return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
    if (data instanceof Blob) return new Uint8Array(await data.arrayBuffer());
    return null;
  }

  // ---------------------------------------------------------------- roster
  // Presence comes from each entry's status, never from whether one response
  // happened to list it. Live evidence (2026-11-15): roster RPC responses
  // never listed the bot's own entry, so replacing the list with each one
  // reported everybody, the bot included, as leaving and rejoining. A real
  // leave arrives on the collections channel as status 6 for that device.
  // An RPC response can still prune a participant that went missing without
  // a status change, but only when it lists the bot itself (so it is a full
  // roster) and only after SNAPSHOT_PRUNE_MISSES such responses in a row.
  const roster = {
    selfId: "",
    people: new Map(),    // deviceId -> latest merged entry, never pruned
    present: new Set(),   // deviceIds whose status is in meeting or waiting room
    missing: new Map(),   // deviceId -> full RPC rosters in a row without it
    sharers: new Set(),   // parentDeviceId of live screenshare devices
    outputs: new Map(),   // "deviceId|kind" -> device output
    streams: new Map(),   // streamId -> deviceId
    peakInMeeting: 0,
  };

  function decodeParticipant(fields) {
    const marker = firstValue(fields, 7);
    return {
      deviceId: str(fields, 1),
      fullName: str(fields, 2),
      status: num(fields, 4),
      selfMarker: marker instanceof Uint8Array ? marker.length > 0 : !!marker,
      parentDeviceId: str(fields, 21),
      displayName: str(fields, 29),
      isHost: num(fields, 34) !== 0,
    };
  }

  function publicUser(p) {
    return {
      deviceId: p.deviceId,
      displayName: p.displayName,
      fullName: p.fullName,
      status: p.status,
      parentDeviceId: p.parentDeviceId,
      isCurrentUser: !!roster.selfId && p.deviceId === roster.selfId,
      isHost: !!p.isHost,
    };
  }

  function isPresentStatus(status) {
    return status === STATUS_IN_MEETING || status === STATUS_WAITING_ROOM;
  }

  function noteSelf(entries) {
    for (const p of entries) {
      if (!roster.selfId && p.selfMarker && p.deviceId) roster.selfId = p.deviceId;
    }
  }

  // A partial update may leave fields out. An absent status (0) or an empty
  // string keeps the previous value; anything present wins.
  function mergeEntry(before, p) {
    if (!before) return p;
    const merged = Object.assign({}, p);
    for (const key of ["fullName", "displayName", "parentDeviceId"]) {
      if (!merged[key]) merged[key] = before[key];
    }
    if (!merged.status) merged.status = before.status;
    merged.selfMarker = before.selfMarker || p.selfMarker;
    return merged;
  }

  // Applies entries (from either source) and the ids an RPC roster proved
  // gone, then reports the presence changes. Joins and leaves are presence
  // transitions: an entry first seen with status 6 is never a join.
  function applyRoster(entries, goneIds) {
    noteSelf(entries);
    const added = [];
    const updated = [];
    const removed = [];
    for (const raw of entries) {
      if (!raw.deviceId) continue;
      const id = raw.deviceId;
      const before = roster.people.get(id);
      const p = mergeEntry(before, raw);
      roster.people.set(id, p);
      const was = roster.present.has(id);
      const now = isPresentStatus(p.status);
      if (now) {
        roster.present.add(id);
        roster.missing.delete(id);
      } else {
        roster.present.delete(id);
      }
      if (now && !was) added.push(p);
      else if (was && !now) removed.push(p);
      else if (was && now && JSON.stringify(publicUser(before)) !== JSON.stringify(publicUser(p))) {
        updated.push(p);
      }
    }
    for (const id of goneIds || []) {
      roster.missing.delete(id);
      if (roster.present.delete(id)) removed.push(roster.people.get(id));
    }

    const people = (list) => list.filter((p) => !p.parentDeviceId).map(publicUser);
    const newUsers = people(added);
    const updatedUsers = people(updated);
    const removedUsers = people(removed);
    if (newUsers.length || updatedUsers.length || removedUsers.length) {
      sendJson({type: "UsersUpdate", newUsers, updatedUsers, removedUsers});
    }
    roster.peakInMeeting = Math.max(roster.peakInMeeting, inMeetingCount());

    const sharers = new Set();
    for (const id of roster.present) {
      const p = roster.people.get(id);
      if (p && p.parentDeviceId && p.status === STATUS_IN_MEETING) sharers.add(p.parentDeviceId);
    }
    for (const id of sharers) {
      if (!roster.sharers.has(id)) {
        sendJson({type: "ScreenshareStartStopEvent", participantId: id,
                  isScreenshareStart: true, timestamp: Date.now()});
      }
    }
    for (const id of roster.sharers) {
      if (!sharers.has(id)) {
        sendJson({type: "ScreenshareStartStopEvent", participantId: id,
                  isScreenshareStart: false, timestamp: Date.now()});
      }
    }
    roster.sharers = sharers;
    retryPendingVideoTracks();
  }

  // Compact roster rows for debug/page.jsonl: [deviceId, status, flags].
  function debugRows(entries) {
    return entries.map((p) => [p.deviceId, p.status,
      (p.selfMarker ? "self" : "") + (p.parentDeviceId ? "share" : "")]);
  }

  // Field numbers at the first levels of a message, for when an RPC response
  // decodes to no participants and the layout needs checking.
  function fieldLayout(fields, depth) {
    const out = {};
    for (const [number, values] of fields) {
      const first = values[0];
      out[number] = depth > 0 && first instanceof Uint8Array
        ? (() => { try { return fieldLayout(fieldsOf(first), depth - 1); } catch (e) { return "bytes"; } })()
        : typeof first === "number" ? "varint" : "bytes";
    }
    return out;
  }

  function upsertOutputs(entries) {
    let changed = false;
    for (const fields of entries) {
      const output = {
        kind: num(fields, 2),
        streamId: str(fields, 4),
        deviceId: str(fields, 6),
        disabled: num(sub(fields, 10), 1) !== 0,
      };
      if (!output.deviceId) continue;
      const key = output.deviceId + "|" + output.kind;
      const before = roster.outputs.get(key);
      if (!before || before.streamId !== output.streamId || before.disabled !== output.disabled) {
        changed = true;
      }
      roster.outputs.set(key, output);
      if (output.streamId) roster.streams.set(output.streamId, output.deviceId);
    }
    if (changed) {
      sendJson({type: "DeviceOutputsUpdate", outputs: Array.from(roster.outputs.values())});
      retryPendingVideoTracks();
    }
  }

  function participantFor(deviceId) {
    return roster.people.get(deviceId) || null;
  }

  function inMeetingCount() {
    let count = 0;
    for (const id of roster.present) {
      const p = roster.people.get(id);
      if (p && p.status === STATUS_IN_MEETING && !p.parentDeviceId) count += 1;
    }
    return count;
  }

  function peakInMeetingCount() {
    return roster.peakInMeeting;
  }

  // The bot's own roster status: 1 in meeting, 3 waiting room, 0 unknown.
  function selfStatus() {
    if (!roster.selfId) return 0;
    const self = participantFor(roster.selfId);
    return self ? Number(self.status) || 0 : 0;
  }

  function selfInWaitingRoom() {
    if (!roster.selfId) return false;
    const self = participantFor(roster.selfId);
    return !!self && self.status === STATUS_WAITING_ROOM;
  }

  async function handleRosterResponse(response) {
    const text = await response.text();
    const top = fieldsOf(base64Bytes(text));
    const entries = subs(sub(sub(top, 2), 2), 2).map(decodeParticipant).filter((p) => p.deviceId);
    noteSelf(entries);
    const listed = new Set(entries.map((p) => p.deviceId));
    // Only a response that lists the bot itself is a full roster. Absence
    // from one of those counts as a miss; enough misses in a row is a leave.
    const full = !!roster.selfId && listed.has(roster.selfId);
    const gone = [];
    if (full) {
      for (const id of roster.present) {
        if (listed.has(id)) continue;
        const misses = (roster.missing.get(id) || 0) + 1;
        if (misses >= SNAPSHOT_PRUNE_MISSES) gone.push(id);
        else roster.missing.set(id, misses);
      }
    }
    const debug = {type: "RosterDebug", source: "rpc", wall_ms: Date.now(),
                   full, entries: debugRows(entries), pruned: gone};
    if (!entries.length) debug.layout = fieldLayout(top, 2);
    sendJson(debug);
    applyRoster(entries, gone);
  }

  async function handleCollections(bytes) {
    const container = sub(sub(fieldsOf(await inflate(bytes)), 1), 2);
    const outputs = subs(sub(container, 3), 2);
    if (outputs.length) upsertOutputs(outputs);
    const list = sub(sub(container, 13), 1);
    const entries = subs(list, 2).map(decodeParticipant).filter((p) => p.deviceId);
    if (!entries.length) return;
    sendJson({type: "RosterDebug", source: "collections", wall_ms: Date.now(),
              entries: debugRows(entries)});
    // An update that leaves someone out says nothing about them.
    applyRoster(entries, []);
  }

  // -------------------------------------------------------------- captions
  function emitCaption(caption) {
    if (!api.mediaEnabled || !caption.text) return;
    sendJson({type: "CaptionUpdate", caption});
  }

  function handleCaptions(bytes) {
    for (const c of subs(fieldsOf(bytes), 1)) {
      const caption = {
        deviceId: str(c, 1),
        captionId: num(c, 2),
        version: num(c, 3),
        isFinal: num(c, 4),
        text: str(c, 6),
      };
      if (c.has(8)) caption.languageId = num(c, 8);
      emitCaption(caption);
    }
  }

  function handleCaptionsV2(bytes) {
    for (const event of subs(fieldsOf(bytes), 1)) {
      if (!event.has(3)) continue;
      const c = sub(event, 3);
      const code = str(c, 4);
      emitCaption({
        deviceId: str(c, 6),
        captionId: num(event, 1),
        version: num(event, 2),
        isFinal: num(c, 2),
        text: str(c, 3),
        language: code,
        languageCode: code,
      });
    }
  }

  // ---------------------------------------------------------- data channels
  const watchedChannels = new WeakSet();

  function watchChannel(channel) {
    if (!channel || watchedChannels.has(channel)) return;
    watchedChannels.add(channel);
    const label = String(channel.label || "");
    sendJson({type: "DataChannelCreate", label});
    let handler = null;
    if (label === "collections") handler = handleCollections;
    else if (label === "captions" && config.captureCaptions) handler = handleCaptions;
    else if (label === "captions_v2" && config.captureCaptions) handler = handleCaptionsV2;
    if (!handler) return;
    // Strict arrival order, even when a message needs async decompression.
    let chain = Promise.resolve();
    channel.addEventListener("message", (event) => {
      const data = event.data;
      chain = chain
        .then(() => asBytes(data))
        .then((bytes) => (bytes ? handler(bytes) : undefined))
        .catch((error) => noteError("channel " + label, error));
    });
  }

  // --------------------------------------------------- contributing sources
  const lastSources = new WeakMap();
  let nativeContributingSources = null;

  function liveSources(receiver) {
    try {
      const list = nativeContributingSources
        ? nativeContributingSources.call(receiver)
        : receiver.getContributingSources();
      return Array.isArray(list) ? list : [];
    } catch (error) {
      return [];
    }
  }

  // diag, when given, collects per-track counters for the periodic
  // AttributionDebug message.
  function loudestSource(receiver, diag) {
    if (!receiver) return null;
    let list = liveSources(receiver);
    if (!list.length) list = lastSources.get(receiver) || [];
    if (diag && list.length) diag.withSources += 1;
    let best = null;
    for (const source of list) {
      const level = Number(source.audioLevel) || 0;
      if (diag) diag.maxSourceLevel = Math.max(diag.maxSourceLevel, level);
      const deviceId = roster.streams.get(String(source.source));
      if (!deviceId) {
        if (diag && diag.unmapped.size < 8) diag.unmapped.add(String(source.source));
        continue;
      }
      if (!best || level > best.level) best = {deviceId, level};
    }
    return best;
  }

  // ----------------------------------------------------------- audio batches
  // Shared by the audio Worker (as source text) and the main-thread fallback.
  // Must not use anything outside its own body.
  function audioBatcher(batchMs, emit) {
    let rate = 0;
    let target = 0;
    let parts = [];
    let pending = 0;
    let expectedUs = null;
    let gapMs = 0;
    // nonZeroFrames and peak are measured on the copied samples, before any
    // transfer, so a capture_health row can tell whether zeros came from
    // Chrome or from somewhere after the copy. format is the source format.
    const counters = {framesRead: 0, samplesRead: 0, gapCount: 0, nonZeroFrames: 0, peak: 0,
                      format: ""};

    function flush() {
      if (!pending) return;
      const samples = new Float32Array(pending);
      let at = 0;
      for (const part of parts) {
        samples.set(part, at);
        at += part.length;
      }
      let energy = 0;
      for (let i = 0; i < samples.length; i++) energy += samples[i] * samples[i];
      const durationMs = (pending * 1000) / rate;
      emit({
        sampleRate: rate,
        wallMs: Date.now() - durationMs,
        gapMs,
        level: Math.sqrt(energy / pending),
        samples,
      });
      parts = [];
      pending = 0;
      gapMs = 0;
    }

    function push(audio) {
      const frames = audio.numberOfFrames;
      const channels = audio.numberOfChannels;
      const sampleRate = audio.sampleRate;
      if (!frames || !channels || !sampleRate) return;
      if (sampleRate !== rate) {
        flush();
        rate = sampleRate;
        target = Math.max(1, Math.round((rate * batchMs) / 1000));
        expectedUs = null;
      }
      if (expectedUs !== null) {
        const jumpMs = (audio.timestamp - expectedUs) / 1000;
        if (jumpMs > 200) {
          flush();
          gapMs = jumpMs;
          counters.gapCount += 1;
        } else if (jumpMs < -20) {
          gapMs = 0;
        }
      }
      expectedUs = audio.timestamp + (frames * 1e6) / sampleRate;

      // Silence is kept: an all-zero frame is part of the continuous track.
      const mono = new Float32Array(frames);
      if (channels === 1) {
        audio.copyTo(mono, {planeIndex: 0, format: "f32-planar"});
      } else {
        const plane = new Float32Array(frames);
        for (let c = 0; c < channels; c++) {
          audio.copyTo(plane, {planeIndex: c, format: "f32-planar"});
          for (let i = 0; i < frames; i++) mono[i] += plane[i];
        }
        for (let i = 0; i < frames; i++) mono[i] /= channels;
      }
      let peak = 0;
      for (let i = 0; i < frames; i++) {
        const value = mono[i] < 0 ? -mono[i] : mono[i];
        if (value > peak) peak = value;
      }
      parts.push(mono);
      pending += frames;
      counters.framesRead += 1;
      counters.samplesRead += frames;
      if (peak > 0) counters.nonZeroFrames += 1;
      if (peak > counters.peak) counters.peak = peak;
      if (!counters.format) counters.format = String(audio.format || "");
      if (pending >= target) flush();
    }

    function snapshot() {
      return {
        framesRead: counters.framesRead,
        samplesRead: counters.samplesRead,
        gapCount: counters.gapCount,
        pendingSamples: pending,
        nonZeroFrames: counters.nonZeroFrames,
        peak: counters.peak,
        format: counters.format,
      };
    }

    return {push, flush, snapshot};
  }

  // Runs inside the audio Worker. It owns every read from the transferred
  // stream, so a busy page thread cannot make the processor drop frames.
  function audioWorkerMain() {
    let batcher = null;
    let reader = null;
    let stopping = false;
    const idle = {framesRead: 0, samplesRead: 0, gapCount: 0, pendingSamples: 0};

    async function run(readable, batchMs) {
      batcher = audioBatcher(batchMs, (batch) => {
        const buffer = batch.samples.buffer;
        self.postMessage({
          type: "batch",
          sampleRate: batch.sampleRate,
          wallMs: batch.wallMs,
          gapMs: batch.gapMs,
          level: batch.level,
          samples: buffer,
        }, [buffer]);
      });
      reader = readable.getReader();
      self.postMessage({type: "ready"});
      try {
        for (;;) {
          const result = await reader.read();
          if (result.done) break;
          try {
            batcher.push(result.value);
          } finally {
            result.value.close();
          }
        }
      } catch (error) {
        if (!stopping) self.postMessage({type: "error", message: String(error)});
      }
      batcher.flush();
      self.postMessage({type: "ended"});
    }

    self.onmessage = (event) => {
      const message = event.data || {};
      if (message.type === "start") {
        run(message.readable, message.batchMs);
      } else if (message.type === "stats") {
        self.postMessage(Object.assign({type: "stats"}, batcher ? batcher.snapshot() : idle));
      } else if (message.type === "stop") {
        stopping = true;
        if (batcher) batcher.flush();
        const done = () => self.postMessage({type: "stopped"});
        if (reader) reader.cancel().then(done, done);
        else done();
      }
    };
  }

  const AUDIO_WORKER_SOURCE = '"use strict";\n' + audioBatcher.toString() +
    "\n(" + audioWorkerMain.toString() + ")();\n";

  const audioCaptures = new Map();      // trackId -> capture
  const audioStatsByTrack = new Map();  // trackId -> latest worker counters
  const audioReceivers = new Set();
  const peerConnections = new Set();    // every page peer connection, for trackReport

  function newAttributionDiag() {
    return {batches: 0, withSources: 0, attributed: 0, maxSourceLevel: 0, maxRms: 0,
            unmapped: new Set()};
  }

  // Every 30 s while media is on: per track, how many batches had
  // contributing sources, how many mapped to a participant, the loudest
  // source and batch levels, and unmapped source ids. Goes to page.jsonl.
  // Counters reset after each report.
  function sendAttributionDebug() {
    if (!api.mediaEnabled || !audioCaptures.size) return;
    const tracks = {};
    for (const capture of audioCaptures.values()) {
      const d = capture.diag;
      tracks[capture.trackId] = {
        batches: d.batches,
        with_sources: d.withSources,
        attributed: d.attributed,
        max_source_level: d.maxSourceLevel,
        max_rms: Math.round(d.maxRms * 1e6) / 1e6,
        unmapped_sources: Array.from(d.unmapped),
      };
      capture.diag = newAttributionDiag();
    }
    const audioStreams = [];
    for (const output of roster.outputs.values()) {
      if (output.kind === 1) audioStreams.push([output.streamId, output.deviceId, output.disabled]);
    }
    sendJson({type: "AttributionDebug", wall_ms: Date.now(), tracks, audio_streams: audioStreams});
  }

  function attribute(capture, wallMs, rms) {
    const diag = capture.diag;
    diag.batches += 1;
    diag.maxRms = Math.max(diag.maxRms, rms || 0);
    const top = loudestSource(capture.receiver, diag);
    if (top && top.level > 0) {
      diag.attributed += 1;
      return {participantId: top.deviceId, level: top.level};
    }
    const resolver = capture.resolve || window.__ollieAttributionProbe;
    if (typeof resolver === "function") {
      try {
        const found = resolver(capture.trackId, wallMs);
        if (found && found.participantId) {
          return {participantId: String(found.participantId),
                  level: finite(found.audioLevel, rms)};
        }
      } catch (error) {
        logError("attribution", error);
      }
    }
    return {participantId: "", level: rms};
  }

  function deliverAudioBatch(capture, batch) {
    if (!api.mediaEnabled) return;
    const samples = batch.samples;
    if (!samples || !samples.length) return;
    const who = attribute(capture, batch.wallMs, batch.level);
    const frame = encodeAudio(capture.trackId, who.participantId, batch.wallMs,
                              batch.gapMs || 0, batch.sampleRate, who.level, samples);
    if (!frame) {
      if (!capture.idErrorNoted) {
        capture.idErrorNoted = true;
        noteError("audio", "track or participant id longer than 255 bytes, batches skipped");
      }
      return;
    }
    const index = capture.batchIndex;
    capture.batchIndex += 1;
    stats.audioBatches += 1;
    stats.audioSamples += samples.length;
    stats.audioBytes += frame.byteLength;
    send("audio", frame);
    if (!who.participantId && !capture.unattributedSent && who.level > UNATTRIBUTED_LEVEL) {
      capture.unattributedSent = true;
      sendJson({
        type: "AudioUnattributed",
        track_id: capture.trackId,
        audio_level: who.level,
        reason: "no_contributing_source",
        batch_wall_ms: Math.round(batch.wallMs),
        batch_index: index,
      });
    }
  }

  function finishAudioCapture(capture) {
    if (capture.worker) {
      try { capture.worker.terminate(); } catch (error) { /* ignore */ }
      capture.worker = null;
    }
    clearTimeout(capture.readyTimer);
    if (audioCaptures.get(capture.trackId) === capture) audioCaptures.delete(capture.trackId);
    if (capture.track.readyState === "ended" && capture.receiver) audioReceivers.delete(capture.receiver);
    for (const done of capture.stopWaiters.splice(0)) done();
  }

  function runAudioOnMainThread(capture, reason) {
    if (capture.worker) {
      try { capture.worker.terminate(); } catch (error) { /* ignore */ }
      capture.worker = null;
    }
    clearTimeout(capture.readyTimer);
    capture.mode = "main-thread";
    stats.audioWorker = "main-thread";
    stats.audioWorkerError = errorText("audio worker", reason);
    logError("audio worker fallback", reason);
    try {
      const processor = new MediaStreamTrackProcessor({track: capture.track, maxBufferSize: 2000});
      const reader = processor.readable.getReader();
      const batcher = audioBatcher(config.audioBatchMs, (batch) => deliverAudioBatch(capture, batch));
      capture.reader = reader;
      capture.batcher = batcher;
      (async () => {
        try {
          for (;;) {
            const result = await reader.read();
            if (result.done) break;
            try {
              batcher.push(result.value);
            } finally {
              result.value.close();
            }
          }
        } catch (error) {
          if (!capture.stopping) noteError("audio read", error);
        }
        batcher.flush();
        finishAudioCapture(capture);
      })();
    } catch (error) {
      noteError("audio start", error);
      finishAudioCapture(capture);
    }
  }

  function onAudioWorkerMessage(capture, message) {
    if (message.type === "ready") {
      clearTimeout(capture.readyTimer);
      capture.mode = "worker";
      if (stats.audioWorker !== "main-thread") stats.audioWorker = "worker";
    } else if (message.type === "batch") {
      deliverAudioBatch(capture, {
        sampleRate: message.sampleRate,
        wallMs: message.wallMs,
        gapMs: message.gapMs,
        level: message.level,
        samples: new Float32Array(message.samples),
      });
    } else if (message.type === "stats") {
      audioStatsByTrack.set(capture.trackId, {
        framesRead: message.framesRead || 0,
        samplesRead: message.samplesRead || 0,
        gapCount: message.gapCount || 0,
        pendingSamples: message.pendingSamples || 0,
        nonZeroFrames: message.nonZeroFrames || 0,
        peak: message.peak || 0,
        format: message.format || "",
      });
    } else if (message.type === "stopped") {
      for (const done of capture.stopWaiters.splice(0)) done();
    } else if (message.type === "ended") {
      finishAudioCapture(capture);
    } else if (message.type === "error") {
      noteError("audio worker", message.message);
    }
  }

  function startAudioWorker(capture) {
    let worker = null;
    try {
      const processor = new MediaStreamTrackProcessor({track: capture.track, maxBufferSize: 2000});
      worker = createWorker(AUDIO_WORKER_SOURCE, "audio");
      capture.worker = worker;
      worker.onmessage = (event) => onAudioWorkerMessage(capture, event.data || {});
      worker.onerror = (event) => {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        const reason = (event && event.message) || "worker failed to load";
        if (capture.mode === "starting") runAudioOnMainThread(capture, reason);
        else noteError("audio worker", reason);
      };
      capture.readyTimer = setTimeout(() => {
        if (capture.mode === "starting") runAudioOnMainThread(capture, "worker did not start");
      }, AUDIO_WORKER_READY_MS);
      worker.postMessage({type: "start", readable: processor.readable,
                          batchMs: config.audioBatchMs}, [processor.readable]);
    } catch (error) {
      runAudioOnMainThread(capture, error);
    }
  }

  function startAudioCapture(options) {
    try {
      const opts = options || {};
      const track = opts.track;
      if (!track || track.kind !== "audio") throw new Error("startAudioCapture needs an audio track");
      if (typeof window.MediaStreamTrackProcessor !== "function") {
        throw new Error("MediaStreamTrackProcessor is not available");
      }
      const trackId = track.id || "unknown-track";
      if (audioCaptures.has(trackId)) return Promise.resolve(false);
      const capture = {
        trackId,
        track,
        receiver: opts.receiver || null,
        resolve: typeof opts.resolveParticipantId === "function" ? opts.resolveParticipantId : null,
        worker: null,
        reader: null,
        batcher: null,
        mode: "starting",
        readyTimer: 0,
        stopping: false,
        stopPromise: null,
        stopWaiters: [],
        batchIndex: 0,
        unattributedSent: false,
        idErrorNoted: false,
        diag: newAttributionDiag(),
      };
      audioCaptures.set(trackId, capture);
      if (capture.receiver) audioReceivers.add(capture.receiver);
      track.addEventListener("ended", () => {
        stopAudioCapture(capture, 1500).then(() => finishAudioCapture(capture));
      });
      startAudioWorker(capture);
      return Promise.resolve(true);
    } catch (error) {
      noteError("audio start", error);
      return Promise.reject(error);
    }
  }

  // Flushes the partial batch. Resolves once the flush has been delivered or
  // after timeoutMs.
  function stopAudioCapture(capture, timeoutMs) {
    if (capture.stopPromise) return capture.stopPromise;
    capture.stopping = true;
    capture.stopPromise = new Promise((resolve) => {
      const timer = setTimeout(resolve, timeoutMs);
      const done = () => {
        clearTimeout(timer);
        resolve();
      };
      if (capture.worker) {
        capture.stopWaiters.push(done);
        try {
          capture.worker.postMessage({type: "stop"});
        } catch (error) {
          done();
        }
      } else if (capture.reader) {
        if (capture.batcher) capture.batcher.flush();
        capture.reader.cancel().then(done, done);
      } else {
        done();
      }
    });
    return capture.stopPromise;
  }

  // ------------------------------------------------------------ video frames
  // Shared by the video Worker (as source text) and the main-thread fallback.
  function fitWithin(width, height, maxWidth, maxHeight) {
    const scale = Math.min(1, maxWidth / width, maxHeight / height);
    return {
      width: Math.max(1, Math.round(width * scale)),
      height: Math.max(1, Math.round(height * scale)),
    };
  }

  // Runs inside the video Worker: scale, change detection, JPEG encode.
  function videoWorkerMain() {
    const THUMB_W = 256;
    const THUMB_H = 144;
    const counters = {encoded: 0, unchanged: 0, forced: 0, failed: 0};
    let canvas = null;
    let ctx = null;
    let thumb = null;
    let thumbCtx = null;
    let previous = null;
    let lastEncodeMs = -Infinity;

    function changedRatio(pixelDelta) {
      thumbCtx.drawImage(canvas, 0, 0, THUMB_W, THUMB_H);
      const rgba = thumbCtx.getImageData(0, 0, THUMB_W, THUMB_H).data;
      const luma = new Float32Array(THUMB_W * THUMB_H);
      let changed = 0;
      for (let i = 0, p = 0; i < luma.length; i++, p += 4) {
        const y = 0.30 * rgba[p] + 0.59 * rgba[p + 1] + 0.11 * rgba[p + 2];
        luma[i] = y;
        if (previous && Math.abs(y - previous[i]) >= pixelDelta) changed += 1;
      }
      const ratio = previous ? changed / luma.length : 1;
      previous = luma;
      return ratio;
    }

    async function encode(message) {
      const frame = message.frame;
      let open = true;
      try {
        const size = fitWithin(frame.displayWidth, frame.displayHeight,
                               message.maxWidth, message.maxHeight);
        if (!canvas || canvas.width !== size.width || canvas.height !== size.height) {
          canvas = new OffscreenCanvas(size.width, size.height);
          ctx = canvas.getContext("2d", {alpha: false});
        }
        ctx.imageSmoothingEnabled = true;
        ctx.imageSmoothingQuality = "high";
        ctx.drawImage(frame, 0, 0, size.width, size.height);
        frame.close();
        open = false;

        if (!thumb) {
          thumb = new OffscreenCanvas(THUMB_W, THUMB_H);
          thumbCtx = thumb.getContext("2d", {alpha: false, willReadFrequently: true});
          thumbCtx.imageSmoothingEnabled = true;
        }
        const ratio = changedRatio(message.pixelDelta);
        const now = performance.now();
        const keyframeDue = now - lastEncodeMs >= message.forceKeyframeMs;
        const unchanged = message.detect && ratio < message.minChangedRatio;
        if (unchanged && !keyframeDue) {
          counters.unchanged += 1;
          self.postMessage({type: "video-skip"});
          return;
        }
        const blob = await canvas.convertToBlob({type: "image/jpeg", quality: message.quality});
        const bytes = await blob.arrayBuffer();
        lastEncodeMs = now;
        counters.encoded += 1;
        if (unchanged) counters.forced += 1;
        self.postMessage({type: "jpeg", bytes, width: size.width, height: size.height,
                          perfMs: message.perfMs, wallMs: message.wallMs,
                          forced: unchanged, commandId: message.commandId || ""}, [bytes]);
      } catch (error) {
        counters.failed += 1;
        self.postMessage({type: "error", message: String(error),
                          commandId: message.commandId || ""});
      } finally {
        if (open) {
          try { frame.close(); } catch (error) { /* ignore */ }
        }
      }
    }

    self.onmessage = (event) => {
      const message = event.data || {};
      if (message.type === "frame") encode(message);
      else if (message.type === "stats") self.postMessage(Object.assign({type: "stats"}, counters));
    };
  }

  const VIDEO_WORKER_SOURCE = '"use strict";\n' + fitWithin.toString() +
    "\n(" + videoWorkerMain.toString() + ")();\n";

  const videoCaptures = new Map();   // track id -> capture
  const videoStatsById = new Map();  // track id -> worker counters

  // Returns true once the JPEG frame was handed to the socket. A frame forced
  // by a chat command is announced first with a ForcedFrame control message
  // on the same socket, so the writer can flag it in frames/index.jsonl.
  function sendVideo(capture, bytes, width, height, perfMs, wallMs, commandId) {
    if (!api.mediaEnabled) return false;
    const jpeg = new Uint8Array(bytes);
    const frame = encodeVideo(capture.participantId, capture.isScreenShare, perfMs, wallMs,
                              width, height, jpeg);
    if (!frame) {
      if (!capture.idErrorNoted) {
        capture.idErrorNoted = true;
        noteError("video", "participant id longer than 255 bytes, frames skipped");
      }
      return false;
    }
    if (commandId) {
      sendJson({type: "ForcedFrame", commandId, perfMs, wallMs,
                participantId: capture.participantId});
    }
    if (send("video", frame)) {
      stats.videoFrames += 1;
      stats.videoBytes += jpeg.length;
      if (commandId) stats.videoForced += 1;
      return true;
    }
    return false;
  }

  // Settles the pending chat screenshot of a capture, if any.
  function settleForce(capture, result) {
    const force = capture.inflightForce;
    capture.inflightForce = null;
    if (force) force.done(result);
  }

  function onVideoWorkerMessage(capture, message) {
    if (message.type === "jpeg") {
      capture.busy = false;
      const sent = sendVideo(capture, message.bytes, message.width, message.height,
                             message.perfMs, message.wallMs, message.commandId);
      if (message.commandId) {
        settleForce(capture, sent
          ? {ok: true, wallMs: message.wallMs, width: message.width, height: message.height}
          : {ok: false, reason: "send_failed"});
      }
    } else if (message.type === "video-skip") {
      capture.busy = false;
      stats.videoSkipped += 1;
    } else if (message.type === "error") {
      capture.busy = false;
      stats.videoErrors += 1;
      logError("video worker", message.message);
      if (message.commandId) settleForce(capture, {ok: false, reason: "encode_failed"});
    } else if (message.type === "stats") {
      Object.assign(capture.stats, {
        encoded: message.encoded || 0,
        unchanged: message.unchanged || 0,
        forced: message.forced || 0,
        failed: message.failed || 0,
      });
    }
  }

  function useVideoFallback(capture, reason) {
    if (capture.worker) {
      try { capture.worker.terminate(); } catch (error) { /* ignore */ }
      capture.worker = null;
    }
    capture.busy = false;
    capture.stats.fallback = true;
    logError("video worker fallback", reason);
    if (capture.inflightForce) settleForce(capture, {ok: false, reason: "encode_failed"});
  }

  function encodeOnMainThread(capture, frame, perfMs, wallMs, commandId) {
    let size;
    let canvas;
    try {
      size = fitWithin(frame.displayWidth, frame.displayHeight,
                       capture.source.maxWidth, capture.source.maxHeight);
      canvas = capture.canvas || (capture.canvas = document.createElement("canvas"));
      if (canvas.width !== size.width) canvas.width = size.width;
      if (canvas.height !== size.height) canvas.height = size.height;
      const ctx = canvas.getContext("2d", {alpha: false});
      ctx.imageSmoothingEnabled = true;
      ctx.drawImage(frame, 0, 0, size.width, size.height);
    } catch (error) {
      capture.busy = false;
      capture.stats.failed += 1;
      stats.videoErrors += 1;
      logError("video encode", error);
      if (commandId) settleForce(capture, {ok: false, reason: "encode_failed"});
      return;
    } finally {
      frame.close();
    }
    canvas.toBlob((blob) => {
      if (!blob) {
        capture.busy = false;
        capture.stats.failed += 1;
        stats.videoErrors += 1;
        if (commandId) settleForce(capture, {ok: false, reason: "encode_failed"});
        return;
      }
      blob.arrayBuffer().then((bytes) => {
        capture.busy = false;
        capture.stats.encoded += 1;
        const sent = sendVideo(capture, bytes, size.width, size.height, perfMs, wallMs,
                               commandId);
        if (commandId) {
          settleForce(capture, sent
            ? {ok: true, wallMs, width: size.width, height: size.height}
            : {ok: false, reason: "send_failed"});
        }
      }, (error) => {
        capture.busy = false;
        capture.stats.failed += 1;
        stats.videoErrors += 1;
        logError("video encode", error);
        if (commandId) settleForce(capture, {ok: false, reason: "encode_failed"});
      });
    }, "image/jpeg", capture.source.jpegQuality / 100);
  }

  function handleVideoFrame(capture, frame) {
    const perfMs = performance.now();
    const wallMs = Date.now();
    if (!api.mediaEnabled || capture.stopped) {
      frame.close();
      return;
    }
    if (capture.busy && perfMs - capture.busySince > VIDEO_BUSY_RESET_MS) {
      capture.busy = false;
      logError("video", "encoder did not answer for 10 s, resetting");
      if (capture.inflightForce) settleForce(capture, {ok: false, reason: "encode_failed"});
    }
    // A chat screenshot takes the next frame the encoder can accept, past
    // the rate cap, socket pressure and change detection.
    const force = capture.force && !capture.busy ? capture.force : null;
    const intervalMs = 1000 / capture.source.fps;
    if (!force && !capture.first && perfMs - capture.lastForwardMs < 0.85 * intervalMs) {
      stats.videoRateLimited += 1;
      frame.close();
      return;
    }
    if (capture.busy || !socketIsOpen() || (!force && underPressure())) {
      stats.videoDropped += 1;
      frame.close();
      return;
    }
    // The first frame of a capture skips the rate cap and change detection,
    // so a new share shows up at once.
    const detect = !capture.first && !force;
    const commandId = force ? force.commandId : "";
    if (force) {
      capture.force = null;
      capture.inflightForce = force;
    }
    capture.first = false;
    capture.lastForwardMs = perfMs;
    capture.busy = true;
    capture.busySince = perfMs;
    if (capture.worker) {
      const detection = config.videoDetection;
      try {
        capture.worker.postMessage({
          type: "frame",
          frame,
          maxWidth: capture.source.maxWidth,
          maxHeight: capture.source.maxHeight,
          quality: capture.source.jpegQuality / 100,
          perfMs,
          wallMs,
          detect,
          pixelDelta: detection.pixelDelta,
          minChangedRatio: detection.minChangedRatio,
          forceKeyframeMs: detection.forceKeyframeMs,
          commandId,
        }, [frame]);
        return;
      } catch (error) {
        useVideoFallback(capture, error);
        capture.busy = true;
      }
    }
    encodeOnMainThread(capture, frame, perfMs, wallMs, commandId);
  }

  // Chat "screenshot": the next frame of the live screenshare is encoded
  // immediately and flagged with the command id. Resolves with {ok, wallMs}
  // once it is on the socket, or {ok: false, reason} ("not_sharing",
  // "socket_closed", "no_frame", "encode_failed", "send_failed").
  function forceScreenshot(commandId, timeoutMs) {
    const id = String(commandId || "");
    if (!id) return Promise.resolve({ok: false, reason: "no_command_id"});
    let capture = null;
    for (const item of videoCaptures.values()) {
      if (item.isScreenShare && !item.stopped && item.track.readyState === "live") capture = item;
    }
    if (!capture) return Promise.resolve({ok: false, reason: "not_sharing"});
    if (!api.mediaEnabled) return Promise.resolve({ok: false, reason: "media_disabled"});
    if (!socketIsOpen()) return Promise.resolve({ok: false, reason: "socket_closed"});
    const target = capture;
    return new Promise((resolve) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (target.force && target.force.commandId === id) target.force = null;
        finish({ok: false, reason: "no_frame"});
      }, Math.max(500, finite(timeoutMs, 5000)));
      function finish(result) {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(Object.assign({commandId: id, participantId: target.participantId}, result));
      }
      if (target.force) target.force.done({ok: false, reason: "superseded"});
      target.force = {commandId: id, done: finish};
    });
  }

  function stopVideoCapture(capture) {
    if (capture.force) capture.force.done({ok: false, reason: "share_ended"});
    if (capture.inflightForce) capture.inflightForce.done({ok: false, reason: "share_ended"});
    capture.force = null;
    capture.inflightForce = null;
    capture.stopped = true;
    if (capture.reader) capture.reader.cancel().catch(() => {});
    if (capture.worker) {
      try { capture.worker.terminate(); } catch (error) { /* ignore */ }
      capture.worker = null;
    }
    if (videoCaptures.get(capture.id) === capture) videoCaptures.delete(capture.id);
  }

  function startVideoCapture(options) {
    try {
      const opts = options || {};
      const track = opts.track;
      if (!track || track.kind !== "video") throw new Error("startVideoCapture needs a video track");
      if (typeof window.MediaStreamTrackProcessor !== "function") {
        throw new Error("MediaStreamTrackProcessor is not available");
      }
      if (videoCaptures.has(track.id)) return Promise.resolve(false);
      const capture = {
        id: track.id,
        track,
        participantId: String(opts.participantId || ""),
        isScreenShare: !!opts.isScreenShare,
        source: sourceConfig(opts.sourceConfig || config.screenshare),
        worker: null,
        reader: null,
        canvas: null,
        busy: false,
        busySince: 0,
        force: null,
        inflightForce: null,
        first: true,
        lastForwardMs: -Infinity,
        stopped: false,
        idErrorNoted: false,
        stats: {encoded: 0, unchanged: 0, forced: 0, failed: 0, fallback: false},
      };
      videoCaptures.set(track.id, capture);
      videoStatsById.set(track.id, capture.stats);
      try {
        capture.worker = createWorker(VIDEO_WORKER_SOURCE, "video");
        capture.worker.onmessage = (event) => onVideoWorkerMessage(capture, event.data || {});
        capture.worker.onerror = (event) => {
          if (event && typeof event.preventDefault === "function") event.preventDefault();
          useVideoFallback(capture, (event && event.message) || "worker failed to load");
        };
      } catch (error) {
        useVideoFallback(capture, error);
      }
      const processor = new MediaStreamTrackProcessor({track, maxBufferSize: 8});
      capture.reader = processor.readable.getReader();
      (async () => {
        try {
          for (;;) {
            const result = await capture.reader.read();
            if (result.done) break;
            handleVideoFrame(capture, result.value);
          }
        } catch (error) {
          if (!capture.stopped) noteError("video read", error);
        }
        stopVideoCapture(capture);
      })();
      return Promise.resolve(true);
    } catch (error) {
      noteError("video start", error);
      return Promise.reject(error);
    }
  }

  // ------------------------------------------------- pending video tracks
  // Meet often delivers a screenshare track before the roster says whose
  // stream it is. Unresolved tracks wait here and are retried on every device
  // output or roster update and once a second, for up to a minute.
  const pendingVideoTracks = new Map();  // track id -> {track, streamId, firstSeenMs}
  let pendingTimer = 0;

  function resolvePendingVideoTrack(trackId) {
    const entry = pendingVideoTracks.get(trackId);
    if (!entry) return;
    const deviceId = roster.streams.get(entry.streamId);
    const participant = deviceId ? participantFor(deviceId) : null;
    if (participant) {
      pendingVideoTracks.delete(trackId);
      if (participant.parentDeviceId) {
        videoTrackStats.started += 1;
        startVideoCapture({
          track: entry.track,
          participantId: participant.parentDeviceId,
          isScreenShare: true,
          sourceConfig: config.screenshare,
        }).catch(() => {});
      } else {
        videoTrackStats.config_disabled += 1;
      }
      return;
    }
    if (Date.now() - entry.firstSeenMs >= VIDEO_TRACK_RESOLVE_MS) {
      pendingVideoTracks.delete(trackId);
      videoTrackStats.unresolved += 1;
    }
  }

  function retryPendingVideoTracks() {
    for (const trackId of Array.from(pendingVideoTracks.keys())) resolvePendingVideoTrack(trackId);
    if (!pendingVideoTracks.size && pendingTimer) {
      clearInterval(pendingTimer);
      pendingTimer = 0;
    } else if (pendingVideoTracks.size && !pendingTimer) {
      pendingTimer = setInterval(retryPendingVideoTracks, VIDEO_RETRY_MS);
    }
  }

  function onRemoteVideoTrack(track, stream) {
    if (!stream) {
      videoTrackStats.no_stream += 1;
      return;
    }
    videoTrackStats.seen += 1;
    pendingVideoTracks.set(track.id, {track, streamId: stream.id, firstSeenMs: Date.now()});
    track.addEventListener("ended", () => {
      pendingVideoTracks.delete(track.id);
      retryPendingVideoTracks();
    });
    retryPendingVideoTracks();
  }

  function onRemoteTrack(event) {
    const track = event && event.track;
    if (!track) return;
    if (track.kind === "audio") {
      if (event.receiver) audioReceivers.add(event.receiver);
      if (config.captureAudio) {
        startAudioCapture({track, receiver: event.receiver}).catch(() => {});
      }
    } else if (track.kind === "video" && config.captureVideo) {
      onRemoteVideoTrack(track, event.streams && event.streams[0]);
    }
  }

  // --------------------------------------------------------- speech events
  const speakers = new Map();  // deviceId -> {speaking, misses, silentSinceMs}

  function sampleSpeech() {
    const now = Date.now();
    const heard = new Set();
    for (const receiver of audioReceivers) {
      // Same fallback as loudestSource: a live poll can come back empty even
      // while the receiver is carrying audio, and the last recorded result is
      // still the truth for this tick.
      let sources = liveSources(receiver);
      if (!sources.length) sources = lastSources.get(receiver) || [];
      for (const source of sources) {
        if ((Number(source.audioLevel) || 0) < SPEECH_LEVEL) continue;
        const deviceId = roster.streams.get(String(source.source));
        if (deviceId) heard.add(deviceId);
      }
    }
    for (const deviceId of heard) {
      let state = speakers.get(deviceId);
      if (!state) {
        state = {speaking: false, misses: 0, silentSinceMs: 0};
        speakers.set(deviceId, state);
      }
      state.misses = 0;
      if (!state.speaking) {
        state.speaking = true;
        sendJson({type: "ParticipantSpeechStartStopEvent", participantId: deviceId,
                  isSpeechStart: true, timestamp: now});
      }
    }
    for (const [deviceId, state] of speakers) {
      if (!state.speaking || heard.has(deviceId)) continue;
      if (state.misses === 0) state.silentSinceMs = now;
      state.misses += 1;
      if (state.misses >= SPEECH_SILENT_POLLS) {
        state.speaking = false;
        state.misses = 0;
        sendJson({type: "ParticipantSpeechStartStopEvent", participantId: deviceId,
                  isSpeechStart: false, timestamp: state.silentSinceMs});
      }
    }
  }

  // ------------------------------------------------------ page-side checks
  const reportedDialogs = new WeakSet();
  const sentStatusChanges = new Set();

  function textHasAny(text, needles) {
    const lower = String(text || "").toLowerCase();
    return needles.some((needle) => lower.includes(needle.toLowerCase()));
  }

  function checkPage() {
    try {
      const dialogs = document.querySelectorAll(
        'div[aria-modal="true"][role="dialog"], div[aria-modal="true"][role="alertdialog"]');
      for (const dialog of dialogs) {
        if (!textHasAny(dialog.innerText || dialog.textContent, CONSENT_TEXTS)) continue;
        const button = dialog.querySelector('button[data-mdc-dialog-action="ok"]');
        if (button) {
          button.click();
          sendJson({type: "UiInteraction", action: "consent_dialog_accepted", wall_ms: Date.now()});
        } else if (!reportedDialogs.has(dialog)) {
          reportedDialogs.add(dialog);
          noteError("consent dialog", "dialog has no accept button");
        }
      }
      const endScreen = document.querySelector(".roSPhc");
      if (endScreen) {
        const text = endScreen.innerText || endScreen.textContent || "";
        let change = "";
        if (textHasAny(text, REMOVED_TEXTS)) change = "removed_from_meeting";
        else if (textHasAny(text, ENDED_TEXTS)) change = "meeting_ended";
        if (change && !sentStatusChanges.has(change)) {
          sentStatusChanges.add(change);
          sendJson({type: "MeetingStatusChange", change});
        }
      }
    } catch (error) {
      logError("page check", error);
    }
  }

  let speechTimer = 0;
  let pageTimer = 0;

  function startMediaTimers() {
    if (config.speechEvents && !speechTimer) speechTimer = setInterval(sampleSpeech, SPEECH_POLL_MS);
    if (!pageTimer) pageTimer = setInterval(checkPage, PAGE_TASK_MS);
  }

  function stopMediaTimers() {
    clearInterval(speechTimer);
    clearInterval(pageTimer);
    speechTimer = 0;
    pageTimer = 0;
  }

  function enableMedia() {
    api.mediaEnabled = true;
    startMediaTimers();
    return Promise.resolve(true);
  }

  async function disableMedia() {
    try {
      stopMediaTimers();
      const captures = Array.from(audioCaptures.values());
      await Promise.all(captures.map((capture) => stopAudioCapture(capture, 1500)));
      await waitForDrain(1000);
      for (const capture of captures) finishAudioCapture(capture);
      for (const capture of Array.from(videoCaptures.values())) stopVideoCapture(capture);
    } catch (error) {
      logError("disable media", error);
    }
    api.mediaEnabled = false;
    return true;
  }

  // ----------------------------------------------------------------- stats
  function pollWorkerStats() {
    for (const capture of audioCaptures.values()) {
      if (capture.worker) {
        try { capture.worker.postMessage({type: "stats"}); } catch (error) { /* ignore */ }
      } else if (capture.batcher) {
        audioStatsByTrack.set(capture.trackId, capture.batcher.snapshot());
      }
    }
    for (const capture of videoCaptures.values()) {
      if (capture.worker) {
        try { capture.worker.postMessage({type: "stats"}); } catch (error) { /* ignore */ }
      }
    }
  }

  // Inbound RTP counters per captured audio track, refreshed every other
  // stats tick. packetsReceived staying flat means Meet sent no audio, so
  // zero samples are real silence rather than a capture fault.
  function pollInboundAudio() {
    for (const capture of audioCaptures.values()) {
      const receiver = capture.receiver;
      if (!receiver || typeof receiver.getStats !== "function") continue;
      receiver.getStats().then((report) => {
        report.forEach((row) => {
          if (row.type !== "inbound-rtp" || row.kind !== "audio") return;
          capture.inbound = {
            packets: row.packetsReceived || 0,
            bytes: row.bytesReceived || 0,
            level: row.audioLevel || 0,
            energy: row.totalAudioEnergy || 0,
            samples: row.totalSamplesReceived || 0,
            concealed: row.concealedSamples || 0,
          };
        });
      }, () => {});
    }
  }

  // Which tracks are captured, what state they are in, and the bot's own
  // local (sender) tracks, so a capture of our own mic would be obvious.
  function trackReport() {
    const captured = [];
    for (const capture of audioCaptures.values()) {
      const track = capture.track;
      captured.push(Object.assign({
        id: capture.trackId,
        kind: track.kind,
        state: track.readyState,
        muted: !!track.muted,
        enabled: !!track.enabled,
        mode: capture.mode,
        local: false,
        inbound: capture.inbound || null,
      }, (capture.batcher ? capture.batcher.snapshot() : audioStatsByTrack.get(capture.trackId)) || {}));
    }
    const local = [];
    for (const pc of Array.from(peerConnections)) {
      if (pc.signalingState === "closed") {
        peerConnections.delete(pc);
        continue;
      }
      try {
        for (const sender of pc.getSenders()) {
          const track = sender.track;
          if (track) local.push({id: track.id, kind: track.kind, enabled: !!track.enabled});
        }
      } catch (error) { /* ignore */ }
    }
    const localIds = new Set(local.map((t) => t.id));
    for (const row of captured) row.local = localIds.has(row.id);
    return {captured, local};
  }

  function statsMessage() {
    const audioTotals = {framesRead: 0, samplesRead: 0, gapCount: 0, pendingSamples: 0,
                         nonZeroFrames: 0};
    for (const row of audioStatsByTrack.values()) {
      for (const key of Object.keys(audioTotals)) audioTotals[key] += row[key] || 0;
    }
    const videoTotals = {encoded: 0, unchanged: 0, forced: 0, failed: 0, fallback: false};
    for (const row of videoStatsById.values()) {
      videoTotals.encoded += row.encoded;
      videoTotals.unchanged += row.unchanged;
      videoTotals.forced += row.forced;
      videoTotals.failed += row.failed;
      videoTotals.fallback = videoTotals.fallback || row.fallback;
    }
    return {
      type: "CaptureStats",
      wall_ms: Date.now(),
      buffered_amount: bufferedAmount(),
      audio_batches: stats.audioBatches,
      audio_samples: stats.audioSamples,
      audio_bytes: stats.audioBytes,
      video_frames: stats.videoFrames,
      video_bytes: stats.videoBytes,
      video_dropped: stats.videoDropped,
      video_rate_limited: stats.videoRateLimited,
      video_skipped: stats.videoSkipped,
      video_errors: stats.videoErrors,
      video_forced: stats.videoForced,
      audio_worker: stats.audioWorker,
      audio_worker_error: stats.audioWorkerError,
      audio_worker_stats: audioTotals,
      audio_queue_dropped: stats.audioQueueDropped,
      control_queue_dropped: stats.controlQueueDropped,
      video_worker_stats: videoTotals,
      video_track_stats: Object.assign({}, videoTrackStats, {pending: pendingVideoTracks.size}),
      tracks: trackReport(),
      long_tasks: stats.longTasks,
      long_task_ms: Math.round(stats.longTaskMs),
      visibility: document.visibilityState,
      hidden: document.hidden,
      errors: stats.errors.slice(-10),
    };
  }

  function sendStats() {
    return sendJson(statsMessage());
  }

  // ----------------------------------------------------------------- hooks
  function hookPeerConnection() {
    const Native = window.RTCPeerConnection;
    if (typeof Native !== "function") return;
    const Wrapped = function RTCPeerConnection(...args) {
      if (!new.target) return Native(...args);
      const pc = Reflect.construct(Native, args, new.target === Wrapped ? Native : new.target);
      try {
        peerConnections.add(pc);
        pc.addEventListener("datachannel", (event) => {
          try { watchChannel(event.channel); } catch (error) { logError("datachannel", error); }
        });
        pc.addEventListener("track", (event) => {
          try { onRemoteTrack(event); } catch (error) { noteError("track", error); }
        });
      } catch (error) {
        logError("peer connection hook", error);
      }
      return pc;
    };
    // Meet makes createDataChannel read-only on its peer connections, so the
    // method is wrapped once on the prototype here, before Meet's scripts run,
    // rather than on each instance.
    const nativeCreateDataChannel = Native.prototype.createDataChannel;
    if (typeof nativeCreateDataChannel === "function") {
      Native.prototype.createDataChannel = function createDataChannel(...channelArgs) {
        const channel = nativeCreateDataChannel.apply(this, channelArgs);
        try { watchChannel(channel); } catch (error) { logError("datachannel", error); }
        return channel;
      };
    }
    Wrapped.prototype = Native.prototype;
    Object.setPrototypeOf(Wrapped, Native);
    try {
      Object.defineProperty(Native.prototype, "constructor", {
        value: Wrapped, writable: true, configurable: true, enumerable: false});
    } catch (error) { /* keep the native constructor link */ }
    window.RTCPeerConnection = Wrapped;
    if (window.webkitRTCPeerConnection === Native) window.webkitRTCPeerConnection = Wrapped;
  }

  function hookContributingSources() {
    const Receiver = window.RTCRtpReceiver;
    if (!Receiver || !Receiver.prototype ||
        typeof Receiver.prototype.getContributingSources !== "function") return;
    const native = Receiver.prototype.getContributingSources;
    nativeContributingSources = native;
    Receiver.prototype.getContributingSources = function getContributingSources() {
      const result = native.apply(this, arguments);
      try { lastSources.set(this, result); } catch (error) { /* ignore */ }
      return result;
    };
  }

  function hookFetch() {
    const native = window.fetch;
    if (typeof native !== "function") return;
    // This is a fetch interceptor, not a UI data-fetching component.
    window.fetch = function fetch(...args) {  // ui-craft-detect-ignore
      const pending = native.apply(this, args);
      try {
        pending.then((response) => {
          try {
            if (response && String(response.url).split("?")[0] === ROSTER_RPC_URL) {
              handleRosterResponse(response.clone()).catch((error) => noteError("roster", error));
            }
          } catch (error) {
            logError("roster", error);
          }
        }, () => {});
      } catch (error) { /* never interfere with Meet's request */ }
      return pending;
    };
  }

  function watchLongTasks() {
    if (typeof PerformanceObserver !== "function") return;
    const observer = new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        stats.longTasks += 1;
        stats.longTaskMs += entry.duration || 0;
      }
    });
    observer.observe({type: "longtask", buffered: true});
  }

  // --------------------------------------------------------------- install
  for (const [name, install] of [
    ["peer connection", hookPeerConnection],
    ["contributing sources", hookContributingSources],
    ["fetch", hookFetch],
    ["long tasks", watchLongTasks],
  ]) {
    try { install(); } catch (error) { logError("install " + name, error); }
  }

  let statsTicks = 0;
  setInterval(() => {
    try {
      pollWorkerStats();
      if (statsTicks % 2 === 0) pollInboundAudio();
      sendStats();
      statsTicks += 1;
      if (statsTicks % ATTRIBUTION_DEBUG_EVERY === 0) sendAttributionDebug();
    } catch (error) {
      logError("stats", error);
    }
  }, STATS_MS);

  Object.assign(api, {
    connect,
    socketState,
    bufferedAmount,
    pendingCount: () => queue.length,
    enableMedia,
    disableMedia,
    sendJson,
    sendStats,
    inMeetingCount,
    peakInMeetingCount,
    selfInWaitingRoom,
    selfStatus,
    forceScreenshot,
    // The bot's camera tile (virtual_devices.js), reached through this handle.
    tile: window.ollieTile || null,
    createWorker,
    startAudioCapture,
    startVideoCapture,
  });
  window.ollieRetryPendingVideoTracks = retryPendingVideoTracks;
  if (config.autoConnect) connect();
  api.ready = true;
  window.ollieCapture = api;
})();
