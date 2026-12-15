#!/usr/bin/env bash
# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
# Installs or updates comfy-on-tap on Linux or a Mac:
#
#   curl -fsSL https://comfyontap.com/install.sh | bash
#
# It checks for Docker (and offers to install it on Linux), downloads comfy-on-tap to ~/comfy-on-tap and runs its setup.sh.
# It asks before it changes anything outside that folder. Run it again to update: your settings, keys and images stay.
#
#   COMFY_ON_TAP_DIR=/some/folder      install somewhere else
#   COMFY_ON_TAP_BIND=192.168.1.20     the address to listen on, instead of asking
set -euo pipefail

REPO=https://github.com/thebattlewithin/comfy-on-tap
TARBALL="${COMFY_ON_TAP_TARBALL:-https://codeload.github.com/thebattlewithin/comfy-on-tap/tar.gz/refs/heads/main}"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf '\n\033[31mStopped:\033[0m %s\n' "$*" >&2; exit 1; }
has() { command -v "$1" >/dev/null 2>&1; }

# The script itself arrives through the pipe, so questions go to the terminal directly.
tty_ok() { { : </dev/tty; } 2>/dev/null; }
ask() {   # ask "question" default -> $answer
  answer="$2"
  if tty_ok; then printf '%s ' "$1" >/dev/tty; read -r answer </dev/tty || answer=""; answer="${answer:-$2}"; fi
}
yes_no() { ask "$1 [y/N]" n; case "$answer" in y|Y|yes|Yes|YES) true;; *) false;; esac; }

as_root() { if [ "$(id -u)" -eq 0 ]; then "$@"; elif has sudo; then sudo "$@"; else die "this needs administrator rights, and there is no sudo here. Run it as root."; fi; }

private_ip() { case "$1" in 10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*) true;; *) false;; esac; }
lan_ip() {
  if [ "$os" = mac ]; then ipconfig getifaddr "$(route -n get default 2>/dev/null | awk '/interface:/{print $2}')" 2>/dev/null || true
  else ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1 || true; fi
}
in_use() { (exec 3<>"/dev/tcp/$1/$2") 2>/dev/null; }

# A user who was only just added to the docker group gets the right at the next login; sg gives it to one command now.
use_sg=0
with_docker() { if [ "$use_sg" = 1 ]; then sg docker -c "$(printf '%q ' "$@")"; else "$@"; fi; }

docker_on_mac() {
  if ! has docker && [ ! -d /Applications/Docker.app ]; then
    die "Docker Desktop is needed first. It is a normal Mac app:
  1. Download it from https://www.docker.com/products/docker-desktop/ and move it to Applications.
  2. Open it once, and wait until it says that it is running.
  3. Run this command again."
  fi
  has docker || PATH="$PATH:/Applications/Docker.app/Contents/Resources/bin"
  docker info >/dev/null 2>&1 || die "Docker is installed but not running. Open the Docker app, wait until it says that it is running, and run this again."
}

docker_on_linux() {
  if ! has docker; then
    say "Docker is not installed yet"
    echo "comfy-on-tap runs inside Docker. This can install it now with Docker's own script (https://get.docker.com)."
    echo "That adds Docker's package source to this computer and needs administrator rights."
    yes_no "Install Docker?" || die "install Docker first (https://docs.docker.com/engine/install/), then run this again."
    curl -fsSL https://get.docker.com -o "$tmp/get-docker.sh" || die "could not download Docker's script. Is there an internet connection?"
    if ! as_root sh "$tmp/get-docker.sh"; then
      echo; echo "That did not work. Trying once more in 20 seconds, in case it was a passing problem."
      sleep 20
      as_root sh "$tmp/get-docker.sh" || die "Docker's script did not finish. The reason is above.
  If it says \"Failed to fetch\" or \"is no longer signed\", it names a package source on this computer that does not work right
  now, often one that another program added. Try again later, or switch that source off.
  You can also install Docker by hand: https://docs.docker.com/engine/install/"
    fi
  fi
  docker info >/dev/null 2>&1 && return
  if ! as_root docker info >/dev/null 2>&1; then
    has systemctl && as_root systemctl enable --now docker >/dev/null 2>&1 || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do as_root docker info >/dev/null 2>&1 && break; sleep 1; done
    as_root docker info >/dev/null 2>&1 || die "Docker is installed but does not start. Try: sudo systemctl status docker"
  fi
  docker info >/dev/null 2>&1 && return
  me="$(id -un)"
  if ! id -nG "$me" | tr ' ' '\n' | grep -qx docker; then
    say "Your user may not use Docker yet"
    echo "Adding $me to the group \"docker\" allows it. Users in that group can control this whole computer."
    yes_no "Add $me to that group?" || die "comfy-on-tap needs a user that can use Docker."
    as_root usermod -aG docker "$me"
  fi
  has sg || die "log out and in again, so that your user may use Docker, and then run this again."
  use_sg=1
  with_docker docker info >/dev/null 2>&1 || die "log out and in again, so that your user may use Docker, and then run this again."
}

choose_address() {
  bind="${COMFY_ON_TAP_BIND:-}"
  [ -z "$bind" ] || return 0
  bind=127.0.0.1
  local ip; ip="$(lan_ip)"
  private_ip "${ip:-none}" || { echo "This computer has no private network address, so the pages open only on itself."; return 0; }
  say "Who may open the pages?"
  echo "  1  Only this computer (safest)"
  echo "  2  Every device in your home network, at $ip"
  echo "ComfyUI has no login. On a rented server (VPS), or in a network you share with strangers, choose 1."
  ask "Your choice [1]:" 1
  case "$answer" in 1) ;; 2) bind="$ip";; *) echo "I did not understand \"$answer\", so it is 1.";; esac
}

