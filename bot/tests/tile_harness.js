// SPDX-License-Identifier: AGPL-3.0-only
//
// Runs the real ollie_tile.js and virtual_devices.js in node with a fake
// canvas, fake requestAnimationFrame and a fake captureStream, and reports
// what the tile did. Driven by test_tile.py.
//
// Usage: node tile_harness.js <payload dir> <scenario.json>
// Scenario: {"steps": [{"wait_ms": 0, "set": {...}, "tick": [seconds, counts]}]}
// Prints one JSON object: {frames, rest_frames, transition_frames, states,
//   track_frames, keepalive_frames, size, renders}.
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const payloadDir = process.argv[2];
const scenario = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

// ------------------------------------------------------------- fake canvas
let now = 0;
const frames = [];          // performance.now() of every onFrame
let trackFrames = 0;        // requestFrame() calls
let keepaliveFrames = 0;

function makeContext() {
  const noop = () => {};
  const ctx = {
    canvas: null,
    font: "",
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    lineJoin: "",
    lineCap: "",
    textAlign: "",
    textBaseline: "",
    globalAlpha: 1,
    imageSmoothingQuality: "",
    letterSpacing: "0px",
    beginPath: noop,
    closePath: noop,
    moveTo: noop,
    lineTo: noop,
    quadraticCurveTo: noop,
    arc: noop,
    rect: noop,
    roundRect: noop,
    fill: noop,
    stroke: noop,
    clip: noop,
    save: noop,
    restore: noop,
    translate: noop,
    scale: noop,
    setTransform: noop,
    fillRect: noop,
    clearRect: noop,
    fillText: noop,
    drawImage: noop,
    createLinearGradient: () => ({addColorStop: noop}),
    measureText: (text) => ({width: String(text).length * 8}),
  };
  return ctx;
}

function makeCanvas() {
  const canvas = {width: 0, height: 0};
  const ctx = makeContext();
  ctx.canvas = canvas;
  canvas.getContext = () => ctx;
  canvas.captureStream = () => ({
    getVideoTracks: () => [{
      kind: "video",
      readyState: "live",
      requestFrame: () => { trackFrames += 1; },
      clone() { return this; },
    }],
  });
  return canvas;
}

// --------------------------------------------------------------- fake DOM
const rafQueue = [];
globalThis.window = globalThis;
globalThis.performance = {now: () => now};
// The keep-alive compares Date.now(), so it follows the fake clock too.
const RealDate = Date;
globalThis.Date = class extends RealDate {
  static now() { return now; }
};
globalThis.requestAnimationFrame = (fn) => { rafQueue.push(fn); return rafQueue.length; };
globalThis.cancelAnimationFrame = () => {};
globalThis.setTimeout = (fn, ms) => {
  // The tile's hold timer returns to idle; run it when the scenario asks.
  (globalThis.__timers = globalThis.__timers || []).push({fn, at: now + (ms || 0)});
  return globalThis.__timers.length;
};
globalThis.clearTimeout = () => {};
// Intervals are scheduled on the fake clock so the 1 s redraw, the 2 s
// keep-alive and the 150 ms frame burst all fire at their real cadence.
let intervalSeq = 0;
const intervals = new Map();
globalThis.setInterval = (fn, ms) => {
  const id = ++intervalSeq;
  intervals.set(id, {fn, ms: ms || 0, next: now + (ms || 0)});
  return id;
};
globalThis.clearInterval = (id) => { intervals.delete(id); };
function fireIntervals() {
  for (const timer of intervals.values()) {
    while (timer.next <= now) {
      timer.next += timer.ms;
      timer.fn();
    }
  }
}
globalThis.Image = class {
  constructor() { this.complete = false; this.naturalWidth = 0; }
  set src(value) { this._src = value; }
  get src() { return this._src; }
};
globalThis.document = {
  createElement: (tag) => (tag === "canvas" ? makeCanvas() : {}),
};
Object.defineProperty(globalThis, "navigator", {
  value: {mediaDevices: {getUserMedia: async () => null}},
  configurable: true,
  writable: true,
});
globalThis.MediaStream = class {
  constructor(tracks) { this.tracks = tracks || []; }
  getVideoTracks() { return this.tracks.filter((t) => t.kind === "video"); }
  getAudioTracks() { return this.tracks.filter((t) => t.kind === "audio"); }
};
globalThis.AudioContext = class {
  createMediaStreamDestination() {
    return {stream: new globalThis.MediaStream([{kind: "audio", readyState: "live",
                                                clone() { return this; }}])};
  }
};

