#!/usr/bin/env bash
# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
# Installs or updates comfy-on-tap on this server. Safe to run again: it keeps your settings, key and password.
#
#   ./setup.sh             first run: asks for an address; then builds and starts
#   ./setup.sh prepare     the same, but stops before building and starting the containers
#
# install.sh answers the two questions with COMFY_ON_TAP_BIND and COMFY_ON_TAP_NAME.
set -euo pipefail
cd "$(dirname "$0")"
die() { echo "ERROR: $*" >&2; exit 1; }

# The containers never run as root. On a server that has only root, they use user number 1000.
uid="$(id -u)"; gid="$(id -g)"
[ "$uid" -ne 0 ] || { uid=1000; gid=1000; }
private_ip() { case "$1" in 10.*|127.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*) true;; *) false;; esac; }
timezone() {
  cat /etc/timezone 2>/dev/null && return
  local link; link="$(readlink /etc/localtime 2>/dev/null || true)"
  case "$link" in */zoneinfo/*) echo "${link##*/zoneinfo/}";; *) echo Etc/UTC;; esac
}
if [ "${1:-}" != prepare ]; then
  docker compose version >/dev/null 2>&1 || die "Docker with the compose plugin is needed: https://docs.docker.com/engine/install/"
  docker info >/dev/null 2>&1 || die "this user cannot use docker (is it running? is the user in the docker group?)"
fi

if [ ! -f config.env ]; then
  answer="${COMFY_ON_TAP_BIND:-}"
  if [ -z "$answer" ]; then
    ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
    private_ip "${ip:-none}" || ip=127.0.0.1            # never suggest an address that is open to the internet
    read -r -p "Address to listen on [$ip]: " answer || die "the first setup asks a few questions: run it in a terminal"
  fi
  ip="${answer:-$ip}"
  case "$ip" in *[!0-9.]*|'') die "that is not an IPv4 address: $ip";; esac
  private_ip "$ip" || echo "WARNING: $ip is open to the internet, and ComfyUI has no login. See Security in README.md."
  answer="${COMFY_ON_TAP_NAME:-}"
  [ -n "$answer" ] || read -r -p "Host name or address you will type in the browser [$ip]: " answer || die "the first setup asks a few questions: run it in a terminal"
  name="${answer:-$ip}"
  case "$name" in *[!A-Za-z0-9.-]*) die "that is not a host name: $name";; esac
  tz="$(timezone)"
  sed -e "s|^BIND_IP=.*|BIND_IP=$ip|" \
      -e "s|^COMFY_PUBLIC_URL=.*|COMFY_PUBLIC_URL=http://$name:8188|" \
      -e "s|^CONTROLLER_PUBLIC_URL=.*|CONTROLLER_PUBLIC_URL=http://$name:8190|" \
      -e "s|^PUID=.*|PUID=$uid|" -e "s|^PGID=.*|PGID=$gid|" -e "s|^TZ=.*|TZ=$tz|" \
      config.env.example > config.env
  echo "wrote config.env"
fi
ln -sfn config.env .env            # docker compose reads .env for the \${...} values in docker-compose.yml

data="$(sed -n 's/^DATA_ROOT=//p' config.env)"
[ -n "$data" ] || die "DATA_ROOT is empty in config.env"
mkdir -p "$data"/controller/{state,logs} "$data"/comfy/{custom_nodes,user,input,models} "$data"/output
mkdir -p "$data"/controller/{secrets,ssh}
chmod 700 "$data"/controller/{secrets,ssh}
if [ "$(id -u)" -eq 0 ]; then       # made by root just now, used by the containers' user
  owner="$(sed -n 's/^PUID=//p' config.env):$(sed -n 's/^PGID=//p' config.env)"
  chown "$owner" "$data"/controller "$data"/controller/{state,logs,secrets,ssh} "$data"/comfy "$data"/comfy/{custom_nodes,user,input,models} "$data"/output
fi

[ "${1:-}" != prepare ] || { echo "prepared; run ./setup.sh to build and start"; exit 0; }

running="$(docker compose ps -q)"
[ -n "$running" ] || echo "Building and starting. The first time this downloads a lot, so give it several minutes; it may pause on one line for a while."
docker compose up -d --build --remove-orphans
# The code is mounted into the containers, so an update needs a restart; a first install does not.
[ -z "$running" ] || docker compose restart
pw="$data/controller/secrets/panel_password"
for _ in $(seq 30); do [ -s "$pw" ] && break; sleep 1; done
echo
echo "ComfyUI:        $(sed -n 's/^COMFY_PUBLIC_URL=//p' config.env)"
echo "Control panel:  $(sed -n 's/^CONTROLLER_PUBLIC_URL=//p' config.env)"
case "$(cat "$pw" 2>/dev/null)" in
  Gustav|Gustaf) echo "Password:       see https://github.com/thebattlewithin/comfy-on-tap#install. Open the control panel now and choose your own." ;;
  *) echo "Password:       in $pw" ;;
esac
if [ -z "$running" ]; then
  echo
  echo "ComfyUI still needs a few minutes for its first start, and its page does not open until then."
  echo "To watch it:    docker compose logs -f comfy     (Ctrl+C stops watching, not ComfyUI)"
fi
