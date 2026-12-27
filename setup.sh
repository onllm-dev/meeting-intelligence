#!/usr/bin/env bash
# Meeting Intelligence setup for a fresh Apple Silicon Mac.
#
# Safe to rerun: existing environments, caches and the bot image are reused.
# Pass --yes to accept the default answer to every prompt (used by CI and by
# the fresh-clone verification).

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

ASSUME_YES=0
for arg in "$@"; do
    case "$arg" in
        --yes|-y) ASSUME_YES=1 ;;
        --help|-h)
            echo "Usage: ./setup.sh [--yes]"
            echo "  --yes  answer yes to every install prompt"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            echo "Usage: ./setup.sh [--yes]" >&2
            exit 2
            ;;
    esac
done

CHECK_NAMES=()
CHECK_STATES=()
check() {
    CHECK_NAMES+=("$1")
    CHECK_STATES+=("$2")
}
info() { printf '\n== %s\n' "$*"; }
ok() { printf '  OK   %s\n' "$*"; }
warn() { printf '  WARN %s\n' "$*"; }
fail() { printf '  FAIL %s\n' "$*"; }
die() { fail "$*"; exit 1; }

ask_yes() {
    if [ "$ASSUME_YES" -eq 1 ]; then
        return 0
    fi
    local answer
    printf '  %s [y/N] ' "$1"
    read -r answer || answer=""
    case "$answer" in
        y|Y|yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

find_python312() {
    for candidate in \
        /opt/homebrew/bin/python3.12 \
        /usr/local/bin/python3.12 \
        /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12
    do
        if [ -x "$candidate" ]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    if command -v python3.12 >/dev/null 2>&1; then
        command -v python3.12
        return 0
    fi
    return 1
}

# ------------------------------------------------------------------ platform
info "Checking this Mac"
if [ "$(uname -s)" != "Darwin" ]; then
    die "Meeting Intelligence needs macOS. This is $(uname -s)."
fi
if [ "$(uname -m)" != "arm64" ]; then
    die "Meeting Intelligence needs an Apple Silicon Mac (arm64). This is $(uname -m)."
fi
ok "macOS on Apple Silicon"

if command -v brew >/dev/null 2>&1; then
    BREW="$(command -v brew)"
    ok "Homebrew found at $BREW"
    check "Homebrew" "OK"
else
    fail "Homebrew is not installed."
    echo "  Install it from https://brew.sh and run ./setup.sh again."
    check "Homebrew" "MISSING"
    exit 1
fi

# -------------------------------------------------------------------- python
info "Checking Python 3.12"
PYTHON_BIN="$(find_python312 || true)"
if [ -z "$PYTHON_BIN" ]; then
    warn "Python 3.12 was not found."
    if ask_yes "Install Python 3.12 with Homebrew now?"; then
        "$BREW" install python@3.12
        PYTHON_BIN="$(find_python312 || true)"
    fi
fi
if [ -z "$PYTHON_BIN" ]; then
    fail "Python 3.12 is required. Install it with: brew install python@3.12"
    check "Python 3.12" "MISSING"
    exit 1
fi
PY_VERSION="$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if [ "$PY_VERSION" != "3.12" ]; then
    die "$PYTHON_BIN is Python $PY_VERSION; Python 3.12 is required."
fi
ok "Python 3.12 found at $PYTHON_BIN"
check "Python 3.12" "OK"

# ---------------------------------------------------------------- node, ffmpeg
info "Checking Node.js and npm"
if command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1; then
    ok "Node $(node --version), npm $(npm --version)"
    check "Node and npm" "OK"
else
    warn "Node.js or npm was not found."
    if ask_yes "Install Node.js and npm with Homebrew now?"; then
        "$BREW" install node
    fi
    if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
        fail "Node.js and npm are required. Install them with: brew install node"
        check "Node and npm" "MISSING"
        exit 1
    fi
    ok "Node $(node --version), npm $(npm --version)"
    check "Node and npm" "OK"
fi

info "Checking ffmpeg"
if command -v ffmpeg >/dev/null 2>&1; then
    ok "ffmpeg found at $(command -v ffmpeg)"
    check "ffmpeg" "OK"
else
    warn "ffmpeg was not found. It is used to export shared meetings."
    if ask_yes "Install ffmpeg with Homebrew now?"; then
        "$BREW" install ffmpeg
    fi
    if ! command -v ffmpeg >/dev/null 2>&1; then
        fail "ffmpeg is required. Install it with: brew install ffmpeg"
        check "ffmpeg" "MISSING"
        exit 1
    fi
    ok "ffmpeg installed"
    check "ffmpeg" "OK"
fi

# ------------------------------------------------------------ container engine
info "Checking the container engine"
ENGINE="none"
if command -v docker >/dev/null 2>&1; then
    CONTEXT="$(docker context show 2>/dev/null || true)"
    DOCKER_OS="$(docker info --format '{{.OperatingSystem}}' 2>/dev/null || true)"
    if [ "$CONTEXT" = "orbstack" ] || printf '%s' "$DOCKER_OS" | grep -qi orbstack; then
        ENGINE="orbstack"
    elif [ -d /Applications/OrbStack.app ]; then
        ENGINE="orbstack"
    else
        ENGINE="docker-desktop"
    fi
elif [ -d /Applications/OrbStack.app ]; then
    ENGINE="orbstack"
fi

if [ "$ENGINE" = "none" ]; then
    warn "No container engine was found."
    echo "  Meeting Intelligence is built for OrbStack."
    if ask_yes "Install OrbStack with Homebrew now?"; then
        "$BREW" install orbstack
        ENGINE="orbstack"
    fi
fi

if [ "$ENGINE" = "docker-desktop" ]; then
    warn "Docker Desktop was detected."
    echo "  Meeting Intelligence is built for OrbStack. Docker Desktop's idle CPU"
    echo "  and memory use is much higher. We recommend installing OrbStack"
    echo "  (brew install orbstack)."
    if ! ask_yes "Continue with Docker Desktop anyway?"; then
        die "Install OrbStack, then run ./setup.sh again."
    fi
    ok "Continuing with Docker Desktop"
    check "Container engine" "OK (Docker Desktop, not recommended)"
elif [ "$ENGINE" = "orbstack" ]; then
    ok "OrbStack detected"
    check "Container engine" "OK (OrbStack)"
else
    fail "No container engine. Install OrbStack with: brew install orbstack"
    check "Container engine" "MISSING"
    exit 1
fi

if [ "$ENGINE" = "orbstack" ] && command -v orb >/dev/null 2>&1; then
    echo "  Starting OrbStack..."
    orb start >/dev/null 2>&1 || true
fi
for _ in $(seq 1 60); do
    if docker info >/dev/null 2>&1; then
        break
    fi
    sleep 2
done
if ! docker info >/dev/null 2>&1; then
    die "The container engine did not start. Open OrbStack once, then rerun ./setup.sh."
fi
ok "Container engine is running"

# --------------------------------------------------------------- app venv
info "Creating the app Python environment (.venv)"
if [ ! -x .venv/bin/python ]; then
    "$PYTHON_BIN" -m venv .venv
    ok "Created .venv"
else
    ok "Reusing the existing .venv"
fi
.venv/bin/python -m pip install --upgrade pip --disable-pip-version-check
echo "  Installing backend, ASR, VAD and test requirements (this can take a few minutes)..."
.venv/bin/pip install --disable-pip-version-check \
    -r backend/requirements.txt \
    -r requirements-asr.txt \
    -r requirements-dev.txt
if .venv/bin/python -c \
    "import torch, transformers, silero_vad, onnxruntime; from transformers import AutoModelForMultimodalLM" \
    >/dev/null 2>&1; then
    ok "ASR and VAD runtime import correctly"
    check "Python environment" "OK"
else
    fail "The Python environment could not import the ASR runtime."
    check "Python environment" "BROKEN"
    exit 1
fi

# --------------------------------------------------------------- bot venv
info "Creating the bot Python environment (bot/.venv)"
if [ ! -x bot/.venv/bin/python ]; then
    "$PYTHON_BIN" -m venv bot/.venv
    ok "Created bot/.venv"
else
    ok "Reusing the existing bot/.venv"
fi
bot/.venv/bin/python -m pip install --upgrade pip --disable-pip-version-check >/dev/null
bot/.venv/bin/pip install --disable-pip-version-check \
    -r bot/requirements.txt -r bot/requirements-dev.txt
ok "Bot requirements installed"
check "Bot environment" "OK"

# --------------------------------------------------------------- frontend
info "Installing frontend packages"
if [ -f frontend/package-lock.json ]; then
    (cd frontend && npm ci --no-audit --no-fund)
else
    (cd frontend && npm install --no-audit --no-fund)
fi
ok "Frontend packages installed"
check "Frontend packages" "OK"

# --------------------------------------------------------------- bot image
info "Building the bot container image"
if docker image inspect ollie-bot:latest >/dev/null 2>&1; then
    ok "Bot image ollie-bot:latest already exists (skipping rebuild)"
    check "Bot image" "OK"
else
    (cd bot && ./.venv/bin/python -m ollie_bot.cli build)
    ok "Built ollie-bot:latest"
    check "Bot image" "OK"
fi

# --------------------------------------------------------------- .env
info "Checking .env"
if [ ! -f .env ]; then
    cp .env.example .env
    ok "Created .env from .env.example"
else
    ok "Reusing the existing .env"
fi
MISSING_KEYS="$(.venv/bin/python - <<'PY'
from pathlib import Path

missing = []
for line in Path(".env").read_text(encoding="utf-8").splitlines():
    text = line.strip()
    if not text or text.startswith("#") or "=" not in text:
        continue
    key, _, value = text.partition("=")
    key = key.strip().removeprefix("export ").strip()
    value = value.strip().strip('"').strip("'")
    if "replace-with" in value or value == "":
        missing.append(key)
print(" ".join(missing))
PY
)"
if [ -n "$MISSING_KEYS" ]; then
    warn "Some keys still need real values in .env:"
    echo "  $MISSING_KEYS"
    echo "  Keys are never printed by this script. Add them yourself; the app"
    echo "  fails clearly if a cloud stage needs a missing key."
    check ".env keys" "NEEDS VALUES"
