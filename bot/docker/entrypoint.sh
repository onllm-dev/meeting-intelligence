#!/bin/sh
# Start Xvfb, then exec the requested command under tini.
set -e

: "${DISPLAY:=:99}"
export DISPLAY

Xvfb "$DISPLAY" -screen 0 1920x1080x24 -nolisten tcp -ac >/tmp/xvfb.log 2>&1 &
XVFB_PID=$!
trap 'kill "$XVFB_PID" 2>/dev/null || true' EXIT

# Wait for the X socket before starting Chrome.
i=0
while [ ! -S /tmp/.X11-unix/X99 ]; do
    i=$((i + 1))
    if [ "$i" -ge 100 ]; then
        echo "Xvfb did not start" >&2
        cat /tmp/xvfb.log >&2 || true
        exit 1
    fi
    sleep 0.1
done

# A pulseaudio null sink is only needed if Chrome cannot decode remote WebRTC
# audio without an audio sink. Tested without it first; set OLLIE_PULSE=1 to
# enable it when the image includes pulseaudio.
if [ "${OLLIE_PULSE:-0}" = "1" ] && command -v pulseaudio >/dev/null 2>&1; then
    pulseaudio --start --exit-idle-time=-1 >/tmp/pulse.log 2>&1 || true
    pactl load-module module-null-sink sink_name=ollie >/dev/null 2>&1 || true
fi

exec "$@"