main() {
  case "$(uname -s)" in Linux) os=linux;; Darwin) os=mac;; *) die "this works on Linux and on a Mac. On Windows, run it inside WSL (Ubuntu).";; esac
  case "$(uname -m)" in x86_64|amd64|aarch64|arm64) ;; *) die "this kind of processor ($(uname -m)) is not supported.";; esac
  has curl && has tar || die "curl and tar are needed."
  umask 022                                   # the containers have to be able to read the files
  tmp="$(mktemp -d)"; trap 'rm -rf "${tmp:?}"' EXIT
  dir="${COMFY_ON_TAP_DIR:-$HOME/comfy-on-tap}"

  say "comfy-on-tap: ComfyUI here, a GPU only when you need one"
  echo "Folder: $dir"
  new=1
  if [ -e "$dir" ] && [ -n "$(ls -A "$dir" 2>/dev/null)" ]; then
    grep -qs '^name: comfy-on-tap$' "$dir/docker-compose.yml" || die "$dir exists already and is something else. Choose another folder: curl ... | COMFY_ON_TAP_DIR=~/other-folder bash"
    [ ! -f "$dir/config.env" ] || new=0
  fi

  if [ "$os" = mac ]; then docker_on_mac; else docker_on_linux; fi
  with_docker docker compose version >/dev/null 2>&1 || die "Docker is here, but its \"compose\" part is missing: https://docs.docker.com/compose/install/linux/"

  if [ "$new" = 1 ]; then
    choose_address
    for port in 8188 8190; do
      ! in_use "$bind" "$port" || die "something else on this computer already uses port $port$([ $port = 8188 ] && echo " (another ComfyUI?)"). Stop it first, then run this again."
    done
    free="$(df -Pk "$(dirname "$dir")" | awk 'NR==2 {print int($4/1048576)}')"
    [ "${free:-99}" -ge 15 ] || yes_no "Only $free GB of disk space is free; about 15 GB is needed. Try anyway?" || die "make some room first."
  else
    data="$(sed -n 's/^DATA_ROOT=//p' "$dir/config.env")"
    case "$data" in /*) ;; *) data="$dir/$data";; esac
    phase="$(sed -n 's/^ *"phase": "\([a-z]*\)".*/\1/p' "$data/controller/state/state.json" 2>/dev/null | head -1)"
    [ "${phase:-off}" = off ] || die "a GPU is on. Turn it off in the control panel first, then update."
  fi

  say "$([ "$new" = 1 ] && echo Downloading || echo Updating)"
  if [ -d "$dir/.git" ]; then
    has git || die "$dir was made with git, but git is not installed."
    git -C "$dir" pull --ff-only || die "could not update $dir with git. See the message above."
  else
    curl -fsSL "$TARBALL" -o "$tmp/code.tar.gz" || die "could not download comfy-on-tap from GitHub. Is there an internet connection?"
    mkdir "$tmp/code"
    tar -xzf "$tmp/code.tar.gz" -C "$tmp/code" --strip-components=1
    [ -f "$tmp/code/setup.sh" ] && [ -f "$tmp/code/docker-compose.yml" ] || die "the download is not complete. Try again."
    chmod -R u+rwX,go+rX "$tmp/code"           # root's tar keeps the modes of the download; the containers must be able to read it
    mkdir -p "$dir"
    cp -R "$tmp/code/." "$dir/"
  fi

  say "Setting up (the first time takes 5 to 15 minutes)"
  cd "$dir"
  if [ "$new" = 1 ]; then
    export COMFY_ON_TAP_BIND="$bind" COMFY_ON_TAP_NAME="${COMFY_ON_TAP_NAME:-$([ "$bind" = 127.0.0.1 ] && echo localhost || echo "$bind")}"
  fi
  with_docker ./setup.sh </dev/null || die "the setup did not finish. The reason is above. Running this again is safe. Help: $REPO/issues"

  panel="$(sed -n 's/^CONTROLLER_PUBLIC_URL=//p' config.env)"
  say "Done. Next: open $panel"
  case "$panel" in https:*)
    echo "Your browser will warn you, once for each of the two pages. That is expected: the connection is encrypted, but only"
    echo "your own server vouches for its certificate. To go on:"
    echo "  Firefox         Advanced > Accept the Risk and Continue"
    echo "  Chrome, Edge    Advanced > Proceed"
    echo "  Safari          Show Details > visit this website"
    echo;;
  esac
  if [ "$(sed -n 's/^BIND_IP=//p' config.env)" = 127.0.0.1 ] && [ -n "${SSH_CONNECTION:-}" ]; then
    echo "The pages open only on the server itself. To reach them from your own computer, run this there and leave it open:"
    echo
    echo "  ssh -L 8190:localhost:8190 -L 8188:localhost:8188 $(id -un)@$(echo "$SSH_CONNECTION" | awk '{print $3}')"
    echo
    echo "Then open $panel in your browser there. The connection is encrypted."
  elif [ "$os" = mac ] && [ "$new" = 1 ] && tty_ok; then
    open "$panel" || true
  fi
  if [ "$os" = mac ]; then
    printf '\n\033[1mImportant on a Mac:\033[0m while it sleeps, nothing can turn your GPU off, and it keeps costing money.\n'
    echo "Turn the GPU off before you close the lid, or let a computer that is always on do this job."
  fi
  [ "$use_sg" = 0 ] || echo "To use docker yourself, log out and in again first."
}

main "$@"          # at the very end: a download that breaks off half-way does nothing
