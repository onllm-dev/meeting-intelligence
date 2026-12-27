/*
 * Local WebRTC loopback for the Ollie capture selftest.
 *
 * Four sender/receiver pairs run in this page: two audio slots and two video
 * slots. Each audio slot is shared by three synthetic participants whose
 * active speaker switches on a fixed timeline, which exercises the payload's
 * per-batch attribution (no caching). The received tracks are handed to the
 * exact payload functions the Meet bot uses (ollieCapture.startAudioCapture
 * and ollieCapture.startVideoCapture), so batching, the audio Worker,
 * OffscreenCanvas JPEG encoding, change detection, and the binary websocket
 * protocol are all exercised. The Python side runs the same MeetingStore
 * writers.
 */
(() => {
  "use strict";

  const params = new URLSearchParams(location.search);
  const runId = params.get("run_id") || "selftest";
  const durationMs = parseInt(params.get("duration_ms") || "180000", 10);
  const preview = document.getElementById("preview");
  const previewCtx = preview.getContext("2d", {alpha: false});
  const statusEl = document.getElementById("status");

  // Two shared audio slots, three participants each, switching every 4 s.
  const schedule = {
    epoch_ms: Date.now(),
    period_ms: 4000,
    slots: {
      slot1: ["selftest-a", "selftest-b", "selftest-c"],
      slot2: ["selftest-d", "selftest-e", "selftest-f"]
    }
  };
  const trackToSlot = {};

  function activeFor(slot, wallMs) {
    const participants = schedule.slots[slot] || [];
    if (!participants.length) return null;
    const index = Math.floor((wallMs - schedule.epoch_ms) / schedule.period_ms);
    return participants[((index % participants.length) + participants.length)
                         % participants.length];
  }

  // The payload consults this only when no Meet contributing source resolves.
  // It returns the ground-truth speaker for the slot at the batch time.
  window.__ollieAttributionProbe = (trackId, wallMs) => {
    const slot = trackToSlot[trackId];
    if (!slot) return null;
    const participantId = activeFor(slot, wallMs);
    if (!participantId) return null;
    return {participantId: participantId, audioLevel: 0.5};
  };

  const stats = {
    ontrackAudio: 0,
    ontrackVideo: 0,
    draws: 0,
    audioCtxState: "none",
    pairs: {},
    errors: [],
    phase: "startup",
    remote: {},
    staticShare: false,
    smallTextChanges: []
  };
  const pairs = [];
  let audioContext = null;

  function log(text) {
    statusEl.textContent = String(text);
  }

  function send(obj) {
    const capture = window.ollieCapture;
    if (!capture || capture.socketState() !== WebSocket.OPEN) return;
    capture.sendJson(obj);
  }

  function record(where, error) {
    const text = where + ": " + String((error && error.stack) || error);
    stats.errors.push(text);
    send({type: "SelftestError", run_id: runId, where, error: text});
    log(text);
  }

  async function waitForPayload() {
    const deadline = performance.now() + 20000;
    while (performance.now() < deadline) {
      const capture = window.ollieCapture;
      if (capture && capture.ready && capture.socketState() === WebSocket.OPEN) {
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    throw new Error("payload or websocket not ready");
  }

  // ---------------------------------------------------------------- synthetic
  function makeSlotSource(slotName) {
    const dest = audioContext.createMediaStreamDestination();
    const participants = schedule.slots[slotName];
    const gains = new Map();
    let frequency = 180;
    for (const participantId of participants) {
      const oscillator = audioContext.createOscillator();
      oscillator.type = "sine";
      oscillator.frequency.value = frequency;
      frequency += 73;
      const gain = audioContext.createGain();
      gain.gain.value = 0.015;
      oscillator.connect(gain).connect(dest);
      oscillator.start();
      gains.set(participantId, gain);
    }

    setInterval(() => {
      const now = Date.now();
      const active = activeFor(slotName, now);
      for (const [participantId, gain] of gains) {
        const target = participantId === active ? 0.5 : 0.015;
        gain.gain.setTargetAtTime(target, audioContext.currentTime, 0.02);
      }
    }, 50);
    return dest;
  }

  function drawStaticBase() {
    const w = preview.width;
    const h = preview.height;
    const gradient = previewCtx.createLinearGradient(0, 0, w, h);
    gradient.addColorStop(0, "rgb(24,40,66)");
    gradient.addColorStop(1, "rgb(60,110,150)");
    previewCtx.fillStyle = gradient;
    previewCtx.fillRect(0, 0, w, h);
    previewCtx.fillStyle = "rgba(0,0,0,0.55)";
    previewCtx.fillRect(0, h - 150, w, 150);
    previewCtx.fillStyle = "#fff";
    previewCtx.font = "bold 72px monospace";
    previewCtx.fillText("Ollie static screenshare", 60, h - 60);
    previewCtx.fillStyle = "rgba(255,255,255,0.25)";
    previewCtx.fillRect(80, 80, w - 160, h - 280);
  }

  let smallTextCounter = 0;
  function drawSmallText(recordChange) {
    // One small text region (about 1% of the 1080p frame). Everything else
    // stays pixel-identical, so a change here is a small-text-only edit. The
    // background alternates so the change survives thumbnail downscaling.
    previewCtx.fillStyle = (smallTextCounter % 2 === 0)
      ? "rgba(20,20,20,0.85)" : "rgba(70,70,70,0.95)";
    previewCtx.fillRect(100, 100, 320, 70);
    previewCtx.fillStyle = "#ffd166";
    previewCtx.font = "bold 40px monospace";
    previewCtx.fillText("note " + smallTextCounter, 120, 150);
    if (recordChange) {
      const entry = {type: "SelftestSmallText", run_id: runId,
                     wall_ms: Date.now(), counter: smallTextCounter};
      stats.smallTextChanges.push(entry);
      send(entry);
    }
    smallTextCounter += 1;
  }

  function heavyFrame(tick) {
    const w = preview.width;
    const h = preview.height;
    const now = performance.now();
    const gradient = previewCtx.createLinearGradient(0, 0, w, h);
    gradient.addColorStop(0, "hsl(" + ((tick * 37) % 360) + ",70%,22%)");
    gradient.addColorStop(1, "hsl(" + ((tick * 91 + 120) % 360) + ",70%,48%)");
    previewCtx.fillStyle = gradient;
    previewCtx.fillRect(0, 0, w, h);

    // Seeded pseudo-random heavy content changes once per second.
    let seed = (tick * 2654435761) >>> 0;
    function random() {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 4294967296;
    }
    for (let i = 0; i < 260; i++) {
      const x = random() * w;
      const y = random() * h;
      const rw = 20 + random() * 260;
      const rh = 12 + random() * 140;
      previewCtx.fillStyle = "rgba(" + Math.floor(random() * 255) + "," +
        Math.floor(random() * 255) + "," + Math.floor(random() * 255) + ",0.55)";
      previewCtx.fillRect(x, y, rw, rh);
    }
    previewCtx.fillStyle = "rgba(0,0,0,0.55)";
    previewCtx.fillRect(0, h - 150, w, 150);
    previewCtx.fillStyle = "#fff";
    previewCtx.font = "bold 96px monospace";
    previewCtx.fillText("Ollie screenshare " + tick + "  " +
                        new Date().toISOString().slice(11, 19), 60, h - 60);
    // A small element moves every 200 ms so the source keeps producing frames
    // between the once-per-second full redraws.
    previewCtx.fillStyle = "#ffd166";
    previewCtx.fillRect(40 + (now / 20) % (w - 120), 40, 120, 40);
    stats.draws += 1;
  }

  function makeVideoTrack() {
    let tick = 0;
    heavyFrame(tick);
    const track = preview.captureStream(5).getVideoTracks()[0];
    const heavyTimer = setInterval(() => {
      if (stats.staticShare) return;
      tick += 1;
      heavyFrame(tick);
    }, 1000);
    const motionTimer = setInterval(() => {
      if (stats.staticShare) return;
      // Small motion only; full content changes once per second.
      const now = performance.now();
      previewCtx.fillStyle = "rgba(20,20,20,0.7)";
      previewCtx.fillRect(0, 0, 700, 90);
      previewCtx.fillStyle = "#fff";
      previewCtx.font = "bold 48px monospace";
      previewCtx.fillText(stats.phase + " " + (now / 1000).toFixed(1) + "s", 40, 62);
      previewCtx.fillStyle = "#06d6a0";
      previewCtx.fillRect(40 + (now / 12) % (preview.width - 200), 100, 160, 30);
    }, 200);

    // Python switches to a static share near the end of the run. Everything is
    // frozen except a small text label that changes every 3 s, which is the
    // small-text change detection test.
    window.__ollieStartStaticShare = () => {
      if (stats.staticShare) return;
      stats.staticShare = true;
      clearInterval(heavyTimer);
      clearInterval(motionTimer);
      drawStaticBase();
      drawSmallText(false);
      setTimeout(() => {
        drawSmallText(true);
        setInterval(() => { drawSmallText(true); }, 3000);
      }, 2000);
    };
    return track;
  }

  // ------------------------------------------------------------------ webrtc
  function waitForIce(pc) {
    if (pc.iceGatheringState === "complete") return Promise.resolve();
    return new Promise((resolve) => {
      const timer = setTimeout(resolve, 5000);
      const done = () => {
        if (pc.iceGatheringState === "complete") {
          clearTimeout(timer);
          pc.removeEventListener("icegatheringstatechange", done);
          resolve();
        }
      };
      pc.addEventListener("icegatheringstatechange", done);
    });
  }

  async function connectPair(name, kind, track, stream, onRemoteTrack) {
    const sender = new RTCPeerConnection();
    const receiver = new RTCPeerConnection();
    const pair = {name, kind, sender, receiver, state: "new"};
    pairs.push(pair);
    stats.pairs[name] = pair;

    sender.addEventListener("connectionstatechange", () => {
      pair.state = sender.connectionState;
      stats.pairs[name] = {state: pair.state};
    });
    sender.addEventListener("icecandidate", (event) => {
      if (event.candidate) receiver.addIceCandidate(event.candidate).catch(() => {});
    });
    receiver.addEventListener("icecandidate", (event) => {
      if (event.candidate) sender.addIceCandidate(event.candidate).catch(() => {});
    });
    receiver.addEventListener("track", (event) => onRemoteTrack(event));

    sender.addTrack(track, stream);
    const offer = await sender.createOffer();
    await sender.setLocalDescription(offer);
    await waitForIce(sender);
    await receiver.setRemoteDescription(sender.localDescription);
    const answer = await receiver.createAnswer();
    await receiver.setLocalDescription(answer);
    await waitForIce(receiver);
    await sender.setRemoteDescription(receiver.localDescription);
    return pair;
  }

  function attachSink(track, name) {
    try {
      const sink = document.createElement("audio");
      sink.autoplay = true;
      sink.muted = false;
      sink.volume = 0;
      sink.srcObject = new MediaStream([track]);
      document.body.appendChild(sink);
      sink.play().catch(() => {});
      stats.remote[name] = "sink-attached";
    } catch (error) {
      record("audio-sink", error);
    }
  }

  // ------------------------------------------------------------------ telemetry
  async function collectRtp() {
    const out = {};
    for (const pair of pairs) {
      try {
        const report = await pair.sender.getStats();
        report.forEach((entry) => {
          if (entry.type === "outbound-rtp") {
            out[pair.name + ":out:" + entry.kind] = {
              packets: entry.packetsSent || 0,
              bytes: entry.bytesSent || 0,
              frames: entry.framesEncoded || 0
            };
          }
        });
        const inbound = await pair.receiver.getStats();
        inbound.forEach((entry) => {
          if (entry.type === "inbound-rtp") {
            out[pair.name + ":in:" + entry.kind] = {
              packets: entry.packetsReceived || 0,
              bytes: entry.bytesReceived || 0,
              frames: entry.framesDecoded || 0
            };
          }
        });
      } catch (error) {
        stats.errors.push("stats " + pair.name + ": " + String(error));
      }
    }
    return out;
  }

  async function publishState() {
    const rtp = await collectRtp();
    send({
      type: "SelftestState",
      run_id: runId,
      wall_ms: Date.now(),
      perf_ms: performance.now(),
      phase: stats.phase,
      audio_ctx: stats.audioCtxState,
      draws: stats.draws,
      static_share: stats.staticShare,
      ontrack_audio: stats.ontrackAudio,
      ontrack_video: stats.ontrackVideo,
      pairs: Object.fromEntries(pairs.map((p) => [p.name, p.state])),
      rtp,
      remote_audio: stats.remote,
      visibility: document.visibilityState,
      hidden: document.hidden,
      has_focus: document.hasFocus(),
      errors: stats.errors.slice(-10)
    });
  }

  // ---------------------------------------------------------------------- boot
  async function start() {
    try {
      await waitForPayload();
      audioContext = new AudioContext({sampleRate: 48000});
      await audioContext.resume();
      stats.audioCtxState = audioContext.state;

      // No frames may be dropped because the flag was still false when the
      // first remote track arrived.
      window.ollieCapture.mediaEnabled = true;

      const slot1 = makeSlotSource("slot1");
      const slot2 = makeSlotSource("slot2");
      const a1 = slot1.stream.getAudioTracks()[0];
      const a2 = slot2.stream.getAudioTracks()[0];
      const video = makeVideoTrack();

      await connectPair("slot1", "audio", a1, slot1.stream, (event) => {
        stats.ontrackAudio += 1;
        trackToSlot[event.track.id] = "slot1";
        attachSink(event.track, "slot1");
        window.ollieCapture.startAudioCapture({
          track: event.track,
          receiver: event.receiver
        }).catch((error) => record("start-audio-slot1", error));
      });
      await connectPair("slot2", "audio", a2, slot2.stream, (event) => {
        stats.ontrackAudio += 1;
        trackToSlot[event.track.id] = "slot2";
        attachSink(event.track, "slot2");
        window.ollieCapture.startAudioCapture({
          track: event.track,
          receiver: event.receiver
        }).catch((error) => record("start-audio-slot2", error));
      });
      await connectPair("share", "video", video, new MediaStream([video]), (event) => {
        stats.ontrackVideo += 1;
        window.ollieCapture.startVideoCapture({
          track: event.track,
          participantId: "selftest-share",
          isScreenShare: true,
          sourceConfig: {
            maxWidth: 1920,
            maxHeight: 1080,
            fps: 1,
            jpegQuality: 80
          }
        }).catch((error) => record("start-video", error));
      });

      send({
        type: "SelftestHello",
        run_id: runId,
        wall_ms: Date.now(),
        attribution_epoch_ms: schedule.epoch_ms,
        attribution_period_ms: schedule.period_ms,
        attribution_slots: schedule.slots,
        track_to_slot: trackToSlot,
        ua: navigator.userAgent,
        webdriver: navigator.webdriver,
        secure: window.isSecureContext,
        mstp: typeof MediaStreamTrackProcessor,
        worker: typeof Worker,
        offscreen: typeof OffscreenCanvas,
        audio_ctx: stats.audioCtxState
      });

      setInterval(() => {
        publishState().catch((error) => record("state", error));
      }, 1000);
      publishState().catch(() => {});

      setTimeout(() => {
        send({
          type: "SelftestDone",
          run_id: runId,
          wall_ms: Date.now(),
          elapsed_ms: performance.now(),
          draws: stats.draws
        });
      }, durationMs);
      log("running " + (durationMs / 1000).toFixed(0) + "s");
    } catch (error) {
      record("start", error);
    }
  }

  window.__ollieSetPhase = (phase) => {
    stats.phase = String(phase);
    send({type: "SelftestPhase", run_id: runId, wall_ms: Date.now(), phase: stats.phase});
  };

  start();
})();
