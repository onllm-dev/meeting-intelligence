"""Command line entry point for `./ollie`.

The container (OrbStack, Linux) is the default runtime. `--native` keeps the
macOS path available for debugging.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import browser, config, container
from .bot import meeting_code, unique_output_dir
from .state import (latest_log_path, meta_state, pid_alive, read_pidfile,
                    running_bot, write_pidfile)
from .storage_guard import ensure_meetings_root


def _require_browser() -> bool:
    if not config.browser_present():
        print(config.missing_browser_message())
        return False
    return True


def _container_mode(args) -> bool:
    return not bool(getattr(args, "native", False))


def _stop_orb_if_requested(args, pidfile: dict | None = None) -> None:
    requested = bool(getattr(args, "stop_orb_after", False))
    if not requested and pidfile:
        requested = bool(pidfile.get("stop_orb_after"))
    if requested:
        print("stopping OrbStack")
        try:
            container.stop_orb()
        except container.ContainerError as exc:
            print(f"could not stop OrbStack: {exc}")


# ----------------------------------------------------------------------- join
def _join_options(args, alone_seconds: float | None) -> dict:
    return {
        "max_minutes": args.max_minutes,
        "lobby_timeout": args.lobby_timeout,
        "not_started_timeout": args.not_started_timeout,
        "alone_seconds": (alone_seconds if alone_seconds is not None
                          else args.alone_seconds),
        "warmup": args.warmup,
        "join_dwell": args.join_dwell,
        "block_retries": args.block_retries,
        "block_backoff": args.block_backoff,
        "video_pixel_delta": args.video_pixel_delta,
        "video_change_ratio": args.video_change_ratio,
        "video_keyframe_seconds": args.video_keyframe_seconds,
        "camera_on": args.camera_on,
        "extra_flags": args.extra_flag,
    }


def _join_container(args, code: str, output_dir: Path, log_path: Path,
                    alone_seconds: float | None = None) -> int:
    name = container.container_name(code)
    if container.container_exists(name) and \
            container.container_state(name).get("Status") == "running":
        print(f"already running in container {name}")
        print("status: ./ollie status    leave: ./ollie leave")
        return 1
    options = _join_options(args, alone_seconds)
    options["code"] = code
    try:
        result = container.run_join(args.meet_url, output_dir, args.name, options)
    except container.ContainerError as exc:
        print(f"container join failed: {exc}")
        return 1

    write_pidfile({
        "pid": 0,
        "mode": "container",
        "container": result["name"],
        "container_id": result.get("id"),
        "meeting_url": args.meet_url,
        "meeting_code": code,
        "output_dir": str(output_dir),
        "log_path": str(log_path),
        "mode_flag": "headed",
        "name": args.name,
        "stop_orb_after": bool(args.stop_orb_after),
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(
            timespec="milliseconds"),
    })

    time.sleep(2.0)
    state = container.container_state(result["name"])
    if state.get("Status") != "running":
        print(f"container exited immediately (status {state.get('Status')})")
        container.container_logs(result["name"], lines=40)
        return 1

    print("Ollie joined in the OrbStack container")
    print(f"  container: {result['name']}")
    print(f"  meeting:   {args.meet_url}  ({code})")
    print(f"  output:    {output_dir}")
    print(f"  log:       {log_path}")
    print("  status:    ./ollie status")
    print("  leave:     ./ollie leave")
    return 0


def cmd_join(args) -> int:
    config.ensure_app_dirs()
    try:
        code = meeting_code(args.meet_url)
    except ValueError as exc:
        print(f"error: {exc}")
        return 1

    root = config.meetings_root()
    guard = ensure_meetings_root(str(root))
    if not guard.ok:
        print("REFUSING TO START: the meeting folder is not safely writable.")
        print(f"  root: {root}")
        print(f"  why:  {guard.message}")
        print("Fix the folder or set OLLIE_MEETINGS_ROOT to a writable path and retry.")
        return 1
    for warning in guard.warnings:
        print(f"warning: {warning}")

    active = running_bot()
    if active:
        print(f"already running: pid {active.get('pid')}  {active.get('meeting_url')}")
        print("status: ./ollie status    leave: ./ollie leave")
        return 1

    output_dir = unique_output_dir(root, code)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = config.LOG_DIR / f"ollie-{stamp}-{code}.log"
    config.LATEST_LOG.write_text(str(log_path), encoding="utf-8")

    alone_seconds = args.alone_seconds
    if args.alone_minutes is not None:
        alone_seconds = args.alone_minutes * 60.0

    if _container_mode(args):
        guard = ensure_meetings_root(str(output_dir))
        if not guard.ok:
            print(f"REFUSING TO START: {guard.message}")
            return 1
        log_path.write_text("container runtime; logs: docker logs\n", encoding="utf-8")
        return _join_container(args, code, output_dir, log_path,
                               alone_seconds=alone_seconds)

    if not _require_browser():
        return 1
    # A forced stop can leave Chrome and chromedriver behind; clear them before
    # every native join. The persistent profile is included so a ghost Chrome
    # cannot hold its lock.
    leftovers = browser.cleanup_all_ollie(config.bot_profile_dir())
    if leftovers["chrome"] or leftovers["chromedriver"]:
        print(f"cleaned up leftovers: {leftovers}")

    argv = [
        sys.executable, "-m", "ollie_bot.bot",
        "--url", args.meet_url,
        "--output-dir", str(output_dir),
        "--name", args.name,
        "--max-minutes", str(args.max_minutes),
        "--mode", args.mode,
        "--lobby-timeout", str(args.lobby_timeout),
        "--not-started-timeout", str(args.not_started_timeout),
        "--alone-seconds", str(alone_seconds),
        "--join-dwell", str(args.join_dwell),
        "--block-retries", str(args.block_retries),
        "--block-backoff", str(args.block_backoff),
        "--video-pixel-delta", str(args.video_pixel_delta),
        "--video-change-ratio", str(args.video_change_ratio),
        "--video-keyframe-seconds", str(args.video_keyframe_seconds),
    ]
    if not args.warmup:
        argv.append("--no-warmup")
    if not args.camera_on:
        argv.append("--no-camera")
    for flag in args.extra_flag:
        argv.extend(["--extra-flag", flag])

    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    with open(log_path, "ab", buffering=0) as log_handle:
        process = subprocess.Popen(
            argv,
            cwd=str(config.PROJECT_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )

    write_pidfile({
        "pid": process.pid,
        "mode": "native",
        "meeting_url": args.meet_url,
        "meeting_code": code,
        "output_dir": str(output_dir),
        "log_path": str(log_path),
        "mode_flag": args.mode,
        "name": args.name,
        "stop_orb_after": bool(args.stop_orb_after),
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(
            timespec="milliseconds"),
    })

    time.sleep(1.5)
    if process.poll() is not None:
        print(f"bot exited immediately with code {process.returncode}")
        print(f"log: {log_path}")
        try:
            tail = subprocess.run(["tail", "-n", "30", str(log_path)],
                                  capture_output=True, text=True, timeout=5)
            print(tail.stdout)
        except Exception:
            pass
        return 1

    print("Ollie joined as a background process (native macOS)")
    print(f"  pid:     {process.pid}")
    print(f"  meeting: {args.meet_url}  ({code})")
    print(f"  output:  {output_dir}")
    print(f"  log:     {log_path}")
    print("  status:  ./ollie status")
    print("  leave:   ./ollie leave")
    return 0


# --------------------------------------------------------------------- status
def _container_running(pidfile: dict) -> bool:
    name = pidfile.get("container")
    if not name:
        return False
    return container.container_state(name).get("Status") == "running"


def cmd_status(_args) -> int:
    data = read_pidfile()
    if not data:
        print("not running (no pidfile)")
        path = latest_log_path()
        if path:
            print(f"last log: {path}")
        return 0
    if data.get("mode") == "container":
        name = data.get("container") or "?"
        state = container.container_state(name)
        running = state.get("Status") == "running"
        print(f"{'running' if running else 'stopped'}: container {name}"
              f" ({state.get('Status') or 'missing'})")
        print(f"  meeting: {data.get('meeting_url')}  ({data.get('meeting_code')})")
        print(f"  started: {data.get('started_at')}")
        print(f"  output:  {data.get('output_dir')}")
        meta = meta_state(data.get("output_dir"))
        if meta:
            detail = meta.get("state_detail")
            print(f"  state:   {meta.get('state')}"
                  + (f" ({detail})" if detail else ""))
            if meta.get("leave_reason"):
                print(f"  reason:  {meta.get('leave_reason')}"
                      + (f" (outcome {meta.get('outcome')})"
                         if meta.get("outcome") else ""))
            if meta.get("ended_at"):
                print(f"  ended:   {meta.get('ended_at')}")
            print(f"  counts:  {json.dumps(meta.get('counts') or {}, sort_keys=True)}")
            health = meta.get("capture_health") or {}
            if health:
                print(f"  capture: {json.dumps(health, sort_keys=True)[:500]}")
        else:
            print("  state:   (no meta.json yet)")
        return 0

    pid = int(data.get("pid") or -1)
    alive = pid_alive(pid)
    meta = meta_state(data.get("output_dir"))
    print(f"{'running' if alive else 'stopped'}: pid {pid}")
    print(f"  meeting: {data.get('meeting_url')}  ({data.get('meeting_code')})")
    print(f"  mode:    {data.get('mode_flag')}")
    print(f"  started: {data.get('started_at')}")
    print(f"  output:  {data.get('output_dir')}")
    print(f"  log:     {data.get('log_path')}")
    if meta:
        detail = meta.get("state_detail")
        print(f"  state:   {meta.get('state')}" +
              (f" ({detail})" if detail else ""))
        if meta.get("leave_reason"):
            print(f"  reason:  {meta.get('leave_reason')}"
                  + (f" (outcome {meta.get('outcome')})"
                     if meta.get("outcome") else ""))
        if meta.get("ended_at"):
            print(f"  ended:   {meta.get('ended_at')}")
        print(f"  counts:  {json.dumps(meta.get('counts') or {}, sort_keys=True)}")
        health = meta.get("capture_health") or {}
        if health:
            print(f"  capture: {json.dumps(health, sort_keys=True)[:500]}")
    else:
        print("  state:   (no meta.json yet)")
    if not alive:
        print("  note: pidfile is stale; the bot is not running")
    return 0


# ---------------------------------------------------------------------- leave
def cmd_leave(args) -> int:
    data = running_bot()
    if not data:
        print("not running")
        _stop_orb_if_requested(args)
        return 0

    if data.get("mode") == "container":
        name = data.get("container")
        print(f"stopping container {name} (SIGTERM for a graceful leave and flush)")
        try:
            result = container.stop_container(name, grace=45)
        except container.ContainerError as exc:
            print(f"container stop failed: {exc}")
            return 1
        if result.get("kill_sent"):
            print("still running after 45 s; SIGKILL sent and container removed")
        meta = meta_state(data.get("output_dir"))
        print(f"final state: {meta.get('state')}  "
              f"reason={meta.get('leave_reason')}  exit={meta.get('exit_code')}")
        print(f"ended: {meta.get('ended_at')}")
        print(f"output: {data.get('output_dir')}")
        _stop_orb_if_requested(args, data)
        return 0

    pid = int(data["pid"])
    print(f"sending SIGTERM to {pid} (graceful leave and flush)")
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        print(f"could not signal: {exc}")
    deadline = time.time() + 45
    while time.time() < deadline:
        if not pid_alive(pid):
            break
        time.sleep(0.5)
    if pid_alive(pid):
        print("still running after 45 s; sending SIGKILL")
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        time.sleep(1)
    # SIGKILL skips the bot's cleanup; kill its Chrome and chromedriver here.
    leftovers = browser.cleanup_all_ollie(config.bot_profile_dir())
    if leftovers["chrome"] or leftovers["chromedriver"]:
        print(f"cleaned up leftovers: {leftovers}")
    meta = meta_state(data.get("output_dir"))
    print(f"final state: {meta.get('state')}  "
          f"reason={meta.get('leave_reason')}  exit={meta.get('exit_code')}")
    print(f"ended: {meta.get('ended_at')}")
    print(f"output: {data.get('output_dir')}")
    _stop_orb_if_requested(args, data)
    return 0


# ----------------------------------------------------------------------- logs
def cmd_logs(args) -> int:
    data = read_pidfile() or {}
    if data.get("mode") == "container" and data.get("container"):
        if not container.container_exists(data["container"]):
            print(f"container {data['container']} no longer exists")
            return 1
        return container.container_logs(data["container"], lines=args.lines,
                                        follow=args.follow)
    path = data.get("log_path")
    if not path or not Path(path).exists():
        latest = latest_log_path()
        path = str(latest) if latest else None
    if not path or not Path(path).exists():
        print("no log file found")
        return 1
    command = ["tail", "-n", str(args.lines)]
    if args.follow:
        command.append("-f")
    command.append(path)
    try:
        return subprocess.call(command)
    except KeyboardInterrupt:
        return 0


# ------------------------------------------------------------------- selftest
def cmd_selftest(args) -> int:
    config.ensure_app_dirs()
    if _container_mode(args):
        try:
            code = container.run_selftest(args.seconds)
        except container.ContainerError as exc:
            print(f"container selftest failed: {exc}")
            return 1
        _stop_orb_if_requested(args)
        return code

    from .selftest import run_selftest

    if not _require_browser():
        return 1
    if running_bot():
        print("a bot is running; leave it before running selftest")
        return 1
    leftovers = browser.cleanup_all_ollie()
    if leftovers["chrome"] or leftovers["chromedriver"]:
        print(f"cleaned up leftovers: {leftovers}")
    code = run_selftest(args.mode, args.seconds)
    _stop_orb_if_requested(args)
    return code


def cmd_prejoin(args) -> int:
    config.ensure_app_dirs()
    if _container_mode(args):
        try:
            code = container.run_prejoin(args.url, args.timeout)
        except container.ContainerError as exc:
            print(f"container prejoin failed: {exc}")
            return 1
        _stop_orb_if_requested(args)
        return code

    from .prejoin import run_prejoin

    if not _require_browser():
        return 1
    if running_bot():
        print("a bot is running; leave it before checking pre-join")
        return 1
    leftovers = browser.cleanup_all_ollie()
    if leftovers["chrome"] or leftovers["chromedriver"]:
        print(f"cleaned up leftovers: {leftovers}")
    return run_prejoin(args.mode, args.url, args.timeout)


# ---------------------------------------------------------------------- build
def cmd_build(args) -> int:
    try:
        info = container.build_image(args.tag)
    except container.ContainerError as exc:
        print(f"build failed: {exc}")
        return 1
    print(f"built {info['tag']}: {info['size']} in {info['build_s']}s")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ollie", description="Lean Google Meet capture bot "
                                  "(OrbStack container by default)")
    sub = parser.add_subparsers(dest="command", required=True)

    join = sub.add_parser("join", help="join a meeting (container, detached)")
    join.add_argument("meet_url")
    join.add_argument("--name", default="Ollie")
    join.add_argument("--max-minutes", type=float, default=180)
    join.add_argument("--mode", default=config.DEFAULT_MODE,
                      choices=["agent", "headless", "headed"],
                      help="native only")
    join.add_argument("--lobby-timeout", type=float, default=15,
                      help="minutes to wait in the lobby")
    join.add_argument("--not-started-timeout", type=float, default=20,
                      help="minutes to retry when the meeting has not started")
    join.add_argument("--alone-seconds", type=float,
                      default=config.ALONE_TIMEOUT_S,
                      help="leave after this many seconds alone; 0 disables")
    join.add_argument("--alone-minutes", type=float, default=None,
                      help="deprecated alias: alone timeout in minutes")
    join.add_argument("--video-pixel-delta", type=float,
                      default=config.VIDEO_PIXEL_DELTA,
                      help="per-pixel luma delta for screenshare change detection")
    join.add_argument("--video-change-ratio", type=float,
                      default=config.VIDEO_MIN_CHANGED_RATIO,
                      help="fraction of thumbnail pixels that must change")
    join.add_argument("--video-keyframe-seconds", type=float,
                      default=config.VIDEO_FORCE_KEYFRAME_S,
                      help="force a screenshare keyframe at this interval")
    join.add_argument("--no-warmup", dest="warmup", action="store_false",
                      help="skip the google.com warm-up visit before the meeting")
    join.add_argument("--no-camera", dest="camera_on", action="store_false",
                      default=config.CAMERA_ON,
                      help="turn the camera off instead of showing the tile")
    join.add_argument("--join-dwell", type=float, default=2.5,
                      help="seconds to pause and move the pointer before the "
                           "join click (default 2.5)")
    join.add_argument("--block-retries", type=int, default=1,
                      help="retries after Google's guest risk block (default 1)")
    join.add_argument("--block-backoff", type=float, default=90.0,
                      help="seconds to wait before a risk-block retry (default 90)")
    join.add_argument("--extra-flag", action="append", default=[])
    join.add_argument("--native", action="store_true",
                      help="use the native macOS debug runtime")
    join.add_argument("--stop-orb-after", action="store_true",
                      help="stop OrbStack when the container exits (honored by leave)")
    join.set_defaults(func=cmd_join)

    status = sub.add_parser("status", help="show the running bot")
    status.set_defaults(func=cmd_status)

    leave = sub.add_parser("leave", help="leave gracefully and flush output")
    leave.add_argument("--stop-orb-after", action="store_true")
    leave.set_defaults(func=cmd_leave)

    logs = sub.add_parser("logs", help="show the bot log")
    logs.add_argument("--follow", "-f", action="store_true")
    logs.add_argument("--lines", "-n", type=int, default=200)
    logs.set_defaults(func=cmd_logs)

    selftest = sub.add_parser("selftest", help="local loopback capture test")
    selftest.add_argument("--mode", default=config.DEFAULT_MODE,
                          choices=["agent", "headless", "headed"])
    selftest.add_argument("--seconds", type=float, default=180.0,
                          help="measured capture duration (default 180)")
    selftest.add_argument("--native", action="store_true")
    selftest.add_argument("--stop-orb-after", action="store_true")
    selftest.set_defaults(func=cmd_selftest)

    prejoin = sub.add_parser("prejoin",
                             help="open a Meet pre-join screen, verify capture, screenshot")
    prejoin.add_argument("--url", required=True,
                         help="a Meet link, e.g. https://meet.google.com/abc-defg-hij")
    prejoin.add_argument("--mode", default=config.DEFAULT_MODE,
                         choices=["agent", "headless", "headed"])
    prejoin.add_argument("--timeout", type=float, default=45)
    prejoin.add_argument("--native", action="store_true")
    prejoin.add_argument("--stop-orb-after", action="store_true")
    prejoin.set_defaults(func=cmd_prejoin)

    build = sub.add_parser("build", help="build the Ollie container image")
    build.add_argument("--tag", default=container.IMAGE)
    build.set_defaults(func=cmd_build)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
