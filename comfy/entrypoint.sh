#!/usr/bin/env bash
# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
# Starts the always-on ComfyUI. Before that it clones the custom nodes listed in /config/custom-nodes.txt
# (once, into the persistent custom_nodes folder) and installs every custom node's Python
# requirements (fast when they are already there; the venv lives in the image, so after a rebuild
# this reinstalls them). Torch stays the CPU build: /opt/constraints.txt pins it.
set -uo pipefail
cd /opt/ComfyUI

# Clone into a temporary folder and move it into place when complete, so that a start which is interrupted
# half-way does not leave a broken custom node behind.
rm -rf custom_nodes/.cloning
if [ -f /config/custom-nodes.txt ]; then
  grep -vE '^\s*(#|$)' /config/custom-nodes.txt | while read -r url ref _; do
    dir="custom_nodes/$(basename "$url" .git)"
    if [ ! -e "$dir" ]; then
      echo "[comfy-on-tap] cloning $url"
      if git clone -q --recursive "$url" custom_nodes/.cloning \
         && { [ -z "${ref:-}" ] || git -C custom_nodes/.cloning -c advice.detachedHead=false checkout -q "$ref"; }; then
        mv custom_nodes/.cloning "$dir"
      else
        echo "[comfy-on-tap] WARNING: clone failed, will try again at the next start: $url"
        rm -rf custom_nodes/.cloning
      fi
    fi
  done
fi

for d in custom_nodes/*/; do
  [ -f "$d/requirements.txt" ] || continue
  uv pip install -q -c /opt/constraints.txt -r "$d/requirements.txt" \
    || echo "[comfy-on-tap] WARNING: requirements failed for $(basename "$d")"
done

args=(--cpu --listen 0.0.0.0 --port 8188 --preview-method auto)
[ -f manager_requirements.txt ] && args+=(--enable-manager)
# shellcheck disable=SC2086
exec python main.py "${args[@]}" ${COMFY_EXTRA_ARGS:-}
