# Ollie

Ollie is a lean Google Meet capture bot. Its primary runtime is a small Linux
container on OrbStack (Debian bookworm arm64, Xvfb, Chromium 134.0.6998.88).
It joins a Meet from a pasted link
as an anonymous guest, and writes per-track audio, screenshare frames, events,
and Meet captions. ASR, frame selection, and notes are deliberately left to a
later pipeline.

A plain `./ollie join <url>` now uses the guest configuration that got past
Google's risk check: a persistent profile, a warm-up only when the profile has
no recent Google cookies, host timezone and en-US locale, humanized X11 input,
and a 2.5 s dwell with pointer movement before Ask to join. See "Guest join:
root cause and defaults" below.

Native macOS still works with `--native` and is kept as a debug fallback. The
container removes the macOS-specific problems: focus stealing, keychain and
permission prompts, and a page reporting `document.hidden=true`.

## What it captures

- Audio per Meet capture track (a shared audio slot) at 16 kHz mono, 16-bit
  PCM, crash-safe WAV chunks, plus an attribution sidecar that names the active
  speaker for every 150 ms batch.
- Screenshare frames as JPEG, about 1 fps, up to 1080p, only when a perceptual
  change is detected, with a forced keyframe every 20 s. The first frame of a
  new share is always encoded: it bypasses both the rate gate and the change
  test, so Ollie adds no delay to the sender's first keyframe.
- Participant join/leave, speech start/stop, screenshare start/stop, and Meet
  captions.
- Capture health every 10 s in `events.jsonl`, including page visibility.

## Guest join: root cause and defaults

Every earlier guest attempt was rejected about 2 s after Ask to join with a page
that says:

```
You can't join this video call
Your meeting is safe
No one can join a meeting unless invited or admitted by the host
Returning to home screen in 60 seconds
```

That is Google's guest risk check, not a host denial. It fired with Attendee's
browser and flags, a new meeting link, and real X11 input, and it got worse
when Ask to join was clicked repeatedly. A real denial uses different text
("Someone in the call denied your request to join") and is terminal.

The configuration that was admitted changed several things at once, so the
causal split is unproven. What changed, and why each is plausible:

- **Chromium 134.0.6998.88**, not Chrome for Testing 156. This is the Debian
  bookworm-security build, installed from a checksum-pinned snapshot. The
  container image builds this from scratch.
- **Warm-up.** A profile without recent Google cookies visits
  `https://www.google.com/` and waits 6 to 10 s before the meeting. That sets
  the ordinary consent and NID cookies (`AEC`, `SEARCH_SAMESITE`,
  `__Secure-ENID`) a person following a link would already have. With the
  persistent profile the visit is skipped on later joins, and again after a
  warm-up recorded less than seven days ago. Default on.
- **Host timezone and en-US locale.** `TZ` is the host IANA zone and the image
  ships a generated `en_US.UTF-8` locale, so Chrome does not report UTC/C.
- **Humanized input.** The guest name, media toggles, and Ask to join use real
  X11 XTEST events, not Selenium/CDP synthetic events, with human-like
  pointer paths. This is the reason for xdotool, xclip, and python-xlib in the
  image.
- **Dwell.** After the form is filled, the bot moves the pointer and waits
  2.5 s (plus 0 to 2 s jitter) before clicking Ask to join. Default 2.5 s.
- **No retry storm.** One retry at most, after 90 s and a fresh warm-up. See
  the retry policy below.

`./ollie join <url>` alone now uses all of these. The old
`OLLIE_BLOCK_RETRIES`, `OLLIE_WARMUP`, and `OLLIE_JOIN_DWELL` env plumbing is
gone; overrides are CLI flags.

### Retry policy

- A risk block right after Ask to join is recorded as `google_block` and, on
  the first hit, `blocked_by_google_guest_check`. The bot waits 90 s, visits
  google.com again on the same profile, reloads the meeting, and clicks join
  once more.
- If the second attempt is blocked, the run exits with
  `blocked_by_google_guest_check` (exit 1). The detail says Google rejected
  the guest join, so wait and retry later or ask the host to check meeting
  access. It does not keep clicking.
- Defaults: `--block-retries 1`, `--block-backoff 90`, `--join-dwell 2.5`.
  `--block-retries 0` fails on the first block. Larger values exist for an
  experiment, not for production.

