#!/usr/bin/env bash
# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
# Installs or updates comfy-on-tap on this server. Safe to run again: it keeps your settings, key and password.
#
#   ./setup.sh             first run: asks for an address and your CloudRift API key; then builds and starts
#   ./setup.sh prepare     the same, but stops before building and starting the containers
set -euo pipefail
cd "$(dirname "$0")"
die() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "run this as a normal user that can use docker, not as root"
if [ "${1:-}" != prepare ]; then
  docker compose version >/dev/null 2>&1 || die "Docker with the compose plugin is needed: https://docs.docker.com/engine/install/"
  docker info >/dev/null 2>&1 || die "this user cannot use docker (is it running? is the user in the docker group?)"
fi

if [ ! -f config.env ]; then
  ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  read -r -p "Address to listen on [${ip:-127.0.0.1}]: " answer || die "the first setup asks a few questions: run it in a terminal"
  ip="${answer:-${ip:-127.0.0.1}}"
  case "$ip" in *[!0-9.]*|'') die "that is not an IPv4 address: $ip";; esac
  read -r -p "Host name or address you will type in the browser [$ip]: " answer || die "the first setup asks a few questions: run it in a terminal"
  name="${answer:-$ip}"
  case "$name" in *[!A-Za-z0-9.-]*) die "that is not a host name: $name";; esac
  tz="$(cat /etc/timezone 2>/dev/null || echo Etc/UTC)"
  sed -e "s|^BIND_IP=.*|BIND_IP=$ip|" \
      -e "s|^COMFY_PUBLIC_URL=.*|COMFY_PUBLIC_URL=http://$name:8188|" \
      -e "s|^CONTROLLER_PUBLIC_URL=.*|CONTROLLER_PUBLIC_URL=http://$name:8190|" \
      -e "s|^PUID=.*|PUID=$(id -u)|" -e "s|^PGID=.*|PGID=$(id -g)|" -e "s|^TZ=.*|TZ=$tz|" \
      config.env.example > config.env
  echo "wrote config.env"
fi
ln -sfn config.env .env            # docker compose reads .env for the \${...} values in docker-compose.yml

data="$(sed -n 's/^DATA_ROOT=//p' config.env)"
[ -n "$data" ] || die "DATA_ROOT is empty in config.env"
mkdir -p "$data"/controller/{state,logs} "$data"/comfy/{custom_nodes,user,input,models} "$data"/output
mkdir -p "$data"/controller/{secrets,ssh}
chmod 700 "$data"/controller/{secrets,ssh}

key="$data/controller/secrets/cloudrift_api_key"
if [ ! -s "$key" ]; then
  read -r -s -p "CloudRift API key (not shown; Enter to add it later): " answer || echo "no answer (not in a terminal?); put the key in $key later"; echo
  if [ -n "$answer" ]; then (umask 077; printf '%s\n' "$answer" > "$key"); echo "saved to $key"; fi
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
echo "Password:       in $pw"
if [ -z "$running" ]; then
  echo
  echo "ComfyUI still needs a few minutes for its first start, and its page does not open until then."
  echo "To watch it:    docker compose logs -f comfy     (Ctrl+C stops watching, not ComfyUI)"
fi
