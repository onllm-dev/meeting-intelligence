// SPDX-License-Identifier: AGPL-3.0-only
//
// Runs the real page payload in node with fake WebRTC, fetch and WebSocket
// objects, feeds it roster RPC responses and collections messages built here,
// and prints what the page sent after each step. Driven by test_roster.py.
//
// Usage: node roster_harness.js <payload dir> < scenario.json
// A scenario is a list of steps:
//   {"rpc": [participant, ...]}
//   {"collections": [participant, ...], "outputs": [output, ...]}
// participant: {id, name, status, self, parent, host}  (all but id optional)
// output: {kind, stream, id, disabled}
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const payloadDir = process.argv[2];
const ROSTER_RPC_URL = "https://meet.google.com/$rpc/" +
  "google.rtc.meetings.v1.MeetingSpaceService/SyncMeetingSpaceCollections";

const sent = [];

class FakeSocket {
  constructor(url) {
    this.url = url;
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
    const bytes = new Uint8Array(data);
    const type = new DataView(bytes.buffer, bytes.byteOffset).getInt32(0, true);
    if (type === 1) sent.push(JSON.parse(Buffer.from(bytes.subarray(4)).toString("utf8")));
  }
}

class FakePeerConnection {
  constructor() { this.listeners = {}; }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  fire(type, event) {
    for (const fn of this.listeners[type] || []) fn(event);
  }
}
FakePeerConnection.prototype.createDataChannel = function createDataChannel(label) {
  return {label};
};

let rpcBody = "";
globalThis.window = globalThis;
globalThis.location = {hostname: "localhost", origin: "http://localhost", href: "http://localhost/"};
globalThis.WebSocket = FakeSocket;
globalThis.RTCPeerConnection = FakePeerConnection;
globalThis.fetch = async (url) => ({
  url,
  clone: () => ({text: async () => rpcBody}),
});
globalThis.ollieConfig = {websocketUrl: "ws://127.0.0.1:1/ws", autoConnect: true};

for (const file of ["js_libs/protobufjs/7.4.0/protobuf.min.js",
                    "js_libs/pako/2.1.0/pako.min.js", "meet_capture.js"]) {
  vm.runInThisContext(fs.readFileSync(path.join(payloadDir, file), "utf8"), {filename: file});
}
const protobuf = globalThis.protobuf;
const pako = globalThis.pako;

// ------------------------------------------------------------ encoding
function message(build) {
  const writer = protobuf.Writer.create();
  build(writer);
  return writer.finish();
}
const tag = (field, wire) => (field << 3) | wire;
function putString(w, field, value) { if (value) w.uint32(tag(field, 2)).string(String(value)); }
function putVarint(w, field, value) { if (value) w.uint32(tag(field, 0)).uint64(value); }
function putMessage(w, field, bytes) { w.uint32(tag(field, 2)).bytes(bytes); }

function participant(p) {
  return message((w) => {
    putString(w, 1, p.id);
    putString(w, 2, p.name);
    putVarint(w, 4, p.status);
    if (p.self) putString(w, 7, "self");
    putString(w, 21, p.parent);
    putString(w, 29, p.name);
    putVarint(w, 34, p.host ? 1 : 0);
  });
}

function rpcResponse(list) {
  const inner = message((w) => { for (const p of list) putMessage(w, 2, participant(p)); });
  const middle = message((w) => putMessage(w, 2, inner));
  const top = message((w) => putMessage(w, 2, middle));
  return Buffer.from(top).toString("base64");
}

function collectionsMessage(list, outputs) {
  const container = message((w) => {
    if (outputs && outputs.length) {
      putMessage(w, 3, message((o) => {
        for (const out of outputs) {
          putMessage(o, 2, message((e) => {
            putVarint(e, 2, out.kind);
            putString(e, 4, out.stream);
            putString(e, 6, out.id);
            putMessage(e, 10, message((s) => putVarint(s, 1, out.disabled ? 1 : 0)));
          }));
        }
      }));
    }
    if (list && list.length) {
      const wrapper = message((l) => {
        putMessage(l, 1, message((info) => putVarint(info, 1, 1)));
        for (const p of list) putMessage(l, 2, participant(p));
      });
      putMessage(w, 13, message((m) => putMessage(m, 1, wrapper)));
    }
  });
  const body = message((w) => putMessage(w, 2, container));
  return pako.deflate(message((w) => putMessage(w, 1, body)));
}

// ------------------------------------------------------------- driving
const settle = () => new Promise((resolve) => setTimeout(resolve, 20));

async function main() {
  const steps = JSON.parse(fs.readFileSync(0, "utf8"));
  const capture = window.ollieCapture;
  const pc = new window.RTCPeerConnection();
  const channel = {label: "collections", listeners: [],
                   addEventListener(type, fn) { if (type === "message") this.listeners.push(fn); }};
  pc.fire("datachannel", {channel});
  await settle();
  const results = [];
  for (const step of steps) {
    sent.length = 0;
    if (step.rpc) {
      rpcBody = rpcResponse(step.rpc);
      await window.fetch(ROSTER_RPC_URL);
    }
    if (step.collections || step.outputs) {
      const data = collectionsMessage(step.collections, step.outputs);
      for (const fn of channel.listeners) fn({data: data.buffer});
    }
    await settle();
    results.push({
      sent: sent.filter((m) => !["CaptureHello", "CaptureStats", "DataChannelCreate"].includes(m.type)),
      count: capture.inMeetingCount(),
      peak: capture.peakInMeetingCount(),
      waiting: capture.selfInWaitingRoom(),
    });
  }
  process.stdout.write(JSON.stringify(results));
  process.exit(0);
}

main().catch((error) => {
  process.stderr.write(String(error && error.stack || error));
  process.exit(1);
});