else
    ok ".env keys are filled in"
    check ".env keys" "OK"
fi

# --------------------------------------------------------------- locations
env_value() {
    .venv/bin/python - "$1" <<'PY'
import os
import sys
from pathlib import Path

key = sys.argv[1]
if os.environ.get(key):
    print(os.environ[key])
    raise SystemExit(0)
path = Path(".env")
if path.is_file():
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        name, _, value = text.partition("=")
        if name.strip().removeprefix("export ").strip() == key:
            value = value.strip().strip('"').strip("'")
            if value:
                print(value)
            break
PY
}

HF_HOME_VALUE="$(env_value HF_HOME || true)"
MEETINGS_VALUE="$(env_value OLLIE_MEETINGS_ROOT || true)"
export HF_HOME="${HF_HOME_VALUE:-$HOME/MeetingIntelligence/models}"
MEETINGS_ROOT="${MEETINGS_VALUE:-$HOME/MeetingIntelligence/meetings}"
export TORCH_HOME="$HF_HOME/torch"
mkdir -p "$HF_HOME" "$MEETINGS_ROOT"
ok "Model cache: $HF_HOME"
ok "Meeting recordings: $MEETINGS_ROOT"
check "Data folders" "OK"

# --------------------------------------------------------------- models
info "Pre-downloading ASR and VAD models"
.venv/bin/python - <<'PY'
from pathlib import Path