### "Not started" versus "blocked"

After the Ask to join click, a personal-Gmail Meet shows the same "You can't
join this video call / Your meeting is safe" page both when no host has
started the meeting and when Google's risk check rejects the guest. The page
carries no extra no-host wording, so **the two are indistinguishable after the
click**. The bot therefore treats that page as the risk block.

Before the click, if the pre-join page never loads and shows the same block,
`_open_prejoin` still retries every 30 s as `meeting_not_started` until
`--not-started-timeout`. A page that explicitly says "The meeting hasn't
started" or "Waiting for the host to join" is also treated as
`meeting_not_started`, but that wording was not observed in this
personal-Gmail meeting.

### Guest profile: persistent

Ollie keeps one Chromium profile across joins at
`~/MeetingIntelligence/bot-profile` (or `OLLIE_BOT_PROFILE`, mounted at
`/profile` in the container). Cookies therefore survive between runs, which
matches a person returning to Meet and lets the google.com warm-up run only on
the first join, or when the recorded warm-up is more than seven days old. The
warm-up time is stored in `ollie-warmup.json` in that folder. A crash can leave
Chromium's `SingletonLock`, `SingletonSocket` or `SingletonCookie` behind; the
bot kills any Chrome using the profile and then removes those lock files before
each launch. Prejoin and selftest still use short-lived profiles under
`/profiles/guest`. If Google starts blocking guest joins, delete the profile
folder to start again from a first-run profile; that is the one deliberate risk
of keeping cookies between joins.

### Remaining differences from Attendee, and why

- **Warm-up.** Ollie adds the google.com visit when the persistent profile has
  no recent cookies. Attendee goes straight to the meeting. This is the main
  deliberate difference, based on the successful join.
- **Retry budget.** Attendee treats the block as retryable and keeps trying.
  Ollie caps at one retry after 90 s because repeated Ask-to-join clicks are
  themselves a risk signal.
- **Profile.** Attendee does not set `--user-data-dir`, so ChromeDriver makes a
  fresh temporary profile per launch. Ollie sets `--user-data-dir` to the
  app-owned persistent folder so the Google cookies survive between joins.
- **Sandbox and display.** Ollie runs Chromium non-root with `--no-sandbox`
  inside OrbStack because the VM blocks the sandbox, on Xvfb. Attendee's
  production containers use their own display setup.
- **Humanized input and selectors.** Both use XTEST for trusted clicks and
  typing. Ollie has its own selector module and state machine, so a Meet UI
  change is a one-file update.

## Audio attribution

Meet multiplexes speakers over a few shared audio slots. Ollie therefore never
labels a whole track with one guessed participant. It writes one WAV set per
track and appends one line per batch to
`audio/<track_id>/attribution.jsonl`:

```json
{"sample_offset": 48000, "sample_count": 7200,
 "batch_start_wall_ms": 1793291540000, "duration_ms": 150.0,
 "participant_id": "abc123", "audio_level": 0.42, "gap_ms": 0.0,
 "track_id": "5a7c..."}
```

`sample_offset` is the offset into the concatenated track (silence included)
at the first sample of the batch. `batch_media_ms` is that offset on the
track's media timeline. `participant_id` is the loudest contributing source
resolved for that batch, or empty when no source resolved (the audio is still
written). `audio_level` is that source's level, or the batch RMS if no source
was available. `gap_ms` is the explicit media-timestamp gap. Downstream ASR
should slice the track by these offsets, not by wall time.

### Offline speaker inference

Live attribution can miss a few non-silent batches when Meet exposes no
contributing source (4.35 s of one participant's speech in the 2026-10-29
capture). `scripts/infer_attribution.py` fills those batches offline and never
edits the raw sidecar:

```sh
# Summary only.
python3 scripts/infer_attribution.py /Volumes/Data/meetings/<code>_<ts>

# Write audio/<track>/attribution.inferred.jsonl and
# analysis/attribution-infer-report.json.
python3 scripts/infer_attribution.py /Volumes/Data/meetings/<code>_<ts> --infer
```

