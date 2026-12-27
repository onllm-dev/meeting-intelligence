// SPDX-License-Identifier: AGPL-3.0-only
//
// Runs the real page payload in node, hands it one remote stereo audio track
// whose AudioData frames carry a 440 Hz sine, and prints the binary audio
// frames the page sent (base64) and the CaptureStats track report. With no
// Worker in node the capture takes the main-thread path, which shares the
// batcher with the Worker. Driven by test_audio_path.py.
//
// Usage: node audio_harness.js <payload dir>
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const payloadDir = process.argv[2];
const RATE = 48000;
const FRAMES = 480;
const CHUNKS = 45;  // three full 150 ms batches
const AMPLITUDE = 0.5;

const binary = [];
const json = [];

class FakeSocket {
  constructor() {
    this.readyState = 0;
    this.bufferedAmount = 0;
    this.listeners = {};
    setTimeout(() => {
      this.readyState = 1;
      for (const fn of this.listeners.open || []) fn({});
    }, 0);
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  send(data) {
    const bytes = Buffer.from(new Uint8Array(data));
    if (bytes.readInt32LE(0) === 1) json.push(JSON.parse(bytes.subarray(4).toString("utf8")));
    else binary.push(bytes.toString("base64"));
  }
}

// Planar f32 like Chrome's WebRTC output; copyTo honours planeIndex.
class FakeAudioData {
  constructor(index) {
    this.format = "f32-planar";
    this.sampleRate = RATE;
    this.numberOfFrames = FRAMES;
    this.numberOfChannels = 2;
    this.timestamp = (index * FRAMES * 1e6) / RATE;
    this.planes = [new Float32Array(FRAMES), new Float32Array(FRAMES)];
    for (let i = 0; i < FRAMES; i++) {
      const value = AMPLITUDE * Math.sin((2 * Math.PI * 440 * (index * FRAMES + i)) / RATE);
      this.planes[0][i] = value;
      this.planes[1][i] = value;
    }
  }
  copyTo(dest, options) {
    if (options.format !== "f32-planar") throw new Error("unsupported format " + options.format);
    dest.set(this.planes[options.planeIndex]);
  }
  close() {}
}

// After the last chunk the reader waits like a live track, so the capture is
// still listed when the stats are taken.
class FakeProcessor {
  constructor({track}) {
    let index = 0;
    this.readable = {
      getReader: () => ({
        read: async () => (index < track.chunks
          ? {done: false, value: new FakeAudioData(index++)}
          : new Promise(() => {})),  // a live track: no more frames yet
        cancel: async () => {},
      }),
    };
  }
}

const localTrack = {id: "local-mic", kind: "audio", enabled: true};

class FakePeerConnection {
  constructor() { this.listeners = {}; this.signalingState = "stable"; }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  fire(type, event) {
    for (const fn of this.listeners[type] || []) fn(event);
  }
  getSenders() { return [{track: localTrack}]; }
}
FakePeerConnection.prototype.createDataChannel = function createDataChannel(label) {
  return {label};
};

globalThis.window = globalThis;
globalThis.location = {hostname: "localhost", origin: "http://localhost", href: "http://localhost/"};
globalThis.document = {visibilityState: "visible", hidden: false};
globalThis.WebSocket = FakeSocket;
globalThis.RTCPeerConnection = FakePeerConnection;
globalThis.MediaStreamTrackProcessor = FakeProcessor;
globalThis.ollieConfig = {websocketUrl: "ws://127.0.0.1:1/ws", autoConnect: true,
                          captureAudio: true, audioBatchMs: 150};

vm.runInThisContext(fs.readFileSync(path.join(payloadDir, "meet_capture.js"), "utf8"),
                    {filename: "meet_capture.js"});

const settle = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const capture = window.ollieCapture;
  await settle(10);
  await capture.enableMedia();
  const pc = new window.RTCPeerConnection();
  const track = {id: "remote-audio-1", kind: "audio", readyState: "live", muted: false,
                 enabled: true, chunks: CHUNKS, addEventListener() {}};
  const receiver = {getContributingSources: () => [], getStats: async () => new Map()};
  pc.fire("track", {track, receiver, streams: []});
  await settle(100);
  json.length = 0;
  capture.sendStats();
  const stats = json.find((m) => m.type === "CaptureStats");
  process.stdout.write(JSON.stringify({frames: binary, tracks: stats && stats.tracks,
                                       errors: stats && stats.errors}),
                       () => process.exit(0));
}

main().catch((error) => {
  process.stderr.write(String(error && error.stack || error));
  process.exit(1);
});
