#!/usr/bin/env bash
# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
# Turns a fresh CloudRift Ubuntu 24.04 GPU VM into a headless ComfyUI worker.
# Run ON the VM (the controller copies this here and runs it over SSH).
#
#   * `all` downloads models while ComfyUI and PyTorch install (both are network-bound)
#   * MODELS_LIST names the model list (the controller uses one file per download job)
#   * custom nodes come from ~/comfy-worker/nodes-sync (copied from the server's ComfyUI, the exact same code)
#     plus the git list in custom-nodes.txt (nodes only the worker needs)
#   * aria2 writes files as they arrive (no preallocation), so the controller can show progress
#
#   bash bootstrap.sh [all|comfy|nodes|models|service]     (default: all)
#
# Safe to run again: everything already installed or downloaded is skipped.
# ComfyUI listens on 127.0.0.1:8188 only; the controller reaches it through an SSH tunnel.
#
# Environment (all optional):
#   COMFY_REF     ComfyUI git tag/branch to check out (default: master). The controller
#                 passes its own version so node definitions match on both sides.
#   TORCH_INDEX   PyTorch wheel index (default: auto = cu130, or cu126 for Volta and older)
#   PYTHON_VER    Python for the venv (default: 3.12)
#   EXTRA_ARGS    extra ComfyUI launch flags, e.g. "--fast --use-sage-attention"
# Secrets (HF_TOKEN, CIVITAI_TOKEN) are read from ~/comfy-worker/secrets.env if present.
set -euo pipefail

STEP="${1:-all}"
W="$HOME/comfy-worker"
COMFY="$W/ComfyUI"
VENV="$COMFY/.venv"
PY="$VENV/bin/python"
COMFY_REF="${COMFY_REF:-master}"
TORCH_INDEX="${TORCH_INDEX:-auto}"
PYTHON_VER="${PYTHON_VER:-3.12}"
EXTRA_ARGS="${EXTRA_ARGS:-}"
PORT=8188
export PATH="$HOME/.local/bin:$PATH"
export UV_HTTP_TIMEOUT=300 UV_CONCURRENT_DOWNLOADS=16