It is standard library only. A batch is eligible only above
`--silence-threshold` (default 0.01, about -40 dBFS). A track that resolved
exactly one participant for the whole capture assigns that participant to every
unattributed non-silent batch. On a multi-speaker track, a batch is filled only
when exactly one participant's `speech_start`/`speech_stop` window covers it or
exactly one participant has a caption within `--caption-window-ms`. Filled rows
carry `"inferred": true` and an `inference` reason. On the 2026-10-29
recording the script recovers exactly the 29 batches (4.35 s) listed in
`analysis/REVIEW.md`.

## Measured results

Container selftest, Chromium 134.0.6998.88 image, 180 s (2026-10-29):

- coverage 1.0000 on both tracks, 180.45 s audio in 180.15 s wall time, zero
  gaps over 50 ms;
- attribution 2457/2457 batches correct (1.0000), 6 distinct participants,
  0 unattributed;
- small text edits 12/12 captured, 156 frames at 0.87 fps, 0 dropped or
  errored;
- audio worker `worker`, `gapCount=0`, `buffered=0`, visibility `visible`;
- phase 2 RSS mean 1641 MB, peak 1865 MB (the container limit is 2 GB);
- all 9 criteria passed.

Live guest capture (2026-10-29, 3 participants, 120.47 s
joined):

- 119.19 to 119.20 s audio per track, 98.95% of joined wall time, zero media
  gaps over 50 ms, no coverage dip during screenshare;
- 1035 of 2385 batches attributed (43.4%), the rest empty; 99.3% of the empty
  batches are digital silence, and there are no conflicting batches;
- 141 caption events with correct names and `language=en-US`;
- 107 screenshare frames, 0.94 fps, 0 dropped.

The full review is kept with that recording, outside the repository.

## How it works

1. `bot/ollie join URL` checks the storage mount, starts OrbStack if needed,
   and runs the container detached with a name derived from the meeting code.
2. Inside the container, entrypoint starts Xvfb on `:99`, then the bot.
   Chromium 134 is launched through chromedriver with the persistent guest
   profile mounted at `/profile`. The payload is injected with
   `Page.addScriptToEvaluateOnNewDocument` together with a per-run websocket
   token.
3. On the first join, or when the last warm-up is more than seven days old,
   the bot visits google.com first. It then loads the meeting. After the Meet
   document exists, Python calls `window.ollieCapture.connect()`.
   The page opens `ws://127.0.0.1:<port>/ws?token=...`; the receiver validates
   the token and the Origin (`https://meet.google.com`, or the local selftest
   origin).
4. The bot fills the guest name if needed (real X11 input), turns the
   microphone off (the camera stays on so participants see the Ollie tile;
   `--no-camera` or `OLLIE_CAMERA_ON=0` turns it off), moves the pointer,
   waits the dwell, clicks Ask to join / Join now with a trusted XTEST click,
   and waits for admission. A risk block gets one retry after 90 s and a fresh
   warm-up, then exits with `blocked_by_google_guest_check`. It never sends
   its own microphone.
5. On join it enables media sending and Meet captions, logs
   `document.visibilityState`, then monitors state, alone timer, captions,
   consent dialogs, socket, mount, and health.
6. On leave or failure it disables media, clicks Leave, flushes WAV chunks and
   JSONL, writes final meta, and exits. In the container, `tini` is PID 1, so
   killing the container kills Chrome, chromedriver, Xvfb, and Python.

Capture paths inside the page:

- Audio: a `MediaStreamTrackProcessor` with `maxBufferSize: 2000` is created on
  the page, and its `ReadableStream` is transferred to a dedicated Worker. The
  Worker reads every AudioData frame (all-zero frames included), mixes channels
  to mono, batches 150 ms, and posts binary Float32 buffers with a wall clock
  and an explicit gap. The page attributes each batch to the loudest
  contributing source (no caching), then forwards it. Audio and control
  messages are queued while the socket is down, with bounds and counters;
  audio overflow is reported, never silent. Video is dropped instead of queued.
- Video: the page reads VideoFrames at the configured rate (1 fps), transfers
  each frame to a Worker, and the Worker draws to an `OffscreenCanvas`,
  compares a smoothed 256x144 luminance thumbnail against the configured
  perceptual threshold (small text edits survive downscaling), forces a
  keyframe at the configured interval, and calls `convertToBlob` with JPEG
  quality 80. The first frame of each capture is always encoded. It records
  encoded, unchanged, and forced counts. JPEG bytes are sent raw, never base64.
