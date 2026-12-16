#!/usr/bin/env bash
# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
# Optional. Installs the Mac side of comfy-on-tap:
#   * comfy-pull (copies finished outputs from the server to ~/ComfyUI Exports and shows the
#     GPU controller's alerts as notifications), run by launchd every minute
#   * gustav-tap, a small command-line remote for the GPU worker
# Files go to ~/.local/share/comfy-on-tap (launchd jobs cannot read scripts kept on the Desktop).
#
#   ./install-mac.sh user@server [FOLDER]   install or update. FOLDER is where comfy-on-tap is on the server
#                                           (default: comfy-on-tap, in the home folder). Needs an SSH key login.
#   ./install-mac.sh uninstall              remove the launchd job and the installed scripts (keeps your exports)
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
LABEL=comfy-on-tap.pull
APP="$HOME/.local/share/comfy-on-tap"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/comfy-on-tap-pull.log"

if [ "${1:-}" = uninstall ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST" "$APP/comfy-pull.py" "$APP/gustav-tap" "$HOME/.local/bin/gustav-tap" "$APP/comfy-tap" "$HOME/.local/bin/comfy-tap"
  echo "removed (ledger and settings in ~/.config/comfy-on-tap were kept)"
  exit 0
fi

HOST="${1:-}"; FOLDER="${2:-comfy-on-tap}"
CONF="$HOME/.config/comfy-on-tap/client.conf"
if [ -z "$HOST" ] && [ ! -f "$CONF" ]; then sed -n '2,10p' "$0"; exit 1; fi

mkdir -p "$APP" "$HOME/Library/LaunchAgents" "$HOME/.config/comfy-on-tap" "$HOME/.local/bin"
install -m 755 "$here/comfy-pull.py" "$APP/comfy-pull.py"
install -m 755 "$here/gustav-tap" "$APP/gustav-tap"
ln -sf "$APP/gustav-tap" "$HOME/.local/bin/gustav-tap"
if [ -e "$APP/comfy-tap" ]; then ln -sf "$APP/gustav-tap" "$APP/comfy-tap"; fi      # its name before December 16, 2026

if [ -n "$HOST" ]; then
  touch "$CONF"
  { grep -vE '^(HOST|REMOTE_DIR)=' "$CONF" || true; echo "HOST=$HOST"; echo "REMOTE_DIR=$FOLDER/data/output"; } > "$CONF.new"
  mv "$CONF.new" "$CONF"
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$HOST" true || echo "WARNING: cannot log in to $HOST with an SSH key yet; nothing is copied until that works"
fi

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/usr/bin/python3</string><string>-I</string><string>$APP/comfy-pull.py</string></array>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed: launchd job $LABEL (every 60 s), log $LOG"
echo "command:   $HOME/.local/bin/gustav-tap  (status | on | off | hold | open | log | pull)"
echo "next:      gustav-tap login https://YOUR-SERVER:8190    (needed for commands and notifications)"
