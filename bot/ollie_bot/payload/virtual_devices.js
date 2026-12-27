// SPDX-License-Identifier: AGPL-3.0-only
//
// Virtual camera and microphone for the Ollie guest.
//
// Meet's pre-join page asks for a camera and a microphone, and a guest that
// reports no devices at all looks automated. getUserMedia is answered with a
// 1280x720 canvas video track driven by the Ollie tile (ollie_tile.js,
// injected before this file) and a silent audio track, and the real devices
// are never opened. Every call returns clones, so Meet stopping a track never
// ends the source.
//
// Frames are produced only when the tile draws: captureStream(0) plus
// requestFrame() in the tile's onFrame, so about one frame a second at rest
// and about twelve per transition. A track that never produces a frame can be
// stalled by Meet or WebRTC, so a keep-alive re-pushes the last frame at most
// every KEEPALIVE_MS (2 s), never faster.
//
// A single frame every second or two leaves the encoder stuck at keyframe
// quality, which is what made the tile look soft in a live call. Each change
// therefore pushes a short burst of the same frame (BURST_FRAMES at
// BURST_MS apart) so the encoder can refine it, and the track is marked
// contentHint 'detail' so WebRTC spends bitrate on sharpness rather than
// motion. At rest that is about four frames a second of identical content.
//
// window.ollieTile is the state API the chat command handler drives:
// setState({kind, ...}) for a command, tick(elapsedSeconds, {bookmarks,
// actions}) for the meeting clock and running counts.
(() => {
  "use strict";
  const TILE = {width: 1280, height: 720};
  const KEEPALIVE_MS = 2000;
  const BURST_FRAMES = 4;
  const BURST_MS = 150;
  if (window.ollieVirtualDevices) return;

  let videoSource = null;
  let audioSource = null;
  let audioContext = null;
  let tile = null;
  let canvas = null;
  let track = null;
  let lastFrameAt = 0;
  let keepAliveTimer = 0;
  let burstTimer = 0;
  let burstLeft = 0;
  let frameCount = 0;

  function pushFrame() {
    lastFrameAt = Date.now();
    if (track && track.readyState === "live" && typeof track.requestFrame === "function") {
      try { track.requestFrame(); frameCount += 1; } catch (error) { /* a stopped track is fine */ }
    }
  }

  // One draw, then a short burst of the same frame so the encoder converges.
  // A new draw restarts the burst rather than stacking timers.
  function pushBurst() {
    pushFrame();
    burstLeft = BURST_FRAMES - 1;
    if (burstTimer) return;
    burstTimer = setInterval(() => {
      if (burstLeft <= 0 || !track || track.readyState !== "live") {
        clearInterval(burstTimer);
        burstTimer = 0;
        burstLeft = 0;
        return;
      }
      burstLeft -= 1;
      pushFrame();
    }, BURST_MS);
  }

  // The tile draws on change and once a second at rest. Each draw pushes a
  // burst; the keep-alive covers a stream that went quiet for too long.
  function ensureTile() {
    if (tile) return tile;
    canvas = document.createElement("canvas");
    canvas.width = TILE.width;
    canvas.height = TILE.height;
    const create = window.createTile;
    if (typeof create !== "function") return null;
    tile = create(canvas, {onFrame: pushBurst});
    return tile;
  }

  function sourceVideoTrack() {
    if (videoSource && videoSource.readyState === "live") return videoSource;
    const created = ensureTile();
    if (!created) return null;
    const stream = canvas.captureStream(0);
    track = stream.getVideoTracks()[0];
    // Screen-content hint: preserve resolution and sharpness over frame rate.
    try { track.contentHint = "detail"; } catch (error) { /* older Chrome */ }
    videoSource = track;
    // A frame is pushed by the tile; this only keeps a quiet track alive.
    keepAliveTimer = setInterval(() => {
      if (!videoSource || videoSource.readyState !== "live") {
        clearInterval(keepAliveTimer);
        keepAliveTimer = 0;
        return;
      }
      if (Date.now() - lastFrameAt >= KEEPALIVE_MS) pushFrame();
    }, KEEPALIVE_MS);
    return videoSource;
  }

  function sourceAudioTrack() {
    if (audioSource && audioSource.readyState === "live") return audioSource;
    // Created on first use, never at install, and never routed to the
    // speakers: nothing is connected to the destination, so it is silent.
    if (!audioContext) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      audioContext = new Ctx();
    }
    audioSource = audioContext.createMediaStreamDestination().stream.getAudioTracks()[0];
    return audioSource;
  }

  function wants(constraints, kind) {
    return !!(constraints && constraints[kind]);
  }

  async function getUserMedia(constraints) {
    const video = wants(constraints, "video");
    const audio = wants(constraints, "audio");
    if (!video && !audio) return originalGetUserMedia(constraints);
    const tracks = [];
    if (video) {
      const source = sourceVideoTrack();
      if (source) tracks.push(source.clone());
    }
    if (audio) tracks.push(sourceAudioTrack().clone());
    return new MediaStream(tracks);
  }

  const originalGetUserMedia = navigator.mediaDevices &&
    typeof navigator.mediaDevices.getUserMedia === "function"
    ? navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices) : null;

  // The state API exists even when getUserMedia cannot be replaced, so the
  // chat handler and the selftest can always drive the tile.
  window.ollieTile = {
    size: Object.assign({}, TILE),
    setState: (state) => {
      const created = ensureTile();
      return created ? created.setState(state) : null;
    },
    tick: (elapsedSeconds, counts) => {
      const created = ensureTile();
      if (created) created.tick(elapsedSeconds, counts);
    },
    state: () => (tile ? tile.state() : null),
    isRunning: () => !!(tile && tile.isRunning()),
    renders: () => (tile && tile.renders ? tile.renders() : 0),
  };

  // Ask the sender to keep resolution when bandwidth is tight. This only
  // touches the sender's own parameters, never the SDP, so Meet's negotiation
  // is untouched; a browser that rejects it is ignored.
  function preferResolution(pc) {
    if (!pc || typeof pc.getSenders !== "function") return;
    let senders = [];
    try { senders = pc.getSenders(); } catch (error) { return; }
    for (const sender of senders) {
      if (!sender.track || sender.track.kind !== "video") continue;
      if (typeof sender.getParameters !== "function" ||
          typeof sender.setParameters !== "function") continue;
      try {
        const params = sender.getParameters();
        if (!params.encodings || !params.encodings.length) continue;
        params.degradationPreference = "maintain-resolution";
        const result = sender.setParameters(params);
        if (result && typeof result.catch === "function") result.catch(() => {});
      } catch (error) { /* not supported here; the contentHint still applies */ }
    }
  }

  // Meet builds its peer connections after this file runs, so wrap the
  // constructor and apply the preference once the local track is attached.
  function hookPeerConnection() {
    const Native = window.RTCPeerConnection;
    if (typeof Native !== "function" || Native.__ollieResolution) return;
    const Wrapped = function RTCPeerConnection(...args) {
      if (!new.target) return Native(...args);
      const pc = Reflect.construct(Native, args, new.target === Wrapped ? Native : new.target);
      const apply = () => { try { preferResolution(pc); } catch (error) { /* ignore */ } };
      try {
        pc.addEventListener("track", apply);
        pc.addEventListener("negotiationneeded", apply);
        // Encodings only exist once the offer is set, so retry there too.
        pc.addEventListener("signalingstatechange", apply);
      } catch (error) { /* ignore */ }
      return pc;
    };
    Wrapped.prototype = Native.prototype;
    Object.setPrototypeOf(Wrapped, Native);
    Wrapped.__ollieResolution = true;
    try {
      Object.defineProperty(Native.prototype, "constructor", {
        value: Wrapped, writable: true, configurable: true, enumerable: false});
    } catch (error) { /* keep the native constructor link */ }
    window.RTCPeerConnection = Wrapped;
    if (window.webkitRTCPeerConnection === Native) window.webkitRTCPeerConnection = Wrapped;
  }

  try {
    if (!originalGetUserMedia) return;
    navigator.mediaDevices.getUserMedia = getUserMedia;
    hookPeerConnection();
    window.ollieVirtualDevices = {
      getUserMedia,
      videoTrack: () => sourceVideoTrack(),
      audioTrack: () => sourceAudioTrack(),
      canvas: () => canvas,
      frames: () => frameCount,
    };
  } catch (error) {
    try { console.warn("[ollie] virtual devices not installed: " + error); } catch (e) { /* ignore */ }
  }
})();