- Python writes each audio batch by sample count. Contiguous batches are
  appended back to back. An explicit gap over 200 ms finalizes the current
  chunk, writes a silence chunk of exactly `gap_ms`, and starts the next chunk.
  The wall-clock delta is never used to invent a hole. Only a missing batch
  with a real media gap produces silence.

Module map:

```
bot/
  ollie                      CLI wrapper (uses bot/.venv, dispatches to Docker)
  Dockerfile                 Debian bookworm arm64 + pinned Chromium 134
  docker/entrypoint.sh       Xvfb, exec under tini
  ollie_bot/
    cli.py                   join, status, leave, logs, selftest, prejoin, build
    container.py             OrbStack lifecycle, docker run
    bot.py                   launch, pre-join, join, monitor, leave
    browser.py               Chrome flags, agent shim, payload injection
    capture_server.py        127.0.0.1 websocket receiver, token and Origin checks
    capture.py               crash-safe WAV/JPEG/JSONL writers, health metrics
    protocol.py              binary audio/video/JSON decoding
    meet_selectors.py        all Meet selectors and text probes
    meet_ui.py               pre-join, join, lobby, captions, debug capture
    x11_input.py             real pointer and key events through XTEST
    pointer_path.py          human-like pointer paths (minimum jerk, Fitts' law)
    prejoin.py               Meet pre-join check
    selftest.py              loopback selftest and measurement
    selftest_page/           shared audio slots with switching speakers, 1080p canvas
    payload/meet_capture.js  page capture: WebRTC hooks, audio/video Workers, roster
    payload/ollie_tile.js    the animated camera tile (Canvas 2D, 1280x720)
    payload/virtual_devices.js  virtual camera (the tile) and microphone
    payload/js_libs/         bundled protobufjs and pako builds, with their LICENSE files
    agent_shim/              macOS accessory-app shim (native only)
  scripts/fetch_browsers.sh  pinned Chrome for Testing download (native only)
  scripts/infer_attribution.py offline speaker inference for a recording
  scripts/tile_loopback.py   WebRTC loopback sharpness check for the camera tile
  tests/                     lifecycle, profile, pointer path, config and selector tests
```

Run the unit tests with:

```sh
cd bot
./.venv/bin/python -m pytest tests -q
```

The tests are unittest-style; `unittest discover` also works.

## Setup

Container (primary):

```sh
cd bot
orb config set memory_mib 3072   # keep the VM small on a 16 GB Mac
orb config set cpu 4
./ollie build                    # builds ollie-bot:latest, about 1.4 GiB
```

The image is Debian bookworm-slim arm64 with Python 3, Xvfb, tini,
xdotool, xclip, python-xlib, the en_US.UTF-8 locale, tzdata, and Chromium
`134.0.6998.88` with its matching ChromeDriver. The browser packages come from
a pinned `snapshot.debian.org` pool and are sha256-checked (`chromium`,
`chromium-common`, `chromium-driver`, plus eight pinned library packages).
They are extracted rather than installed with dpkg so bookworm-only
dependencies cannot break later `apt-get` calls.

The native macOS path still uses Chrome for Testing `156.0.8078.73`; it is
independent of the container image.

Native fallback:

```sh
# One-time: pinned Chrome for Testing and chromedriver (about 400 MB) into
# ~/Library/Application Support/ollie/browsers. Never into the repo.
./scripts/fetch_browsers.sh

python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./ollie selftest --native --seconds 60
```

Recordings default to `~/MeetingIntelligence/meetings`. Set
`OLLIE_MEETINGS_ROOT` to use another folder, for example an external SSD such
as `/Volumes/Data/meetings`. `join` checks the folder on the host before
starting the container: a path under `/Volumes` that resolves to the internal
disk is refused, because that usually means the drive is not mounted. Other
internal-disk paths are allowed with a free-space warning.

## Commands