from huggingface_hub import snapshot_download

repo = "Qwen/Qwen3-ASR-1.7B-hf"
path = None
try:
    cached = Path(snapshot_download(repo, local_files_only=True))
    weights = list(cached.glob("*.safetensors")) + list(cached.glob("*.bin"))
    if any(item.is_file() and item.stat().st_size > 100_000_000 for item in weights):
        path = cached
        print(f"  OK   {repo} is already cached")
except Exception:
    path = None
if path is None:
    print(f"  .... downloading {repo} (about 3.5 GB, one time)")
    path = Path(snapshot_download(repo))
    print(f"  OK   {repo} cached")
print(f"       {path}")
PY
.venv/bin/python - <<'PY'
from silero_vad import load_silero_vad

load_silero_vad(onnx=True)
print("  OK   Silero VAD ONNX model ready")
PY
check "ASR model" "OK"
check "VAD model" "OK"

# --------------------------------------------------------------- summary
info "Setup summary"
for index in "${!CHECK_NAMES[@]}"; do
    printf '  %-20s %s\n' "${CHECK_NAMES[$index]}" "${CHECK_STATES[$index]}"
done

printf '\nNext steps:\n'
if [ -n "$MISSING_KEYS" ]; then
    printf '  1. Add the missing keys to .env (never share them).\n'
    printf '  2. Run ./run.sh\n'
else
    printf '  1. Run ./run.sh\n'
fi
printf '  Then open http://localhost:7462\n'
