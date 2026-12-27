"""FastAPI app for the local Ollie meeting product.

M0-M2 surface:
  - bot control plane: join, leave, status
  - meeting list, detail, import
  - transcript pagination and cross-meeting keyword search
  - pipeline process trigger and job diagnostics
  - local settings and retention

The old upload/cloud routes are replaced. The error envelope is unchanged:
{ "error": { "code": "...", "message": "..." } }. CORS stays limited to
localhost. No external services are called.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import shutil
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import config, media, ollie, retention, setup_checks, sharing, store, timeline
from .pipeline import io as pipeline_io
from .pipeline import providers as provider_clients
from .pipeline import recording as recording_stage
from .pipeline import runner
from .pipeline import stage as stage_module
from .schemas import (ExportRequest, ImportRequest, JoinRequest, NoteItemUpdate,
                      ProcessRequest, SettingsUpdate, SetupKeysUpdate)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("backend")

router = APIRouter()

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_MEETINGS: set[str] = set()
# One pipeline at a time. Requests that arrive while a run is active wait here
# and are drained by the running task, in arrival order.
_PENDING: list[dict[str, Any]] = []

ACTIVE_BOT_STATUSES = {"joining", "recording"}
IN_PROGRESS_STATUSES = {"queued", "processing"}
TERMINAL_STATUSES = {"ready", "failed", "needs_review", "cancelled"}
INTERRUPTED_ERROR = "Processing was interrupted. Click Process again."
RECORDING_MISSING_ERROR = "Processing was interrupted and the recording is missing."
CLOUD_PROVIDERS = {"minimax", "deepseek", "openai", "anthropic"}


def error_response(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message}},
    )


def _pipeline_params(app: Any, meeting_id: str, from_stage: str | None) -> dict[str, Any]:
    return {
        "meeting_id": meeting_id,
        "from_stage": from_stage,
        "backend": getattr(app.state, "asr_backend", None),
        "vad": getattr(app.state, "vad", None),
        "asr_python": getattr(app.state, "asr_python", None),
        "vision_provider": getattr(app.state, "vision_provider", None),
        "notes_provider": getattr(app.state, "notes_provider", None),
    }


def _record_pipeline_failure(meeting_id: str, exc: Exception) -> None:
    """Persist a pipeline failure so the meeting never stays "recording".

    run_pipeline writes the failure for errors raised inside a stage. This is
    the safety net for every other failure path (missing recording, lock
    contention, an unexpected exception before or after the stage loop): the
    UI reads the meeting row, so an unrecorded failure looks like a bot that
    is still in the call forever.
    """
    message = (str(exc) or exc.__class__.__name__)[:2000]
    try:
        meeting = store.get_meeting(meeting_id)
        if not meeting:
            return
        status = meeting.get("status")
        if status in {"ready", "needs_review", "cancelled"}:
            return
        # Leave a more specific error written by the runner in place.
        if status == "failed" and meeting.get("error"):
            return
        stage_name = meeting.get("stage") or "p0"
        store.update_meeting(meeting_id, status="failed", error=message)
        store.upsert_job(meeting_id, stage_name, status="failed", error=message,
                         ended_at=stage_module.timestamp())
    except Exception:
        log.exception("could not record pipeline failure for %s", meeting_id)


def _recording_available(meeting: dict[str, Any]) -> bool:
    path = meeting.get("recording_path")
    return bool(path) and Path(str(path)).is_dir()


def recover_interrupted_meetings() -> list[str]:
    """Fail meetings whose pipeline died with the process.

    A pipeline runs in this process, so a queued or processing meeting that
    the restarted backend inherited can never finish. Mark it failed with a
    plain message instead of leaving it "processing" forever, and fail any job
    rows that were left running. Skip everything when a live run owns the
    pipeline lock or when this process itself is running the meeting. Never
    starts processing: RAM is why processing is not automatic on startup.
    """
    owner = runner.live_lock_owner()
    if owner is not None:
        log.info("pipeline lock held by live pid %s; skipping startup recovery", owner)
        return []
    with _ACTIVE_LOCK:
        live = set(_ACTIVE_MEETINGS) | {
            item.get("meeting_id") for item in _PENDING
        }
    recovered: list[str] = []
    for meeting in store.list_meetings():
        if meeting.get("status") not in IN_PROGRESS_STATUSES:
            continue
        meeting_id = meeting["id"]
        if meeting_id in live:
            continue
        message = (INTERRUPTED_ERROR if _recording_available(meeting)
                   else RECORDING_MISSING_ERROR)
        store.update_meeting(meeting_id, status="failed", error=message)
        for job in store.list_jobs(meeting_id):
            if job.get("status") in {"running", "pending"}:
                store.upsert_job(
                    meeting_id, job["stage"], status="failed", error=message,
                    ended_at=stage_module.timestamp(),
                )
        recovered.append(meeting_id)
    if recovered:
        log.info("marked %d interrupted meeting(s) as failed", len(recovered))
    return recovered


def _run_pipeline_params(params: dict[str, Any]) -> None:
    meeting_id = params["meeting_id"]
    try:
        runner.run_pipeline(
            meeting_id, from_stage=params.get("from_stage"),
            asr_backend=params.get("backend"), vad=params.get("vad"),
            asr_python=params.get("asr_python"),
            vision_provider=params.get("vision_provider"),
            notes_provider=params.get("notes_provider"),
        )
    except runner.PipelineBusy as exc:
        # Another run owns the pipeline and keeps its own status updates.
        log.warning("pipeline busy for %s: %s", meeting_id, exc)
    except Exception as exc:
        log.exception("pipeline failed for %s", meeting_id)
        _record_pipeline_failure(meeting_id, exc)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_MEETINGS.discard(meeting_id)


def _drain_pending() -> None:
    while True:
        with _ACTIVE_LOCK:
            if _ACTIVE_MEETINGS or not _PENDING:
                return
            params = _PENDING.pop(0)
            _ACTIVE_MEETINGS.add(params["meeting_id"])
        _run_pipeline_params(params)


def _pipeline_entry(params: dict[str, Any]) -> None:
    _run_pipeline_params(params)
    _drain_pending()


def _schedule_now(
    params: dict[str, Any], background: BackgroundTasks | None = None
) -> bool:
    """Reserve now when idle; queue behind the active run otherwise.

    Returns True when the task waits in the queue. The active task drains the
    queue in arrival order, so only one pipeline run ever executes at a time.
    A meeting that is already running or pending is never scheduled twice.

    ``background`` comes from a request. The server-side watcher has no
    request, so it starts a plain daemon thread instead.
    """
    meeting_id = params["meeting_id"]
    with _ACTIVE_LOCK:
        if meeting_id in _ACTIVE_MEETINGS or any(
                item.get("meeting_id") == meeting_id for item in _PENDING):
            return True
        if _ACTIVE_MEETINGS:
            _PENDING.append(params)
            return True
        _ACTIVE_MEETINGS.add(meeting_id)
    if background is not None:
        background.add_task(_pipeline_entry, params)
    else:
        threading.Thread(
            target=_pipeline_entry, args=(params,),
            name=f"pipeline-{meeting_id[:8]}", daemon=True,
        ).start()
    return False


def _schedule_pipeline(background: BackgroundTasks, params: dict[str, Any]) -> bool:
    return _schedule_now(params, background)


def _maybe_auto_process(
    background: BackgroundTasks | None, app: Any, meeting: dict[str, Any] | None
) -> bool:
    """Start processing after a normal bot leave. Never after a failed join."""
    if not meeting or meeting.get("status") != "recorded":
        return False
    if not meeting.get("recording_path"):
        return False
    if not ollie.is_normal_leave(
            meeting.get("bot_state"), meeting.get("leave_reason")):
        return False
    params = _pipeline_params(app, meeting["id"], None)
    _schedule_now(params, background)
    store.update_meeting(meeting["id"], status="queued", stage="p0", error=None)
    return True


def _get_ollie(request: Request) -> ollie.OllieAdapter:
    return request.app.state.ollie


def _agent_name() -> str:
    """The configured display name. Used for new joins and user-facing copy."""
    return str(store.get_settings().get("agent_name")
               or config.DEFAULT_SETTINGS["agent_name"])


def _handle_ollie_error(exc: ollie.OllieError) -> JSONResponse:
    return error_response(exc.code, exc.message, exc.status)


# --------------------------------------------------------------- setup helpers
def _is_loopback(host: str | None) -> bool:
    """Only the machine itself may change keys. TestClient has no peer IP."""
    if not host:
        return False
    if host in ("localhost", "testclient"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _loopback_only(request: Request) -> JSONResponse | None:
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client else None
    if _is_loopback(host):
        return None
    return error_response(
        "loopback_only",
        "This endpoint only accepts requests from this computer.",
        403,
    )


_ENV_KEY_NAMES = {
    "minimax": config.MINIMAX_KEY_ENV,
    "deepseek": config.DEEPSEEK_KEY_ENV,
}


def _write_env_keys(values: dict[str, str]) -> list[str]:
    """Update only the requested key lines in the env file.

    Other lines, comments and ordering are preserved. Values are written but
    never returned, logged or included in an error message.
    """
    path = config.ENV_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    except OSError:
        lines = []
    updated: list[str] = []
    remaining = dict(values)
    output: list[str] = []
    for line in lines:
        text = line.strip()
        name = ""
        if text and not text.startswith("#") and "=" in text:
            name = line.partition("=")[0].strip()
            if name.startswith("export "):
                name = name[len("export "):].strip()
        if name in remaining:
            output.append(f"{name}={remaining.pop(name)}")
            updated.append(name)
        else:
            output.append(line)
    for name, value in remaining.items():
        output.append(f"{name}={value}")
        updated.append(name)
    if not path.is_file() or output:
        path.write_text("\n".join(output) + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    return updated


def _redact(text: str, secrets: list[str]) -> str:
    cleaned = str(text)
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned[:400]


async def http_exception_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, dict) and "code" in detail:
        return error_response(str(detail["code"]), str(detail.get("message", "")), exc.status_code)
    return error_response("http_error", str(detail), exc.status_code)


async def validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    first = exc.errors()[0] if exc.errors() else {}
    location = ".".join(str(part) for part in first.get("loc", []))
    message = first.get("msg", "Invalid request")
    return error_response("validation_error", f"{location}: {message}" if location else message, 422)


async def unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error")
    return error_response("internal_error", str(exc)[:500], 500)


def create_app(
    adapter: ollie.OllieAdapter | None = None, *, watch: bool = False
) -> FastAPI:
    """Build the app. ``watch`` starts the server-side bot watcher.

    The uvicorn entry point passes watch=True. Tests keep it off so no thread
    calls the real bot CLI or races their database fixtures.
    """
    stop_watcher = threading.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if watch:
            threading.Thread(
                target=_watch_bots, args=(_app, stop_watcher),
                name="bot-watcher", daemon=True,
            ).start()
            threading.Thread(
                target=_watch_retention, args=(stop_watcher,),
                name="retention-watcher", daemon=True,
            ).start()
        try:
            yield
        finally:
            stop_watcher.set()

    app = FastAPI(
        title="Meeting Intelligence", version=config.PIPELINE_VERSION,
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"http://(localhost|127\.0\.0\.1):\d+",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition"],
    )
    app.state.ollie = adapter or ollie.OllieAdapter()
    app.state.asr_backend = None
    app.state.vad = None
    app.state.asr_python = None
    app.state.vision_provider = None
    app.state.notes_provider = None
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)
    app.include_router(router)
    store.init_db()
    recover_interrupted_meetings()
    return app


# --------------------------------------------------------------------- health
@router.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "pipeline_version": config.PIPELINE_VERSION,
        "asr_model": config.ASR_MODEL_ID,
        "translit_method": config.TRANSLIT_METHOD,
        "translit_version": config.TRANSLIT_VERSION,
    }


# ---------------------------------------------------------------- bot control
@router.post("/api/ollie/join")
def join_meeting(request: Request, body: JoinRequest) -> JSONResponse:
    adapter = _get_ollie(request)
    try:
        code = ollie.parse_meeting_url(body.meeting_url)
    except ollie.OllieError as exc:
        return _handle_ollie_error(exc)

    for meeting in store.list_meetings():
        if meeting.get("status") in ACTIVE_BOT_STATUSES:
            return error_response(
                "bot_active",
                f"Meeting {meeting['id']} is already {meeting['status']}.",
                409,
            )
    agent_name = _agent_name()
    try:
        launched = adapter.join(body.meeting_url, agent_name)
    except ollie.OllieError as exc:
        return _handle_ollie_error(exc)

    meeting_id = store.create_meeting(
        meeting_code=code,
        title=f"Meeting {code}",
        status="joining",
        joined_at=launched.get("launched_at"),
        agent_name=agent_name,
    )
    store.update_meeting(meeting_id, bot_state="starting")
    store.upsert_job(meeting_id, "p0", status="pending")
    return JSONResponse(status_code=202, content={
        "meeting_id": meeting_id,
        "status": "joining",
        "meeting_code": code,
        "recording_path": None,
    })


def _meeting_age_s(meeting: dict[str, Any], now_s: float) -> float | None:
    started_ms = ollie._parse_iso_ms(meeting.get("created_at"))
    if started_ms is None:
        return None
    return max(0.0, now_s - started_ms / 1000)


def _mark_dead_bot(meeting: dict[str, Any], *, grace_expired: bool) -> dict[str, Any] | None:
    """Turn a bot that stopped without a terminal record into an honest state.

    A dead process that captured audible audio becomes a `recorded` meeting
    with a partial-recording reason, so the UI offers Process and never
    auto-starts the pipeline. A dead process with no usable recording becomes
    `failed` after the start grace, so it cannot sit in `joining` or
    `recording` forever.
    """
    recording_path = meeting.get("recording_path")
    if recording_path and Path(recording_path).is_dir():
        if ollie.recording_has_audio(recording_path):
            return {
                "status": "recorded",
                "error": ollie.partial_recording_error("bot_process_died"),
                "bot_state": "bot_process_died",
            }
        if grace_expired:
            return {
                "status": "failed",
                "error": "bot_process_died",
                "bot_state": "bot_process_died",
            }
        return None
    if grace_expired:
        return {
            "status": "failed",
            "error": "bot_process_died",
            "bot_state": "bot_process_died",
        }
    return None


def _refresh_active_meeting(
    adapter: Any, meeting: dict[str, Any], *, running: bool, now_s: float
) -> dict[str, Any]:
    """Read the recording output into the meeting row, then judge a dead bot."""
    try:
        updates = adapter.refresh_meeting(meeting)
    except Exception:
        updates = {}
    if updates:
        store.update_meeting(meeting["id"], **updates)
        meeting = store.get_meeting(meeting["id"]) or meeting
    if not running and meeting.get("status") in ACTIVE_BOT_STATUSES:
        age = _meeting_age_s(meeting, now_s)
        dead = _mark_dead_bot(
            meeting,
            grace_expired=age is None or age >= config.BOT_START_GRACE_S,
        )
        if dead:
            store.update_meeting(meeting["id"], **dead)
            meeting = store.get_meeting(meeting["id"]) or meeting
    return meeting


def _watch_active_meetings(app: Any, adapter: Any) -> list[dict[str, Any]]:
    """Refresh every joining or recording call and queue a finished one.

    This is the server-side path that starts processing. The browser is only a
    viewer: closing the tab, or sitting on a meeting page that polls the
    detail endpoint instead of the bot status, must not delay a pipeline.
    """
    candidates = [
        meeting for meeting in store.list_meetings()
        if meeting.get("status") in ACTIVE_BOT_STATUSES
    ]
    if not candidates:
        return []
    running = adapter.is_active()
    now_s = float(getattr(adapter, "clock", time.time)())
    seen: list[dict[str, Any]] = []
    for meeting in candidates:
        meeting = _refresh_active_meeting(adapter, meeting, running=running, now_s=now_s)
        if meeting.get("status") == "recorded":
            _maybe_auto_process(None, app, meeting)
            meeting = store.get_meeting(meeting["id"]) or meeting
        seen.append(meeting)
    return seen


def _watch_bots(app: Any, stop: threading.Event) -> None:
    adapter = app.state.ollie
    interval = max(0.25, float(config.BOT_WATCH_INTERVAL_S))
    while not stop.is_set():
        try:
            _watch_active_meetings(app, adapter)
        except Exception:
            log.exception("bot watcher tick failed")
        stop.wait(interval)


def _run_retention_sweep(*, apply: bool = True) -> list[dict[str, Any]]:
    """Apply raw retention with the stored retention_days setting.

    The sweep is safe by construction: only raw audio, raw frames, events and
    metadata are removed, an active or processing call is skipped, and only
    recordings that already have processed artifacts are eligible. Imported
    meetings are never touched.
    """
    try:
        settings = store.get_settings()
        meetings = store.list_meetings()
        actions = retention.run_retention(settings, meetings, apply=apply)
    except Exception:
        log.exception("retention sweep failed")
        return []
    deleted = [action for action in actions if action.get("action") == "deleted_raw"]
    if deleted:
        log.info("retention removed raw artifacts for %d meetings", len(deleted))
    return actions


def _watch_retention(stop: threading.Event) -> None:
    """Run one sweep shortly after startup, then once a day."""
    if stop.wait(max(0.0, float(config.RETENTION_START_DELAY_S))):
        return
    interval = max(60.0, float(config.RETENTION_INTERVAL_S))
    while not stop.is_set():
        _run_retention_sweep()
        stop.wait(interval)


@router.get("/api/ollie/status")
def ollie_status(request: Request, background: BackgroundTasks) -> dict[str, Any]:
    adapter = _get_ollie(request)
    running = adapter.is_active()
    now_s = float(getattr(adapter, "clock", time.time)())
    active_meeting = None
    for meeting in store.list_meetings():
        if meeting.get("status") not in ACTIVE_BOT_STATUSES:
            continue
        active_meeting = _refresh_active_meeting(
            adapter, meeting, running=running, now_s=now_s)
        break
    if active_meeting and active_meeting.get("status") in TERMINAL_STATUSES and not running:
        active_meeting = None
    if active_meeting and active_meeting.get("status") == "recorded":
        _maybe_auto_process(background, request.app, active_meeting)
        active_meeting = store.get_meeting(active_meeting["id"]) or active_meeting
    last_error = ollie.read_latest_error(store.list_meetings())
    return {
        "bot": {
            "running": running,
            "state": (active_meeting or {}).get("bot_state"),
            "status": (active_meeting or {}).get("status"),
            "leave_reason": (active_meeting or {}).get("leave_reason"),
            "meeting_id": (active_meeting or {}).get("id"),
            "meeting_code": (active_meeting or {}).get("meeting_code"),
            "recording_path": (active_meeting or {}).get("recording_path"),
        },
        "active_meeting": active_meeting,
        "last_error": last_error,
    }


@router.post("/api/meetings/{meeting_id}/leave")
def leave_meeting(request: Request, meeting_id: str,
                  background: BackgroundTasks) -> JSONResponse:
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        return error_response("not_found", "meeting not found", 404)
    if meeting.get("read_only"):
        return error_response("read_only", "A shared meeting cannot be controlled.", 403)
    adapter = _get_ollie(request)
    try:
        result = adapter.leave(meeting.get("agent_name") or _agent_name())
    except ollie.OllieError as exc:
        return _handle_ollie_error(exc)
    try:
        updates = adapter.refresh_meeting(meeting)
    except Exception:
        updates = {}
    if not updates.get("recording_path") and meeting.get("recording_path"):
        updates["recording_path"] = meeting["recording_path"]
    if not updates.get("recording_path"):
        updates["status"] = "cancelled"
        updates["error"] = "bot left before a recording was discovered"
    else:
        updates.setdefault("status", "recorded")
    store.update_meeting(meeting_id, **updates)
    current = store.get_meeting(meeting_id)
    _maybe_auto_process(background, request.app, current)
    current = store.get_meeting(meeting_id) or current
    return JSONResponse(status_code=200, content={
        "meeting_id": meeting_id,
        "status": (current or {}).get("status"),
        "recording_path": updates.get("recording_path"),
        "leave": result,
    })


# ------------------------------------------------------------------- meetings
@router.get("/api/meetings")
def list_meetings() -> dict[str, Any]:
    return {"meetings": store.list_meetings()}


def _provider_indicator(provider: str | None, model: str | None) -> dict[str, Any] | None:
    if not provider and not model:
        return None
    name = (provider or "").lower()
    if name:
        cloud = name in CLOUD_PROVIDERS
    else:
        cloud = not str(model or "").startswith(("mlx-community", "local"))
    return {"provider": provider, "model": model, "cloud": cloud}


def _meeting_providers(meeting_id: str) -> dict[str, Any]:
    """Which provider produced vision and notes, for the privacy indicator."""
    vision_rows = store.get_vision(meeting_id)
    vision_provider = None
    vision_model = None
    if vision_rows:
        structured = vision_rows[0].get("structured") or {}
        vision_provider = structured.get("provider") or vision_rows[0].get("provider")
        vision_model = structured.get("model") or vision_rows[0].get("model")
    published = store.get_notes(meeting_id)
    notes_json = (published or {}).get("json") or {}
    return {
        "vision": _provider_indicator(vision_provider, vision_model),
        "notes": _provider_indicator(
            notes_json.get("provider") or (published or {}).get("model"),
            notes_json.get("model") or (published or {}).get("model"),
        ),
    }


def _backfill_agent_name(meeting: dict[str, Any]) -> None:
    """Fill the join-time name for rows created before the setting existed."""
    if meeting.get("agent_name") or not meeting.get("recording_path"):
        return
    meta = pipeline_io.read_json(
        Path(meeting["recording_path"]) / "meta.json", default=None)
    name = str((meta or {}).get("bot_name") or "").strip()
    if not name:
        return
    store.update_meeting(meeting["id"], agent_name=name)
    meeting["agent_name"] = name


@router.get("/api/meetings/{meeting_id}")
def meeting_detail(meeting_id: str) -> JSONResponse:
    meeting = store.meeting_summary(meeting_id)
    if not meeting:
        return error_response("not_found", "meeting not found", 404)
    _backfill_agent_name(meeting)
    meeting["jobs"] = store.list_jobs(meeting_id)
    meeting["providers"] = _meeting_providers(meeting_id)
    return JSONResponse(content=meeting)


def _publish_if_processed(meeting_id: str, path: Path, valid: bool) -> bool:
    """Publish existing processed artifacts. No model runs and no stage runs."""
    if not valid:
        return False
    if not (path / "processed" / "transcript.jsonl").is_file():
        return False
    try:
        runner.publish_artifacts(meeting_id, path)
    except Exception:
        log.exception("could not publish processed artifacts for %s", path)
        return False
    return True


@router.post("/api/meetings/import")
def import_recording(body: ImportRequest) -> JSONResponse:
    path = Path(body.recording_path).expanduser()
    if not path.is_dir():
        return error_response("invalid_recording_path", f"not a directory: {path}", 400)
    try:
        recording = recording_stage.load_recording(path)
        manifest = recording_stage.build_manifest(recording)
    except recording_stage.RecordingError as exc:
        return error_response("invalid_recording", exc.message, 422)

    existing = store.find_meeting_by_recording(str(path))
    if existing:
        updates = {
            "participants": manifest.get("participants") or {},
            "counts": manifest.get("counts") or {},
        }
        if manifest.get("agent_name"):
            updates["agent_name"] = manifest["agent_name"]
        if existing.get("status") not in TERMINAL_STATUSES:
            updates["status"] = "recorded"
        store.update_meeting(existing["id"], **updates)
        _publish_if_processed(existing["id"], path, manifest["valid"])
        return JSONResponse(status_code=200, content=store.get_meeting(existing["id"]) or existing)

    meeting_id = store.create_meeting(
        meeting_code=manifest["meeting_code"],
        title=f"Imported {manifest['meeting_code']}",
        recording_path=str(path),
        status="recorded" if manifest["valid"] else "needs_review",
        participants=manifest.get("participants") or {},
        counts=manifest.get("counts") or {},
        joined_at=manifest.get("started_at"),
        agent_name=manifest.get("agent_name"),
    )
    if not manifest["valid"]:
        store.update_meeting(
            meeting_id, error="; ".join(manifest.get("errors") or [])[:2000], stage="p0"
        )
    else:
        _publish_if_processed(meeting_id, path, manifest["valid"])
    meeting = store.get_meeting(meeting_id) or {}
    return JSONResponse(status_code=202, content={
        **meeting,
        "valid": manifest["valid"],
        "warnings": manifest.get("warnings") or [],
        "errors": manifest.get("errors") or [],
    })


# ------------------------------------------------------------------- sharing
@router.post("/api/meetings/{meeting_id}/export")
def export_meeting(meeting_id: str, body: ExportRequest):
    """Build and stream a password-protected `.mtg` file."""
    try:
        path, filename = sharing.export_meeting(meeting_id, body.password)
    except sharing.SharingError as exc:
        return error_response(exc.code, exc.message, exc.status)
    return FileResponse(
        str(path),
        media_type=sharing.MEDIA_TYPE,
        filename=filename,
        background=BackgroundTask(sharing.cleanup_export, path),
    )


@router.post("/api/import/mtg")
def import_mtg_file(
    file: UploadFile = File(...),
    password: str = Form(""),
    replace: bool = Form(False),
) -> JSONResponse:
    """Import a shared `.mtg` file into the app's own data directory."""
    if not password or not password.strip():
        return error_response(
            "password_required", "Enter the password that came with the file.", 400)
    try:
        data = file.file.read()
    finally:
        file.file.close()
    try:
        result = sharing.import_mtg(data, password, replace=replace)
    except sharing.SharingError as exc:
        return error_response(exc.code, exc.message, exc.status)
    except Exception as exc:  # noqa: BLE001 - never leak a traceback to the client
        log.exception("mtg import failed")
        return error_response(
            "import_failed", f"This .mtg file could not be imported: {str(exc)[:300]}", 400)
    return JSONResponse(status_code=201, content=result)