```sh
# Build the container image (one time, or after code changes).
./ollie build

# Join as a guest in the background. This is the full working config:
# persistent profile, conditional warm-up, host TZ, en-US, X11 input,
# 2.5 s dwell, one retry at 90 s.
./ollie join https://meet.google.com/abc-defg-hij --name Ollie

# Native macOS debug fallback.
./ollie join URL --native --mode agent

# Optional knobs. Defaults are in parentheses.
./ollie join URL --max-minutes 120 --lobby-timeout 15 \
  --not-started-timeout 20 --alone-seconds 60 \
  --join-dwell 2.5 --block-retries 1 --block-backoff 90 --no-warmup \
  --video-pixel-delta 10 --video-change-ratio 0.0015 \
  --video-keyframe-seconds 20

./ollie status
./ollie leave
./ollie logs -f

# Fill speaker labels for unattributed audio batches in an existing recording.
./.venv/bin/python scripts/infer_attribution.py RECORDING_DIR
./.venv/bin/python scripts/infer_attribution.py RECORDING_DIR --infer

# Local WebRTC selftest in the container, same capture code, 180 s default.
./ollie selftest --seconds 180
./ollie selftest --native --seconds 60

# Meet pre-join check: full payload, token-auth websocket, screenshot saved,
# no join clicked.
./ollie prejoin --url https://meet.google.com/abc-defg-hij
```

`--stop-orb-after` on `leave` stops OrbStack once the container is gone. A
detached join cannot stop the VM when it launches, so the flag is recorded in
the pidfile and honored by `leave`.

Useful overrides, all optional: `--no-warmup`, `--join-dwell`,
`--block-retries`, `--block-backoff`, `--extra-flag` for an A/B browser flag,
and the three screenshare thresholds `--video-pixel-delta`,
`--video-change-ratio`, and `--video-keyframe-seconds`. `--alone-minutes` is
kept as a deprecated alias for `--alone-seconds`. `OLLIE_NO_SANDBOX=0` and
`OLLIE_LNA_CHECKS=1` remain as explicit experiment switches; they are not
needed for normal joins.

The live guest test:

```sh
cd bot
./ollie build
./ollie join https://meet.google.com/abc-defg-hij --name Ollie
./ollie status
./ollie leave --stop-orb-after
```

For a safe pre-join-only test (never clicks Ask to join):

```sh
./ollie prejoin --url https://meet.google.com/abc-defg-hij
```

## Output layout

```
<meetings root>/<meeting_code>_<UTC timestamp>/
  audio/
    index.jsonl                     every chunk, all tracks
    <track_id>/
      chunk-000000-<start_ms>.wav
      timestamps.jsonl              start/end wall clock, start/end media clock,
                                    sample_offset, samples, silence flag
      attribution.jsonl             one line per batch: sample_offset,
                                    batch_media_ms, participant_id,
                                    audio_level, gap_ms
  frames/
    frame-000000-<start_ms>-<pid>.jpg
    index.jsonl
  events.jsonl                      bot states, participants, speech, captions,
                                    screenshare, page_visibility, capture_health,
                                    bot_finished
  meta.json                         options, Chrome flags, timings, final state,
                                    leave_reason, ended_at
  debug/
    chrome.log, chromedriver.log
    browser.log (on demand)
    page.jsonl, selftest.jsonl
    screenshots and HTML for unexpected UI
```

WAV chunks are contiguous in `seq` order. Concatenate them to get a gapless
per-track stream. Explicit `silence: true` chunks appear only for real media
gaps over 200 ms. Attribution is per batch, so a track that carries several
speakers can be split with `attribution.jsonl` and `sample_offset`.
`sample_offset` is the true offset into the concatenated track, including the
offset inside the current 5.1 s chunk. Two clocks are recorded:

- `_wall_ms` fields are measured arrival times. They drift by up to a few
  hundred ms at chunk boundaries because the page clock and the browser's media
  clock are not the same clock.
- `start_media_ms`, `end_media_ms`, and `batch_media_ms` are derived from
  `sample_offset` at 16 kHz on a per-track timeline anchored at the first
  batch. They are gapless and monotonic.

Use `sample_offset` or the media clock for slicing and alignment. Wall time is
approximate and is kept only for observability. Speech and screenshare events
carry `page_ts_ms` (browser clock), `received_ts_ms` (receiver clock),
`skew_ms` (receipt minus page), and `media_offset_ms` (page time relative to
admission), so event windows can be matched to media time without the skew.

Container layout:

- `/out` is a bind mount of the parent folder that holds the recording under
  `OLLIE_MEETINGS_ROOT`.
- `/profile` is a bind mount of the persistent guest profile
  (`~/MeetingIntelligence/bot-profile` by default).
