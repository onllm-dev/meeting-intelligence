"""Open a Meet URL as a guest, stop at the pre-join screen, and verify capture.

This never clicks Ask to join and never joins a meeting. It starts the capture
receiver, injects the payload, opens the Meet pre-join page, calls the payload's
connect() from the page, and waits for the websocket to reach 127.0.0.1. That is
the same local-network path Meet would use, so this is the authoritative LNA
check.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import secrets
import shutil
import time

from selenium.common.exceptions import WebDriverException

from . import browser, config
from .capture import MeetingStore
from .capture_server import CaptureServer
from .meet_ui import MeetUI, log


def run_prejoin(mode: str, url: str, timeout: float = 45.0) -> int:
    config.ensure_app_dirs()
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = config.ARTIFACTS_DIR / f"prejoin-{mode}-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)

    profile = config.profile_for()
    token = secrets.token_urlsafe(24)
    existing = browser.find_chrome_pids(profile)
    if existing:
        log(f"refusing: profile {profile} is in use by pids {existing}")
        return 1

    store = MeetingStore(out_dir, {
        "kind": "prejoin",
        "mode": mode,
        "url": url,
        "lna_checks_disabled": browser.lna_checks_disabled(),
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
    })
    server = CaptureServer(store, token, serve_selftest=False)
    port = server.start()
    log(f"capture receiver on 127.0.0.1:{port} (LNA checks disabled="
        f"{browser.lna_checks_disabled()})")

    before = browser.frontmost_app()
    result = {
        "mode": mode,
        "url": url,
        "started_at": stamp,
        "frontmost_before": before,
        "lna_checks_disabled": browser.lna_checks_disabled(),
        "reached_prejoin": False,
        "ws_connected": False,
        "renderer_alive": False,
    }
    session = None
    try:
        session = browser.launch(mode, profile, out_dir / "debug")
        driver = session.driver
        driver.set_page_load_timeout(30)
        browser.install_payload(driver, port, token, selftest=False)
        try:
            driver.execute_cdp_cmd("Browser.grantPermissions", {
                "origin": "https://meet.google.com",
                "permissions": ["geolocation", "audioCapture", "displayCapture",
                                "videoCapture"],
            })
        except WebDriverException:
            pass

        result["frontmost_after_launch"] = browser.frontmost_app()
        result["application_type"] = browser.application_type(
            config.CHROME_BUNDLE_ID if mode == "agent" else config.CHROME_PROCESS_NAME
        )
        result["window_bounds"] = browser.window_bounds(driver)
        try:
            driver.get(url)
        except Exception as exc:
            result["navigation_warning"] = repr(exc)

        ui = MeetUI(driver)
        state = ui.wait_for_state(
            {"prejoin_guest_choice", "prejoin_name", "prejoin_join", "joined",
             "lobby", "blocked", "not_found", "denied", "removed", "ended",
             "unexpected"},
            timeout=timeout,
        )
        result.update({
            "state": state,
            "reached_prejoin": state in ("prejoin_guest_choice", "prejoin_name",
                                         "prejoin_join", "lobby"),
            "url_after": ui.url(),
            "title": driver.title,
            "navigator_webdriver": driver.execute_script("return navigator.webdriver;"),
            "has_name_input": ui.has_name_input(),
            "has_join_button": ui.has_join_button(),
        })

        # Connect the payload socket from the page, exactly as the bot does
        # after the Meet document exists.
        try:
            connect = driver.execute_script(
                "const capture = window.ollieCapture;"
                "if (!capture || !capture.ready) return 'not-ready';"
                "capture.connect();"
                "return 'requested';"
            )
            result["connect_call"] = connect
        except WebDriverException as exc:
            result["connect_call"] = f"failed: {exc!r}"

        deadline = time.time() + 20
        while time.time() < deadline:
            if server.connections > 0 and store.capture_hello:
                break
            time.sleep(0.25)
        result["ws_connected"] = server.connections > 0
        result["connection_events"] = server.connection_events
        result["capture_hello"] = store.capture_hello or None
        try:
            result["ws_probe"] = driver.execute_script(
                "const capture = window.ollieCapture;"
                "return {url: capture ? capture.url : null,"
                " state: capture ? capture.socketState() : -1,"
                " errors: capture ? capture.stats.errors : null,"
                " pending: capture ? capture.pendingCount() : -1};"
            )
        except WebDriverException as exc:
            result["ws_probe"] = {"error": repr(exc)}

        # Can this origin create blob Workers (Trusted Types) and load an
        # AudioWorklet module? Meet enforces a stricter policy than a local
        # page, so the answer decides which capture path is used there.
        try:
            result["worker_probe"] = driver.execute_script(
                """
                try {
                  const src = 'self.onmessage = () => {};';
                  const blob = new Blob([src], {type: 'application/javascript'});
                  let url = URL.createObjectURL(blob);
                  if (window.trustedTypes && window.trustedTypes.createPolicy) {
                    let policy;
                    try {
                      policy = window.trustedTypes.createPolicy(
                        'ollie-probe', {createScriptURL: (value) => value});
                    } catch (error) {
                      return 'policy-fail: ' + String(error);
                    }
                    url = policy.createScriptURL(url);
                  }
                  const worker = new Worker(url);
                  worker.terminate();
                  return 'worker-ok';
                } catch (error) {
                  return 'worker-fail: ' + String(error);
                }
                """
            )
        except WebDriverException as exc:
            result["worker_probe"] = f"error: {exc!r}"
        try:
            result["payload_worker_probe"] = driver.execute_script(
                """
                try {
                  if (!window.ollieCapture || !window.ollieCapture.createWorker) {
                    return 'not-exposed';
                  }
                  const worker = window.ollieCapture.createWorker(
                    'self.onmessage = () => {};', 'probe');
                  worker.terminate();
                  return 'payload-worker-ok';
                } catch (error) {
                  return 'payload-worker-fail: ' + String(error);
                }
                """
            )
        except WebDriverException as exc:
            result["payload_worker_probe"] = f"error: {exc!r}"
        try:
            driver.set_script_timeout(10)
            result["worklet_probe"] = driver.execute_async_script(
                """
                const done = arguments[arguments.length - 1];
                try {
                  const src = 'class P extends AudioWorkletProcessor { process() { return true; } }'
                    + ' registerProcessor("ollie-probe", P);';
                  const blob = new Blob([src], {type: 'application/javascript'});
                  const url = URL.createObjectURL(blob);
                  const ctx = new AudioContext();
                  ctx.audioWorklet.addModule(url)
                    .then(() => { ctx.close(); done('worklet-ok'); })
                    .catch((error) => { ctx.close(); done('worklet-fail: ' + String(error)); });
                } catch (error) {
                  done('worklet-error: ' + String(error));
                }
                """
            )
        except WebDriverException as exc:
            result["worklet_probe"] = f"error: {exc!r}"

        # If the renderer had crashed, this would raise.
        try:
            result["renderer_alive"] = driver.execute_script("return 1 + 1;") == 2
        except WebDriverException as exc:
            result["renderer_alive"] = False
            result["renderer_error"] = repr(exc)

        # Fingerprint signals that Google can use to decide whether to admit a
        # guest. Capture them on the pre-join page (allowed without joining) and
        # compare native against the container.
        try:
            driver.set_script_timeout(15)
            result["fingerprint"] = driver.execute_async_script(
                """
                const done = arguments[arguments.length - 1];
                (async () => {
                  let devices = [];
                  try {
                    devices = (await navigator.mediaDevices.enumerateDevices())
                      .map(d => ({kind: d.kind, label: d.label,
                                  has_id: !!d.deviceId}));
                  } catch (e) { devices = 'error: ' + String(e); }
                  done({
                    ua: navigator.userAgent,
                    ua_brands: navigator.userAgentData
                      ? navigator.userAgentData.brands : null,
                    ua_mobile: navigator.userAgentData
                      ? navigator.userAgentData.mobile : null,
                    platform: navigator.platform,
                    languages: navigator.languages,
                    webdriver: navigator.webdriver,
                    hardware_concurrency: navigator.hardwareConcurrency,
                    device_memory: navigator.deviceMemory,
                    plugins: navigator.plugins.length,
                    has_window_chrome: !!window.chrome,
                    devices: devices,
                    bot_output_manager: !!window.ollieVirtualDevices,
                    media_get_user_media: String(
                      navigator.mediaDevices &&
                      navigator.mediaDevices.getUserMedia).slice(0, 60),
                    recaptcha_loaded: !!document.querySelector(
                      'script[src*="recaptcha"]'),
                    visibility: document.visibilityState,
                    hidden: document.hidden,
                  });
                })().catch(e => done({error: String(e)}));
                """
            )
        except WebDriverException as exc:
            result["fingerprint"] = {"error": repr(exc)}

        result["frontmost_during"] = browser.frontmost_app()
        result["page_state_after_connect"] = ui.classify()
        result["text_excerpt"] = ui.page_text()[:2500]
        result["visibility"] = driver.execute_script(
            "return {state: document.visibilityState, hidden: document.hidden,"
            " focus: document.hasFocus()};"
        )
        try:
            result["buffer"] = driver.execute_script(
                "return window.ollieCapture ? window.ollieCapture.bufferedAmount() : -1;"
            )
        except WebDriverException:
            pass

        shot = out_dir / "prejoin.png"
        html = out_dir / "prejoin.html"
        try:
            driver.save_screenshot(str(shot))
            result["screenshot"] = str(shot)
        except Exception as exc:
            result["screenshot_error"] = repr(exc)
        try:
            html.write_text(driver.page_source or "", encoding="utf-8")
            result["html"] = str(html)
        except Exception as exc:
            result["html_error"] = repr(exc)
        try:
            logs = driver.get_log("browser")
            (out_dir / "debug" / "browser.log").write_text(
                "\n".join(json.dumps(entry, default=str) for entry in logs),
                encoding="utf-8",
            )
            result["console_tail"] = logs[-10:]
        except Exception:
            pass
    except Exception as exc:
        result["error"] = repr(exc)
        log(f"prejoin failed: {exc}")
    finally:
        if session:
            session.close()
        browser.cleanup_all_ollie(profile)
        server.stop()
        store.close()
        shutil.rmtree(profile, ignore_errors=True)

    summary_path = out_dir / "prejoin.json"
    summary_path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")

    print("")
    print(f"Meet pre-join check: mode={mode}")
    print(f"  state: {result.get('state')}")
    print(f"  reached pre-join: {result.get('reached_prejoin')}")
    print(f"  LNA checks disabled: {result.get('lna_checks_disabled')}")
    print(f"  websocket connected from page origin: {result.get('ws_connected')}")
    print(f"  page origin: {(result.get('capture_hello') or {}).get('origin')}")
    print(f"  renderer alive after connect: {result.get('renderer_alive')}")
    print(f"  frontmost: {result.get('frontmost_before')} -> "
          f"{result.get('frontmost_during')}")
    print(f"  application type: {result.get('application_type')}")
    print(f"  screenshot: {result.get('screenshot')}")
    print(f"  summary: {summary_path}")
    print("")
    ok = (result.get("reached_prejoin") and result.get("ws_connected")
          and result.get("renderer_alive"))
    return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default=config.DEFAULT_MODE)
    parser.add_argument("--url", required=True)
    parser.add_argument("--timeout", type=float, default=45.0)
    args = parser.parse_args()
    raise SystemExit(run_prejoin(args.mode, args.url, args.timeout))
