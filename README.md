# Meeting Intelligence

Meeting Intelligence is a local-first notetaker for Google Meet. You paste a
Meet link, a guest bot joins the call and records it on your Mac, and after
the call you get notes where every decision, action item and topic links back
to the exact transcript line or screen-share frame it came from. Speech is
transcribed on your machine. Only the selected screen frames and the
transcript text are sent to the cloud models you choose, with your own API
keys, and both stages can be switched to local models instead.

## What makes it different

- **Local transcription.** Qwen3-ASR-1.7B runs on your Mac (Apple Silicon,
  PyTorch MPS), one call per speaker segment. Audio never leaves the machine.
- **Mixed Hindi and English.** The speech model handles Hindi, English and
  Hinglish in the same sentence. Every Devanagari line also gets a Roman copy,
  and search finds the same words in Devanagari, Latin or a misspelling.
- **Screen-aware, cited notes.** Notes cite transcript segments and screen
  frames by ID. Every citation is checked against stored metadata after the
  model writes the notes: claims with invented IDs are dropped, and owners,
  dates and numbers that the cited text does not support are cleared or
  flagged.
- **Frame selection driven by spoken cues.** The app does not send every
  screen-share frame to a vision model. It listens for phrases such as "look
  at this", "this number", "ye dekho" or "is slide mein", scores the frames
  around them, removes near-duplicates and keeps a small per-hour budget. A
  frame only reaches the notes when someone actually talked about it.

## Requirements

- A Mac with Apple Silicon. 16 GB of RAM is enough if the bot container is
  stopped while transcription runs.