- `/profiles/guest` holds the short-lived profiles used by prejoin and
  selftest.
- `/state` holds logs and app state; `/app/artifacts` is bind-mounted from
  `bot/artifacts` for prejoin and selftest output.

## Browser mode, flags, and why

Container mode (`headed` through chromedriver on Xvfb, the default) and native
`agent` mode:

- Chromium 134 (container) and Chrome for Testing 156 (native) run with
  `--disable-backgrounding-occluded-windows`,
  `--disable-renderer-backgrounding`, and `--disable-background-timer-throttling`.
  On Xvfb the page reports `document.visibilityState=visible`, which is logged
  as `page_visibility` after join.
- The container runs Chromium as a non-root user mapped to the host uid. The
  sandbox is not usable in the OrbStack VM (unprivileged user namespaces and
  the setuid sandbox are blocked), so the container sets `OLLIE_NO_SANDBOX=1`.
  Native macOS keeps the sandbox on.
- `--remote-allow-origins=*` is not used. Selenium attaches over the DevTools
  port with only local connections.
- The websocket requires a per-run random token and an allowed Origin. The
  token is generated in Python, injected with the payload, and never written
  to meta or logs.

Native `agent` mode details:

- Chrome for Testing is started directly, not via LaunchServices, with an
  ad-hoc signed `ollie_agent.dylib` injected through `DYLD_INSERT_LIBRARIES`.
- The shim forces `NSApplicationActivationPolicyAccessory` (no Dock icon, no
  menu bar) and makes `activate` / `activateIgnoringOtherApps` no-ops.
- It keeps the NSWindow invisible (alpha 0, mouse-transparent, moved offscreen).
- Selenium attaches over the DevTools port instead of letting chromedriver
  launch Chrome.

Measured: `lsappinfo` reports `UIElement`, there is no Dock icon and no popup
window, and the frontmost app before and after launch is unchanged. One
caveat from the 2026-10-29 short native selftest: while Orca was frontmost on
macOS 26, Chrome was reported frontmost for about 3 s during startup and the
`no_focus_steal` criterion failed, three runs in a row. The shim and launch
path were not changed in this review, and all capture criteria still passed
(100% coverage, 100% attribution, frames, small text). Treat the native path as
a debug fallback, not the production runtime. `--headless=new` is available as
`--mode headless`.

Always-on flags include `--use-mock-keychain --password-store=basic`,
`--mute-audio`, `--use-fake-device-for-media-stream`,
`--use-fake-ui-for-media-stream`, `--autoplay-policy=no-user-gesture-required`,
`--disable-background-timer-throttling`,
`--disable-backgrounding-occluded-windows`, `--disable-renderer-backgrounding`,
and a single merged
`--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling,Translate,MediaRouter,LocalNetworkAccessChecks,LocalNetworkAccessChecksWebSockets,LocalNetworkAccessChecksWebRTC,LocalNetworkAccessChecksWarn,LocalNetworkAccessRestrictionsTemporaryOptOut,BlockInsecurePrivateNetworkRequests,PrivateNetworkAccessRespectPreflightResults`.

The bot never uses the user's browsers or profiles, never takes OS screenshots,
and uses fake media devices so no real mic or camera permission prompt is
triggered.

## Local Network Access finding

Chrome 156 enforces Local Network Access for a public origin reaching loopback.
The finding below was measured on Chrome for Testing 156, which is the native
binary. The container now runs Chromium 134; that build may not enforce LNA,
but the same `--disable-features` list is harmless and is kept for both. The
feature strings were read from the 156 binary:

```
LocalNetworkAccessChecks
LocalNetworkAccessChecksWebSockets
LocalNetworkAccessChecksWebRTC
LocalNetworkAccessChecksWarn
LocalNetworkAccessRestrictionsTemporaryOptOut
```

Measured on the Meet origin:

- Checks enabled: `ws://127.0.0.1:<port>/ws` ends CLOSED, the receiver sees no
  connection, and the page remains alive. There was no renderer crash.
- Checks disabled: the socket reaches OPEN and the receiver logs
  `origin=https://meet.google.com`; the renderer stays alive and the pre-join
  state is detected.

Chrome honors only one `--disable-features` flag, so the LNA names are merged
with the occlusion and throttling names in `browser.py` (and any user-supplied
`--disable-features` is merged too).

