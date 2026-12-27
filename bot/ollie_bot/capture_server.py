"""Local capture server.

Binds to 127.0.0.1 only. Chrome's Local Network Access checks are disabled with
a merged --disable-features flag (see browser.py), so a page loaded from
meet.google.com can open ws://127.0.0.1:<port>/ws. The selftest page is served
from the same listener, on a different path.

Runs in a background thread with its own asyncio loop so the Selenium driven
bot stays synchronous.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import sys
import threading

from aiohttp import WSMsgType, web

from .capture import MeetingStore, now_ms
from .config import SELFTEST_PAGE_DIR


def _log(message: str) -> None:
    sys.stderr.write(f"[capture] {message}\n")
    sys.stderr.flush()


class CaptureServer:
    def __init__(self, store: MeetingStore, token: str, host: str = "127.0.0.1",
                 port: int = 0, serve_selftest: bool = False):
        self.store = store
        self.token = token
        self.host = host
        self.requested_port = port
        self.port = 0
        self.serve_selftest = serve_selftest
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._stop_event: asyncio.Event | None = None
        self._error: BaseException | None = None
        self.connections = 0
        self.connection_events: list[dict] = []

    def start(self, timeout: float = 15.0) -> int:
        self._thread = threading.Thread(target=self._run, name="ollie-capture-server",
                                        daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            raise RuntimeError("capture websocket server did not start in time")
        if self._error:
            raise RuntimeError(f"capture websocket server failed: {self._error}")
        return self.port

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._serve())
        except BaseException as exc:  # pragma: no cover - defensive
            self._error = exc
            self._ready.set()
        finally:
            loop.close()

    async def _serve(self) -> None:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_get("/health", self._health)
        app.router.add_get("/ws", self._websocket)
        if self.serve_selftest:
            app.router.add_get("/", self._selftest_index)
            app.router.add_get("/selftest", self._selftest_index)
            app.router.add_get("/selftest.js", self._selftest_js)
            app.router.add_get("/chat", self._selftest_chat)
        app.router.add_get("/favicon.ico", lambda _request: web.Response(status=204))

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.requested_port)
        await site.start()
        sockets = site._server.sockets if site._server else []
        if sockets:
            self.port = sockets[0].getsockname()[1]
        self._stop_event = asyncio.Event()
        self._ready.set()
        _log(f"listening on ws://{self.host}:{self.port}/ws")
        await self._stop_event.wait()
        await runner.cleanup()

    def _stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()

    def stop(self, timeout: float = 10.0) -> None:
        if self._loop is not None and self._stop_event is not None:
            try:
                self._loop.call_soon_threadsafe(self._stop)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    async def _health(self, _request):
        return web.json_response({"ok": True, "connections": self.connections,
                                  "messages": self.store.messages})

    async def _selftest_index(self, _request):
        return web.Response(
            body=(SELFTEST_PAGE_DIR / "index.html").read_bytes(),
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def _selftest_js(self, _request):
        return web.Response(
            body=(SELFTEST_PAGE_DIR / "selftest.js").read_bytes(),
            content_type="application/javascript",
            headers={"Cache-Control": "no-store"},
        )

    async def _selftest_chat(self, _request):
        return web.Response(
            body=(SELFTEST_PAGE_DIR / "chat.html").read_bytes(),
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    def _origin_allowed(self, origin: str | None) -> bool:
        if origin is None:
            # Non-browser clients (selftest tooling, health checks).
            return True
        return origin in {
            "https://meet.google.com",
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
        }

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        supplied = request.query.get("token") or ""
        if not self.token or not hmac.compare_digest(supplied, self.token):
            _log("rejected websocket: bad token")
            return web.Response(status=403, text="forbidden")
        origin = request.headers.get("Origin")
        if not self._origin_allowed(origin):
            _log(f"rejected websocket origin {origin}")
            self.store.event("ws_rejected", origin=origin, reason="origin")
            return web.Response(status=403, text="forbidden")
        ws = web.WebSocketResponse(max_msg_size=0, heartbeat=30, compress=False)
        await ws.prepare(request)
        peer = request.remote
        self.connections += 1
        info = {"origin": origin, "peer": peer, "path": request.path, "at_ms": now_ms()}
        self.connection_events.append(info)
        self.store.event("ws_connected", origin=origin, peer=peer, path=request.path)
        _log(f"websocket connected from {peer} origin={origin}")
        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    try:
                        self.store.handle_bytes(bytes(msg.data),
                                                received_wall_ms=now_ms())
                    except Exception as exc:
                        _log(f"message decode error: {exc}")
                elif msg.type == WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(payload, dict):
                        self.store.handle_json(payload)
                elif msg.type == WSMsgType.ERROR:
                    _log(f"websocket error: {ws.exception()}")
        finally:
            self.connections -= 1
            self.store.event("ws_disconnected", origin=origin, peer=peer)
            _log(f"websocket closed from {peer}")
        return ws
