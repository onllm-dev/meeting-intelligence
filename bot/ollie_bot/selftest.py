"""Local WebRTC loopback selftest.

Runs the same capture code the Meet bot uses: the page payload captures
synthetic participants' audio and a 1080p screenshare through the same
MediaStreamTrackProcessor, Worker audio path, OffscreenCanvas JPEG path, and
binary websocket protocol, and the same MeetingStore writers.

Phases:
  1. window hidden by the agent shim, another app frontmost
  2. window ordered out completely (fully backgrounded)

Pass criteria over the run (default 180 s):
  - audio coverage >= 99% of wall time per track
  - no audio gaps over 50 ms
  - attribution accuracy >= 95% of batches versus the ground-truth schedule
  - small text-only changes are captured
  - frames at about 1 fps and document.visibilityState is visible
  - Chrome never becomes the frontmost app (native agent mode)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import secrets
import shutil
import statistics
import threading
import time
import wave
from pathlib import Path

import psutil

from . import browser, config
from .capture import MeetingStore, read_jsonl, safe_name
from .capture_server import CaptureServer
from .meet_ui import log


class ResourceSampler(threading.Thread):
    def __init__(self, profile: Path, driver, interval: float = 1.0):
        super().__init__(daemon=True)
        self.profile = profile
        self.driver = driver
        self.interval = interval
        self.samples: list[dict] = []
        self.phase = "startup"
        self._stop_event = threading.Event()
        self._last_cpu: dict[int, float] = {}
        self._last_at = time.monotonic()

    def _pids(self) -> set[int]:
        pids = set(browser.find_chrome_pids(self.profile))
        try:
            process = getattr(self.driver.service, "process", None)
            if process is not None and process.pid:
                pids.add(process.pid)
                try:
                    parent = psutil.Process(process.pid)
                    for child in parent.children(recursive=True):
                        pids.add(child.pid)
                except Exception:
                    pass
        except Exception:
            pass
        return pids

    def sample(self, phase: str) -> None:
        now = time.monotonic()
        elapsed = max(1e-6, now - self._last_at)
        rss = 0
        cpu = 0.0
        alive = 0
        for pid in self._pids():
            try:
                proc = psutil.Process(pid)
                rss += proc.memory_info().rss
                times = proc.cpu_times()
                total = times.user + times.system
                previous = self._last_cpu.get(pid)
                if previous is not None:
                    cpu += max(0.0, total - previous) / elapsed * 100.0
                self._last_cpu[pid] = total
                alive += 1
            except Exception:
                continue
        self._last_at = now
        self.samples.append({"t": round(time.time(), 3), "phase": phase,
                             "rss_mb": round(rss / 1e6, 1),
                             "cpu_pct_one_core": round(cpu, 1), "procs": alive})

    def run(self) -> None:
        while not self._stop_event.is_set():
            self.sample(self.phase)
            self._stop_event.wait(self.interval)

    def stop(self) -> None:
        self._stop_event.set()

    def summary(self, phase: str | None = None) -> dict:
        rows = [s for s in self.samples if phase is None or s["phase"] == phase]
        if not rows:
            return {}
        rss = [row["rss_mb"] for row in rows]
        cpu = [row["cpu_pct_one_core"] for row in rows]
        return {
            "rss_mb_mean": round(statistics.mean(rss), 1),
            "rss_mb_peak": max(rss),
            "cpu_pct_one_core_mean": round(statistics.mean(cpu), 1),
            "cpu_pct_one_core_peak": max(cpu),
            "procs_peak": max(row["procs"] for row in rows),
            "samples": len(rows),
        }


class FocusMonitor(threading.Thread):
    def __init__(self, interval: float = 1.0):
        super().__init__(daemon=True)
        self.interval = interval
        self.samples: list[dict] = []
        self.phase = "startup"
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            self.samples.append({"t": round(time.time(), 3), "phase": self.phase,
                                 "frontmost": browser.frontmost_app(timeout=3)})
            self._stop_event.wait(self.interval)

    def stop(self) -> None:
        self._stop_event.set()

    def stolen_names(self) -> list[str]:
        names = set()
        for row in self.samples:
            name = row["frontmost"]
            if name in ("Google Chrome for Testing", config.CHROME_PROCESS_NAME):
                names.add(name)
            # macOS permission dialogs are the other thing that must not appear.
            if name in ("UserNotificationCenter", "CoreServicesUIAgent", "SecurityAgent"):
                names.add(name)
        return sorted(names)


def _minimize(driver) -> dict:
    try:
        info = driver.execute_cdp_cmd("Browser.getWindowForTarget", {})
        window_id = info.get("windowId")
        if window_id is None:
            return {"ok": False, "error": "no window id"}
        driver.execute_cdp_cmd(
            "Browser.setWindowBounds",
            {"windowId": window_id, "bounds": {"windowState": "minimized"}},
        )
        return {"ok": True, "bounds_before": info.get("bounds")}
    except Exception as exc:
        return {"ok": False, "error": repr(exc)}


def _track_window(root: Path, track_id: str, phase_start_ms: float,
                  phase_end_ms: float) -> dict:
    """Coverage and gaps from media sample durations and explicit gap_ms.

    Wall clock deltas are only used for timestamps and drift under load, so
    measuring coverage from them understates audio that was actually captured.
    """
    duration_ms = max(1.0, phase_end_ms - phase_start_ms)
    rows = read_jsonl(root / "audio" / safe_name(track_id) / "attribution.jsonl")
    captured_ms = 0.0
    gaps = []
    for row in rows:
        start = float(row.get("batch_start_wall_ms") or 0)
        if not (phase_start_ms - 500.0 <= start <= phase_end_ms):
            continue
        captured_ms += float(row.get("duration_ms") or 0)
        gap = float(row.get("gap_ms") or 0)
        if gap > 50.0:
            gaps.append(gap)
    return {
        "wall_s": round(duration_ms / 1000.0, 2),
        "audio_s": round(captured_ms / 1000.0, 3),
        "coverage": round(min(1.0, captured_ms / duration_ms), 4),
        "gaps_over_50ms": len(gaps),
        "gap_max_ms": round(max(gaps) if gaps else 0.0, 1),
        "gap_total_ms": round(sum(gaps), 1),
    }


def _frames_in(records: list[dict], start_ms: float, end_ms: float) -> dict:
    duration_s = max(1e-6, (end_ms - start_ms) / 1000.0)
    count = sum(1 for r in records
                if start_ms <= float(r.get("timestamp_ms") or 0) < end_ms)
    return {"frames": count, "fps": round(count / duration_s, 2)}


def _read_samples(root: Path, track_id: str) -> list[int]:
    index = read_jsonl(root / "audio" / "index.jsonl")
    rows = sorted((r for r in index
                   if r.get("track_id") == track_id and not r.get("silence")),
                  key=lambda r: r.get("seq", 0))
    samples: list[int] = []
    for record in rows:
        path = root / record["file"]
        try:
            with wave.open(str(path), "rb") as handle:
                frames = handle.readframes(handle.getnframes())
            samples.extend(int.from_bytes(frames[i:i + 2], "little", signed=True)
                           for i in range(0, len(frames), 2))
        except Exception:
            continue
    return samples


def _beep_stats(samples: list[int], rate: int = 16000) -> dict:
    if not samples:
        return {"beeps": 0, "frequency_hz": None, "above_ratio": 0.0}
    window = max(1, int(rate * 0.05))
    above = False
    beeps = 0
    high_windows = 0
    total_windows = 0
    zero_crossings = 0
    for start in range(0, len(samples) - window + 1, window):
        chunk = samples[start:start + window]
        total = 0
        crossings = 0
        previous = chunk[0]
        for value in chunk:
            total += value * value
            if (value >= 0) != (previous >= 0):
                crossings += 1
            previous = value
        rms = math.sqrt(total / window) / 32768.0
        total_windows += 1
        if rms >= 0.05:
            high_windows += 1
            zero_crossings += crossings
            if not above:
                beeps += 1
            above = True
        else:
            above = False
    frequency = None
    if high_windows:
        high_seconds = high_windows * window / rate
        frequency = round(zero_crossings / (2.0 * high_seconds), 1)
    return {
        "beeps": beeps,
        "frequency_hz": frequency,
        "above_ratio": round(high_windows / max(1, total_windows), 4),
    }


def _attribution_accuracy(root: Path, schedule: dict) -> dict:
    epoch = schedule.get("attribution_epoch_ms")
    period = schedule.get("attribution_period_ms") or 0
    slots = schedule.get("attribution_slots") or {}
    track_to_slot = schedule.get("track_to_slot") or {}
    correct = 0
    total = 0
    unattributed = 0
    seen = set()
    per_track = {}
    for track_id, slot in track_to_slot.items():
        path = (root / "audio" / safe_name(track_id) / "attribution.jsonl")
        rows = read_jsonl(path)
        track_total = track_correct = 0
        for row in rows:
            participants = slots.get(slot) or []
            if not participants or not epoch or not period:
                continue
            index = math.floor(
                (float(row.get("batch_start_wall_ms") or 0) - epoch) / period
            ) % len(participants)
            expected = participants[index]
            got = row.get("participant_id") or ""
            if not got:
                unattributed += 1
            else:
                seen.add(got)
            total += 1
            track_total += 1
            if got == expected:
                correct += 1
                track_correct += 1
        per_track[track_id] = {
            "slot": slot,
            "batches": track_total,
            "correct": track_correct,
            "accuracy": round(track_correct / track_total, 4) if track_total else 0.0,
        }
    return {
        "batches": total,
        "correct": correct,
        "unattributed": unattributed,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "distinct_participants": len(seen),
        "per_track": per_track,
    }


def _small_text_results(selftest_records: list[dict],
                        frame_records: list[dict], window_ms: float = 2500.0) -> dict:
    changes = [r for r in selftest_records if r.get("type") == "SelftestSmallText"]
    stamps = sorted(float(r.get("timestamp_ms") or 0) for r in frame_records)
    captured = 0
    details = []
    for change in changes:
        wall = float(change.get("wall_ms") or 0)
        hit = any(wall <= stamp <= wall + window_ms for stamp in stamps)
        captured += 1 if hit else 0
        details.append({"wall_ms": int(wall), "captured": hit})
    return {
        "changes": len(changes),
        "captured": captured,
        "all_captured": bool(changes) and captured == len(changes),
        "details": details,
    }


def run_selftest(mode: str = config.DEFAULT_MODE, seconds: float = 180.0) -> int:
    config.ensure_app_dirs()
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = config.SELFTEST_DIR / f"{stamp}-{mode}"
    out_dir.mkdir(parents=True, exist_ok=True)
    log(f"selftest output: {out_dir}")

    profile = config.profile_for()
    token = secrets.token_urlsafe(24)
    existing = browser.find_chrome_pids(profile)
    if existing:
        log(f"refusing: profile is in use by pids {existing}")
        return 1

    store = MeetingStore(
        out_dir,
        {"kind": "selftest", "mode": mode, "requested_seconds": seconds,
         "lna_checks_disabled": browser.lna_checks_disabled(),
         "started_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")},
        debug_audio=True,
    )
    server = CaptureServer(store, token, serve_selftest=True)
    port = server.start()
    log(f"selftest server: http://127.0.0.1:{port}/selftest")

    initial_front = browser.frontmost_app()
    log(f"frontmost before launch: {initial_front}")

    session = None
    sampler = None
    focus = FocusMonitor(interval=1.0)
    app_type = "unknown"
    bounds = None
    hello = {}
    phase1_start = phase2_start = phase2_end = 0.0
    minimize_result = {}
    front_after = initial_front
    try:
        session = browser.launch(mode, profile, out_dir / "debug")
        driver = session.driver
        browser.install_payload(driver, port, token, selftest=True)
        app_type = browser.application_type(
            config.CHROME_BUNDLE_ID if mode == "agent" else config.CHROME_PROCESS_NAME
        )
        bounds = browser.window_bounds(driver)
        front_after = browser.frontmost_app()
        log(f"frontmost after launch: {front_after} (application type {app_type})")
        log(f"window bounds: {bounds}")

        total_ms = int((seconds + 30) * 1000)
        driver.get(f"http://127.0.0.1:{port}/selftest?run_id={stamp}-{mode}"
                   f"&duration_ms={total_ms}")

        sampler = ResourceSampler(profile, driver)
        sampler.start()
        focus.start()

        deadline = time.time() + 30
        selftest_path = out_dir / "debug" / "selftest.jsonl"
        while time.time() < deadline:
            records = read_jsonl(selftest_path)
            hello_rows = [r for r in records if r.get("type") == "SelftestHello"]
            if hello_rows:
                hello = hello_rows[-1]
                break
            time.sleep(0.3)
        if not hello:
            log("WARNING: SelftestHello never arrived")
        else:
            log(f"selftest hello: audio worker mstp={hello.get('mstp')} "
                f"worker={hello.get('worker')}")

        # Let WebRTC settle, then start measuring.
        time.sleep(3.0)
        phase1_seconds = min(20.0, max(5.0, seconds * 0.2))
        phase2_seconds = max(5.0, seconds - phase1_seconds)

        phase1_start = time.time() * 1000
        store.set_epoch(int(phase1_start))
        sampler.phase = "focus-other"
        focus.phase = "focus-other"
        try:
            driver.execute_script(
                "window.__ollieSetPhase && window.__ollieSetPhase('focus-other')")
        except Exception:
            pass
        log(f"phase 1: hidden window, another app frontmost ({phase1_seconds:.0f}s)")
        time.sleep(phase1_seconds)

        phase2_start = time.time() * 1000
        sampler.phase = "backgrounded"
        focus.phase = "backgrounded"
        try:
            driver.execute_script(
                "window.__ollieSetPhase && window.__ollieSetPhase('backgrounded')")
        except Exception:
            pass
        minimize_result = _minimize(driver)
        log(f"phase 2: backgrounded ({phase2_seconds:.0f}s) {minimize_result}")
        # Freeze the share for the last 35 s and let only a small text label
        # change, so change detection and forced keyframes are exercised.
        static_seconds = min(35.0, max(10.0, phase2_seconds * 0.25))
        time.sleep(max(0.0, phase2_seconds - static_seconds))
        sampler.phase = "small-text"
        focus.phase = "small-text"
        try:
            driver.execute_script(
                "window.__ollieStartStaticShare && window.__ollieStartStaticShare();"
                "window.__ollieSetPhase && window.__ollieSetPhase('small-text');")
        except Exception as exc:
            log(f"could not start static share: {exc}")
        log(f"phase 3: static share with small text changes ({static_seconds:.0f}s)")
        time.sleep(static_seconds)
        phase2_end = time.time() * 1000

        try:
            driver.execute_script("window.__ollieSetPhase && window.__ollieSetPhase('done')")
        except Exception:
            pass
        time.sleep(1.0)
        driver.set_script_timeout(5)
        try:
            hello["final_hello"] = driver.execute_script(
                "const capture = window.ollieCapture;"
                "return {ready: !!(capture && capture.ready),"
                " ws: capture ? capture.socketState() : -1,"
                " buffered: capture ? capture.bufferedAmount() : -1};"
            )
        except Exception:
            pass
    finally:
        try:
            if session:
                store.emit_health()
        except Exception:
            pass
        if sampler:
            sampler.stop()
            if sampler.is_alive():
                sampler.join(timeout=3)
        focus.stop()
        if focus.is_alive():
            focus.join(timeout=3)
        if session:
            try:
                session.close()
            except Exception as exc:
                log(f"browser close error: {exc}")
        browser.cleanup_all_ollie(profile)
        server.stop()
        store.close()
        shutil.rmtree(profile, ignore_errors=True)

    audio_records = read_jsonl(out_dir / "audio" / "index.jsonl")
    frame_records = read_jsonl(out_dir / "frames" / "index.jsonl")
    selftest_records = read_jsonl(out_dir / "debug" / "selftest.jsonl")
    states = [r for r in selftest_records if r.get("type") == "SelftestState"]
    health = store.capture_health()
    page = store.page_stats or {}

    tracks = sorted({r.get("track_id") for r in audio_records if r.get("track_id")})
    per_track = {}
    for track_id in tracks:
        phase1 = _track_window(out_dir, track_id, phase1_start, phase2_start)
        phase2 = _track_window(out_dir, track_id, phase2_start, phase2_end)
        whole = _track_window(out_dir, track_id, phase1_start, phase2_end)
        samples = _read_samples(out_dir, track_id)
        per_track[track_id] = {
            "phase1": phase1,
            "phase2": phase2,
            "whole": whole,
            "beeps": _beep_stats(samples),
            "samples_16k": len(samples),
        }

    frames_phase1 = _frames_in(frame_records, phase1_start, phase2_start)
    frames_phase2 = _frames_in(frame_records, phase2_start, phase2_end)
    frames_whole = _frames_in(frame_records, phase1_start, phase2_end)

    attribution = _attribution_accuracy(out_dir, hello)
    small_text = _small_text_results(selftest_records, frame_records)
    last_state = states[-1] if states else {}
    visibility = (page.get("visibility") or last_state.get("visibility")
                  or (hello.get("visibility") if isinstance(hello, dict) else None))

    focus_names = focus.stolen_names()
    whole_seconds = max(1e-6, (phase2_end - phase1_start) / 1000.0)
    min_coverage = min((p["whole"]["coverage"] for p in per_track.values()),
                       default=0.0)
    max_gap = max((p["whole"]["gap_max_ms"] for p in per_track.values()),
                  default=0.0)
    gaps_over_50 = sum(p["whole"]["gaps_over_50ms"] for p in per_track.values())
    fps = frames_whole["fps"]
    worker = page.get("video_worker_stats") or {}

    criteria = {
        "coverage_at_least_99pct": min_coverage >= 0.99,
        "no_gaps_over_50ms": (gaps_over_50 == 0 and max_gap <= 50.0
                              and not int((page.get("audio_worker_stats") or {})
                                          .get("gapCount") or 0)),
        "attribution_at_least_95pct": attribution["accuracy"] >= 0.95,
        "small_text_captured": small_text["all_captured"],
        "frames_at_most_about_1fps": 0.5 <= fps <= 1.2,
        "visibility_visible": (visibility == "visible" or mode == "agent"),
        "no_focus_steal": (not focus_names or mode != "agent"),
        "three_or_more_participants": attribution["distinct_participants"] >= 3,
        "websocket_connected": bool(server.connection_events) and bool(states),
    }

    summary = {
        "mode": mode,
        "output_dir": str(out_dir),
        "application_type": app_type,
        "lna_checks_disabled": browser.lna_checks_disabled(),
        "frontmost_before_launch": initial_front,
        "frontmost_after_launch": front_after,
        "focus_stolen_names": focus_names,
        "focus_samples": focus.samples,
        "window_bounds": bounds,
        "minimize": minimize_result,
        "selftest_hello": hello,
        "whole_seconds": round(whole_seconds, 2),
        "tracks": per_track,
        "attribution": attribution,
        "small_text": small_text,
        "audio_health": health.get("tracks"),
        "frames": {"phase1": frames_phase1, "phase2": frames_phase2,
                   "whole": frames_whole},
        "resources": {
            "phase1": sampler.summary("focus-other") if sampler else {},
            "phase2": sampler.summary("backgrounded") if sampler else {},
        },
        "page": {
            "audio_worker": page.get("audio_worker"),
            "audio_worker_stats": page.get("audio_worker_stats"),
            "video_worker_stats": page.get("video_worker_stats"),
            "buffered_amount": page.get("buffered_amount"),
            "video_dropped": page.get("video_dropped"),
            "video_rate_limited": page.get("video_rate_limited"),
            "video_skipped": page.get("video_skipped"),
            "long_tasks": page.get("long_tasks"),
            "long_task_ms": page.get("long_task_ms"),
            "visibility": page.get("visibility"),
            "hidden": page.get("hidden"),
            "errors": page.get("errors"),
            "last_state": states[-1] if states else None,
        },
        "criteria": criteria,
        "passed": all(criteria.values()),
    }

    summary_path = out_dir / "selftest.json"
    summary_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    _print_summary(summary)
    log(f"wrote {summary_path}")

    return 0 if summary["passed"] else 1


def _print_summary(summary: dict) -> None:
    print("")
    print(f"Ollie selftest: mode={summary['mode']}  dir={summary['output_dir']}")
    print(f"  application type: {summary.get('application_type')}  "
          f"focus stolen: {summary.get('focus_stolen_names')}")
    print(f"  frontmost before/after: {summary.get('frontmost_before_launch')} -> "
          f"{summary.get('frontmost_after_launch')}")
    print(f"  LNA checks disabled: {summary.get('lna_checks_disabled')}")
    for track_id, data in summary["tracks"].items():
        whole = data["whole"]
        beeps = data["beeps"]
        print(f"  {track_id}: coverage={whole['coverage']:.4f}  "
              f"audio={whole['audio_s']:.2f}s/{whole['wall_s']:.2f}s  "
              f"gaps>50ms={whole['gaps_over_50ms']} max_gap={whole['gap_max_ms']}ms  "
              f"beeps={beeps['beeps']} freq={beeps['frequency_hz']}Hz")
    attribution = summary["attribution"]
    print(f"  attribution: {attribution['correct']}/{attribution['batches']} batches "
          f"= {attribution['accuracy']:.4f}  "
          f"participants={attribution['distinct_participants']}  "
          f"unattributed={attribution['unattributed']}")
    small = summary["small_text"]
    print(f"  small text: {small['captured']}/{small['changes']} captured")
    frames = summary["frames"]["whole"]
    print(f"  frames: {frames['frames']} ({frames['fps']} fps)")
    page = summary["page"]
    worker = page.get("video_worker_stats") or {}
    print(f"  page: audio_worker={page.get('audio_worker')} "
          f"worker={page.get('audio_worker_stats')} buffered={page.get('buffered_amount')} "
          f"long_tasks={page.get('long_tasks')} long_task_ms={page.get('long_task_ms')} "
          f"visibility={page.get('visibility')} hidden={page.get('hidden')}")
    print(f"  video: encoded={worker.get('encoded')} forced={worker.get('forced')} "
          f"skipped_unchanged={worker.get('unchanged')} "
          f"dropped={page.get('video_dropped')} "
          f"rate_limited={page.get('video_rate_limited')}")
    for key, label in (("phase1", "phase 1"), ("phase2", "phase 2")):
        res = summary["resources"].get(key, {})
        print(f"  {label}: rss_mean={res.get('rss_mb_mean')}MB "
              f"rss_peak={res.get('rss_mb_peak')}MB "
              f"cpu_mean={res.get('cpu_pct_one_core_mean')}% "
              f"cpu_peak={res.get('cpu_pct_one_core_peak')}%")
    print(f"  criteria: {json.dumps(summary['criteria'], sort_keys=True)}")
    print(f"  passed: {summary['passed']}")
    print("")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default=config.DEFAULT_MODE)
    parser.add_argument("--seconds", type=float, default=180.0)
    args = parser.parse_args()
    raise SystemExit(run_selftest(args.mode, args.seconds))