Transport is plain `ws://` on `127.0.0.1`, not `wss://`. Loopback is a
potentially trustworthy origin, so mixed content does not block it, and with
LNA checks disabled it connects reliably with no local CA. wss is unnecessary
complexity here. The receiver binds to `127.0.0.1` only.

## Audio loss root cause and fix

The first capture version had 189 to 196 s of audio per participant in a 360 s call,
with identical per-10 s coverage for both participants, collapsing to 2 to 31%
during the screenshare.

Root cause: per-participant audio was read by a JavaScript loop on the page main
thread with `new MediaStreamTrackProcessor({track})`, whose default queue holds
one frame. The same main thread synchronously encoded 1080p screenshare frames
with `canvas.toDataURL("image/jpeg")` and converted everything to base64. Every
main-thread stall made the processor drop all audio frames arriving during the
stall. Both participants use the same main thread, so their coverage moved
together, and the damage peaked during screen share. Ten-millisecond messages
and WebSocket/JSON overhead made the timing worse but were not the primary
cause.

Fix:

- Audio is read in a dedicated Worker. The page builds the processor with a
  2000-frame queue (about 20 s of 10 ms frames) and transfers its
  `ReadableStream` to the Worker. A raw MediaStreamTrack is not transferable in
  this Chrome build; the stream is. This was measured: the direct track
  transfer raised `DataCloneError`, and the stream transfer works.
- The Worker keeps every frame, including silence, batches 150 ms, and sends
  binary Float32 with a wall clock and an explicit gap. No base64.
- Video is encoded in a separate Worker with `OffscreenCanvas.convertToBlob`,
  only when a thumbnail hash changes, capped at 1 fps. The old synchronous
  `toDataURL` is gone.
- The page drops frames, never audio, when `bufferedAmount` exceeds 2 MB.
- Python places samples by sample count. Jitter under 200 ms is absorbed;
  larger gaps become explicit silence chunks.

Selftest result: 100% coverage for both participants over 180 s, zero gaps over
50 ms, 0.94 fps frames, zero dropped frames, zero buffered bytes, and audio
worker gap counter 0.

## Earlier zero-audio spike root cause

The previous selftest produced no audio and no page telemetry at all. The cause
was a JavaScript syntax error in the injected payload, not LNA and not the
audio path. A stray `}` after a block comment closed the `WebSocketClient` class
early, so every following method was parsed at top level and the whole payload
failed with:

```
Uncaught SyntaxError: Unexpected identifier 'enableMediaSending'
```

`node --check` on the injected script fails at that line. Because the payload
never ran, its page control object was never created, no websocket was opened, and the
selftest saw zero messages. Removing the stray brace fixed it. The earlier
"ws:// crashed Chrome" observation could not have been caused by this version of
the payload, because this version did not parse; the LNA behavior above is the
separately measured explanation for connection failures.

## Capture health

Every 10 s the bot appends a `capture_health` event with:

- per participant: audio seconds received, wall seconds, coverage, message
  count, gap count, total gap ms, late ms;
- frames received, dropped, rate limited, skipped unchanged, errors;
- WebSocket `bufferedAmount`;
- main-thread long task count and total duration (`PerformanceObserver`);
- audio worker mode (`worker` or `main-thread`), worker gap count and pending
  samples, video worker counters;
- visibility and hidden state.

## Resilience states

Each is recorded as a `bot_state` event and in `meta.json`:

- `meeting_not_started`: retry every 30 s for up to 20 min (pre-join page did
  not load, or explicit no-host wording).
- `blocked_by_google_guest_check`: the guest risk page appeared after Ask to
  join. Retry once after 90 s and a fresh warm-up; then exit 1 and tell the
  caller to wait and retry later or ask the host to check meeting access.
- `lobby_timeout`: 15 min by default.
- `denied`, `removed`, `ended`: the bot leaves on removal, host end, or denial.
- `alone_timeout`: 60 s by default (`--alone-seconds`, 0 disables). The timer
  starts only after at least one other participant has been seen, so a roster
  that never loads cannot end the call. If someone rejoins, the timer is
  cancelled and a later departure starts a fresh window.