for (const file of ["ollie_tile.js", "virtual_devices.js"]) {
  vm.runInThisContext(fs.readFileSync(path.join(payloadDir, file), "utf8"), {filename: file});
}

// --------------------------------------------------------------- driving
function flushRaf(limit) {
  let ran = 0;
  while (rafQueue.length && ran < limit) {
    const fn = rafQueue.shift();
    fn(now);
    ran += 1;
  }
}

async function main() {
  const canvas = makeCanvas();
  const tile = window.createTile(canvas, {onFrame: () => frames.push(now)});
  const states = [];
  let restFrames = 0;
  let transitionFrames = 0;
  let transitionUntil = -1;

  for (const step of scenario.steps || []) {
    if (step.set) {
      states.push(tile.setState(step.set));
      transitionUntil = now + 400;
    }
    if (step.tick) tile.tick(step.tick[0], step.tick[1]);
    const wait = step.wait_ms || 0;
    const end = now + wait;
    let nextTick = now + 1000;
    while (now < end) {
      now += 16;
      // The bot ticks the meeting clock once a second.
      if (now >= nextTick) {
        nextTick += 1000;
        tile.tick(Math.floor(now / 1000), {bookmarks: 1, actions: 0});
      }
      const before = frames.length;
      flushRaf(1000);
      // The tile's 1 s interval redraws the clock at rest; the camera's
      // 150 ms interval pushes the post-change burst.
      fireIntervals();
      const produced = frames.length - before;
      if (now <= transitionUntil) transitionFrames += produced;
      else restFrames += produced;
    }
  }

  // The virtual camera: one getUserMedia call, then count requestFrame calls.
  const stream = await navigator.mediaDevices.getUserMedia({video: true, audio: true});
  const track = stream.getVideoTracks()[0];
  const before = trackFrames;
  window.ollieTile.setState({kind: "bookmark", time: "12:34", by: "Priya"});
  now += 16;
  flushRaf(1000);
  // The burst follows the draw on the 150 ms interval.
  now += 600;
  fireIntervals();
  const afterTransition = trackFrames - before;

  // At rest the camera pushes one draw a second plus its burst: about four
  // frames a second of identical content, never a continuous loop.
  const restTrackBefore = trackFrames;
  const restEnd = now + 10000;
  let nextTick = now + 1000;
  while (now < restEnd) {
    now += 16;
    if (now >= nextTick) {
      nextTick += 1000;
      window.ollieTile.tick(Math.floor(now / 1000), {bookmarks: 1, actions: 0});
    }
    flushRaf(1000);
    fireIntervals();
  }
  const restTrackFrames = trackFrames - restTrackBefore;

  // A quiet track is re-pushed by the keep-alive, never faster than 2 s.
  const keepaliveBefore = trackFrames;
  now += 2500;
  fireIntervals();
  const keepaliveFrames = trackFrames - keepaliveBefore;

  process.stdout.write(JSON.stringify({
    frames: frames.length,
    rest_frames: restFrames,
    rest_track_frames: restTrackFrames,
    transition_frames: transitionFrames,
    states,
    size: window.ollieTile.size,
    canvas: {width: canvas.width, height: canvas.height},
    content_hint: track ? track.contentHint : null,
    renders: window.ollieTile.renders(),
    track_frames_on_transition: afterTransition,
    keepalive_frames: keepaliveFrames,
    has_video_track: !!track,
    virtual_devices: !!window.ollieVirtualDevices,
  }));
  process.exit(0);
}

main().catch((error) => {
  process.stderr.write(String((error && error.stack) || error));
  process.exit(1);
});