@router.get("/api/meetings/{meeting_id}/transcript")
def transcript(
    meeting_id: str,
    q: str | None = None,
    speaker: str | None = None,
    script: str = "both",
    offset: int = 0,
    limit: int = 100,
) -> JSONResponse:
    if not store.get_meeting(meeting_id):
        return error_response("not_found", "meeting not found", 404)
    if script not in ("both", "original", "roman"):
        return error_response("invalid_script", "script must be both, original or roman", 400)
    offset = max(0, offset)
    limit = max(1, min(500, limit))
    rows, total = store.list_segments(
        meeting_id, query=q, speaker=speaker, script=script, offset=offset, limit=limit
    )
    return JSONResponse(content={
        "meeting_id": meeting_id,
        "total": total,
        "offset": offset,
        "limit": limit,
        "segments": rows,
    })


@router.get("/api/search")
def search(q: str | None = None, meeting_id: str | None = None, limit: int = 50) -> JSONResponse:
    if not q or not q.strip():
        return error_response("invalid_query", "q is required", 400)
    if meeting_id and not store.get_meeting(meeting_id):
        return error_response("not_found", "meeting not found", 404)
    results = store.search(q, meeting_id=meeting_id, limit=max(1, min(200, limit)))
    return JSONResponse(content={"query": q, "results": results})


