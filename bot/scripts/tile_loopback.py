# SPDX-License-Identifier: AGPL-3.0-only
"""WebRTC loopback sharpness test for the Ollie camera tile.

Serves scripts/tile_loopback.html with the real payload, opens it in headless
Chrome, and reports PSNR and gradient energy of the received frame against the
source frame after the encoder settles at rest. Run it against a checkout of
the old code and the new code to compare.

  cd bot && .venv/bin/python scripts/tile_loopback.py [--settle 5] [--json]

The page is served from a temporary HTTP server on loopback; nothing leaves
the machine. Chrome is the vendored Chrome for Testing, headless=new, and is
always closed.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import shutil
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ollie_bot import browser, config  # noqa: E402

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent  # bot/, so /scripts and /ollie_bot/payload both resolve


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:  # keep the run quiet
        pass


def serve() -> tuple[http.server.ThreadingHTTPServer, int]:
    handler = functools.partial(Handler, directory=str(ROOT))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--settle", type=float, default=5.0)
    parser.add_argument("--bitrate", type=int, default=300000,
                        help="cap the sender bitrate, as Meet does (0 = uncapped)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    server, port = serve()
    profile = Path(tempfile.mkdtemp(prefix="ollie-loopback-"))
    session = None
    try:
        session = browser.launch("headless", profile, profile / "debug")
        driver = session.driver
        driver.set_script_timeout(args.settle + 30)
        driver.get(f"http://127.0.0.1:{port}/scripts/tile_loopback.html")
        result = driver.execute_async_script(
            "const done = arguments[arguments.length - 1];"
            f"window.__run({int(args.settle * 1000)}, {args.bitrate})"
            "  .then((r) => done(r))"
            "  .catch((e) => done({error: String(e)}));")
        if "error" in result:
            print(json.dumps(result), file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, indent=1))
        else:
            print(f"source {result['source']['width']}x{result['source']['height']}"
                  f" -> received {result['received']['width']}x{result['received']['height']}"
                  f" (compared at {result['display']['width']}x{result['display']['height']})")
            print(f"contentHint {result['contentHint']}")
            print(f"PSNR {result['psnr']:.2f} dB")
            print(f"gradient source {result['source_gradient']:.2f}"
                  f" received {result['received_gradient']:.2f}"
                  f" ratio {result['received_gradient'] / max(1e-9, result['source_gradient']):.3f}")
            print(f"frames encoded {result['frames_encoded']}"
                  f" bytes {result['bytes_sent']}"
                  f" limited by {result['quality_limitation']}")
        return 0
    finally:
        if session is not None:
            session.close()
        server.shutdown()
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