- [OrbStack](https://orbstack.dev) (recommended) or Docker Desktop. The bot
  runs Chromium in a container.
- Homebrew, Python 3.12, Node.js with npm, and ffmpeg. `setup.sh` offers to
  install any that are missing.
- About 4 GB of disk for the speech model, plus space for recordings.
- Your own API keys:
  - **DeepSeek** (an OpenCode Go key) for reading screen-share frames and
    writing notes. The default endpoint is the OpenCode Go gateway
    (`OLLIE_DEEPSEEK_BASE_URL`); any OpenAI-compatible endpoint that serves the
    configured model works.
  - **MiniMax** is optional, only if you switch screen reading back to MiniMax.

## Quickstart

```sh
git clone https://github.com/onllm-dev/meeting-intelligence.git && cd meeting-intelligence
./setup.sh
./run.sh
```

Then open http://localhost:7462.

`setup.sh` checks your tools, creates `.venv` and `bot/.venv`, runs `npm ci`,
builds the bot image and downloads the speech and voice activity models once.
It is safe to rerun and asks before installing anything with Homebrew; pass
`--yes` to accept every default. `run.sh` starts the backend on port 7461 and
the frontend on port 7462, writes logs to `data/logs/`, and stops both on
Ctrl-C. Set `BACKEND_PORT` and `FRONTEND_PORT` to use other ports.

The first launch opens a setup wizard: your name, the bot's display name in
Meet (default `Notetaker`), the storage folder, your two API keys with a Test
button, and the same system checks as `setup.sh`. Keys are written only to
the repo-root `.env`, which is gitignored. You can also copy `.env.example` to
`.env` and fill it in by hand.

## How to use it

1. Paste a Google Meet link (`https://meet.google.com/abc-defg-hij`) into the
   home screen and press Join.
2. The bot asks to join as a guest. Someone in the call must admit it. It
   joins with its microphone and camera off and turns on Meet captions.
3. Talk and share your screen as usual. The home screen shows the live bot
   state.
4. Press Leave in the app, or let the bot leave on its own when the meeting
   ends or it has been alone for a minute.
5. Processing starts automatically. When it finishes, the meeting opens to a
   Brief with decisions, action items, topics and key screens. Click any
   citation to see the transcript line or frame behind it, click a transcript
   line to play its audio, or search across all meetings.

A meeting can also be exported as a password-protected `.mtg` file and
imported read-only by another Meeting Intelligence user.

## Limitations

- **Mac only.** The speech model runs on Apple Silicon through PyTorch MPS.
  Linux and Windows are not supported.
- **Google Meet only.** Zoom, Teams and other platforms are not supported.
- **The bot can break when Meet changes its UI.** It drives the Meet web page
  in Chromium. All selectors live in `bot/ollie_bot/meet_selectors.py`, but a
  Meet update can stop joins or capture until they are fixed.
- **Some Google Workspace organisations block bots.** Meetings that do not
  allow guests, or that Google's guest risk check rejects, end with a clear
  "Blocked by Google" status. Retrying in a loop does not help.
- Running transcription while the bot container is active can exhaust 16 GB
  of RAM. Stop the container first.
- Grounded chat over meetings is not implemented yet.

## Responsible use

Meeting Intelligence is a personal tool. Recording other people carries legal
and ethical duties, and they are yours.

- The bot joins as a visible guest and must be admitted by the host. Do not
  use it to join meetings you were not invited to.
- Tell everyone in the call that the meeting is being recorded and
  transcribed. Where the law requires every participant to consent to a
  recording, get that consent before the bot joins.
- This project is not affiliated with, endorsed by or sponsored by Google.
  Google Meet is a trademark of Google LLC.
- You are responsible for following Google's terms of service and your
  organisation's policies when you use it.

## How it works

```
Meet call
  -> bot/ (Chromium in an OrbStack or Docker container)
       per-speaker audio, captions, participant events, screen-share frames
  -> recording folder (~/MeetingIntelligence/meetings by default, read-only after capture)
  -> backend/pipeline (FastAPI app on 7461 runs it after the bot leaves)
  -> SQLite database and processed/ artifacts
  -> frontend/ (React and Vite on 7462)
```

The bot captures Meet's remote audio tracks and screen-share video inside the
page, writes 16 kHz WAV chunks per track with a speaker label per 150 ms
batch, and saves changed screen frames as JPEG. Speaker labels come only from
Meet's own metadata, never from guessing. See `bot/README.md` for the capture
design.

### Pipeline stages

```
P0 ingest       processed/manifest.json, processed/events.normalized.jsonl
P1 segment      processed/segments_speaker.jsonl   (Silero VAD + attribution)
P2 ASR          processed/transcript.jsonl         (Qwen3-ASR-1.7B, local)
P3 translit     processed/transcript_roman.jsonl   (per-token Roman copy)
P4 align        processed/alignment.json           (captions, speech, screenshare)
P5 cues         processed/cues.jsonl               (spoken and slide-change cues)
P6 frames       processed/frame_candidates.jsonl, selected_frames.json
P7 vision       processed/vision.jsonl             (one observation per frame)
P8 notes        processed/notes_raw/, notes.json    (block notes and merge)
P9 validate     processed/notes.validated.json, validation.json
publish         SQLite segments, speakers, frames, vision, notes and FTS
```

Every stage writes a done marker with its input hashes, its config, its
outputs and timings, after the outputs are fsynced and renamed. A crash never
leaves a partial artifact that looks finished, and a rerun skips only stages
whose inputs, config and outputs still match. Changing a model, prompt version
or frame budget re-runs that stage and everything after it. One pipeline runs
at a time; later requests queue.

### Design tradeoffs

- **Audio decides which frames matter.** P5 matches cue phrases against both
  the original text and its Roman copy, so Devanagari, Latin and Hinglish
  spellings hit the same rules:

  | Cue type | Strength | Examples |
  |---|---|---|
  | `visual_deixis` | 1.0 | look at this, as you can see, this slide, ye dekho, is slide mein, screen par |
  | `content_reference` | 0.8 | this number, the table, ye graph, is page par |
  | `question_about_screen` | 0.6 | what is this, ye kya hai, kitna |
  | `topic_shift` | 0.5 | next, moving on, ab, aage |
  | `slide_change` | 0.4 | dhash distance above the threshold between consecutive frames |

  P6 scores frames inside screen-share intervals with
  `0.55 * cue_strength + 0.25 * proximity + 0.15 * change + 0.05 * coverage`,
  collapses near-duplicates by 64-bit dhash (which also hides cursor-only
  changes) and keeps 40 frames per hour, at least 12 and at most 60. A
  meeting without a screen share selects no frames. None of this loads a
  model.
- **Notes are speech-first.** A frame enters the notes prompt only when a
  visual, content or question cue links it to spoken segments. Text that
  merely sat in the background of a screen share cannot become a decision or
  an action item.
- **Citations are rebuilt from metadata, never trusted from the model.** P9
  drops claims with no valid citation, unknown IDs, cross-meeting IDs and
  frame-only claims. An owner survives only if the name is in the roster or
  the cited text, and a due date only if the cited text supports it.
- **Notes are written in English.** Hindi and Hinglish are translated by
  meaning. Evidence keeps the original script; the Roman copy is a reading
  and search aid, never a citation source.
- **One model process at a time.** ASR, local vision and local notes each run
  in their own process so memory returns to the OS, and a memory guard waits
  or fails with a retryable message when free memory is low.
- **Recordings are read-only.** All output goes to `<recording>/processed/`
  and the app database. Raw audio, frames and events are deleted after 7 days
  by default; processed artifacts are kept.

### Recording layout

```
<meetings root>/<meeting_code>_<UTC>/
  meta.json
  events.jsonl
  audio/index.jsonl
  audio/<track_id>/{chunk-*.wav,timestamps.jsonl,attribution.jsonl}
  frames/{frame-*.jpg,index.jsonl}
  processed/        (written by the pipeline)
```

## Configuration

Settings in the app cover your name, the bot's display name, the storage
folder, the frame budget, retention, the ASR vocabulary and the API keys. Keys
and providers can also be set in `.env` or exported in your shell; an
exported variable always wins over the file. Key values are never logged,
stored in the database or echoed by the API.

| Variable | Purpose |
|---|---|
| `OLLIE_DEEPSEEK_API_KEY` | OpenCode Go key, used for screen reading and notes |
| `OLLIE_MINIMAX_API_KEY` | MiniMax key, only if `OLLIE_VISION_PROVIDER=minimax` (or notes use MiniMax) |
| `OLLIE_VISION_PROVIDER` | `deepseek` (default), `minimax` or `local` |
| `OLLIE_NOTES_PROVIDER` | `deepseek` (default), `minimax` or `local` |
| `OLLIE_VISION_MODEL` | Cloud vision model, default `deepseek-v4.1-flash` |
| `OLLIE_VISION_FALLBACK_MODEL` | Retry model when the answer is empty or invalid, default `glm-5.3-flash` |
| `OLLIE_NOTES_MODEL` | DeepSeek notes model, default `deepseek-v4.1-flash` |
| `OLLIE_MINIMAX_BASE_URL` | Default `https://api.minimax.io/anthropic` |
| `OLLIE_DEEPSEEK_BASE_URL` | Default `https://opencode.ai/inference/go/v1` |
| `OLLIE_VISION_LOCAL_MODEL` | Local VLM, default `mlx-community/Qwen3-VL-4B-Instruct-4bit` |
| `OLLIE_NOTES_LOCAL_MODEL` | Local notes model, default `mlx-community/Qwen3.5-4B-4bit` |
| `OLLIE_MEETINGS_ROOT` | Recordings folder, default `~/MeetingIntelligence/meetings` |
| `HF_HOME` | Model cache, default `~/MeetingIntelligence/models` |
| `OLLIE_BOT_PROFILE` | Bot Chromium profile, default `~/MeetingIntelligence/bot-profile` |

The local providers run through MLX and are the fully private option. Set
`OLLIE_MODEL_PYTHON` to an interpreter with MLX installed if `.venv` does not
have it. There is no silent fallback: if a cloud key is missing, the stage
fails with a message such as "DeepSeek API key not set, add
OLLIE_DEEPSEEK_API_KEY to .env", and Reprocess retries it once the key is set.
See `.env.example` for every option.

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Blocked by Google" | Google's guest check rejected the join, or the meeting does not allow guests. Ask the host to admit the guest or check meeting access, then retry later. |
| "Join denied" | Someone in the call rejected the join. Ask the host to admit the bot. |
| "Lobby timed out" or "Meeting not started" | Start the meeting and admit the bot sooner, then retry. |
| "Partial recording" with a Process button | The bot stopped mid-call but audio was captured. Press Process; the end of the call may be missing. |
| "Bot stopped" | Check `bot/ollie logs`, then retry the join. |
| A missing API key message | Add the key in Settings or `.env`, then press Reprocess. |
| "Not enough free memory for the local ... model" | Stop the bot container and other large apps, then press Reprocess. |

## Development

```sh
.venv/bin/python -m pytest            # backend suite, no models loaded
cd frontend && npm run build          # type-check and build the UI
```

To run the two processes by hand:

```sh
.venv/bin/python -m uvicorn backend.main:app --reload --port 7461
cd frontend && npm run dev
```

Run the whole pipeline for one meeting with
`.venv/bin/python -m backend.pipeline.runner MEETING_ID`, and preview or apply
raw-data retention with `.venv/bin/python -m backend.retention --days 7
[--apply]`. See `CONTRIBUTING.md` for tests and style.

## License

Meeting Intelligence is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License, version 3 only
(`AGPL-3.0-only`). See `LICENSE`. If you run a modified version as a network
service, the AGPL requires you to offer its source to the users of that
service.

Copyright (C) 2026 the Meeting Intelligence contributors.

The bot's page payload bundles two unmodified third-party builds under their
own licences: pako 2.1.0 (MIT AND Zlib) and protobufjs 7.4.0 (BSD-3-Clause).
Each sits in `bot/ollie_bot/payload/js_libs/` with its `LICENSE` file.