# ---------------------------------------------------------- frames and notes
@router.get("/api/meetings/{meeting_id}/frames")
def meeting_frames(meeting_id: str) -> JSONResponse:
    if not store.get_meeting(meeting_id):
        return error_response("not_found", "meeting not found", 404)
    vision_by_frame = {row["frame_id"]: row for row in store.get_vision(meeting_id)}
    cited: dict[str, list[dict[str, Any]]] = {}
    for item in store.get_note_items(meeting_id):
        for citation_id in (item.get("citations") or {}).get("ids") or []:
            cited.setdefault(citation_id, []).append(
                {"id": item["id"], "kind": item["kind"], "text": item["text"]})
    frames = []
    for frame in store.get_frames(meeting_id, selected_only=True):
        frames.append({
            **frame,
            "image_url": f"/api/frames/{frame['id']}/image?meeting_id={meeting_id}",
            "vision": vision_by_frame.get(frame["id"]),
            "cited_in_notes": cited.get(frame["id"], []),
        })
    return JSONResponse(content={"meeting_id": meeting_id, "frames": frames})


@router.get("/api/meetings/{meeting_id}/timeline")
def meeting_timeline(meeting_id: str) -> JSONResponse:
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        return error_response("not_found", "meeting not found", 404)
    return JSONResponse(content=timeline.build_timeline(meeting))