say()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }
warn() { printf '\033[33mWARNING: %s\033[0m\n' "$*"; }
die()  { printf '\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

# Most of `all` is silent downloading. This tells the controller every 10 s how much has reached the disk since the
# start, so that it can show that the machine is still working. Its sleep must not hold on to our output: the
# controller waits for that to close.
heartbeat() {
  used() { df -Pk "$HOME" | awk 'NR == 2 { print $3 }'; }
  local start; start="$(used)"
  while sleep 10 >/dev/null 2>&1 && kill -0 $$ 2>/dev/null; do
    echo "@@ disk $(( ($(used) - start) * 1024 ))"
  done
}

mkdir -p "$W/logs"
[ -f "$W/secrets.env" ] && { set -a; . "$W/secrets.env"; set +a; }

# --------------------------------------------------------------------------- base
# One try. While Ubuntu publishes an update, some of its servers do not have the new files yet and answer 404
# (2026-12-16: 3 of 9). A fresh package list and another try, often at another server, gets past that.
system_packages() {
  sudo apt-get -o DPkg::Lock::Timeout=600 -o Acquire::Retries=3 update -qq &&
    sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 -o Acquire::Retries=3 install -y -qq \
      git aria2 ffmpeg libgl1 libglib2.0-0 build-essential python3-dev >/dev/null
}

base() {
  say "Machine"
  [ "$(uname -s)" = Linux ] || die "run this on the CloudRift VM"
  command -v nvidia-smi >/dev/null || die "no NVIDIA driver: rent with the 'Ubuntu 24.04 Server (R580, CUDA 13.3)' image"
  nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
  df -h --output=avail,target "$HOME" | tail -1

  # cloud-init may still be running apt when SSH first comes up.
  if command -v cloud-init >/dev/null; then cloud-init status --wait >/dev/null 2>&1 || true; fi

  say "System packages"
  # python3-dev: Triton (pulled in by PyTorch, which runs some ordinary ops as Triton kernels since 2.14)
  # builds a small C helper against Python.h the first time it runs. Without it every workflow failed with
  # "CalledProcessError: gcc ... triton/backends/nvidia/driver.c".
  if ! command -v aria2c >/dev/null || ! command -v ffmpeg >/dev/null || ! command -v git >/dev/null \
     || ! ls /usr/include/python3*/Python.h >/dev/null 2>&1; then
    local try
    for try in 1 2 3 4 5; do
      system_packages && break
      [ "$try" -lt 5 ] || die "Ubuntu's packages could not be installed in 5 tries"
      warn "installing Ubuntu's packages failed (try $try of 5); trying again in $((try * 10)) s"
      sleep $((try * 10))
    done
  fi
  if ! command -v uv >/dev/null; then
    # uv downloads in parallel, which is much faster than plain pip here.
    curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
  fi
  uv --version
}

# --------------------------------------------------------------------------- ComfyUI
comfy() {
  say "ComfyUI ($COMFY_REF)"
  if [ ! -d "$COMFY/.git" ]; then
    git clone -q https://github.com/Comfy-Org/ComfyUI.git "$COMFY"
  fi
  git -C "$COMFY" fetch -q --tags origin || warn "git fetch failed; keeping the current checkout"
  if git -C "$COMFY" rev-parse -q --verify "$COMFY_REF^{commit}" >/dev/null; then
    git -C "$COMFY" -c advice.detachedHead=false checkout -q "$COMFY_REF"
  elif git -C "$COMFY" rev-parse -q --verify "origin/$COMFY_REF^{commit}" >/dev/null; then
    git -C "$COMFY" checkout -q -B "$COMFY_REF" "origin/$COMFY_REF"
  else
    warn "ComfyUI ref '$COMFY_REF' not found; using master"
    git -C "$COMFY" checkout -q master && git -C "$COMFY" pull -q --ff-only || true
  fi
  echo "ComfyUI at $(git -C "$COMFY" describe --tags --always)"

  if [ "$TORCH_INDEX" = auto ]; then
    # CUDA 13 PyTorch builds (cu130) support Turing (7.5) and newer; Volta (V100, 7.0) and older need cu126.
    local cap; cap="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader | head -1 | tr -d ' ')"
    if awk -v c="$cap" 'BEGIN { exit !(c < 7.5) }'; then TORCH_INDEX=cu126; else TORCH_INDEX=cu130; fi
    echo "PyTorch build: $TORCH_INDEX (GPU compute capability $cap)"
  fi
  [ -x "$PY" ] || uv venv -q --python "$PYTHON_VER" "$VENV"
  # Torch first, from PyTorch's own index only, so pip/uv never swaps in a CPU build from PyPI.
  if ! "$PY" -c "import torch,sys; sys.exit(0 if torch.version.cuda else 1)" 2>/dev/null; then
    uv pip install -q --python "$PY" torch torchvision torchaudio --index-url "https://download.pytorch.org/whl/$TORCH_INDEX"
  fi
  uv pip install -q --python "$PY" -r "$COMFY/requirements.txt"
  [ -f "$COMFY/manager_requirements.txt" ] && uv pip install -q --python "$PY" -r "$COMFY/manager_requirements.txt"

  "$PY" - <<'PY' || die "PyTorch cannot use the GPU. Remove $VENV and rerun with TORCH_INDEX=cu128."
import torch, sys
ok = torch.cuda.is_available()
if ok:
    x = torch.randn(256, 256, device="cuda"); (x @ x).sum().item()  # proves kernels exist for this GPU arch
    p = torch.cuda.get_device_properties(0)
    print(f"PyTorch {torch.__version__} | {p.name} | {p.total_memory/2**30:.0f} GiB | sm_{p.major}{p.minor}")
sys.exit(0 if ok else 1)
PY
}

# --------------------------------------------------------------------------- custom nodes
node_deps() {
  local dir="$1"
  [ -f "$dir/requirements.txt" ] && { uv pip install -q --python "$PY" -r "$dir/requirements.txt" || warn "requirements failed for $(basename "$dir")"; }
  [ -f "$dir/install.py" ] && { (cd "$dir" && "$PY" install.py >/dev/null 2>&1) || warn "install.py failed for $(basename "$dir")"; }
  echo "ok    $(basename "$dir")"
}

nodes() {
  say "Custom nodes"
  mkdir -p "$COMFY/custom_nodes"
  # 1. The custom nodes of the server's ComfyUI, copied by the controller (same code on both sides).
  if [ -d "$W/nodes-sync" ]; then
    for src in "$W/nodes-sync"/*/; do
      [ -d "$src" ] || continue
      local name; name="$(basename "$src")"
      rm -rf "$COMFY/custom_nodes/$name"
      cp -a "$src" "$COMFY/custom_nodes/$name"
      node_deps "$COMFY/custom_nodes/$name"
    done
  fi
  # 2. Worker-only nodes. Lines: <git url> [ref]     (# comments and blank lines ignored)
  local list="$W/custom-nodes.txt"
  [ -f "$list" ] || return 0
  { grep -vE '^\s*(#|$)' "$list" || true; } | while read -r url ref _; do
    local dir="$COMFY/custom_nodes/$(basename "$url" .git)"
    if [ ! -d "$dir/.git" ]; then git clone -q --recursive "$url" "$dir" || { warn "clone failed: $url"; continue; }; fi
    if [ -n "${ref:-}" ]; then git -C "$dir" -c advice.detachedHead=false checkout -q "$ref"; fi
    node_deps "$dir"
  done
}

# --------------------------------------------------------------------------- models
models() {
  local list="$W/${MODELS_LIST:-models.txt}"
  [ -f "$list" ] || { echo "no $(basename "$list"); skipping downloads"; return 0; }
  say "Models"
  # Lines: <models subfolder> <url> [file name]
  local job; job="$(mktemp "$W/logs/aria2-input.XXXXXX")"; local n=0
  while read -r sub url name _; do
    [ -n "${url:-}" ] || continue
    case "$sub" in *..*|/*) warn "skipping unsafe folder: $sub"; continue;; esac
    [ -n "${name:-}" ] || name="$(basename "${url%%\?*}")"
    local dir="$COMFY/models/$sub"; mkdir -p "$dir"
    if [ -f "$dir/$name" ] && [ ! -f "$dir/$name.aria2" ]; then echo "have  $sub/$name"; continue; fi
    echo "get   $sub/$name"
    local hdr=""
    case "$url" in
      *huggingface.co*) [ -n "${HF_TOKEN:-}" ] && hdr="Authorization: Bearer $HF_TOKEN" ;;
      *civitai.com*)    [ -n "${CIVITAI_TOKEN:-}" ] && hdr="Authorization: Bearer $CIVITAI_TOKEN" ;;
    esac
    { echo "$url"; echo "  dir=$dir"; echo "  out=$name"; if [ -n "$hdr" ]; then echo "  header=$hdr"; fi; } >> "$job"
    n=$((n + 1))
  done < <(grep -vE '^\s*(#|$)' "$list")
  if [ "$n" -gt 0 ]; then
    aria2c -q -c -j 4 -x 16 -s 16 --auto-file-renaming=false --allow-overwrite=true --file-allocation=none \
      --console-log-level=warn --summary-interval=0 -i "$job" || { rm -f "$job"; die "a download failed; rerun to resume"; }
  fi
  rm -f "$job"
  du -sh "$COMFY/models" | cut -f1 | sed 's/^/models total: /'
}

# --------------------------------------------------------------------------- service
service() {
  say "ComfyUI service"
  local args="--listen 127.0.0.1 --port $PORT --preview-method auto"
  [ -f "$COMFY/manager_requirements.txt" ] && args="$args --enable-manager"
  sudo tee /etc/systemd/system/comfyui.service >/dev/null <<EOF
[Unit]
Description=ComfyUI worker (127.0.0.1:$PORT, reached over SSH tunnel)
After=network-online.target

[Service]
User=$(id -un)
WorkingDirectory=$COMFY
Environment=PYTHONUNBUFFERED=1
ExecStart=$PY main.py $args $EXTRA_ARGS
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable -q comfyui
  sudo systemctl restart comfyui
  printf 'waiting for ComfyUI'
  for _ in $(seq 1 180); do
    if curl -fs "http://127.0.0.1:$PORT/system_stats" >/dev/null; then echo " ready"; return 0; fi
    sleep 2; printf .
  done
  echo; sudo journalctl -u comfyui -n 60 --no-pager
  die "ComfyUI did not start (log above)"
}

case "$STEP" in
  all)     heartbeat & hb=$!
           trap 'kill "$hb" 2>/dev/null || true' EXIT
           base
           # Clone first: models() creates folders under ComfyUI/models, and git cannot clone into them.
           [ -d "$COMFY/.git" ] || git clone -q https://github.com/Comfy-Org/ComfyUI.git "$COMFY"
           models > "$W/logs/models-setup.log" 2>&1 & mpid=$!
           comfy; nodes
           say "Waiting for model downloads"
           if wait "$mpid"; then cat "$W/logs/models-setup.log"; else cat "$W/logs/models-setup.log"; die "model download failed"; fi
           service ;;
  comfy)   base; comfy; service ;;
  nodes)   nodes; service ;;
  models)  models ;;
  service) service ;;
  *) die "unknown step: $STEP (all|comfy|nodes|models|service)" ;;
esac
say "Done"
