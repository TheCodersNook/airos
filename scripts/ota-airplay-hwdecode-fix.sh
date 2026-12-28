#!/usr/bin/env bash
set -euo pipefail

REPO="https://raw.githubusercontent.com/TheCodersNook/airos/main"
TARGET="/usr/lib/airscreen/airscreen/airplayd.py"
SERVICE="airscreen-airplay.service"
TMP="$(mktemp)"
BACKUP="${TARGET}.bak.$(date +%Y%m%d-%H%M%S)"
trap 'rm -f "$TMP"' EXIT

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run this script with sudo/root."
  exit 1
fi

mkdir -p "$(dirname "$TARGET")"
curl -fsSL "$REPO/src/airscreen/airplayd.py" -o "$TMP"

# Ensure this is the expected AirScreen daemon source and syntactically valid.
grep -q 'def build_uxplay_args' "$TMP" || { echo "Downloaded file does not look like airplayd.py"; exit 2; }
grep -q '"-vd", "v4l2h264dec", "-vc", "videoconvert"' "$TMP" || { echo "Downloaded source does not contain the hardware-decoder pipeline fix. Did you commit it to main?"; exit 3; }
python3 -m py_compile "$TMP"

if [[ -f "$TARGET" ]]; then
  cp -a "$TARGET" "$BACKUP"
  echo "Backup created: $BACKUP"
else
  echo "Expected installed daemon not found: $TARGET"
  exit 4
fi

install -o root -g root -m 0644 "$TMP" "$TARGET"
python3 -m py_compile "$TARGET"
systemctl restart "$SERVICE"
systemctl --no-pager --full status "$SERVICE" || true

echo "AirPlay daemon updated. Connect and test mirroring."
echo "Rollback if needed: sudo cp '$BACKUP' '$TARGET' && sudo systemctl restart '$SERVICE'"
