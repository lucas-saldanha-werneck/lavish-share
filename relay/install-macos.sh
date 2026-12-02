#!/bin/bash
# Install (or reinstall) the relay as a macOS LaunchAgent that runs from this checkout.
#   relay/install-macos.sh            install and start
#   relay/install-macos.sh --remove   stop and remove
# Needs ~/.config/lavish-share/env with LAVISH_SHARE_UPSTREAM=... and the token in
# ~/.config/lavish-share/token (chmod 600).
set -euo pipefail
LABEL="${LAVISH_SHARE_LABEL:-com.lavish-share.relay}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
HERE="$(cd "$(dirname "$0")" && pwd)"
LOG="$HOME/Library/Logs/lavish-share-relay.log"
PY="$(command -v python3)"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "${1:-}" = "--remove" ]; then
  rm -f "$PLIST"
  echo "removed $LABEL"
  exit 0
fi

[ -f "$HOME/.config/lavish-share/env" ] || { echo "missing ~/.config/lavish-share/env" >&2; exit 1; }
[ -f "$HOME/.config/lavish-share/token" ] || { echo "missing ~/.config/lavish-share/token" >&2; exit 1; }
chmod 600 "$HOME/.config/lavish-share/token"

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>-u</string><string>$HERE/relay.py</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PL
plutil -lint "$PLIST" >/dev/null
# bootout finishes asynchronously; retry bootstrap for a few seconds.
for _ in 1 2 3 4 5; do launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null && break; sleep 1; done
for _ in $(seq 1 10); do
  if curl -fsS "http://127.0.0.1:${LAVISH_SHARE_RELAY_PORT:-4396}/healthz" >/dev/null 2>&1; then
    echo "relay up: $LABEL"; exit 0
  fi
  sleep 1
done
echo "relay did not answer; see $LOG" >&2
exit 1