@router.get("/api/frames/{frame_id}/image")
def frame_image(frame_id: str, meeting_id: str | None = None):
    frame = store.find_frame(frame_id, meeting_id)
    if not frame:
        return error_response("not_found", "frame not found", 404)
    meeting = store.get_meeting(frame["meeting_id"]) or {}
    recording_path = meeting.get("recording_path")
    if not recording_path:
        return error_response("not_found", "frame image unavailable", 404)
    path = media.safe_recording_file(recording_path, frame.get("path"))
    if path is None or not path.is_file():
        return error_response("not_found", "frame image file is missing", 404)
    media_type = "image/webp" if path.suffix.lower() == ".webp" else "image/jpeg"
    return FileResponse(str(path), media_type=media_type)


@router.get("/api/meetings/{meeting_id}/notes")
def meeting_notes(meeting_id: str) -> JSONResponse:
    if not store.get_meeting(meeting_id):
        return error_response("not_found", "meeting not found", 404)
    published = store.get_notes(meeting_id)
    return JSONResponse(content={
        "meeting_id": meeting_id,
        "notes": (published or {}).get("json"),
        "items": store.get_note_items(meeting_id),
        "providers": _meeting_providers(meeting_id),
    })


@router.patch("/api/note-items/{item_id}")
def patch_note_item(item_id: str, body: NoteItemUpdate) -> JSONResponse:
    item = store.get_note_item(item_id)
    if not item:
        return error_response("not_found", "note item not found", 404)
    meeting = store.get_meeting(item["meeting_id"])
    if meeting and meeting.get("read_only"):
        return error_response(
            "read_only", "Notes from a shared meeting cannot be changed.", 403)
    if not store.update_note_item_status(item_id, body.status):
        return error_response("not_found", "note item not found", 404)
    return JSONResponse(content=store.get_note_item(item_id) or {})