- `max_duration`: 180 min by default.
- `crashed`: Chrome or chromedriver disappeared; flush, record, exit nonzero.
- `unexpected_ui`: CDP screenshot, HTML, text, and URL saved under `debug/`.

### Final state and leave reason

Every run ends with a terminal record written after the media and JSONL flush
completes. `meta.json` (and `./ollie status`) contains:

- `state`: `left` when the bot was in the call and clicked Leave, otherwise the
  outcome (`blocked_by_google_guest_check`, `crashed`, `meeting_not_started`,
  and so on). The reason the leave started is no longer used as the state.
- `leave_reason`: `manual`, `alone_timeout`, `meeting_ended`, `removed`,
  `max_duration`, `blocked_by_google_guest_check`, `denied`, `lost_call`,
  `error`, and so on.
- `outcome`: the internal reason the run ended, kept for debugging.
- `ended_at`, `exit_code`, `joined_duration_s`, and final `counts` and
  `capture_health`.

The same information is appended as one `bot_finished` event. A caller can
therefore treat `state == "left"` as a normal end of capture and inspect
`leave_reason` to learn why.

## License

Ollie is part of Meeting Intelligence and is licensed under AGPL-3.0-only (see
the repository `LICENSE`). The bundled pako 2.1.0 (MIT AND Zlib) and
protobufjs 7.4.0 (BSD-3-Clause) builds keep their own licences, in
`ollie_bot/payload/js_libs/`. The capture approach was inspired by
[Attendee](https://github.com/attendee-labs/attendee).

## Known limitations

- Meet UI selectors and internal data channels change; all selectors are in
  `meet_selectors.py`.
- Audio attribution is resolved per 150 ms batch from Meet's contributing
  sources. If no source resolves, the batch is written with an empty
  `participant_id`. `AudioUnattributed` is now emitted once per track, only
  for an audible batch, and carries `audio_level`, `reason`, `batch_wall_ms`,
  and `batch_index`; it no longer fires for the bot's silent track before
  admission. There is no cached fallback to a guessed participant and no
  `track-<id>` fiction in the live path.
  In the live capture, 4.35 s of one participant's non-silent audio (10.6%
  of their speech) had no label; the other participant had none. The conservative single-speaker-track
  fallback lives offline in `scripts/infer_attribution.py --infer`, not in the
  live path.
- Attribution `sample_offset` before 2026-10-29 was the chunk start for every
  batch in that chunk, not the batch's offset. Fixed in `capture.py`.
  Recordings made before the fix need the offset repair now built into
  `analysis/split_by_speaker.py`.
- Screenshare capture is capped at 1 fps and quality 80. Frames with a
  perceptual change below the threshold are skipped; a keyframe is forced
  every 20 s. Change detection is a 256x144 luma comparison with three
  configurable values: `--video-pixel-delta` (default 10),
  `--video-change-ratio` (default 0.0015), and `--video-keyframe-seconds`
  (default 20). This is for slide-like content, not motion video.
- Frame redundancy is intentionally left to the later semantic selection
  stage. The defaults were not tightened: on the live capture 107 frames
  contained about 43 perceptually distinct images, but the difference between
  a cursor move and a small text edit was not measured on real frames, so a
  more aggressive skip would risk losing text edits. The thresholds are
  configurable for a deliberate experiment.
- The first screenshare frame can still trail `screenshare_start` by about
  2.4 s because the sender has to produce its first keyframe. Ollie now
  encodes the first frame it receives without delay; it cannot make Meet send
  that keyframe sooner.
- `wss://` is not used; the local receiver is plain `ws://` on loopback, with a
  per-run token and an Origin allowlist.
- Chromium's sandbox is unavailable in the OrbStack VM, so the container runs
  non-root with `--no-sandbox`. Native mode keeps the sandbox.
- The container browser is pinned to `134.0.6998.88` in the Dockerfile
  (`CHROMIUM_VERSION`) with sha256-checked Debian packages. The native Chrome
  for Testing version is pinned separately with `OLLIE_CHROME_VERSION`. Bump
  either only with a real join test.
- The data volume is exFAT. Files are written atomically and fsynced per file,
  but exFAT has weaker crash guarantees than APFS.
- The native `agent` mode currently has a startup focus transient on macOS 26
  when an accessory-style app such as Orca is frontmost; see the browser mode
  section. It is not used for production joins.
