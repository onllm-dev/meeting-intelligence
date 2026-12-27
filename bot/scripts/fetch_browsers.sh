#!/bin/bash
# Fetch a pinned Google Chrome for Testing and matching chromedriver.
#
# Downloads come from the official Chrome for Testing JSON endpoints and the
# googlechromelabs storage bucket. Nothing is written into the repository:
# binaries live under ~/Library/Application Support/ollie/browsers.
#
# Usage:
#   bot/scripts/fetch_browsers.sh
#   OLLIE_CHROME_VERSION=156.0.8078.73 bot/scripts/fetch_browsers.sh
set -euo pipefail

VERSION="${OLLIE_CHROME_VERSION:-156.0.8078.73}"
DEST="${OLLIE_BROWSERS_DIR:-$HOME/Library/Application Support/ollie/browsers}"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/ollie-browsers.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

case "$(uname -m)" in
  arm64) PLATFORM="mac-arm64" ;;
  x86_64) PLATFORM="mac-x64" ;;
  *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac

echo "Resolving Chrome for Testing $VERSION for $PLATFORM"
JSON_URL="https://googlechromelabs.github.io/chrome-for-testing/known-good-versions-with-downloads.json"
curl --max-time 30 --retry 3 --retry-delay 2 -fsSL "$JSON_URL" -o "$TMP/versions.json"

python3 - "$TMP/versions.json" "$VERSION" "$PLATFORM" > "$TMP/urls.txt" <<'PY'
import json
import sys

path, version, platform = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, "r", encoding="utf-8") as handle:
    data = json.load(handle)
for entry in data.get("versions", []):
    if entry.get("version") != version:
        continue
    downloads = entry.get("downloads", {})
    found = []
    for name in ("chrome", "chromedriver"):
        url = None
        for item in downloads.get(name, []):
            if item.get("platform") == platform:
                url = item.get("url")
                break
        if not url:
            raise SystemExit(f"no {name} download for {platform} in {version}")
        found.append(url)
    print(found[0])
    print(found[1])
    break
else:
    raise SystemExit(
        f"version {version} is not in the known-good list. "
        "Pick a version from the JSON above or set OLLIE_CHROME_VERSION."
    )
PY

CHROME_URL="$(sed -n '1p' "$TMP/urls.txt")"
DRIVER_URL="$(sed -n '2p' "$TMP/urls.txt")"
echo "  chrome:      $CHROME_URL"
echo "  chromedriver:$DRIVER_URL"

curl --max-time 180 --retry 3 --retry-delay 2 -fL "$CHROME_URL" -o "$TMP/chrome.zip"
curl --max-time 60 --retry 3 --retry-delay 2 -fL "$DRIVER_URL" -o "$TMP/chromedriver.zip"

unzip -q "$TMP/chrome.zip" -d "$TMP/chrome"
unzip -q "$TMP/chromedriver.zip" -d "$TMP/chromedriver"

mkdir -p "$DEST"
rm -rf "$DEST/chrome-$PLATFORM" "$DEST/chromedriver-$PLATFORM"
mv "$TMP/chrome/chrome-$PLATFORM" "$DEST/chrome-$PLATFORM"
mv "$TMP/chromedriver/chromedriver-$PLATFORM" "$DEST/chromedriver-$PLATFORM"

CHROME_BIN="$DEST/chrome-$PLATFORM/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
DRIVER_BIN="$DEST/chromedriver-$PLATFORM/chromedriver"
chmod +x "$CHROME_BIN" "$DRIVER_BIN"
xattr -dr com.apple.quarantine "$DEST/chrome-$PLATFORM" 2>/dev/null || true
xattr -dr com.apple.quarantine "$DEST/chromedriver-$PLATFORM" 2>/dev/null || true

echo "Installed:"
"$CHROME_BIN" --version
"$DRIVER_BIN" --version
echo "Location: $DEST"