# ------------------------------------------------------------------- audio
def _range_response(request: Request, data: bytes, media_type: str) -> Response:
    total = len(data)
    range_header = request.headers.get("range") or ""
    headers = {"Accept-Ranges": "bytes"}
    if range_header.startswith("bytes=") and total:
        spec = range_header.split("=", 1)[1].split(",", 1)[0].strip()
        start_text, _, end_text = spec.partition("-")
        try:
            if start_text:
                start = int(start_text)
                end = int(end_text) if end_text else total - 1
            else:
                length = int(end_text)
                start = max(0, total - length)
                end = total - 1
        except ValueError:
            start, end = 0, total - 1
        end = min(end, total - 1)
        if start > end or start >= total:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{total}"},
                media_type=media_type,
            )
        chunk = data[start:end + 1]
        headers.update({
            "Content-Range": f"bytes {start}-{end}/{total}",
            "Content-Length": str(len(chunk)),
        })
        return Response(content=chunk, status_code=206, headers=headers,
                        media_type=media_type)
    headers["Content-Length"] = str(total)
    return Response(content=data, headers=headers, media_type=media_type)


@router.get("/api/meetings/{meeting_id}/segments/{segment_id}/audio")
def segment_audio(request: Request, meeting_id: str, segment_id: str):
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        return error_response("not_found", "meeting not found", 404)
    segment = store.get_segment(meeting_id, segment_id)
    if not segment:
        return error_response("not_found", "segment not found", 404)
    recording_path = meeting.get("recording_path")
    if not recording_path:
        return error_response("audio_unavailable", "meeting has no recording", 404)
    if meeting.get("source") == "shared":
        payload = media.imported_segment_audio(recording_path, segment_id)
        if not payload:
            return error_response("audio_unavailable", "segment audio is unavailable", 404)
        return _range_response(request, payload, "audio/wav")
    track_id = segment.get("track_id")
    sample_offset = segment.get("sample_offset")
    sample_count = segment.get("sample_count")
    if sample_offset is None or not sample_count:
        # Meetings published before the offsets were stored fall back to the
        # processed transcript artifact, which is the same source the publish
        # stage reads. No raw file is modified.
        from .pipeline import io as pipeline_io

        rows = pipeline_io.read_jsonl(Path(recording_path) / "processed" / "transcript.jsonl")
        source = next(
            (row.get("source_audio") or {} for row in rows
             if row.get("segment_id") == segment_id), {})
        track_id = track_id or source.get("track_id")
        sample_offset = source.get("sample_offset")
        sample_count = source.get("sample_count")
    payload = media.segment_wav(
        recording_path, track_id, sample_offset, sample_count)
    if not payload:
        return error_response("audio_unavailable", "segment audio is unavailable", 404)
    return _range_response(request, payload, "audio/wav")


