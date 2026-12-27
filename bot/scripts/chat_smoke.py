# SPDX-License-Identifier: AGPL-3.0-only
"""Local smoke test of chat commands: observer, replies and forced frames.

Runs headless Chrome against selftest_page/chat.html (a stand-in for the Meet
chat panel) with the real payload, capture server, MeetingStore, MeetUI and
ChatController. No Meet, no network. Prints a JSON report and exits non-zero
on any failed check.

  cd bot && .venv/bin/python scripts/chat_smoke.py
"""

from __future__ import annotations

import json
import queue
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ollie_bot import browser  # noqa: E402
from ollie_bot.capture import MeetingStore, read_jsonl  # noqa: E402
from ollie_bot.capture_server import CaptureServer  # noqa: E402
from ollie_bot.chat_commands import ChatController, ReplyLimiter  # noqa: E402
from ollie_bot.meet_ui import MeetUI  # noqa: E402

START_SHARE_JS = """
const canvas = document.createElement("canvas");
canvas.width = 640; canvas.height = 360;
const ctx = canvas.getContext("2d");
ctx.fillStyle = "#246"; ctx.fillRect(0, 0, 640, 360);
window.__shareTrack = canvas.captureStream(5).getVideoTracks()[0];
window.__shareTimer = setInterval(() => {
  ctx.fillStyle = "#" + Math.floor(Math.random() * 0xfff).toString(16).padStart(3, "0");
  ctx.fillRect(0, 0, 8, 8);
}, 200);
window.ollieCapture.enableMedia();
window.ollieCapture.startVideoCapture({track: window.__shareTrack,
  participantId: "spaces/s/devices/9", isScreenShare: true});
return true;
"""


def main() -> int:
    out = Path(tempfile.mkdtemp(prefix="ollie-chat-smoke-"))
    profile = Path(tempfile.mkdtemp(prefix="ollie-chat-profile-"))
    store = MeetingStore(out, {"kind": "chat_smoke", "state": "starting"})
    token = secrets.token_urlsafe(16)
    server = CaptureServer(store, token, serve_selftest=True)
    port = server.start()
    checks: dict[str, bool] = {}
    session = None
    try:
        session = browser.launch("headless", profile, out / "debug")
        driver = session.driver
        browser.install_payload(driver, port, token, selftest=True)
        driver.get(f"http://127.0.0.1:{port}/chat")
        deadline = time.time() + 10
        while time.time() < deadline and server.connections == 0:
            time.sleep(0.1)
        checks["socket_connected"] = server.connections > 0

        ui = MeetUI(driver, event=store.event)
        driver.execute_script("addMessage('Priya', 'hello before the bot looked')")
        checks["chat_opened"] = ui.open_chat()
        attach = ui.attach_chat()
        checks["chat_attached"] = bool(attach.get("ok")) and ui.chat_attached()
        epoch = int(time.time() * 1000)
        controller = ChatController(ui, store.event, lambda: epoch,
                                    limiter=ReplyLimiter(min_gap_s=0.0, burst=50))

        def pump(seconds: float) -> None:
            end = time.time() + seconds
            while time.time() < end:
                try:
                    payload = store.chat_messages.get(timeout=max(0.05, end - time.time()))
                except queue.Empty:
                    return
                controller.handle_payload(payload)

        say = lambda sender, text, delay=0: driver.execute_script(  # noqa: E731
            "return addMessage(arguments[0], arguments[1], arguments[2])", sender, text, delay)
        say("Priya", "ollie bookmark launch plan")
        say("Priya", "Ollie, action: Send the deck to Sam by Friday", 300)
        say("Sam", "ordinary chat line")
        say("Sam", "@ollie help")
        say("Sam", "ollie screenshot")
        pump(4.0)
        driver.execute_script(START_SHARE_JS)
        time.sleep(1.5)
        say("Priya", "ollie screenshot")
        pump(8.0)
        driver.execute_script("rerender()")
        say("Priya", "thanks")
        pump(2.0)

        events = read_jsonl(out / "events.jsonl")
        commands = [e for e in events if e.get("type") == "chat_command"]
        messages = [e for e in events if e.get("type") == "chat_message"]
        frames = read_jsonl(out / "frames" / "index.jsonl")
        texts = driver.execute_script("return chatTexts()")
        kinds = [c["kind"] for c in commands]
        checks["each_command_once"] = sorted(kinds) == ["action", "bookmark", "help",
                                                        "screenshot", "screenshot"]
        checks["backlog_seen"] = any(m.get("backlog") for m in messages)
        checks["icon_text_excluded"] = not any("more_vert" in m["text"] for m in messages)
        checks["sender_from_header"] = {m["sender"] for m in messages if not m["own"]} \
            == {"Priya", "Sam"}
        checks["action_verbatim"] = any(c["kind"] == "action" and
                                        c["args"] == "Send the deck to Sam by Friday"
                                        for c in commands)
        checks["replies_sent"] = all(c.get("reply_sent") for c in commands)
        checks["replies_in_chat"] = ("Action saved" in texts and
                                     any(t.startswith("Bookmarked ") for t in texts) and
                                     "Nothing is being shared" in texts and
                                     any(t.startswith("Screenshot saved ") for t in texts))
        checks["own_replies_ignored"] = sum(1 for m in messages if m["own"]) >= 5
        checks["no_duplicates_after_rerender"] = len(messages) == len(
            {m.get("message_id") for m in messages})
        shot = [c for c in commands if c["kind"] == "screenshot"]
        checks["not_sharing_reply"] = bool(shot) and shot[0].get("reason") == "not_sharing"
        forced = [f for f in frames if f.get("forced")]
        checks["forced_frame_indexed"] = (len(shot) == 2 and shot[1].get("ok") is True and
                                          len(forced) == 1 and
                                          forced[0]["command_id"] == shot[1]["command_id"])
        tile = driver.execute_script("return window.ollieCapture.tile.state()")
        checks["tile_state_set"] = tile.get("kind") in ("screenshot", "idle")
        # The fake camera is the tile: its track must have produced frames,
        # and a simulated command must move the tile state.
        driver.set_script_timeout(10)
        camera = driver.execute_async_script(
            "const done = arguments[arguments.length - 1];"
            "navigator.mediaDevices.getUserMedia({video: true, audio: true})"
            "  .then((stream) => {"
            "    window.__cameraStream = stream;"
            "    window.ollieTile.setState({kind: 'bookmark', time: '12:34', by: 'Priya'});"
            "    setTimeout(() => {"
            "      const devices = window.ollieVirtualDevices;"
            "      done({frames: devices ? devices.frames() : -1,"
            "            tracks: stream.getVideoTracks().length,"
            "            size: window.ollieTile ? window.ollieTile.size : null});"
            "    }, 600);"
            "  })"
            "  .catch((error) => done({error: String(error)}));")
        checks["camera_track_frames"] = int(camera.get("frames") or 0) > 0
        checks["camera_tile_size"] = camera.get("size") == {"width": 1280, "height": 720}
        moved = driver.execute_script("return window.ollieTile.state()")
        checks["tile_state_changes"] = moved.get("kind") == "bookmark"
        report = {"ok": all(checks.values()), "checks": checks, "out": str(out),
                  "camera": camera,
                  "commands": [{k: c.get(k) for k in ("kind", "args", "sender", "ok",
                                                      "reason", "reply", "reply_sent")}
                               for c in commands],
                  "chat_texts": texts, "frames": len(frames), "forced": forced}
        print(json.dumps(report, indent=1))
        return 0 if report["ok"] else 1
    finally:
        if session is not None:
            session.close()
        server.stop()
        store.close()
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
