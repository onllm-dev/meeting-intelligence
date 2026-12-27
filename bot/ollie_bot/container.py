"""OrbStack/Docker runtime for Ollie.

The container is the primary runtime. Native macOS remains available with
--native for debugging. Everything that touches the host (OrbStack lifecycle,
bind mounts) lives here so cli.py stays small.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import config

IMAGE = "ollie-bot:latest"
CONTAINER_MEMORY = os.environ.get("OLLIE_CONTAINER_MEMORY", "2g")
CONTAINER_CPUS = os.environ.get("OLLIE_CONTAINER_CPUS", "2")


class ContainerError(RuntimeError):
    pass


def _run(argv: list[str], timeout: float = 60.0, check: bool = False,
         **kwargs) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(argv, capture_output=True, text=True,
                                timeout=timeout, **kwargs)
    except FileNotFoundError as exc:
        raise ContainerError(f"{argv[0]} not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ContainerError(f"timed out after {timeout}s: {' '.join(argv)}") from exc
    if check and result.returncode != 0:
        raise ContainerError(
            f"command failed ({result.returncode}): {' '.join(argv)}\n"
            f"{(result.stderr or result.stdout).strip()[:2000]}")
    return result


def docker_available() -> bool:
    return shutil.which("docker") is not None


def orb_available() -> bool:
    return shutil.which("orb") is not None


def orb_running() -> bool:
    if not orb_available():
        return False
    result = _run(["orb", "status"], timeout=20)
    text = (result.stdout or "") + (result.stderr or "")
    return "Running" in text and "not running" not in text.lower()


def start_orb(timeout: float = 120.0) -> None:
    if not orb_available():
        raise ContainerError("OrbStack is not installed (orb not found)")
    if orb_running():
        return
    _run(["orb", "start"], timeout=timeout, check=True)


def stop_orb(timeout: float = 120.0) -> None:
    if orb_available() and orb_running():
        _run(["orb", "stop"], timeout=timeout)


def image_present() -> bool:
    result = _run(["docker", "image", "inspect", IMAGE], timeout=20)
    return result.returncode == 0


def build_image(tag: str = IMAGE, timeout: float = 1200.0) -> dict:
    started = time.time()
    _run(["docker", "build", "--platform", "linux/arm64", "-t", tag,
          "-f", str(config.PROJECT_ROOT / "Dockerfile"),
          str(config.PROJECT_ROOT)],
         timeout=timeout, check=True)
    size = image_size(tag)
    return {"tag": tag, "size": size, "build_s": round(time.time() - started, 1)}


def image_size(tag: str = IMAGE) -> str:
    result = _run(["docker", "image", "inspect", "-f", "{{.Size}}", tag], timeout=20)
    try:
        size = int((result.stdout or "0").strip())
    except ValueError:
        return "unknown"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return "unknown"


def sanitize(value: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", value.lower()).strip("-") or "meeting"


def container_name(code: str) -> str:
    return f"ollie-{sanitize(code)}"


def container_state(name: str) -> dict:
    result = _run(["docker", "inspect", "-f", "{{json .State}}", name], timeout=20)
    if result.returncode != 0:
        return {}
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return {}


def container_exists(name: str) -> bool:
    return bool(container_state(name))


def remove_container(name: str) -> None:
    _run(["docker", "rm", "-f", name], timeout=60)


def container_logs(name: str, lines: int = 200, follow: bool = False) -> int:
    argv = ["docker", "logs", "--tail", str(lines)]
    if follow:
        argv.append("-f")
    argv.append(name)
    try:
        return subprocess.call(argv)
    except KeyboardInterrupt:
        return 0


def stop_container(name: str, grace: float = 45.0) -> dict:
    """SIGTERM for a graceful leave, then SIGKILL and remove.

    tini is PID 1 in the container, so a killed container takes Chrome,
    chromedriver, Xvfb, and the Python process with it.
    """
    state = container_state(name)
    if not state:
        return {"existed": False}
    result = {"existed": True, "term_sent": False, "kill_sent": False,
              "removed": False}
    if state.get("Status") == "running":
        _run(["docker", "kill", "--signal", "TERM", name], timeout=30)
        result["term_sent"] = True
        deadline = time.time() + grace
        while time.time() < deadline:
            if container_state(name).get("Status") != "running":
                break
            time.sleep(0.5)
        if container_state(name).get("Status") == "running":
            _run(["docker", "kill", "--signal", "KILL", name], timeout=30)
            result["kill_sent"] = True
    _run(["docker", "rm", "-f", name], timeout=60)
    result["removed"] = not container_exists(name)
    return result


def host_timezone() -> str:
    """Host IANA zone name, so Chrome reports the same timezone as the user."""
    try:
        target = os.readlink("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return os.environ.get("TZ") or "UTC"


def _common_run_args(output_root: Path, artifacts: bool = False) -> list[str]:
    # The Chromium profile persists between joins so Google already sees the
    # ordinary cookies a returning person would have. It lives on the host and
    # is mounted at a fixed path inside the container.
    profile_dir = config.bot_profile_dir()
    profile_dir.mkdir(parents=True, exist_ok=True)
    args = [
        "docker", "run", "--rm",
        "--platform", "linux/arm64",
        # Non-root, but match the host uid so bind-mounted artifacts on APFS
        # are writable without changing repository ownership.
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--memory", CONTAINER_MEMORY,
        "--cpus", CONTAINER_CPUS,
        "-e", "HOME=/tmp",
        "-e", "OLLIE_APP_DIR=/state",
        "-e", "PYTHONUNBUFFERED=1",
        # Match the host's clock and language. The image now ships the
        # en_US.UTF-8 locale and tzdata, so these actually take effect.
        "-e", f"TZ={host_timezone()}",
        "-e", "LANG=en_US.UTF-8",
        "-e", "LC_ALL=en_US.UTF-8",
        "-e", "OLLIE_BOT_PROFILE=/profile",
        "-v", f"{output_root}:/out",
        "-v", f"{profile_dir}:/profile",
    ]
    if artifacts:
        args += ["-v", f"{config.ARTIFACTS_DIR}:/app/artifacts"]
    # Measured: Chromium exits with "No usable sandbox" in the OrbStack VM
    # (unprivileged user namespaces are blocked and the setuid sandbox is not
    # usable). The container still runs as a non-root, uid-mapped user. Set
    # OLLIE_NO_SANDBOX=0 on the host to try the sandbox again.
    no_sandbox = os.environ.get("OLLIE_NO_SANDBOX", "1")
    args += ["-e", f"OLLIE_NO_SANDBOX={no_sandbox}"]
    # The camera tile is on by default; OLLIE_CAMERA_ON=0 turns it off.
    args += ["-e", f"OLLIE_CAMERA_ON={os.environ.get('OLLIE_CAMERA_ON', '1')}"]
    return args


def run_join(url: str, output_dir: Path, name: str, options: dict) -> dict:
    if not docker_available():
        raise ContainerError("docker not found; install OrbStack")
    start_orb(timeout=180)
    if not image_present():
        raise ContainerError(
            f"image {IMAGE} not built. Run: bot/ollie build")
    host_root = output_dir.parent
    container_out = f"/out/{output_dir.name}"
    cname = container_name(options["code"])
    remove_container(cname)

    # --alone-seconds is the current flag; accept the old minutes key too.
    alone_seconds = options.get("alone_seconds")
    if alone_seconds is None:
        alone_seconds = float(options.get("alone_minutes", 3.0)) * 60.0

    argv = _common_run_args(host_root)
    argv += [
        "-d", "--name", cname,
        IMAGE,
        "env", "OLLIE_MEETINGS_ROOT=/out",
        "python", "-m", "ollie_bot.bot",
        "--url", url,
        "--output-dir", container_out,
        "--name", name,
        "--max-minutes", str(options["max_minutes"]),
        "--mode", "headed",
        "--lobby-timeout", str(options["lobby_timeout"]),
        "--not-started-timeout", str(options["not_started_timeout"]),
        "--alone-seconds", str(alone_seconds),
        "--join-dwell", str(options.get("join_dwell", 2.5)),
        "--block-retries", str(options.get("block_retries", 1)),
        "--block-backoff", str(options.get("block_backoff", 90.0)),
        "--video-pixel-delta", str(options.get("video_pixel_delta",
                                                config.VIDEO_PIXEL_DELTA)),
        "--video-change-ratio", str(options.get("video_change_ratio",
                                                 config.VIDEO_MIN_CHANGED_RATIO)),
        "--video-keyframe-seconds", str(options.get("video_keyframe_seconds",
                                                    config.VIDEO_FORCE_KEYFRAME_S)),
    ]
    if not options.get("warmup", True):
        argv.append("--no-warmup")
    if not options.get("camera_on", config.CAMERA_ON):
        argv.append("--no-camera")
    for flag in options.get("extra_flags") or []:
        argv.extend(["--extra-flag", flag])

    result = _run(argv, timeout=120, check=True)
    cid = (result.stdout or "").strip().splitlines()[-1] if result.stdout else ""
    time.sleep(1.0)
    state = container_state(cname)
    return {"name": cname, "id": cid, "state": state,
            "output_dir": output_dir, "container_output": container_out}


def run_selftest(seconds: float) -> int:
    if not docker_available():
        raise ContainerError("docker not found")
    start_orb(timeout=180)
    if not image_present():
        raise ContainerError(f"image {IMAGE} not built. Run: bot/ollie build")
    config.ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    argv = _common_run_args(config.ARTIFACTS_DIR, artifacts=True)
    # Make selftest output land under bot/artifacts and survive the container.
    argv += ["-e", "OLLIE_APP_DIR=/app/artifacts/selftest-state",
             IMAGE, "python", "-m", "ollie_bot.selftest",
             "--mode", "headed", "--seconds", str(seconds)]
    print("running container selftest:", " ".join(argv[-6:]))
    try:
        return subprocess.call(argv)
    except KeyboardInterrupt:
        return 130


def run_prejoin(url: str, timeout: float) -> int:
    if not docker_available():
        raise ContainerError("docker not found")
    start_orb(timeout=180)
    if not image_present():
        raise ContainerError(f"image {IMAGE} not built. Run: bot/ollie build")
    config.ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    argv = _common_run_args(config.ARTIFACTS_DIR, artifacts=True)
    argv += ["-e", "OLLIE_APP_DIR=/app/artifacts/prejoin-state",
             IMAGE, "python", "-m", "ollie_bot.prejoin",
             "--mode", "headed", "--url", url, "--timeout", str(timeout)]
    try:
        return subprocess.call(argv)
    except KeyboardInterrupt:
        return 130


def now_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