# ------------------------------------------------------------------ pipeline
@router.post("/api/meetings/{meeting_id}/process")
def process_meeting(request: Request, meeting_id: str, background: BackgroundTasks,
                    body: ProcessRequest | None = None) -> JSONResponse:
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        return error_response("not_found", "meeting not found", 404)
    if meeting.get("read_only"):
        return error_response(
            "read_only", "Shared meetings are read-only and cannot be reprocessed.", 403)
    if not meeting.get("recording_path"):
        return error_response("no_recording", "meeting has no recording yet", 409)
    if not Path(meeting["recording_path"]).is_dir():
        return error_response("recording_missing", "recording directory is missing", 409)
    from_stage = body.from_stage if body else None
    store.update_meeting(meeting_id, status="queued", stage=from_stage or "p0", error=None)
    params = _pipeline_params(request.app, meeting_id, from_stage)
    queued = _schedule_pipeline(background, params)
    return JSONResponse(status_code=202, content={
        "meeting_id": meeting_id,
        "status": "queued",
        "from_stage": from_stage or "p0",
        "queued": queued,
    })


@router.get("/api/meetings/{meeting_id}/jobs")
def meeting_jobs(meeting_id: str) -> JSONResponse:
    if not store.get_meeting(meeting_id):
        return error_response("not_found", "meeting not found", 404)
    return JSONResponse(content={"meeting_id": meeting_id, "jobs": store.list_jobs(meeting_id)})


