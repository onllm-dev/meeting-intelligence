"""pidfile and log bookkeeping for the detached bot process."""

from __future__ import annotations

import json
import os
from pathlib import Path

import psutil

from . import config


def read_pidfile() -> dict | None:
    try:
        return json.loads(config.PIDFILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def write_pidfile(data: dict) -> None:
    config.ensure_app_dirs()
    tmp = config.PIDFILE.with_name(".pidfile.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, config.PIDFILE)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def container_running(data: dict) -> bool:
    name = data.get("container")
    if not name:
        return False
    try:
        from . import container
        return container.container_state(name).get("Status") == "running"
    except Exception:
        return False


def running_bot() -> dict | None:
    data = read_pidfile()
    if not data:
        return None
    if data.get("mode") == "container":
        return data if container_running(data) else None
    try:
        pid = int(data.get("pid"))
    except (TypeError, ValueError):
        return None
    if pid_alive(pid):
        return data
    return None


def latest_log_path() -> Path | None:
    try:
        text = config.LATEST_LOG.read_text(encoding="utf-8").strip()
        if text:
            path = Path(text)
            if path.exists():
                return path
    except Exception:
        pass
    logs = sorted(config.LOG_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    return logs[0] if logs else None


def meta_state(output_dir: str | None) -> dict:
    if not output_dir:
        return {}
    try:
        return json.loads((Path(output_dir) / "meta.json").read_text(encoding="utf-8"))
    except Exception:
        return {}