@router.delete("/api/meetings/{meeting_id}")
def delete_meeting(meeting_id: str, raw: bool = False, confirm: str | None = None) -> JSONResponse:
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        return error_response("not_found", "meeting not found", 404)
    if meeting.get("status") in ACTIVE_BOT_STATUSES:
        return error_response("meeting_active", "cannot delete an active meeting", 409)
    removed_raw = False
    if meeting.get("source") == "shared":
        # Imported artifacts live in the app data dir, so they are always
        # removed with the meeting. The raw recording drive is never touched.
        sharing.remove_imported_meeting(meeting)
        removed_raw = True
    elif raw:
        if confirm != "DELETE_RAW":
            return error_response(
                "raw_delete_confirmation_required",
                "pass confirm=DELETE_RAW to delete the raw recording",
                400,
            )
        path = meeting.get("recording_path")
        if path and Path(path).is_dir():
            shutil.rmtree(path)
            removed_raw = True
    store.delete_meeting(meeting_id)
    return JSONResponse(content={"meeting_id": meeting_id, "deleted": True, "raw_deleted": removed_raw})


# ------------------------------------------------------------------ settings
def _settings_payload(settings: dict[str, Any]) -> dict[str, Any]:
    """Add the effective models and replace stale legacy model columns.

    The pipeline reads providers and model ids from config, never from the
    settings row. Older databases still hold a placeholder in the two model
    columns, so report the real values instead of the stored strings.
    """
    models = setup_checks.model_summary()
    settings["models"] = models
    settings["vision_model"] = (
        f"{models['vision']['provider']}:{models['vision']['model']}")
    settings["notes_model"] = (
        f"{models['notes']['provider']}:{models['notes']['model']}")
    return settings


@router.get("/api/settings")
def get_settings() -> dict[str, Any]:
    return _settings_payload(store.get_settings())


@router.post("/api/settings")
def update_settings(body: SettingsUpdate) -> dict[str, Any]:
    fields = {key: value for key, value in body.model_dump().items() if value is not None}
    if "chat_enabled" in fields:
        fields["chat_enabled"] = 1 if fields["chat_enabled"] else 0
    return _settings_payload(store.update_settings(**fields))


# ------------------------------------------------------------------- setup
@router.get("/api/setup/checks")
def setup_status(refresh: bool = False) -> dict[str, Any]:
    storage_path = str(store.get_settings().get("storage_path") or config.MEETINGS_ROOT)
    return {
        "checks": setup_checks.get_checks(storage_path, force=refresh),
        "providers": {
            "vision": os.environ.get("OLLIE_VISION_PROVIDER", "deepseek"),
            "notes": os.environ.get("OLLIE_NOTES_PROVIDER", "deepseek"),
        },
    }


@router.post("/api/setup/keys")
def setup_keys(request: Request, body: SetupKeysUpdate) -> JSONResponse:
    denied = _loopback_only(request)
    if denied is not None:
        return denied
    values: dict[str, str] = {}
    for provider, key in (("minimax", body.minimax), ("deepseek", body.deepseek)):
        if key is None:
            continue
        text = key.strip()
        if not text:
            shown = setup_checks.DISPLAY_NAMES.get(provider, provider.title())
            return error_response(
                "empty_key", f"The {shown} key is empty.", 400)
        values[_ENV_KEY_NAMES[provider]] = text
    if body.use_local is not None:
        values["OLLIE_VISION_PROVIDER"] = "local" if body.use_local else "deepseek"
        values["OLLIE_NOTES_PROVIDER"] = "local" if body.use_local else "deepseek"
    if not values:
        return error_response("no_keys", "No keys were provided.", 400)
    try:
        updated = _write_env_keys(values)
    except OSError:
        return error_response(
            "env_write_failed", "Could not write the environment file.", 500)
    # Reload into this process. Never log or echo the values.
    key_names = set(_ENV_KEY_NAMES.values())
    for name, value in values.items():
        os.environ[name] = value
        if name in key_names:
            provider = next(key for key, env in _ENV_KEY_NAMES.items() if env == name)
            setup_checks.mark_key_untested(provider)
    setup_checks.clear_cache()
    return JSONResponse(content={"ok": True, "updated": updated})


@router.post("/api/setup/test/{provider}")
def setup_test_provider(request: Request, provider: str) -> JSONResponse:
    denied = _loopback_only(request)
    if denied is not None:
        return denied
    name = provider.strip().lower()
    if name not in _ENV_KEY_NAMES:
        return error_response(
            "unknown_provider", "Provider must be minimax or deepseek.", 404)
    env_name = _ENV_KEY_NAMES[name]
    secret = config.credential(env_name)
    if not secret:
        shown = setup_checks.DISPLAY_NAMES.get(name, name.title())
        return JSONResponse(content={
            "provider": name, "ok": False,
            "error": f"No {shown} key is saved yet.",
        })
    messages = [{"role": "user", "content": "Reply with the word OK."}]
    try:
        if name == "deepseek":
            result = provider_clients.deepseek_chat(
                config.NOTES_MODEL, messages, 8, 0.0)
        else:
            result = provider_clients.minimax_chat(
                config.VISION_MINIMAX_MODEL, messages, 8, 0.0)
    except Exception as exc:  # missing SDK is not expected; network errors are values
        return JSONResponse(content={
            "provider": name, "ok": False,
            "error": _redact(str(exc), [secret]),
        })
    error = result.get("error")
    if error:
        return JSONResponse(content={
            "provider": name, "ok": False,
            "error": _redact(error, [secret]),
        })
    setup_checks.mark_key_tested(name)
    setup_checks.clear_cache()
    return JSONResponse(content={
        "provider": name, "ok": True,
        "model": result.get("raw_model") or (
            config.NOTES_MODEL if name == "deepseek" else config.VISION_MINIMAX_MODEL),
    })


# Import-time app for `uvicorn backend.main:app`. It is created after every route
# is registered; tests call create_app() themselves. The watcher is on here
# because this is the only production entry point.
app = create_app(watch=True)
