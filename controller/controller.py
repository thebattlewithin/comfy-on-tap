#!/usr/bin/env python3
# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""comfy-on-tap controller: the rented GPU side of an always-on ComfyUI server.

It runs in its own container next to the ComfyUI container and
  * rents a GPU worker on demand (POST /api/on) and terminates it (POST /api/off),
  * sets the worker up over SSH (worker/bootstrap.sh) and holds an SSH tunnel to the worker's ComfyUI,
    which the ComfyUI container's bridge reaches at http://controller:8189,
  * checks the account balance every minute: warns below BALANCE_WARN and terminates the worker before
    the balance can fall below BALANCE_FLOOR,
  * terminates the worker after IDLE_MINUTES with an empty queue, after a failed setup, and (optionally)
    after MAX_SESSION_HOURS; terminates any other instance carrying its tag (an orphan),
  * downloads models onto the worker on request (from workflow templates or from the bridge on Run),
  * serves a control panel and JSON API on :8190, behind a password (secrets/panel_password).

The company that rents out the GPU is behind providers/ (see providers/__init__.py).

Standard library only. Money is kept in cents.
"""
import collections
import concurrent.futures
import datetime
import hashlib
import hmac
import http.cookies
import http.server
import json
import os
import pathlib
import queue
import re
import secrets
import shlex
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

import providers
from providers import ApiKeyRefused, ProviderError


# ============================================================================= configuration
def _env(name, default=""):
    v = os.environ.get(name, default).strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


def _num(name, default):
    try:
        return float(_env(name, str(default)) or default)
    except ValueError:
        return float(default)


def _list(name, default=""):
    return [x.strip() for x in _env(name, default).split(",") if x.strip()]


def _bool(name, default="0"):
    return _env(name, default).lower() in ("1", "true", "yes", "on")


DATA = pathlib.Path(_env("DATA_DIR", "/data"))
STATE_FILE = DATA / "state" / "state.json"     # shared read-only with the ComfyUI container (bridge)
SECRETS = DATA / "secrets"
SSH_DIR = DATA / "ssh"
SSH_KEY = SSH_DIR / "id_ed25519"
KNOWN_HOSTS = SSH_DIR / "known_hosts"
LOG_FILE = DATA / "logs" / "controller.log"
APP = pathlib.Path(__file__).resolve().parent
WORKER_FILES = pathlib.Path(_env("WORKER_FILES", "/app/worker"))
SERVER_NODES = pathlib.Path(_env("SERVER_CUSTOM_NODES", "/comfy/custom_nodes"))
COMFY_URL = _env("COMFY_URL", "http://comfy:8188").rstrip("/")

TAG = "comfy-on-tap"
TUNNEL_PORT = 8189            # the worker's ComfyUI, on this container (docker network only)
REMOTE_PORT = 8188            # ComfyUI on the worker, bound to its 127.0.0.1
REMOTE_DIR = "comfy-worker"   # ~/comfy-worker on the worker
OWN_NODES = {"comfy-on-tap-bridge", "comfy-on-tap"}

C = {
    "gpu_match": _env("GPU_MATCH", "RTX PRO 6000"),
    "allow_maxq": _bool("ALLOW_MAXQ"),
    "gpu_count": int(_num("GPU_COUNT", 1)),
    "instance_types": _list("INSTANCE_TYPES"),
    "max_price": _num("MAX_PRICE_PER_HOUR", 2.50) * 100,
    "datacenters": _list("DATACENTERS"),
    "floor": _num("BALANCE_FLOOR", 5.00) * 100,
    "warn": _num("BALANCE_WARN", 7.50) * 100,
    "start_min_minutes": _num("START_MIN_MINUTES", 20),
    "poll": max(30.0, _num("BALANCE_POLL_SECONDS", 60)),
    "idle_minutes": _num("IDLE_MINUTES", 30),
    "failure_grace": _num("FAILURE_GRACE_MINUTES", 10),
    "min_speed": _num("MIN_DOWNLOAD_MBS", 1.0),
    "slow_days": _num("SLOW_PLACE_DAYS", 14),
    "ssh_timeout": _num("SSH_TIMEOUT_MINUTES", 10),
    "rent_retries": int(_num("RENT_RETRIES", 1)),
    "worker_ssh_keys": _list("WORKER_SSH_KEYS", ""),
    "bad_node_hours": _num("BAD_NODE_HOURS", 24),
    "failed_clear_sessions": max(1, int(_num("FAILED_CLEAR_SESSIONS", 3))),
    "max_hours": _num("MAX_SESSION_HOURS", 0),
    "comfy_ref": _env("COMFY_REF", "v0.46.3"),
    "torch_index": _env("TORCH_INDEX", "cu130"),
    "worker_args": _env("WORKER_EXTRA_ARGS", ""),
    "default_preload": _list("DEFAULT_PRELOAD"),
    "model_hosts": _list("MODEL_HOSTS", "huggingface.co,civitai.com"),
    "ntfy": _env("NTFY_URL"),
    "allowed_hosts": ({h.lower() for h in _list("ALLOWED_HOSTS") + [_env("BIND_IP")] if h}
                      | {urllib.parse.urlparse(_env(k)).hostname or "localhost"
                         for k in ("COMFY_PUBLIC_URL", "CONTROLLER_PUBLIC_URL")}
                      | {"localhost", "127.0.0.1", "controller"}),
    "comfy_public_url": _env("COMFY_PUBLIC_URL", "http://localhost:8188"),
    "https": _bool("HTTPS"),
    "login_days": max(1.0, _num("LOGIN_DAYS", 30)),
    "terminate_all_low": _bool("TERMINATE_ALL_ON_LOW_BALANCE"),
}

# Settings that can also be changed on the settings page: (lowest, highest) as people enter them, and how many of C's units
# one of those is. What is saved there is used instead of config.env, like the low-balance cutoff.
LIMITS = {"max_price": (0.05, 100.0, 100), "max_hours": (0.0, 168.0, 1)}
CONFIGURED = {k: C[k] for k in LIMITS}         # what config.env says

SAFE_DIR = re.compile(r"^[A-Za-z0-9_\-]+(/[A-Za-z0-9_\-]+)*$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9_\-.+()\[\]]+$")     # no spaces: bootstrap.sh's list is whitespace-separated


def money(cents):
    return "?" if cents is None else f"${cents / 100:.2f}"


# Creator mode hides the balance, for a stream or a tutorial. The pages hide the figures they show themselves; the sentences
# written here (alerts, log, answers) lose every amount when they are about the balance.
HIDDEN = "$*****.**"


def veil(text):
    if not isinstance(text, str) or not STATE.get("creator_mode") or not re.search(r"balance|\bleft\b", text, re.I):
        return text
    return re.sub(r"in about \d+ min", "soon", re.sub(r"-?\$-?\d[\d,]*(\.\d+)?", lambda m: HIDDEN, text))


def veil_alert(a):
    """Title and text belong together: one can name the balance and the other the amount."""
    title, _, text = veil(f"{a['title']}\n{a.get('text') or ''}").partition("\n")
    return {**a, "title": title, "text": text}


# ============================================================================= logging
LOG = collections.deque(maxlen=4000)
_log_lock = threading.Lock()


def log(msg, src="ctl"):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} [{src}] {msg}"
    with _log_lock:
        LOG.append(line)
        print(line, flush=True)
        try:
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > 20_000_000:
                LOG_FILE.replace(LOG_FILE.with_name("controller.log.1"))
            with open(LOG_FILE, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass


def load_log_history():
    try:
        lines = LOG_FILE.read_text(errors="replace").splitlines()[-1500:]
        LOG.extend(lines)
    except OSError:
        pass


PROVIDER = providers.load(_env("PROVIDER") or "cloudrift", secrets=SECRETS, env=_env, log=lambda msg: log(msg))


# ============================================================================= state
_state_lock = threading.RLock()
STATE = {}
DEFAULT_STATE = {"gpu_choice": "cheapest", "phase": "off", "detail": "", "alerts": [], "idle_minutes": C["idle_minutes"],
                 "idle_action": "terminate", "local_port": TUNNEL_PORT}
INSTANCE_KEYS = ("instance_id", "instance_type", "cost_per_hour_cents", "rented_at", "host", "ssh_port",
                 "user", "setup_done", "ready_at", "failure_at", "datacenter", "terminate_requested_at",
                 "stop_reason", "last_activity", "hold_until", "node_id", "pending_at_start", "gpu_brand", "boot_disk",
                 "vram_gib", "speed_checked", "slow_note")


def _write_state():
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(STATE, indent=1))
    os.chmod(tmp, 0o644)
    tmp.replace(STATE_FILE)


def init_state():
    global STATE
    try:
        STATE = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        STATE = {}
    for k, v in DEFAULT_STATE.items():
        STATE.setdefault(k, v)
    apply_limits()
    _write_state()


def apply_limits():
    saved = STATE.get("limits") or {}
    for k in LIMITS:
        C[k] = float(saved.get(k, CONFIGURED[k]))


def st_get(key, default=None):
    with _state_lock:
        return STATE.get(key, default)


def snapshot():
    with _state_lock:
        return json.loads(json.dumps(STATE))


def set_state(**kw):
    with _state_lock:
        STATE.update(kw)
        _write_state()
        return dict(STATE)


def clear_instance(**kw):
    with _state_lock:
        for k in INSTANCE_KEYS:
            STATE.pop(k, None)
        STATE.update(kw)
        _write_state()


def alert(level, title, text=""):
    a = {"id": uuid.uuid4().hex[:12], "ts": time.time(), "level": level, "title": title, "text": text}
    with _state_lock:
        STATE["alerts"] = (STATE.get("alerts") or [])[-59:] + [a]
        _write_state()
    log(f"ALERT {level.upper()}: {title}{' - ' + text if text else ''}")
    if C["ntfy"]:
        threading.Thread(target=_ntfy, args=(level, title, text), daemon=True).start()


def _ntfy(level, title, text):
    try:
        prio = {"error": "urgent", "warn": "high"}.get(level, "default")
        req = urllib.request.Request(C["ntfy"], data=(text or title).encode(), method="POST",
                                     headers={"Title": title.encode("ascii", "replace").decode(), "Priority": prio,
                                              "Tags": "rotating_light" if level == "error" else "computer"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        log(f"ntfy failed: {e}")


# ============================================================================= runtime (not persisted)
class RT:
    op = threading.Lock()             # serialises on/off/provision start
    provision_thread = None
    cancel = threading.Event()
    proc = None                       # long-running subprocess of the provision thread
    balance = None                    # cents, as reported
    pending = 0.0
    holds = {}                # instance id -> cents the provider has set aside for it
    balance_at = 0.0                  # when the balance was last read
    balance_due = 0.0                 # when to read it again
    balance_err = None
    balance_err_since = None
    inst = None                       # our machine, as last read (providers.Machine)
    inst_at = 0.0                     # when `inst` was read: usage since then is added to the estimate
    inst_due = 0.0                    # when to read it again
    worker = None                     # /system_stats from the worker
    queue_info = None
    worker_at = 0.0
    worker_err = None
    worker_ok_at = 0.0
    others = []                       # other active instances on the account
    orphans_at = 0.0
    orphan_seen = {}
    warned = set()                    # one-shot warnings currently raised
    downloads = collections.OrderedDict()
    dl_queue = queue.Queue()
    busy_tasks = set()                # names of controller tasks that count as activity
    offers = None
    offers_at = 0.0
    disks = []                        # saved disks of our terminated workers (see saved_disks)
    offers_err = None
    master_started = 0.0
    templates = None
    templates_at = 0.0
    setup_bytes = None                # what the worker's setup has put on its disk so far, as it last reported
    setup_seen = 0.0                  # when it last reported that
    setup_hist = collections.deque(maxlen=60)      # (when, bytes) of those reports: ten minutes
    need = None                       # the models of the workflow that was last open in a GPU menu (workflow_need)
    sizes = {}                        # model URL -> bytes
    start_need = None                 # `need` when the current start began
    start_args = ([], [])             # what to download during the current start, for a switch to another GPU
    switching = None                  # a token while a switch waits for the old machine to end


class Cancelled(Exception):
    pass


class Unreachable(Exception):
    """The rented VM never answered on SSH, or landed on a node known to be broken."""


class NoWorker(Exception):
    """Starting failed and no instance is left running (nothing to terminate)."""


class KeyRefused(Exception):
    """SSH answered but never accepted the key. Not a node fault, and renting again with the same request would
    fail the same way."""


class SlowPlace(Exception):
    """Downloads crawl on the rented machine, and a better place is free."""


class NodeFault(Exception):
    """The rental landed on a node marked bad recently."""


# ============================================================================= node memory
def mark_node(node_id, what, variant=None, dc=None, reason=None):
    if not node_id:
        return
    with _state_lock:
        marks = STATE.setdefault("node_marks", {})
        marks[node_id] = {"mark": what, "ts": time.time(), "type": variant, "dc": dc, "reason": reason}
        _write_state()
    log(f"node {node_id[:8]} marked {what}" + (f" ({reason})" if reason else ""))


def node_bad_mark(node_id):
    m = (st_get("node_marks") or {}).get(node_id or "")
    return m if m and m["mark"] == "bad" and time.time() - m["ts"] < C["bad_node_hours"] * 3600 else None


def preferred_nodes(variant, dc):
    """Node ids to ask for before 'any node': nodes of this type in this datacenter where a worker came up before,
    newest first. Providers may not let renters list nodes, so these come only from the controller's own successes."""
    marks = st_get("node_marks") or {}
    good = sorted((n for n, m in marks.items() if m["mark"] == "good" and m.get("type") in (None, variant)
                   and m.get("dc") in (None, dc)), key=lambda n: -marks[n]["ts"])
    return [n for n in good if not node_bad_mark(n)]


def check_cancel():
    if RT.cancel.is_set():
        raise Cancelled()


def sleep_or_cancel(seconds):
    if RT.cancel.wait(seconds):
        raise Cancelled()


# ============================================================================= what can be rented
def failure_key(variant, dc):
    return f"{variant}|{dc}"


def recent_failure(variant, dc):
    """The 'failed' tag of a GPU type and location: set when a rental there failed, cleared after
    FAILED_CLEAR_SESSIONS good sessions there (a worker that came up), not by time."""
    f = (st_get("failures") or {}).get(failure_key(variant, dc))
    if not f:
        return None
    return {**f, "good": f.get("good", 0), "good_needed": max(0, C["failed_clear_sessions"] - f.get("good", 0))}


def record_failure(variant, dc, reason):
    with _state_lock:
        fs = STATE.setdefault("failures", {})
        old = fs.get(failure_key(variant, dc)) or {}
        fs[failure_key(variant, dc)] = {"ts": time.time(), "count": old.get("count", 0) + 1, "reason": reason[:200],
                                        "good": 0}
        _write_state()


def record_good_session(variant, dc):
    """A worker came up at this place: counts toward clearing its 'failed' tag."""
    key = failure_key(variant, dc)
    with _state_lock:
        fs = STATE.get("failures") or {}
        f = fs.get(key)
        if not f:
            return
        f["good"] = f.get("good", 0) + 1
        cleared = f["good"] >= C["failed_clear_sessions"]
        if cleared:
            fs.pop(key, None)
        _write_state()
    log(f"{key}: good session {f['good']} of {C['failed_clear_sessions']} since it failed"
        + ("; 'failed' tag cleared" if cleared else ""))
    RT.offers_at = 0          # show the change in the dropdown soon


# How fast setting up went at each datacenter. Distance says little about that: on 2026-12-13 a machine in Taiwan got
# 13-130 kB/s from PyPI and 3-7 MB/s from everywhere else, and was still installing after 39 minutes.
def place_memory(dc):
    m = (st_get("places") or {}).get(dc)
    if not m or time.time() - m["ts"] > C["slow_days"] * 86400:
        return {"slow": False, "ready_min": None}
    return {"slow": bool(m.get("slow")), "ready_min": m.get("ready_min")}


def remember_place(dc, **kw):
    if not dc:
        return
    with _state_lock:
        STATE.setdefault("places", {}).setdefault(dc, {}).update(kw, ts=time.time())
        _write_state()
    RT.offers_at = 0


def place_name(dc):
    return PROVIDER.place(dc) if dc else None


OLD_GPU = re.compile(r"\b(V100|P100|P40|P4)\b", re.I)      # no bfloat16, which most image and video models since FLUX are made for


def usable_gib(vram_gib):
    return 0.97 * vram_gib                   # the driver keeps some: a "32 GB" RTX 5090 has 31.4


def spill_gib(o, need):
    """How many GiB of the workflow's hardest step do not fit in the GPU's memory. ComfyUI keeps those in the machine's normal
    memory and moves them back and forth all the time, which is slow. 0 = it fits; None = not known."""
    if not need or not need["peak_gib"] or not o.get("vram_gib"):
        return None
    return round(max(0.0, need["peak_gib"] - usable_gib(o["vram_gib"])), 1)


def fit(o, need):
    """Does the workflow suit this machine? 'no': its models do not fit on the disk. 'tight': part of a model would spill
    into normal memory (spill_gib). 'all': everything fits in the GPU's memory together, so nothing is reloaded between steps
    or runs. Otherwise None: each step fits by itself. An estimate from file sizes (memory_need)."""
    if not need:
        return None
    if not o.get("disk_id") and o.get("disk_gb") and need["bytes"] / 1e9 + 40 > o["disk_gb"]:      # 40: system, ComfyUI, results
        return "no"
    if spill_gib(o, need) is None:
        return None
    return "tight" if spill_gib(o, need) else "all" if need["all_gib"] <= usable_gib(o["vram_gib"]) else None


def old_for(o, need):
    return bool(need and need["modern"] and OLD_GPU.search(o.get("brand") or ""))


def recommend(offs, need):
    """The cheapest GPU on which no model spills out of the GPU's memory, and, if that is another one, the cheapest that holds
    all models at once. If none is big enough: the one that spills least. Within the price cap."""
    key = lambda o: f"{o['name']}|{o['datacenter']}"
    ranked = [o for o in auto_order([o for o in offs if o.get("cheap_ok")], "cheapest", need) if not o.get("failed")]
    if not need or not need["peak_gib"] or not ranked:
        return None
    best = ranked[0]
    everything = next((o for o in ranked if fit(o, need) == "all" and not o.get("slow") and not old_for(o, need)), None)
    return {"choice": key(best), "spill_gib": spill_gib(best, need), "holds_all": fit(best, need) == "all",
            "all_choice": key(everything) if everything and fit(best, need) != "all" else None}


def auto_order(offs, choice, need):
    """The order in which the Auto choices rent. Also used for the price shown before turning on, so that both agree."""
    types = C["instance_types"] if choice != "cheapest" else []
    return sorted((o for o in offs if fit(o, need) != "no"), key=lambda o: (
        bool(o.get("failed")), spill_gib(o, need) or 0, old_for(o, need), bool(o.get("slow")),
        types.index(o["name"]) if o["name"] in types else len(types), o["cost_per_hour_cents"] or 0))


def current_need():
    n = RT.need
    return n if n and time.time() - n["at"] < 3600 else None


def alternative(st):
    """The cheapest other GPU to switch to from a slow place: somewhere else, with at least as much memory."""
    ok = [o for o in RT.offers or [] if o["datacenter"] != st.get("datacenter") and not o.get("slow") and not o.get("failed")
          and o.get("cheap_ok") and (o["vram_gib"] or 0) >= (st.get("vram_gib") or 0) and fit(o, RT.start_need) in (None, "all")]
    return min(ok, key=lambda o: o["cost_per_hour_cents"] or 0) if ok else None


def all_offers():
    """Every free NVIDIA machine with GPU_COUNT GPUs, one entry per variant and datacenter, cheapest first."""
    out = [{**o, "failed": recent_failure(o["name"], o["datacenter"]), "place": place_name(o["datacenter"]),
            **place_memory(o["datacenter"])} for o in PROVIDER.offers(C["gpu_count"])]
    looks = collections.Counter((o["brand"], o["vram_gib"], o["place"]) for o in out)
    for o in out:                    # two datacenters in one place: say which
        if looks[(o["brand"], o["vram_gib"], o["place"])] > 1 and o["place"] != o["datacenter"]:
            o["place"] += f" ({o['datacenter']})"
    out.sort(key=lambda o: (o["cost_per_hour_cents"] or 0, o["name"], o["datacenter"]))
    return out


AUTO_CHOICES = ("auto", "cheapest")     # auto: cheapest GPU_MATCH machine; cheapest: cheapest of any GPU


def cheap_ok(o):
    return ((o["cost_per_hour_cents"] or 0) <= C["max_price"]
            and (not C["datacenters"] or o["datacenter"] in C["datacenters"]))


def auto_ok(o):
    brand = o["brand"].lower()
    return (C["gpu_match"].lower() in brand and ("max-q" not in brand or C["allow_maxq"])
            and (not C["instance_types"] or o["name"] in C["instance_types"]) and cheap_ok(o))


def candidates(choice=None, strict=False):
    """What to rent, best first. choice: 'variant|datacenter' (or a bare variant) from the dropdown,
    None/'auto' for the cheapest machine matching GPU_MATCH, or 'cheapest' for the cheapest machine of any
    GPU (both under MAX_PRICE_PER_HOUR). The auto modes put places tagged 'failed' last, and leave them out
    when strict (retrying after a failure); a hand-picked place is tried anyway. Before price come also whether the
    workflow's models fit and whether setting up was slow there."""
    offs = all_offers()
    if choice and choice not in AUTO_CHOICES:
        name, _, dc = choice.partition("|")
        return [o for o in offs if o["name"] == name and (not dc or o["datacenter"] == dc)]
    ok = cheap_ok if choice == "cheapest" else auto_ok
    return [o for o in auto_order([o for o in offs if ok(o)], choice or "auto", RT.start_need) if not (strict and o["failed"])]


def offers(refresh=False):
    if refresh or RT.offers is None or time.time() - RT.offers_at > 90:
        try:
            offs = all_offers()
            RT.offers = [public_offer(o) | {"auto_ok": auto_ok(o), "cheap_ok": cheap_ok(o)} for o in offs]
            RT.offers_err = None
            try:
                RT.disks = [public_offer(d) for d in saved_disks(offs)]
            except (ProviderError, AttributeError, KeyError, TypeError) as e:     # never at the cost of the GPU list
                RT.disks = []
                log(f"could not list the saved disks: {e}")
        except ProviderError as e:
            RT.offers, RT.offers_err = [], str(e)
        RT.offers_at = time.time()
    return RT.offers


# A provider may keep the disk of a terminated machine for a while, and a new machine can start from it. A worker's disk
# still has ComfyUI and its models.
WORKER_NAME = "comfy-on-tap-worker"
GPU_CHOICE = re.compile(r"^(disk:[A-Za-z0-9_\-][A-Za-z0-9_.\-]{0,79}|[A-Za-z0-9_.\-]+(\|[A-Za-z0-9_.\-]+)?)\Z")


def disk_unfinished(disk_id, node_id, created_at):
    """Was the last session with this disk ended before its setup was done? Then resuming has to install the rest."""
    for x in reversed(st_get("sessions") or []):
        if x["disk"] == disk_id or (not x["disk"] and x["node"] == node_id and created_at and abs(created_at - x["rented_at"]) < 180):
            return not x["done"]
    return False


def saved_disks(offs):
    """Saved disks of our workers, newest first: the offer (from all_offers) of the machine type a disk is bound to,
    plus disk_id, node_id, saved_at and free. `free` means that a machine of that type is free, not necessarily the one
    with the disk, so renting can still fail."""
    bad, marks, out = st_get("bad_disks") or [], st_get("node_marks") or {}, []
    for d in PROVIDER.saved_disks(WORKER_NAME):
        if d["disk_id"] in bad:
            continue
        name, dc = d["type"], (marks.get(d["node_id"]) or {}).get("dc")
        o = next((o for o in offs if o["name"] == name and dc in (None, o["datacenter"])), None)
        out.append({**(o or {"name": name, "datacenter": dc, "brand": name, "vram_gib": None, "cost_per_hour_cents": None}),
                    "disk_id": d["disk_id"], "node_id": d["node_id"], "free": bool(o), "saved_at": d["saved_at"],
                    "unfinished": disk_unfinished(d["disk_id"], d["node_id"], d.get("created_at"))})
    out.sort(key=lambda d: -d["saved_at"])
    return out


def drop_disk(disk_id):
    """Stops offering a saved disk that turned out to be of no use."""
    if disk_id:
        set_state(bad_disks=((st_get("bad_disks") or []) + [disk_id])[-20:])
        RT.disks = [d for d in RT.disks if d["disk_id"] != disk_id]


def public_offer(o):
    return {k: v for k, v in o.items() if not k.startswith("_")}


def chosen_offer():
    """The offer that ON would rent now (for the price shown before turning on)."""
    choice = st_get("gpu_choice") or "auto"
    offs = RT.offers or []
    if choice.startswith("disk:"):
        return next((d for d in RT.disks if d["disk_id"] == choice[5:] and d["free"]), None)
    if choice not in AUTO_CHOICES:
        name, _, dc = choice.partition("|")
        return next((o for o in offs if o["name"] == name and (not dc or o["datacenter"] == dc)), None)
    flag = "cheap_ok" if choice == "cheapest" else "auto_ok"
    return next(iter(auto_order([o for o in offs if o.get(flag)], choice, current_need())), None)


# ============================================================================= balance
def refresh_balance():
    try:
        a = PROVIDER.account()
        ended = (st_get("last_session") or {}).get("instance_id")           # its hold is released any moment
        RT.balance, RT.pending = float(a.balance), float(a.pending)
        RT.holds = {k: v for k, v in a.holds.items() if not ended or k != ended}
        RT.balance_at = time.time()
        RT.balance_due = RT.balance_at + C["poll"]
        RT.balance_err = None
        RT.balance_err_since = None
    except (ProviderError, TypeError, ValueError) as e:
        RT.balance_err = str(e)
        RT.balance_err_since = RT.balance_err_since or time.time()
        RT.balance_due = time.time() + 20
        log(f"balance check failed: {e}")


def floor_cents():
    """The low-balance cutoff: the one chosen in the panel, or else BALANCE_FLOOR. Never below one cent."""
    v = st_get("floor_cents")
    return max(1.0, float(C["floor"] if v is None else v))


def warn_cents():
    """The early warning keeps its distance to the cutoff (BALANCE_WARN - BALANCE_FLOOR) when the cutoff is changed."""
    return floor_cents() + max(0.0, C["warn"] - C["floor"])


def guard_margin(rate):
    """The GPU is ended this much above the cutoff, so the balance cannot cross it before the next check."""
    return rate * (C["poll"] + 120) / 3600


def set_floor(dollars):
    """Chooses the cutoff. Returns (ok, message)."""
    try:
        cents = round(float(dollars) * 100)
    except (TypeError, ValueError, OverflowError):              # not a number, NaN, infinity
        cents = 0
    if not 1 <= cents <= 10_000_000:
        return False, "The low-balance cutoff must be an amount in dollars, at least 0.01."
    set_state(floor_cents=float(cents))
    RT.warned -= {"balance", "floor"}
    st, eff = snapshot(), effective_balance()
    now_off = (st.get("instance_id") and eff is not None
               and eff - guard_margin(float(st.get("cost_per_hour_cents") or 0)) < cents)
    return True, f"The GPU is turned off before the balance falls below {money(cents)}." + (
        f" About {money(eff)} is left, so it is turned off now." if now_off else "")


def unbilled_cents(st=None):
    """Usage the provider has measured but not yet charged, for our instance."""
    st = st or snapshot()
    inst = RT.inst
    if not st.get("instance_id") or not inst:
        return 0.0
    rate = float(st.get("cost_per_hour_cents") or 0)
    since_read = max(0.0, time.time() - RT.inst_at) if inst.state == "running" else 0.0
    return max(0.0, inst.used_s - inst.billed_s + since_read) / 3600 * rate


def effective_balance(st=None):
    """What is really left: the reported balance, minus charges the provider lists as pending (a
    negative `pending`),
    minus usage of the running worker that is not in `pending` yet. A hold is money set aside for an instance's
    first minutes, so for our own worker the larger of the two counts, not both."""
    if RT.balance is None:
        return None
    st = st or snapshot()
    pend = min(0.0, RT.pending)
    unbilled = unbilled_cents(st)
    if st.get("instance_id"):
        already = max(0.0, float(st.get("pending_at_start") or 0.0) - RT.pending)   # this session's share of pending
        unbilled = max(0.0, unbilled - already)
    own = RT.holds.get(st.get("instance_id"), 0.0) if st.get("instance_id") else 0.0
    return RT.balance + pend - (sum(RT.holds.values()) - own) - max(own, unbilled)


# ============================================================================= SSH
def ensure_ssh_key():
    SSH_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SSH_DIR, 0o700)
    if not SSH_KEY.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "comfy-on-tap-controller",
                        "-f", str(SSH_KEY)], check=True)
        log("generated the worker SSH key")


# Some home routers and firewalls block new SSH connections to an address after a burst of them (seen: about
# 5 SYNs in 2 minutes, lifted after ~2 quiet minutes), which looks like an unreachable VM. So the controller
# opens ONE multiplexed master connection per worker and runs every command, copy and the tunnel inside it,
# and while waiting for a VM to boot it probes with single SYNs.
CM_PATH = str(SSH_DIR / "cm-%C")
MASTER_GAP = 45                      # seconds between new master connections
_master_lock = threading.Lock()


def ssh_opts(mux=True):
    o = ["-i", str(SSH_KEY), "-o", "IdentitiesOnly=yes", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
         # Each worker is a brand-new VM, so its host key is learned on the first connection
         # (trust on first use) and checked strictly after that.
         "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes",
         "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
         "-o", "ConnectTimeout=20", "-o", "LogLevel=ERROR"]
    if mux:
        o += ["-o", "ControlMaster=no", "-o", f"ControlPath={CM_PATH}"]
    return o


def _target(st):
    return ["-p", str(st["ssh_port"]), f"{st['user']}@{st['host']}"]


def master_pid(st):
    try:
        p = subprocess.run(["ssh"] + ssh_opts() + ["-O", "check"] + _target(st), capture_output=True, text=True,
                           timeout=10)
    except subprocess.TimeoutExpired:
        return None
    m = re.search(r"pid=(\d+)", p.stderr + p.stdout)
    return int(m.group(1)) if p.returncode == 0 and m else None


def ensure_master(st, wait=True):
    """Returns the pid of the worker's SSH master connection, starting one if needed (at most one new
    connection per MASTER_GAP seconds). wait=False returns None instead of waiting for the gap."""
    with _master_lock:
        pid = master_pid(st)
        if pid:
            return pid
        gap = MASTER_GAP - (time.time() - RT.master_started)
        if gap > 0:
            if not wait:
                return None
            time.sleep(gap)
        RT.master_started = time.time()
        logf = DATA / "logs" / "ssh-master.log"
        with open(logf, "a") as out:   # not a pipe: the backgrounded master would hold it open
            out.write(f"--- {datetime.datetime.now():%F %T} {st['user']}@{st['host']}:{st['ssh_port']}\n")
            out.flush()
            try:
                p = subprocess.run(["ssh"] + ssh_opts(mux=False) +
                                   ["-o", "ControlMaster=yes", "-o", f"ControlPath={CM_PATH}", "-o", "ControlPersist=yes",
                                    "-o", "GatewayPorts=yes", "-f", "-N"] + _target(st),
                                   stdin=subprocess.DEVNULL, stdout=out, stderr=out, timeout=90)
                rc = p.returncode
            except subprocess.TimeoutExpired:
                rc = "timeout"
        pid = master_pid(st)
        if pid:
            log(f"SSH master connection up (pid {pid})")
        else:
            tail = logf.read_text(errors="replace")[-400:]
            log(f"SSH master connection failed ({rc}): {tail.strip().splitlines()[-1] if tail.strip() else ''}")
            if "REMOTE HOST IDENTIFICATION HAS CHANGED" in tail:
                raise RuntimeError("the worker's SSH host key changed; refusing to connect")
        return pid


def close_master(st):
    if st.get("host") and st.get("ssh_port"):
        subprocess.run(["ssh"] + ssh_opts() + ["-O", "exit"] + _target(st), capture_output=True, timeout=10)


def port_open(host, port):
    """One SYN, no retransmit: the socket is closed before the kernel's 1 s SYN timer fires."""
    import select
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setblocking(False)
    try:
        s.connect_ex((host, int(port)))
        _, w, _ = select.select([], [s], [], 0.9)
        return bool(w) and s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
    except OSError:
        return False
    finally:
        s.close()


def ssh_cmd(st, remote=None, extra=()):
    cmd = ["ssh"] + ssh_opts() + list(extra) + _target(st)
    if remote:
        cmd.append(remote)
    return cmd


def ssh_run(st, remote, input_data=None, timeout=120, check=True):
    ensure_master(st)
    p = subprocess.run(ssh_cmd(st, remote), input=input_data, capture_output=True, timeout=timeout,
                       text=not isinstance(input_data, bytes))
    if check and p.returncode != 0:
        err = p.stderr if isinstance(p.stderr, str) else p.stderr.decode(errors="replace")
        raise RuntimeError(f"remote command failed ({p.returncode}): {remote[:80]}: {err.strip()[-300:]}")
    return p


def scp_put(st, local, remote):
    ensure_master(st)
    cmd = ["scp", "-q"] + ssh_opts() + ["-P", str(st["ssh_port"]), str(local), f"{st['user']}@{st['host']}:{remote}"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError(f"copy of {pathlib.Path(local).name} to the worker failed: {p.stderr.strip()[-300:]}")


def put_text(st, remote_path, text, private=False):
    um = "umask 077; " if private else ""
    ssh_run(st, f"{um}cat > {remote_path}", input_data=text)


def stream(st, remote, src="worker", on_line=None):
    """Runs a remote command, logs its output line by line; raises on failure or cancel."""
    ensure_master(st)
    p = subprocess.Popen(ssh_cmd(st, remote), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, text=True, bufsize=1, errors="replace")
    RT.proc = p
    try:
        for line in p.stdout:
            line = re.sub(r"\x1b\[[0-9;]*m", "", line.rstrip())
            line, beat, rest = line.partition(HEARTBEAT)      # can land at the end of a line that is still being written
            if line:
                log(line, src)
            for part in (line, beat + rest):
                if part and on_line:
                    on_line(part)
        p.wait()
    finally:
        RT.proc = None
    check_cancel()
    if p.returncode != 0:
        raise RuntimeError(f"worker command failed (exit {p.returncode}); see the log")


class Tunnel:
    """The worker's ComfyUI on controller:8189, as a port forward of the worker's SSH master connection."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fwd_pid = None          # master pid that carries the forward
        self.st = None

    def ensure(self, st):
        with self.lock:
            if not (st.get("host") and st.get("ssh_port")):
                return False
            pid = ensure_master(st, wait=False)
            if not pid:
                return False
            if pid == self.fwd_pid:
                return True
            p = subprocess.run(["ssh"] + ssh_opts() + ["-O", "forward", "-L",
                                f"0.0.0.0:{TUNNEL_PORT}:127.0.0.1:{REMOTE_PORT}"] + _target(st),
                               capture_output=True, text=True, timeout=15)
            if p.returncode != 0:
                log(f"tunnel forward failed: {p.stderr.strip()[-200:]}")
                return False
            self.fwd_pid, self.st = pid, dict(st)
            log(f"tunnel up: controller:{TUNNEL_PORT} -> worker 127.0.0.1:{REMOTE_PORT} (master pid {pid})")
            return True

    def ok(self):
        pass

    def stop(self, st=None):
        with self.lock:
            target = st or self.st
            if target:
                try:
                    close_master(target)
                except Exception:
                    pass
            self.fwd_pid = None
            self.st = None


TUNNEL = Tunnel()


def worker_get(path, timeout=8):
    with urllib.request.urlopen(f"http://127.0.0.1:{TUNNEL_PORT}{path}", timeout=timeout) as r:
        return json.loads(r.read())


def poll_worker():
    try:
        RT.worker = worker_get("/system_stats")
        RT.queue_info = worker_get("/queue")
        RT.worker_err = None
        RT.worker_ok_at = time.time()
        TUNNEL.ok()
    except Exception as e:
        RT.worker_err = f"{e.__class__.__name__}: {e}"
    RT.worker_at = time.time()


def worker_busy():
    q = RT.queue_info or {}
    fresh = time.time() - RT.worker_ok_at < 60
    return fresh and bool(q.get("queue_running") or q.get("queue_pending"))


# ============================================================================= templates and models
def http_json(url, timeout=30):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def templates(refresh=False):
    if refresh or RT.templates is None or time.time() - RT.templates_at > 3600:
        idx = http_json(f"{COMFY_URL}/templates/index.json")
        out = []
        for cat in idx:
            if cat.get("type") not in ("image", "video"):
                continue
            for t in cat.get("templates", []):
                if not t.get("openSource") or not t.get("name"):
                    continue
                out.append({"name": t["name"], "title": t.get("title") or t["name"], "category": cat.get("title"),
                            "type": cat.get("type"), "size": t.get("size") or 0, "date": t.get("date"),
                            "tags": t.get("tags") or [], "models": t.get("models") or [],
                            "description": (t.get("description") or "")[:240]})
        RT.templates, RT.templates_at = out, time.time()
    return RT.templates


def extract_models(graph):
    """Model downloads embedded in a workflow: node.properties.models, including inside subgraphs."""
    found = {}

    def walk(g):
        for n in g.get("nodes") or []:
            for m in ((n.get("properties") or {}).get("models") or []):
                if isinstance(m, dict) and m.get("name") and m.get("url") and m.get("directory"):
                    found[(m["directory"], m["name"])] = m["url"]
        for sg in ((g.get("definitions") or {}).get("subgraphs") or []):
            walk(sg)
    walk(graph or {})
    for m in (graph or {}).get("models") or []:          # older top-level form
        if isinstance(m, dict) and m.get("name") and m.get("url") and m.get("directory"):
            found[(m["directory"], m["name"])] = m["url"]
    return [{"directory": d, "name": n, "url": u} for (d, n), u in found.items()]


def template_models(name):
    if not re.match(r"^[A-Za-z0-9_.\-]+$", name):
        raise ValueError(f"bad template name {name!r}")
    return extract_models(http_json(f"{COMFY_URL}/templates/{urllib.parse.quote(name)}.json"))


def validate_models(items):
    ok, bad = [], []
    seen = set()
    for it in items or []:
        try:
            d, n, u = str(it["directory"]).strip("/"), str(it["name"]), str(it["url"])
        except (KeyError, TypeError):
            bad.append({"item": it, "why": "needs directory, name and url"})
            continue
        host = (urllib.parse.urlparse(u).hostname or "").lower()
        why = None
        if not u.startswith("https://"):
            why = "url must be https"
        elif not any(host == h or host.endswith("." + h) for h in C["model_hosts"]):
            why = f"host {host} is not in MODEL_HOSTS"
        elif not SAFE_DIR.match(d) or ".." in d:
            why = "bad directory"
        elif not SAFE_NAME.match(n) or n.startswith("."):
            why = "bad file name"
        if why:
            bad.append({"item": it, "why": why})
        elif (d, n) not in seen:
            seen.add((d, n))
            ok.append({"directory": d, "name": n, "url": u})
    return ok, bad


def models_txt(items):
    return "".join(f"{m['directory']}  {m['url']}  {m['name']}\n" for m in items)


def head_size(url):
    """File size without downloading: Hugging Face puts X-Linked-Size on its redirect."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    for _ in range(5):
        req = urllib.request.Request(url, method="HEAD", headers=hf_headers(url))
        try:
            r = opener.open(req, timeout=20)
            code, hdrs = r.status, r.headers
        except urllib.error.HTTPError as e:
            code, hdrs = e.code, e.headers
        except Exception:
            return None
        size = hdrs.get("X-Linked-Size") or (hdrs.get("Content-Length") if code == 200 else None)
        if size and size.isdigit() and int(size) > 0:
            return int(size)
        loc = hdrs.get("Location")
        if code in (301, 302, 303, 307, 308) and loc:
            url = urllib.parse.urljoin(url, loc)
            continue
        return None
    return None


MODEL_FILE = re.compile(r"^[^\n]{1,200}\.(safetensors|sft|ckpt|pt|pth|gguf|bin|onnx)\Z", re.I)


def unlinked_models(graph, linked):
    """Names of model files the workflow uses without saying where to get them. Muted and bypassed nodes do not count."""
    found = set()

    def walk(g):
        for n in g.get("nodes") or []:
            if n.get("mode") in (2, 4) or "Note" in str(n.get("type")):
                continue
            v = n.get("widgets_values")
            for x in (v.values() if isinstance(v, dict) else v if isinstance(v, list) else []):
                if isinstance(x, str) and MODEL_FILE.match(x):
                    found.add(re.split(r"[/\\]", x)[-1])
        for sg in ((g.get("definitions") or {}).get("subgraphs") or []):
            walk(sg)
    walk(graph)
    return sorted(found - linked)


VIDEO = re.compile(r"video|animate|(?<![a-z])wan|ltx|cosmos|mochi|svd", re.I)


def memory_need(files, graph):
    """GPU memory for a workflow, from the sizes of its files. A model is used at the size of its file, and ComfyUI only has to
    hold together what one step needs: the text encoders, then the main model with its ControlNets. LoRAs are merged into
    the main model. On top comes room to work in: 2 GiB for images (FLUX Fill at 1024x1024 used 1.1 on an A100, 2026-12-13),
    and 8 for video, which is a guess; large sizes, batches and long clips need more."""
    size = collections.defaultdict(list)
    for f in files:
        if f["bytes"]:
            size[f["directory"].split("/")[0]].append(f["bytes"] / 2**30)
    if not size:
        return {"peak_gib": None, "all_gib": None, "room_gib": None, "modern": False}
    main = [x for d in ("diffusion_models", "unet", "checkpoints") for x in size[d]]
    extra = sum(size["controlnet"]) + sum(size["model_patches"])
    texts = sum(size["text_encoders"]) + sum(size["clip"])
    rest = [x for d, xs in size.items() if d != "loras" for x in xs]

    def types(g):
        for n in g.get("nodes") or []:
            if n.get("mode") not in (2, 4):
                yield str(n.get("type"))
        for sg in ((g.get("definitions") or {}).get("subgraphs") or []):
            yield from types(sg)
    room = 8 if any(VIDEO.search(x) for x in list(types(graph)) + [f["name"] for f in files]) else 2
    return {"peak_gib": round(max(max(main, default=0) + extra, texts, max(rest, default=0)) + room, 1),
            "all_gib": round(sum(rest) + room, 1), "room_gib": room,
            "modern": bool(size["diffusion_models"] or size["unet"])}       # SD 1.5 and SDXL come as checkpoints


def workflow_need(graph):
    """What a workflow has to download, and how big that is."""
    items, bad = validate_models(extract_models(graph))
    items = items[:100]
    todo = [m["url"] for m in items if m["url"] not in RT.sizes]
    if todo:
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            for url, size in zip(todo, pool.map(head_size, todo)):
                if size:                                   # otherwise ask again next time
                    RT.sizes[url] = size
        while len(RT.sizes) > 2000:
            RT.sizes.pop(next(iter(RT.sizes)))
    files = [{**m, "bytes": RT.sizes.get(m["url"])} for m in items]
    known = [f for f in files if f["bytes"]]
    big = max(known, key=lambda f: f["bytes"], default=None)
    linked = {f["name"] for f in files}
    return {**memory_need(files, graph), "files": files, "bytes": sum(f["bytes"] for f in known), "unknown": len(files) - len(known),
            "largest": {"name": big["name"], "bytes": big["bytes"]} if big else None,
            "unlinked": (unlinked_models(graph, linked) + [str((b["item"] or {}).get("name"))[:200] for b in bad
                                                           if isinstance(b["item"], dict)])[:20], "at": time.time()}


def secret(name):
    try:
        return (SECRETS / name).read_text().strip()
    except OSError:
        return ""


def save_secret(name, value):
    """Writes a secret so that it is complete and private at every moment; an empty value removes it."""
    f = SECRETS / name
    if not value:
        f.unlink(missing_ok=True)
        return
    tmp = f.with_name(f".{name}.new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(value + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(f)


def hf_headers(url):
    host = urllib.parse.urlparse(url).hostname or ""
    tok = secret("hf_token") if host.endswith("huggingface.co") else secret("civitai_token") if "civitai" in host else ""
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def new_download_job(items, source, bad=()):
    jid = uuid.uuid4().hex[:10]
    job = {"id": jid, "state": "queued", "source": source, "items": items, "rejected": list(bad),
           "created": time.time(), "bytes_total": None, "bytes_done": 0, "done_files": 0, "error": None}
    RT.downloads[jid] = job
    while len(RT.downloads) > 40:
        RT.downloads.popitem(last=False)
    RT.dl_queue.put(jid)
    log(f"download job {jid} ({source}): {len(items)} file(s)")
    return job


def download_loop():
    while True:
        jid = RT.dl_queue.get()
        job = RT.downloads.get(jid)
        if not job:
            continue
        try:
            run_download(job)
        except Exception as e:
            job["state"], job["error"] = "error", str(e)
            log(f"download job {jid} failed: {e}")
        finally:
            RT.busy_tasks.discard("download")
            set_state(last_activity=time.time())


def run_download(job):
    st = snapshot()
    if st.get("phase") != "on":
        raise RuntimeError("the worker is not on")
    job["state"] = "running"
    RT.busy_tasks.add("download")
    items = job["items"]
    paths = [f"{REMOTE_DIR}/ComfyUI/models/{m['directory']}/{m['name']}" for m in items]

    def remote_sizes():
        q = " ".join(shlex.quote(p) for p in paths)
        p = ssh_run(st, f"cd ~ && for f in {q}; do if [ -f \"$f\" ]; then stat -c %s \"$f\"; "
                        f"if [ -f \"$f.aria2\" ]; then echo partial; else echo done; fi; else echo 0; echo none; fi; done",
                    timeout=60, check=False)
        vals = p.stdout.split()
        return [(int(vals[i]), vals[i + 1]) for i in range(0, len(vals) - 1, 2)]

    sizes = [head_size(m["url"]) for m in items]
    job["bytes_total"] = sum(s for s in sizes if s) or None
    state = remote_sizes()
    todo = [m for m, (_, s) in zip(items, state) if s != "done"]
    if not todo:
        job.update(state="done", bytes_done=job["bytes_total"] or 0, done_files=len(items))
        log(f"download job {job['id']}: all files already on the worker")
        return
    name = f"dl-{job['id']}.txt"
    put_text(st, f"{REMOTE_DIR}/{name}", models_txt(todo))
    push_secrets(st)
    remote = (f"cd ~/{REMOTE_DIR} && MODELS_LIST={name} bash bootstrap.sh models 2>&1 | tee -a logs/downloads.log; "
              f"rc=${{PIPESTATUS[0]}}; rm -f {name}; exit $rc")
    ensure_master(st)
    p = subprocess.Popen(ssh_cmd(st, "bash -lc " + shlex.quote(remote)),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                         errors="replace")
    reader = threading.Thread(target=lambda: [log(re.sub(r"\x1b\[[0-9;]*m", "", ln.rstrip()), "worker")
                                              for ln in p.stdout if ln.strip()], daemon=True)
    reader.start()
    while p.poll() is None:
        time.sleep(4)
        try:
            state = remote_sizes()
            job["bytes_done"] = sum(s for s, _ in state)
            job["done_files"] = sum(1 for _, s in state if s == "done")
            set_state(last_activity=time.time())
        except Exception:
            pass
    reader.join(5)
    state = remote_sizes()
    job["bytes_done"] = sum(s for s, _ in state)
    job["done_files"] = sum(1 for _, s in state if s == "done")
    if p.returncode != 0 or job["done_files"] < len(items):
        raise RuntimeError(f"downloads finished with exit {p.returncode}; {job['done_files']}/{len(items)} files complete")
    job["state"] = "done"
    log(f"download job {job['id']} done: {len(items)} file(s), {job['bytes_done'] / 1e9:.1f} GB")


# ============================================================================= worker setup
def push_secrets(st):
    lines = []
    for key, fname in (("HF_TOKEN", "hf_token"), ("CIVITAI_TOKEN", "civitai_token")):
        v = secret(fname)
        if v:
            lines.append(f"{key}={shlex.quote(v)}\n")
    if lines:
        put_text(st, f"~/{REMOTE_DIR}/secrets.env", "".join(lines), private=True)
    else:
        ssh_run(st, f"rm -f ~/{REMOTE_DIR}/secrets.env")          # a saved disk may have old ones


def wipe_secrets(st):
    """The provider may keep the disk after the worker is gone, so take the Hugging Face and Civitai tokens off it."""
    if not st.get("host") or not (secret("hf_token") or secret("civitai_token")):
        return
    try:
        subprocess.run(ssh_cmd(st, f"cd ~/{REMOTE_DIR} && rm -f secrets.env logs/aria2-input.*"), capture_output=True, timeout=8)
    except (subprocess.TimeoutExpired, OSError) as e:
        log(f"could not remove the model site tokens from the worker's disk: {e.__class__.__name__}")


def server_nodes():
    if not SERVER_NODES.is_dir():
        return []
    return sorted(d for d in SERVER_NODES.iterdir()
                  if d.is_dir() and d.name not in OWN_NODES and not d.name.startswith((".", "__"))
                  and any(d.iterdir()))


def push_nodes(st):
    """Copies the server's custom nodes (the exact same code) to the worker's nodes-sync folder."""
    nodes = server_nodes()
    ensure_master(st)
    remote = f"cd ~/{REMOTE_DIR} && rm -rf nodes-sync && mkdir nodes-sync && tar -xzf - -C nodes-sync"
    p = subprocess.Popen(ssh_cmd(st, remote), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)

    def keep(ti):
        parts = pathlib.PurePosixPath(ti.name).parts
        if any(x in (".git", "__pycache__", ".github", "node_modules") for x in parts) or ti.name.endswith(".pyc"):
            return None
        return ti
    try:
        with tarfile.open(fileobj=p.stdin, mode="w|gz") as tar:
            for d in nodes:
                tar.add(str(d), arcname=d.name, filter=keep)
        p.stdin.close()
    except BrokenPipeError:
        pass
    out = p.stdout.read().decode(errors="replace")
    if p.wait() != 0:
        raise RuntimeError(f"copying custom nodes to the worker failed: {out.strip()[-300:]}")
    log(f"custom nodes copied to the worker: {', '.join(d.name for d in nodes) or '(none)'}")


def bootstrap_env():
    env = {"COMFY_REF": C["comfy_ref"], "TORCH_INDEX": C["torch_index"], "EXTRA_ARGS": C["worker_args"]}
    return " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())


# Files of hundreds of MB that stay where they are, from the sites that the setup and the models come from.
SPEED_TESTS = {
    "PyPI": "https://files.pythonhosted.org/packages/5b/29/6b277e63c92d91f9cb4d1a3a554e148983de39d54baa652bb52c798af78e/"
            "nvidia_nccl_cu13-2.32.3-py3-none-manylinux_2_27_x86_64.whl",
    "PyTorch": "https://download.pytorch.org/whl/cu130/torch-2.14.1%2Bcu130-cp312-cp312-manylinux_2_28_x86_64.whl",
    "Hugging Face": "https://huggingface.co/Comfy-Org/z_image_turbo/resolve/main/split_files/vae/ae.safetensors",
}


def measure_speed(st):
    """MB/s from each site, for at most 4 seconds and 40 MB each. Sites that answer oddly are left out; {} if nothing works."""
    script = "".join(f"curl -sL -m 4 -r 0-40000000 -o /dev/null -w '%{{http_code}} %{{speed_download}}\\n' {shlex.quote(u)}; "
                     for u in SPEED_TESTS.values()) + "true"
    try:
        lines = ssh_run(st, script, timeout=40, check=False).stdout.split("\n")
    except Exception as e:
        log(f"speed check skipped: {e}")
        return {}
    out, no_answer = {}, []
    for site, line in zip(SPEED_TESTS, lines):
        try:
            code, speed = line.split()
            if code in ("200", "206"):
                out[site] = round(float(speed.replace(",", ".")) / 1e6, 2)
            elif code == "000":
                no_answer.append(site)
        except ValueError:
            pass
    return {**out, **{s: 0.0 for s in no_answer}} if out else {}


def check_speed(choice, may_move):
    """Before anything is installed: is this a place where that will take forever? An Auto choice moves on once."""
    st = snapshot()
    if st.get("setup_done") or st.get("boot_disk") or st.get("speed_checked") or C["min_speed"] <= 0:
        return
    set_state(detail="Checking how fast it can download")
    speeds = measure_speed(st)
    check_cancel()
    set_state(speed_checked=True)
    if not speeds:
        return
    log("download speed: " + ", ".join(f"{k} {v:g} MB/s" for k, v in speeds.items()))
    dc, crawl = st.get("datacenter"), {k: v for k, v in speeds.items() if v < C["min_speed"]}
    remember_place(dc, slow=bool(crawl), speeds=speeds)
    if not crawl:
        return
    where = " and ".join(f"{k} ({v:.2f} MB/s)" for k, v in crawl.items())
    if choice in AUTO_CHOICES and may_move:
        o = next((o for o in candidates(choice, strict=True) if not o["slow"] and fit(o, RT.start_need) in (None, "all")), None)
        if o:
            raise SlowPlace(f"downloads from {where} crawl in {place_name(dc)}")
    set_state(slow_note=f"Downloads from {where} crawl on this machine, so the setup can take very long.")
    offers(refresh=True)                     # for the suggestion where to switch to
    alert("warn", "This GPU downloads slowly", f"{place_name(dc)}: {where}. The setup goes on, but can take very long. "
          "You can switch to a GPU somewhere else in the GPU menu or the control panel.")


def setup_worker(st, preload, extra_models):
    RT.setup_bytes, RT.setup_seen = None, 0.0
    RT.setup_hist.clear()
    set_step("install", "Copying setup files to the worker")
    ssh_run(st, f"mkdir -p ~/{REMOTE_DIR}/logs")
    scp_put(st, WORKER_FILES / "bootstrap.sh", f"{REMOTE_DIR}/bootstrap.sh")
    extra_nodes = WORKER_FILES / "worker-nodes.txt"
    put_text(st, f"~/{REMOTE_DIR}/custom-nodes.txt", extra_nodes.read_text() if extra_nodes.exists() else "")
    items = list(extra_models or [])
    for name in preload or []:
        try:
            ms = template_models(name)
            items += ms
            log(f"preload {name}: {len(ms)} model file(s)")
        except Exception as e:
            log(f"preload {name}: could not read the template ({e}); skipping")
    items, bad = validate_models(items)
    for b in bad:
        log(f"preload skipped {b['item']}: {b['why']}")
    set_state(start_models=bool(items), start_models_bytes=sum(RT.sizes.get(m["url"]) or 0 for m in items))
    put_text(st, f"~/{REMOTE_DIR}/models.txt", models_txt(items))
    push_secrets(st)
    push_nodes(st)
    check_cancel()
    remote = (f"cd ~/{REMOTE_DIR} && {bootstrap_env()} bash bootstrap.sh all 2>&1 | tee -a logs/bootstrap.log; "
              f"exit ${{PIPESTATUS[0]}}")
    stream(st, "bash -lc " + shlex.quote(remote), on_line=setup_line)
    set_state(setup_done=True)


def sync_nodes_job():
    st = snapshot()
    RT.busy_tasks.add("nodes")
    try:
        push_nodes(st)
        put_text(st, f"~/{REMOTE_DIR}/custom-nodes.txt",
                 (WORKER_FILES / "worker-nodes.txt").read_text() if (WORKER_FILES / "worker-nodes.txt").exists() else "")
        remote = f"cd ~/{REMOTE_DIR} && {bootstrap_env()} bash bootstrap.sh nodes 2>&1 | tee -a logs/bootstrap.log; exit ${{PIPESTATUS[0]}}"
        p = subprocess.run(ssh_cmd(st, "bash -lc " + shlex.quote(remote)), capture_output=True, text=True, timeout=3600)
        for line in (p.stdout or "").splitlines():
            if line.strip():
                log(re.sub(r"\x1b\[[0-9;]*m", "", line), "worker")
        if p.returncode != 0:
            raise RuntimeError(f"node setup failed (exit {p.returncode})")
        alert("info", "Custom nodes synced to the worker", "The worker's ComfyUI restarted with the server's custom nodes.")
    except Exception as e:
        alert("error", "Custom node sync failed", str(e))
    finally:
        RT.busy_tasks.discard("nodes")
        set_state(last_activity=time.time())


# ============================================================================= progress of a start
# What a start is doing, in words for somebody who has never done this. A start takes minutes and is silent for much of
# that, which looks like a hang. The pages and comfy-tap show what progress() says.
HEARTBEAT = "@@ "                     # bootstrap.sh reports "@@ disk BYTES" every 10 s while it sets the machine up
STEPS = {                             # key: (name, what happens, minutes after which it counts as slow)
    "rent": ("Rent a GPU", "Asking {provider} for a machine.", 3),
    "boot": ("Wait for the machine to boot", "It is a whole computer starting up, so this usually takes a minute or two. "
             "If it never answers, it is turned off for you.", 5),
    "install": ("Install ComfyUI on it", "Downloading and installing ComfyUI, PyTorch and your custom nodes: several GB. "
                "This is usually the longest step, and it can stay here for many minutes.", 12),
    "models": ("Finish downloading models", "The models you chose{size} are still downloading. Large ones take a while.", None),
    "launch": ("Start ComfyUI and connect", "Nearly there: starting ComfyUI on the GPU and connecting to it.", 4),
}


def set_step(step, detail):
    now = time.time()
    with _state_lock:
        if STATE.get("step") != step:
            STATE.update(step=step, step_at=now)
        STATE["detail"] = detail
        _write_state()


def setup_line(line):
    """Follows bootstrap.sh by its output."""
    if line.startswith(HEARTBEAT):
        try:
            RT.setup_bytes, RT.setup_seen = max(0, int(line.split()[2])), time.time()
            RT.setup_hist.append((RT.setup_seen, RT.setup_bytes))
        except (IndexError, ValueError):
            pass
        return
    if not line.startswith("== "):
        return
    what = line[3:]
    if what in ("Models", "Done"):            # "Models" heads the log of the downloads, shown after they have finished
        return
    step = st_get("step") or "install"
    if what == "ComfyUI service":
        step = "launch"
    elif what == "Waiting for model downloads" and st_get("start_models"):
        step = "models"
    set_step(step, f"Setting up: {what}")


def crawling():
    """MB added to the machine's disk in the last 3 minutes if that is hardly anything, or None."""
    hist = list(RT.setup_hist)
    old = [b for t, b in hist if t <= hist[-1][0] - 170] if hist else []
    if not old:
        return None
    mb = max(0, hist[-1][1] - old[-1]) / 1e6
    return mb if mb < 30 else None


def progress(st):
    """The steps of the start that is running, or None. 'silent' means that the machine stopped reporting: only then
    might something really be stuck."""
    if st["phase"] != "starting" or st.get("step") not in STEPS:
        return None
    now, cur = time.time(), st["step"]
    keys = [k for k in STEPS if k != "models" or st.get("start_models")]
    if cur not in keys:
        keys = list(STEPS)
    at = keys.index(cur)
    step_s = max(0, now - (st.get("step_at") or now))
    name, hint, slow_after = STEPS[cur]
    size = st.get("start_models_bytes")
    hint = hint.format(provider=PROVIDER.label, size=f" ({size / 1e9:.1f} GB)" if size else "")
    resumed = bool(st.get("boot_disk") or (cur == "rent" and (st.get("gpu_choice") or "").startswith("disk:")))
    if resumed and cur == "install":
        hint = "Most of it is already on the saved disk, so this should be short."
    in_setup = cur in ("install", "models", "launch") and RT.setup_seen and not st.get("setup_done")
    quiet = now - RT.setup_seen if in_setup else 0
    silent = quiet > 60
    slow = slow_after is not None and step_s > slow_after * 60
    crawl = crawling() if cur == "install" and not silent else None
    if silent:
        note = (f"The machine has not reported for {quiet / 60:.0f} min. If that does not change soon, look at the log in the "
                "control panel, or turn the GPU off and try another.")
    elif crawl is not None:
        note = f"Very little is arriving: {crawl:.0f} MB in the last 3 minutes. At this rate it can take very long."
    elif st.get("slow_note") and cur == "install":
        note = st["slow_note"]
    elif slow and in_setup:
        note = "This is taking longer than usual, but the machine is still reporting, so it is working."
    elif slow:
        note = "This is taking longer than usual."
    else:
        note = ""
    other = alternative(st) if silent or crawl is not None or (st.get("slow_note") and cur == "install") else None
    return {
        "switch": {"choice": f"{other['name']}|{other['datacenter']}", "label": f"{other['brand']} in {other['place']}",
                   "cents": other["cost_per_hour_cents"]} if other else None,
        "elapsed_s": max(0, now - (st.get("start_at") or st.get("step_at") or now)), "step_s": step_s,
        "step": at + 1, "steps": [{"name": STEPS[k][0], "state": "done" if i < at else "now" if i == at else "next"}
                                  for i, k in enumerate(keys)],
        "name": name, "hint": hint, "note": note, "silent": silent,
        "setup_bytes": RT.setup_bytes if in_setup and cur != "launch" else None,
        "expect": ("Resuming from a saved disk usually takes a few minutes." if resumed else
                   "Usually 3 to 5 minutes in all; on a slow machine up to half an hour.")
                  + (" Choosing models to download first adds to that." if st.get("start_models") else ""),
        "tips": ["You can close this page or keep building your workflow: your server does the work.",
                 "The power button marked GPU in ComfyUI is amber while the GPU starts and turns green when it is ready. Wait for green before "
                 "you press Run: until then, Run uses your server's own processor, which is very slow."]
                + (["The GPU is billed from the moment it is rented, so also during the setup. Turn off stops it at any time."]
                   if st.get("instance_id") else []),
    }


# ============================================================================= on / off
def est_rate():
    offers()
    o = chosen_offer()
    return (o or {}).get("cost_per_hour_cents") or 195


def start_worker(preload=None, extra_models=None):
    with RT.op:
        st = snapshot()
        if not PROVIDER.key_present():
            return False, f"No {PROVIDER.label} API key yet. Add it under Settings in the control panel."
        if RT.provision_thread and RT.provision_thread.is_alive():
            return False, "The worker is already starting."
        if st["phase"] == "on":
            return False, "The worker is already on."
        if st["phase"] == "stopping":
            return False, "The worker is still being terminated."
        refresh_balance()
        if RT.balance_err:
            refresh_balance()           # a single failed check is not unusual
        eff = effective_balance(st)
        if eff is None or RT.balance_err:           # not on the strength of an old balance
            return False, f"Could not read the {PROVIDER.label} balance: {RT.balance_err}"
        rate = float(st.get("cost_per_hour_cents") or est_rate())
        need = floor_cents() + C["start_min_minutes"] / 60 * rate
        if eff < need:
            return False, (f"Balance {money(eff)} is too low: turning on needs at least {money(need)} "
                           f"(the {money(floor_cents())} cutoff plus {C['start_min_minutes']:g} min of GPU time). Top up or lower the cutoff first.")
        RT.cancel.clear()
        RT.warned.discard("idle")
        RT.start_need, RT.start_args = current_need(), (preload or [], extra_models or [])
        set_state(phase="starting", detail="Starting", stop_reason=None, failure_at=None, start_at=time.time(),
                  start_models=bool(preload or extra_models), step=None)
        set_step("boot" if st.get("instance_id") else "rent", "Starting")
        RT.provision_thread = threading.Thread(target=provision, args=(preload or [], extra_models or []), daemon=True)
        RT.provision_thread.start()
    return True, "Starting the GPU worker. This takes a few minutes."


def switch_worker(choice, max_cents):
    """Ends a worker that is still being set up and starts another instead. The new one must be free at the price that was
    shown, before anything is ended."""
    if st_get("phase") not in ("starting", "error") or not st_get("instance_id"):
        return False, "There is no start to switch."
    o = next((o for o in offers(refresh=True) if f"{o['name']}|{o['datacenter']}" == choice), None)
    if not o:
        return False, "That GPU is no longer free. Nothing was changed."
    if (o["cost_per_hour_cents"] or 0) > max_cents + 0.01:
        return False, f"That GPU now costs {money(o['cost_per_hour_cents'])}/h. Nothing was changed."
    args = RT.start_args
    token = RT.switching = object()
    ok, msg = stop_worker("switched to another GPU")
    if not ok:
        RT.switching = None
        return False, msg

    def go():
        deadline = time.time() + 300
        while st_get("phase") != "off" or (RT.provision_thread and RT.provision_thread.is_alive()):
            if RT.switching is not token or time.time() > deadline:       # turned off meanwhile, or it will not end
                break
            time.sleep(0.5)
        if RT.switching is not token:
            return
        RT.switching = None
        if st_get("phase") != "off":
            return alert("error", "Did not switch", "The old machine did not end in time, so no new one was rented.")
        set_state(gpu_choice=choice)
        ok, msg = start_worker(*args)
        if not ok:
            alert("error", "Did not switch", msg)
    threading.Thread(target=go, daemon=True).start()
    return True, f"Switching to {o['brand']} in {o['place']} at {money(o['cost_per_hour_cents'])}/h."


def provision(preload, extra_models):
    t0 = time.time()
    try:
        retries = 0
        choice = st_get("gpu_choice") or "auto"
        while True:
            if not st_get("instance_id"):
                rent_new(choice, strict=retries > 0)     # a retry never goes back to a place tagged 'failed'
            else:
                log(f"resuming setup of {st_get('instance_id')}")
            check_cancel()
            try:
                wait_vm()
                wait_ssh()
                mark_node(st_get("node_id"), "good", st_get("instance_type"), st_get("datacenter"))
                add_extra_keys(snapshot())
                check_speed(choice, may_move=retries < C["rent_retries"])
                break
            except SlowPlace as e:
                retries += 1
                alert("warn", "Slow downloads: trying a GPU somewhere else", f"{e}. Ended it before installing anything.")
                abandon_instance(st_get("instance_id"))
            except KeyRefused as e:
                disk = st_get("boot_disk")
                abandon_instance(st_get("instance_id"))
                if disk:
                    drop_disk(disk)
                    raise NoWorker(f"the saved disk does not accept this server's key ({e}). It is no longer offered. "
                                   "Pick a GPU in the dropdown for a normal start.")
                raise NoWorker(f"{e}. The worker was terminated; see the README: If something goes wrong.")
            except (NodeFault, Unreachable) as e:
                node, iid, variant, dc = (st_get("node_id"), st_get("instance_id"), st_get("instance_type"),
                                          st_get("datacenter"))
                hrs = f"{C['bad_node_hours']:g} h"
                clears = f"{C['failed_clear_sessions']} good sessions there"
                # Landing on a node known to be bad: rent again in the same place, since the provider may pick
                # another node there (the bad one is dropped before SSH, so this costs about a minute).
                # An unreachable VM is retried only elsewhere, in auto mode (a datacenter's
                # nodes can share one gateway, so the same place again is usually no use).
                if isinstance(e, Unreachable):
                    mark_node(node, "bad", variant, dc, "never answered on SSH")
                    record_failure(variant, dc, str(e))
                same_place = isinstance(e, NodeFault)
                others = (candidates(choice) if same_place
                          else candidates(choice, strict=True) if choice in AUTO_CHOICES else [])
                if retries >= C["rent_retries"] or not others:
                    abandon_instance(iid)
                    if same_place:
                        record_failure(variant, dc, str(e))
                        raise NoWorker(f"{variant} in {dc}: {e}. Node {(node or '?')[:8]} is skipped for {hrs} and "
                                       f"that place is tagged 'failed' until {clears}; pick another GPU in the dropdown.")
                    raise NoWorker(f"{variant} in {dc} was unreachable: {e}. It is tagged 'failed' until {clears}; "
                                   f"pick another GPU in the dropdown"
                                   + ("" if others else " (no other matching GPU is free right now)") + ".")
                retries += 1
                if same_place:
                    alert("warn", f"Broken {PROVIDER.label} node: renting again",
                          f"{variant} in {dc}: {e}. Terminated it; node {(node or '?')[:8]} is skipped for {hrs}.")
                else:
                    alert("warn", "GPU worker unreachable: trying another",
                          f"{variant} in {dc}: {e}. Terminated it; that place is tagged 'failed' until {clears}.")
                abandon_instance(iid)
        st = snapshot()
        fresh_setup = not st.get("setup_done")
        if fresh_setup:
            setup_worker(st, preload, extra_models)     # preloads download during the setup
        check_cancel()
        set_step("launch", "Connecting")
        TUNNEL.ensure(snapshot())
        deadline = time.time() + 180
        while True:
            check_cancel()
            poll_worker()
            if RT.worker_err is None:
                break
            if time.time() > deadline:
                raise RuntimeError(f"the worker's ComfyUI did not answer through the tunnel: {RT.worker_err}")
            TUNNEL.ensure(snapshot())
            sleep_or_cancel(3)
        dev = ((RT.worker or {}).get("devices") or [{}])[0]
        if RT.cancel.is_set():
            raise Cancelled()
        set_state(phase="on", detail="Ready", ready_at=time.time(), last_activity=time.time(), failure_at=None)
        record_good_session(st_get("instance_type"), st_get("datacenter"))
        st = snapshot()
        if fresh_setup and not st.get("boot_disk") and not st.get("start_models"):        # models would blur the comparison
            mins = (time.time() - (st.get("rented_at") or t0)) / 60
            remember_place(st.get("datacenter"), ready_min=round(mins, 1), slow=mins > 15)
        alert("info", "GPU worker is on",
              f"{dev.get('name', 'GPU')}, {dev.get('vram_total', 0) / 2**30:.0f} GiB, ready in "
              f"{(time.time() - t0) / 60:.1f} min at {money(st_get('cost_per_hour_cents'))}/h"
              + (" (resumed from its saved disk)." if st_get("boot_disk") else "."))
        if not fresh_setup and (preload or extra_models):      # resumed worker: fetch them now
            items = list(extra_models)
            for n in preload:
                try:
                    items += template_models(n)
                except Exception as e:
                    log(f"preload {n}: {e}")
            items, _ = validate_models(items)
            if items:
                new_download_job(items, "preload")
    except Cancelled:
        log("start cancelled")
        if st_get("instance_id") and st_get("phase") != "stopping":
            stop_worker("cancelled while starting")
    except Exception as e:
        log("provision failed:\n" + traceback.format_exc())
        if RT.cancel.is_set():
            return
        if st_get("instance_id"):
            set_state(phase="error", detail=str(e), failure_at=time.time())
            alert("error", "GPU worker setup failed",
                  f"{e}. The rented worker is still billing; it will be terminated in "
                  f"{C['failure_grace']:g} min unless you click ON again to retry the setup.")
        else:
            clear_instance(phase="off", detail=str(e))
            alert("error", "Could not start the GPU worker", str(e))


def abandon_instance(iid):
    """Terminates a worker that never became usable and forgets it, staying in 'starting'."""
    TUNNEL.stop(snapshot())
    try:
        PROVIDER.terminate(iid)
    except ProviderError as e:
        alert("error", "Could not terminate the unreachable worker",
              f"{e}. The orphan check retries; check the {PROVIDER.label} console for {iid}.")
    with _state_lock:
        for k in INSTANCE_KEYS:
            if k not in ("last_activity", "hold_until"):
                STATE.pop(k, None)
        _write_state()


ACCOUNT_KEY_NAME = "comfy-on-tap-controller"


def worker_ssh_keys():
    """What PROVIDER.rent() needs to let the controller's own key in (registered on the account as
    comfy-on-tap-controller), and the account keys named in WORKER_SSH_KEYS ('*' = all), so you can also log in to the
    worker from your own machines."""
    pub = SSH_KEY.with_name(SSH_KEY.name + ".pub").read_text().strip()
    keys, RT.extra_keys = PROVIDER.ssh_keys(pub, ACCOUNT_KEY_NAME, C["worker_ssh_keys"])
    return keys


def add_extra_keys(st):
    keys = getattr(RT, "extra_keys", None) or []      # a no-op when the provider already installed them
    if not keys:
        return
    body = "".join(k + "\n" for k in keys)
    try:
        ssh_run(st, "umask 077; mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; "
                    "while read -r k; do grep -qxF \"$k\" ~/.ssh/authorized_keys || echo \"$k\" >> ~/.ssh/authorized_keys; done",
                input_data=body)
        log(f"added {len(keys)} account SSH key(s) to the worker (WORKER_SSH_KEYS) for debugging logins")
    except Exception as e:
        log(f"could not add the account SSH keys: {e}")


def rented(iid, o, pending, disk_id=None):
    """Remembers the new worker."""
    try:
        KNOWN_HOSTS.unlink()
    except OSError:
        pass
    cost = float(o["cost_per_hour_cents"] or 0)
    set_state(instance_id=iid, instance_type=o["name"], cost_per_hour_cents=cost, rented_at=time.time(),
              datacenter=o["datacenter"], setup_done=False, gpu_brand=o["brand"],
              local_port=TUNNEL_PORT, last_activity=time.time(), host=None, ssh_port=None, user=None,
              node_id=None, pending_at_start=pending, boot_disk=disk_id, vram_gib=o["vram_gib"], speed_checked=False,
              slow_note=None)
    alert("info", "Resumed a GPU worker from its saved disk" if disk_id else "Rented a GPU worker",
          f"{o['brand']} {o['vram_gib']} GB, {o['name']} in {o['datacenter']} at {money(cost)}/h (instance {iid[:8]}).")


def rent_saved(disk_id):
    """Rents the machine that has the saved disk, and boots from it. Raises NoWorker if that is not possible now."""
    set_step("rent", "Looking for the saved disk")
    fresh = "Pick a GPU in the dropdown for a normal start."
    d = next((d for d in saved_disks(all_offers()) if d["disk_id"] == disk_id), None)
    if not d:
        raise NoWorker(f"the saved disk is gone: {PROVIDER.label} erases it when its machine needs the space. {fresh}")
    if not d["free"]:
        raise NoWorker(f"the saved disk is still there, but no {d['name']} machine is free now. Try again later. {fresh}")
    ssh_keys = worker_ssh_keys()
    refresh_balance()
    eff, cost = effective_balance(), float(d["cost_per_hour_cents"] or 0)
    if eff is not None and eff < floor_cents() + C["start_min_minutes"] / 60 * cost:
        raise NoWorker(f"balance {money(eff)} too low for {d['name']}")
    check_cancel()
    set_state(detail=f"Resuming {d['brand']} {d['name']} ({money(cost)}/h)")
    log(f"resuming {d['name']} on node {d['node_id'][:8]} from saved disk {disk_id} at {money(cost)}/h")
    try:
        iid = PROVIDER.rent(d, ssh_keys, WORKER_NAME, TAG, node_id=d["node_id"], disk_id=disk_id)
    except ProviderError as e:
        log(f"resume failed: {e}")
        raise NoWorker(f"{PROVIDER.label} could not start the machine with the saved disk; somebody else may be using it. {fresh}")
    rented(iid, d, RT.pending, disk_id)


def rent_new(choice="auto", strict=False):
    if choice.startswith("disk:"):
        return rent_saved(choice[5:])
    set_step("rent", "Finding a free GPU" if choice in AUTO_CHOICES else f"Renting {choice.split('|')[0]}")
    cands = candidates(choice, strict=strict)
    if not cands:
        if choice not in AUTO_CHOICES:
            raise NoWorker(f"{choice.replace('|', ' in ')} is not free right now; pick another GPU in the dropdown")
        what = "GPU" if choice == "cheapest" else C["gpu_match"]
        raise NoWorker(f"no free {what} under {money(C['max_price'])}/h"
                       + (" that has not failed" if strict else "")
                       + "; pick another GPU in the dropdown or try again later")
    ssh_keys = worker_ssh_keys()
    refresh_balance()
    last_err = None
    for o in cands:
        check_cancel()
        name, dc, cost = o["name"], o["datacenter"], float(o["cost_per_hour_cents"] or 0)
        eff = effective_balance()
        if eff is not None and eff < floor_cents() + C["start_min_minutes"] / 60 * cost:
            last_err = f"balance {money(eff)} too low for {name}"
            continue
        # Nodes where a worker came up before are asked for by id first; then any free node of the type.
        for node in preferred_nodes(name, dc) + [None]:
            label = f"node {node[:8]}" if node else "any node"
            set_state(detail=f"Renting {o['brand']} {name} ({money(cost)}/h)")
            log(f"renting {name} ({label}) in {dc} at {money(cost)}/h")
            try:
                iid = PROVIDER.rent(o, ssh_keys, WORKER_NAME, TAG, node_id=node)
            except ProviderError as e:
                last_err = str(e)
                log(f"rent {name} ({label}) failed: {e}")
                continue
            rented(iid, o, RT.pending)
            return
    raise NoWorker(f"could not rent a worker: {last_err}")


def wait_vm():
    iid = st_get("instance_id")
    set_step("boot", "Waiting for the VM")
    deadline = time.time() + 25 * 60
    while True:
        check_cancel()
        try:
            inst = PROVIDER.machine(iid)
        except ProviderError as e:
            log(f"instance check failed: {e}")
            sleep_or_cancel(10)
            continue
        RT.inst, RT.inst_at = inst, time.time()
        RT.inst_due = RT.inst_at + 30
        status = inst.status if inst else "missing"
        if not inst or inst.state in ("failed", "ended", "stopping"):
            raise RuntimeError(f"the instance is {status}: {inst and inst.failure}")
        node = inst.node_id
        if node and node != st_get("node_id"):
            set_state(node_id=node)
            bad = None if st_get("boot_disk") else node_bad_mark(node)       # a saved disk is on this node only
            if bad:
                raise NodeFault(f"it landed on node {node[:8]}, which {bad.get('reason') or 'failed'} recently")
        if inst.state == "running" and inst.host and inst.ready:
            set_state(host=inst.host, ssh_port=inst.port, user=inst.user)
            log(f"VM ready: {inst.user}@{inst.host} port {inst.port}")
            return
        set_state(detail=f"Waiting for the VM ({status}{', booting' if inst.state == 'running' else ''})")
        if time.time() > deadline:
            raise RuntimeError("the VM did not become ready in 25 minutes")
        sleep_or_cancel(10)


def wait_ssh():
    # Normally SSH answers within about 2 minutes of the VM being ready, but a VM can also never answer, so give
    # up after SSH_TIMEOUT_MINUTES. Probing with plain `ssh` every few seconds can trip a router's SSH burst
    # block, which looks exactly like an unreachable VM. Probe with one SYN every 30 s; connect once it answers.
    set_state(detail="Waiting for SSH")
    deadline = time.time() + C["ssh_timeout"] * 60
    probes = denied = 0
    first_denied = None
    sshd_up = False
    while True:
        check_cancel()
        st = snapshot()
        probes += 1
        # While sshd is known to answer (it just refused the key), log in directly instead of probing first:
        # a probe plus a login every 30 s is enough to trip a router's burst block. Otherwise probe with one SYN, since a login to a silent port retransmits its SYN.
        if sshd_up or port_open(st["host"], st["ssh_port"]):
            set_state(detail="SSH port open; logging in")
            if ensure_master(st, wait=True):
                log(f"SSH is up (after {probes} attempt(s))")
                return
            last = (DATA / "logs" / "ssh-master.log").read_text(errors="replace")[-2000:].rsplit("\n--- ", 1)[-1]
            sshd_up = "Permission denied" in last
            if sshd_up:
                denied += 1
                first_denied = first_denied or time.time()
                set_state(detail=f"SSH answered but refused the key ({denied}x); cloud-init may still be adding it")
                # Cloud-init has the keys in place well within a minute of boot.
                if time.time() - first_denied >= 4 * 60:
                    raise KeyRefused(f"the VM's SSH refused the controller's key for 4 min ({denied} logins)")
        if time.time() > deadline:
            raise Unreachable(f"SSH did not answer in {C['ssh_timeout']:g} min ({probes} probes)")
        sleep_or_cancel(60 if denied else 30)


def stop_worker(reason, by="user"):
    """Asks the provider to terminate the worker. The guard confirms it and retries if needed."""
    RT.cancel.set()
    p = RT.proc
    if p is not None and p.poll() is None:
        p.terminate()
    st = snapshot()
    iid = st.get("instance_id")
    if iid:
        wipe_secrets(st)
    TUNNEL.stop(st)
    if not iid:
        if st["phase"] != "off":
            clear_instance(phase="off", detail="")
        return True, "No worker to terminate."
    set_state(phase="stopping", detail=f"Terminating: {reason}", stop_reason=reason,
              terminate_requested_at=time.time())
    log(f"terminating {iid}: {reason} ({by})")
    try:
        PROVIDER.terminate(iid)
    except ProviderError as e:
        alert("error", "Terminate request failed; retrying", f"{e}. {PROVIDER.label} may still be billing {iid[:8]}.")
        return False, f"Terminate failed ({e}); the guard keeps retrying."
    RT.inst_due = 0         # confirm on the next guard tick
    return True, "Terminating the worker."


def finish_stop(inst):
    st = snapshot()
    hrs = (time.time() - (st.get("rented_at") or time.time())) / 3600
    cost = hrs * float(st.get("cost_per_hour_cents") or 0)
    secs = inst.used_s if inst else 0
    if secs:
        hrs, cost = secs / 3600, secs / 3600 * float(st.get("cost_per_hour_cents") or 0)
    reason = st.get("stop_reason") or "stopped"
    if st.get("rented_at"):                  # to tell later what is on the disk that it may leave behind
        set_state(sessions=((st_get("sessions") or []) + [{"disk": st.get("boot_disk"), "node": st.get("node_id"),
                                                           "rented_at": st["rented_at"], "done": bool(st.get("setup_done"))}])[-30:])
    if reason == "setup failed":
        drop_disk(st.get("boot_disk"))
    clear_instance(phase="off", detail=f"Off ({reason})", last_session={
        "instance_id": st.get("instance_id"), "type": st.get("instance_type"), "hours": round(hrs, 3),
        "cost_cents": round(cost, 1), "reason": reason, "ended": time.time()})
    TUNNEL.stop()
    RT.worker = RT.queue_info = None
    RT.inst = None
    RT.warned.discard("idle")
    RT.warned.discard("cap")
    alert("info" if reason in ("turned off", "idle") else "warn", "GPU worker terminated",
          f"Reason: {reason}. Session {hrs * 60:.0f} min, about {money(cost)}. Billing stopped.")
    RT.holds = {k: v for k, v in RT.holds.items() if k != st.get("instance_id")}      # released with the instance
    RT.balance_due = 0      # fresh balance soon
    RT.offers_at = 0        # and a fresh GPU list, with the disk this worker leaves behind


# ============================================================================= guard
def guard_loop():
    while True:
        try:
            guard_tick()
        except Exception:
            log("guard error:\n" + traceback.format_exc())
        time.sleep(5)


def guard_tick():
    now = time.time()
    if PROVIDER.key_present() and now >= RT.balance_due:
        refresh_balance()
    st = snapshot()
    phase, iid = st["phase"], st.get("instance_id")
    provisioning = RT.provision_thread is not None and RT.provision_thread.is_alive()

    # -- instance status (also confirms terminations)
    if iid and now >= RT.inst_due and not (provisioning and not st.get("host")):
        try:
            inst = PROVIDER.machine(iid)
            RT.inst, RT.inst_at = inst, time.time()
            RT.inst_due = RT.inst_at + (10 if st_get("phase") == "stopping" else 30)
            if not inst or inst.state in ("ended", "failed"):
                if phase == "stopping":
                    finish_stop(inst)
                elif not provisioning:
                    set_state(stop_reason=f"{PROVIDER.label} reports the instance {inst.status if inst else 'missing'}")
                    finish_stop(inst)
                return
            if inst.draining and "drain" not in RT.warned:
                RT.warned.add("drain")
                alert("warn", f"{PROVIDER.label} is draining the worker's host", f"{inst.draining}. Save your work.")
        except ProviderError as e:
            RT.inst_due = now + (5 if phase == "stopping" else 15)
            log(f"instance check failed: {e}")

    st = snapshot()
    phase, iid = st["phase"], st.get("instance_id")

    # -- retry a termination that has not gone through
    if phase == "stopping" and iid and now - (st.get("terminate_requested_at") or 0) > 90:
        set_state(terminate_requested_at=now)
        log(f"instance {iid} still not terminated; asking again")
        try:
            PROVIDER.terminate(iid)
        except ProviderError as e:
            alert("error", "Terminate still failing", f"{e}. Check the {PROVIDER.label} console: instance {iid}.")

    # -- balance guard
    eff = effective_balance(st)
    rate = float(st.get("cost_per_hour_cents") or 0)
    floor, warn = floor_cents(), warn_cents()
    if eff is not None:
        if iid and phase in ("starting", "on", "error"):
            if eff - guard_margin(rate) < floor:
                alert("error", f"{PROVIDER.label} balance below {money(floor)}: terminating the GPU worker",
                      f"Balance is about {money(eff)}. Top up or lower the cutoff to use the GPU again.")
                stop_worker(f"balance below {money(floor)}", by="guard")
                if C["terminate_all_low"]:
                    terminate_others("low balance")
                return
            if eff < warn and "balance" not in RT.warned:
                RT.warned.add("balance")
                mins = (eff - floor) / rate * 60 if rate else 0
                alert("warn", f"{PROVIDER.label} balance low: {money(eff)}",
                      f"The worker will be terminated automatically in about {mins:.0f} min, "
                      f"before the balance reaches {money(floor)}.")
        if eff >= warn + 50:
            RT.warned.discard("balance")
        if eff < floor and "floor" not in RT.warned:
            RT.warned.add("floor")
            alert("warn", f"{PROVIDER.label} balance is {money(eff)}, below {money(floor)}",
                  "The GPU worker cannot be turned on until you top up or lower the cutoff.")
        elif eff >= floor + 50:
            RT.warned.discard("floor")
    elif iid and RT.balance_err_since and now - RT.balance_err_since > 600 and "balance_err" not in RT.warned:
        RT.warned.add("balance_err")
        alert("error", f"Cannot read the {PROVIDER.label} balance",
              f"{RT.balance_err}. The balance guard is blind while the worker runs; turn it off if unsure.")
    if RT.balance_err is None:
        RT.warned.discard("balance_err")

    # -- tunnel and worker health
    if iid and st.get("host") and (phase == "on" or (phase == "error" and st.get("setup_done"))):
        TUNNEL.ensure(st)
        if now - RT.worker_at >= 15:
            poll_worker()
            if phase == "on" and RT.worker_err and now - RT.worker_ok_at > 180 and "unreachable" not in RT.warned:
                RT.warned.add("unreachable")
                alert("warn", "GPU worker not reachable", f"{RT.worker_err}. The tunnel keeps retrying.")
            if RT.worker_err is None:
                RT.warned.discard("unreachable")

    # -- idle guard
    if phase == "on":
        idle_min = float(st.get("idle_minutes") or 0)
        if worker_busy() or RT.busy_tasks or (st.get("hold_until") or 0) > now:
            if now - (st.get("last_activity") or 0) > 20:
                set_state(last_activity=now)
            RT.warned.discard("idle")
        elif idle_min > 0:
            idle = now - (st.get("last_activity") or now)
            warn_at = max(idle_min - 5, idle_min * 0.8) * 60
            if idle > warn_at and "idle" not in RT.warned:
                RT.warned.add("idle")
                alert("warn", "GPU worker idle",
                      f"Idle for {idle / 60:.0f} min; it will be terminated in about {max(1, idle_min - idle / 60):.0f} min. "
                      f"Use Hold to keep it.")
            if idle > idle_min * 60:
                stop_worker("idle", by="guard")
                return

    # -- session cap
    if iid and C["max_hours"] > 0 and phase in ("on", "error"):
        up_h = (now - (st.get("rented_at") or now)) / 3600
        if up_h > C["max_hours"] - 1 / 6 and "cap" not in RT.warned:
            RT.warned.add("cap")
            alert("warn", "Session limit soon", f"The worker will be terminated at {C['max_hours']:g} h (MAX_SESSION_HOURS).")
        if up_h > C["max_hours"]:
            stop_worker(f"session limit {C['max_hours']:g} h", by="guard")
            return

    # -- failed setup: terminate after a grace period
    if phase == "error" and iid and not provisioning and now - (st.get("failure_at") or now) > C["failure_grace"] * 60:
        stop_worker("setup failed", by="guard")
        return

    # -- a 'starting' state without a thread (controller restarted mid-setup): resume
    if phase == "starting" and not provisioning:
        log("found an interrupted start; resuming")
        RT.cancel.clear()
        RT.provision_thread = threading.Thread(target=provision, args=([], []), daemon=True)
        RT.provision_thread.start()

    # -- what turning on would rent (shown in the panel and the power button)
    if phase == "off" and PROVIDER.key_present() and now - RT.offers_at > 120:
        offers(refresh=True)

    # -- orphans and other instances
    if PROVIDER.key_present() and now - RT.orphans_at > 300:
        RT.orphans_at = now
        check_orphans(provisioning)


def check_orphans(provisioning):
    try:
        active = PROVIDER.machines()
    except ProviderError as e:
        log(f"instance list failed: {e}")
        return
    mine = st_get("instance_id")
    others = []
    for i in active:
        if i.id == mine:
            continue
        info = {"id": i.id, "name": i.name, "status": i.status, "type": i.type, "cost_per_hour_cents": i.cost_per_hour_cents,
                "tags": i.tags}
        if TAG in i.tags and not provisioning:
            if RT.orphan_seen.get(i.id):
                alert("warn", "Terminating an orphaned comfy-on-tap worker",
                      f"Instance {i.id[:8]} ({i.type}) carries the comfy-on-tap tag but is not the current worker.")
                try:
                    PROVIDER.terminate(i.id)
                except ProviderError as e:
                    alert("error", "Could not terminate the orphan", f"{e}. Terminate {i.id} in the console.")
            else:
                RT.orphan_seen[i.id] = time.time()
        else:
            others.append(info)
    if others and {o["id"] for o in others} != {o["id"] for o in RT.others}:
        alert("warn", f"{len(others)} other {PROVIDER.label} instance(s) running",
              "Not managed by comfy-on-tap (they also use the balance): " +
              ", ".join(f"{o['name'] or o['id'][:8]} {money(o['cost_per_hour_cents'])}/h" for o in others))
    RT.others = others


def terminate_others(reason):
    for o in RT.others:
        try:
            PROVIDER.terminate(o["id"])
            alert("warn", "Terminated another instance", f"{o['name'] or o['id'][:8]} ({reason}).")
        except ProviderError as e:
            alert("error", "Could not terminate another instance", f"{o['id']}: {e}")


# ============================================================================= status
def status():
    st = snapshot()
    now = time.time()
    rate = float(st.get("cost_per_hour_cents") or 0)
    eff = effective_balance(st)
    inst = None
    if st.get("instance_id"):
        up = now - (st.get("rented_at") or now)
        inst = {"id": st["instance_id"], "type": st.get("instance_type"), "cost_per_hour_cents": rate,
                "rented_at": st.get("rented_at"), "uptime_s": up, "cost_so_far_cents": up / 3600 * rate,
                "datacenter": st.get("datacenter"), "place": place_name(st.get("datacenter")), "status": RT.inst.status if RT.inst else None,
                "node_id": st.get("node_id"),
                "ssh": f"ssh -p {st['ssh_port']} {st['user']}@{st['host']}" if st.get("host") else None}
    w = None
    if RT.worker:
        dev = (RT.worker.get("devices") or [{}])[0]
        q = RT.queue_info or {}
        w = {"reachable": RT.worker_err is None, "gpu": dev.get("name"), "vram_total": dev.get("vram_total"),
             "vram_free": dev.get("vram_free"), "comfyui_version": (RT.worker.get("system") or {}).get("comfyui_version"),
             "queue_running": len(q.get("queue_running") or []), "queue_pending": len(q.get("queue_pending") or []),
             "error": RT.worker_err}
    idle_for = now - (st.get("last_activity") or now) if st["phase"] == "on" else 0
    need = current_need()
    shown = chosen_offer()
    if shown:
        shown = {**shown, "fit": fit(shown, need), "spill_gib": spill_gib(shown, need), "old": old_for(shown, need)}
    runway = (eff - floor_cents()) / rate * 60 if (eff is not None and rate and inst) else None
    return {
        "phase": st["phase"], "detail": veil(st.get("detail", "")), "progress": progress(st), "instance": inst, "worker": w,
        "balance": {"cents": RT.balance, "effective_cents": eff, "pending_cents": RT.pending,
                    "checked_at": RT.balance_at if RT.balance is not None else None, "error": RT.balance_err,
                    "floor_cents": floor_cents(), "warn_cents": warn_cents(), "margin_cents": guard_margin(rate),
                    "runway_minutes": runway},
        "idle": {"minutes": st.get("idle_minutes"), "idle_for_s": idle_for, "hold_until": st.get("hold_until"),
                 "busy": sorted(RT.busy_tasks) + (["queue"] if worker_busy() else [])},
        "downloads": list(RT.downloads.values())[-10:],
        "alerts": [veil_alert(a) for a in (st.get("alerts") or [])[-30:]],
        "creator_mode": bool(st.get("creator_mode")),
        "others": RT.others,
        "last_session": st.get("last_session"),
        "offer": shown,
        "gpu_choice": st.get("gpu_choice") or "auto",
        "offers": [{**o, "fit": fit(o, need), "spill_gib": spill_gib(o, need), "old": old_for(o, need)} for o in RT.offers or []],
        "recommend": recommend(RT.offers or [], need),
        "need": need,
        "offers_error": RT.offers_err,
        "disks": [{**d, "fit": fit(d, need), "spill_gib": spill_gib(d, need), "old": old_for(d, need)} for d in RT.disks],
        "api_key_present": PROVIDER.key_present(),
        "provider": {"label": PROVIDER.label, "console_url": PROVIDER.console_url, "keeps_disks": PROVIDER.keeps_disks},
        "ssh_public_key": SSH_KEY.with_name(SSH_KEY.name + ".pub").read_text().strip() if SSH_KEY.exists() else None,
        "config": {k: C[k] for k in ("gpu_match", "max_price", "idle_minutes", "failure_grace",
                                     "max_hours", "comfy_ref", "default_preload", "comfy_public_url", "start_min_minutes")},
        "now": now,
    }


# ============================================================================= settings page
# Keys go in and never come out: the page only learns whether one is there.
TOKENS = {                                       # id: (file, name, where to make one, address that tells whose it is)
    "hf": ("hf_token", "Hugging Face", "https://huggingface.co/settings/tokens", "https://huggingface.co/api/whoami-v2"),
    "civitai": ("civitai_token", "Civitai", "https://civitai.com/user/account", "https://civitai.com/api/v1/me"),
}
KEY_TEXT = re.compile(r"^[\x21-\x7e]{8,500}\Z")      # no spaces or line breaks: it goes into an HTTP header
MIN_PASSWORD = 8


def settings():
    return {
        "keys": [{"id": "provider", "label": PROVIDER.label, "set": PROVIDER.key_present(), "url": PROVIDER.console_url}]
                + [{"id": k, "label": label, "set": bool(secret(f)), "url": url} for k, (f, label, url, _) in TOKENS.items()],
        "limits": {k: {"value": C[k] / unit, "default": CONFIGURED[k] / unit, "min": low, "max": high}
                   for k, (low, high, unit) in LIMITS.items()},
        "min_password": MIN_PASSWORD,
    }


def save_provider_key(key):
    """Tries the key first. While a GPU is rented, only a key that can see (and so end) that machine is accepted."""
    iid = st_get("instance_id")
    if not key and iid:
        return False, "Turn the GPU off first: without the key it could not be turned off any more."
    if key:
        p = PROVIDER.with_key(key)
        try:
            a = p.account()
            if iid and p.machine(iid) is None:
                return False, "This key belongs to another account than the GPU that is on now. Turn the GPU off first."
        except ApiKeyRefused:
            return False, f"{PROVIDER.label} does not accept this key. Check that you copied all of it. Nothing was saved."
        except ProviderError as e:
            return False, f"Could not check the key with {PROVIDER.label}, so nothing was saved. Try again in a minute. ({e})"
    with RT.op:                                  # not while a start is being decided
        if st_get("instance_id") != iid or (RT.provision_thread and RT.provision_thread.is_alive()):
            return False, "A GPU is just being turned on or off. Try again in a minute."
        save_secret(PROVIDER.key_file, key)
        # the new account's figures at once: the balance guard must not be without one while a GPU is on
        RT.balance, RT.pending, RT.holds = (float(a.balance), float(a.pending), dict(a.holds)) if key else (None, 0.0, {})
        RT.balance_at, RT.balance_err, RT.balance_err_since = time.time() if key else 0.0, None, None
        RT.others, RT.orphan_seen = [], {}
        RT.offers, RT.offers_at, RT.offers_err, RT.disks = None, 0, None, []
        RT.balance_due = RT.orphans_at = 0
    log(f"{PROVIDER.label} API key {'saved' if key else 'removed'}")
    if not key:
        return True, f"{PROVIDER.label} key removed."
    refresh_balance()
    low = "" if float(a.balance) > floor_cents() else (f" That is not above your {money(floor_cents())} cutoff, so top up or lower the "
                                                      "cutoff before you turn a GPU on.")
    return True, f"The key works and is saved. Your {PROVIDER.label} balance is {money(float(a.balance))}.{low}"


def save_token(kind, token):
    f, label, _, check = TOKENS[kind]
    st = snapshot()
    if st["phase"] not in ("off", "on"):
        return False, "The GPU is being turned on or off. Try again when that is done."
    note = ""
    if token:
        try:
            req = urllib.request.Request(check, headers={"Authorization": f"Bearer {token}", "User-Agent": "comfy-on-tap"})
            urllib.request.urlopen(req, timeout=15).read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return False, f"{label} does not accept this token. Check that you copied all of it. Nothing was saved."
            note = f" {label} could not check it just now."
        except OSError:
            note = f" {label} could not check it just now."
    if st["phase"] == "on" and not token:
        wipe_secrets(st)                         # while we still know there is one
    save_secret(f, token)
    log(f"{label} token {'saved' if token else 'removed'}")
    if st["phase"] == "on":
        try:
            push_secrets(st)
        except Exception as e:                   # the GPU machine does not answer
            log(f"could not update the model site tokens on the worker: {e.__class__.__name__}")
            note += " The GPU that is on now could not be told; the change applies from the next start."
    return True, f"{label} token {'saved' if token else 'removed'}.{note}"


def save_limits(values):
    new = dict(st_get("limits") or {})
    for k, v in values.items():
        if k not in LIMITS:
            return False, "Unknown setting."
        low, high, unit = LIMITS[k]
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = float("nan")
        if not low <= v <= high:                 # also refuses "not a number"
            return False, {"max_price": f"The highest price must be between ${low:.2f} and ${high:.0f} per hour.",
                           "max_hours": f"The longest session must be between {low:g} and {high:g} hours."}[k]
        new[k] = round(v * unit, 4)
    with _state_lock:
        set_state(limits=new)
        apply_limits()
    if RT.offers:                                # the list on screen follows at once, not at its next refresh
        RT.offers = [{**o, "auto_ok": auto_ok(o), "cheap_ok": cheap_ok(o)} for o in RT.offers]
    RT.warned.discard("cap")
    return True, "Saved."


def change_password(current, new):
    if not check_password(current):
        return False, "The current password is wrong."
    if not isinstance(new, str) or not MIN_PASSWORD <= len(new) <= 200 or new != new.strip() or not new.isprintable():
        return False, f"The new password needs at least {MIN_PASSWORD} characters, and no space at the start or end."
    if any(x in new.lower() for x in FIRST_SPELLINGS):
        return False, f"Choose one without \"{FIRST_PASSWORD}\" in it: everybody knows that one."
    save_secret(PASSWORD_FILE.name, new)
    log("the control panel password was changed; everybody else is logged out")
    return True, "Password changed. Everybody else is logged out."


# ============================================================================= login
# Who may do what:
#   * a person with the password (login cookie, or "Authorization: Bearer <password>" from scripts): everything
#   * the ComfyUI container (BRIDGE_TOKEN): only what pressing Run needs, i.e. fetch models onto a worker that is
#     already on. It cannot turn the GPU on, so a visitor to ComfyUI who has not logged in cannot either.
#   * anybody else: the login page, /api/health, and a status with nothing but the worker's phase
COOKIE = "comfy_on_tap"
PASSWORD_FILE = SECRETS / "panel_password"
SESSION_KEY_FILE = SECRETS / "session_key"
BRIDGE_TOKEN_FILE = DATA / "state" / "bridge_token"    # this folder is mounted read-only in the ComfyUI container
_login_lock = threading.Lock()


def _secret_file(path, make):
    """Reads a secret, creating it (mode 600) on first use."""
    try:
        v = path.read_text().strip()
        if v:
            return v
    except FileNotFoundError:
        pass
    v = make()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(v + "\n")
    os.chmod(path, 0o600)
    return v


# What a new installation starts with. Everybody can read it here, so it opens nothing but the page to choose your own.
FIRST_PASSWORD = "Gustav"
FIRST_SPELLINGS = ("gustav", "gustaf")          # it was "Gustaf" for a few hours on 2026-12-15


def panel_password():
    """Read on every use, so editing the file takes effect at once (and logs everybody out). With an API key already in
    place there is money behind the door, so then it starts with a random one instead."""
    return _secret_file(PASSWORD_FILE, lambda: secrets.token_urlsafe(15) if PROVIDER.key_present() else FIRST_PASSWORD)


def first_password():
    return panel_password().lower() in FIRST_SPELLINGS


def bridge_token():
    return _secret_file(BRIDGE_TOKEN_FILE, lambda: secrets.token_urlsafe(32))


def _same(a, b):
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def _sign(expires):
    key = f"{_secret_file(SESSION_KEY_FILE, lambda: secrets.token_urlsafe(32))}|{panel_password()}"
    return hmac.new(key.encode(), f"login|{expires}".encode(), hashlib.sha256).hexdigest()


def new_session():
    expires = int(time.time() + C["login_days"] * 86400)
    return f"{expires}.{_sign(expires)}"


def session_ok(value):
    expires, _, sig = (value or "").partition(".")
    if not re.match(r"^[0-9]{1,12}$", expires) or int(expires) < time.time():
        return False
    return _same(sig, _sign(int(expires)))


def check_password(given):
    """One try at a time, and a wrong one costs a second, so guessing over the network is slow."""
    with _login_lock:
        if _same(str(given or ""), panel_password()) or (first_password() and str(given or "").strip().lower() in FIRST_SPELLINGS):
            return True
        time.sleep(1)
        return False


# ============================================================================= HTTP
class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "comfy-on-tap"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json", headers=()):
        if isinstance(body, dict) and "message" in body:
            body = {**body, "message": veil(body["message"])}
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in C["allowed_hosts"]

    def _who(self):
        """'user' (knows the password), 'bridge' (the ComfyUI container) or None."""
        try:
            cookie = http.cookies.SimpleCookie(self.headers.get("Cookie") or "").get(COOKIE)
        except http.cookies.CookieError:
            cookie = None
        if cookie and session_ok(cookie.value):
            return "user"
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer ") and check_password(auth[7:]):
            return "user"
        return "bridge" if _same(self.headers.get("X-Bridge-Token"), bridge_token()) else None

    def _login_cookie(self):
        return [("Set-Cookie", f"{COOKIE}={new_session()}; Path=/; HttpOnly; SameSite=Strict; "
                               f"Max-Age={int(C['login_days'] * 86400)}" + ("; Secure" if C["https"] else ""))]

    def _denied(self):
        first = first_password()
        return self._send(401, {"ok": False, "error": "login required", "login_required": True, "first_password": first,
                                "message": "First open the control panel and choose your own password." if first
                                else "Log in with the control panel password first."})

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "host not allowed: add the name you typed to ALLOWED_HOSTS in config.env"})
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, (APP / "panel.html").read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/health":
                return self._send(200, {"ok": True})
            who = self._who()
            first = first_password()
            if u.path == "/api/status" and (who != "user" or first):
                return self._send(200, {"phase": st_get("phase"), "login_required": True, "first_password": first,
                                        "choose_password": first and who == "user", "min_password": MIN_PASSWORD})
            if who is None or (who == "user" and first) or (who == "bridge" and not u.path.startswith("/api/models/jobs/")):
                return self._denied()
            if u.path == "/api/status":
                return self._send(200, status())
            if u.path == "/api/settings":
                return self._send(200, settings())
            if u.path == "/api/log":
                n = min(3000, int((q.get("n") or ["300"])[0]))
                return self._send(200, {"lines": [veil(line) for line in list(LOG)[-n:]]})
            if u.path == "/api/offers":
                return self._send(200, {"offers": offers(refresh="refresh" in q), "disks": RT.disks, "error": getattr(RT, "offers_err", None)})
            if u.path == "/api/templates":
                try:
                    return self._send(200, {"templates": templates(refresh="refresh" in q)})
                except Exception as e:
                    return self._send(502, {"error": f"could not read templates from ComfyUI: {e}"})
            if u.path.startswith("/api/models/jobs/"):
                job = RT.downloads.get(u.path.rsplit("/", 1)[-1])
                return self._send(200 if job else 404, job or {"error": "no such job"})
            return self._send(404, {"error": "not found"})
        except BrokenPipeError:
            pass

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, {"error": "host not allowed"})
        # A custom header forces a CORS preflight, so other web pages cannot trigger these.
        if self.headers.get("X-Comfy-On-Tap") != "1":
            return self._send(403, {"error": "missing X-Comfy-On-Tap header"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2_000_000:
            return self._send(413, {"error": "too large"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except ValueError:
            return self._send(400, {"error": "bad json"})
        path = urllib.parse.urlparse(self.path).path
        body = body if isinstance(body, dict) else {}
        try:
            if path == "/api/login":
                if not check_password(body.get("password")):
                    log("login refused: wrong password")
                    return self._send(403, {"ok": False, "message": "Wrong password."})
                return self._send(200, {"ok": True, "message": "Logged in."}, headers=self._login_cookie())
            if path == "/api/logout":
                return self._send(200, {"ok": True, "message": "Logged out."}, headers=[(
                    "Set-Cookie", f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")])
            who = self._who()
            if who is None or (who == "bridge" and path != "/api/models/ensure") or (
                    who == "user" and first_password() and path != "/api/settings/password"):
                return self._denied()
            return self._post(path, body)
        except Exception as e:
            log(f"POST {path} failed:\n{traceback.format_exc()}")
            return self._send(500, {"ok": False, "message": str(e)})

    def _post(self, path, body):
        if path == "/api/gpu":
            choice = str(body.get("choice") or "auto")
            if not GPU_CHOICE.match(choice):
                return self._send(400, {"ok": False, "message": "bad GPU choice"})
            set_state(gpu_choice=choice)
            o = chosen_offer()
            now = f" (now {o['brand']} {o['vram_gib']} GB, {money(o['cost_per_hour_cents'])}/h)" if o else ""
            return self._send(200, {"ok": True, "message": "GPU: " + (f"Auto: {C['gpu_match']}{now}" if choice == "auto"
                                    else f"Auto: cheapest available{now}" if choice == "cheapest"
                                    else ("saved disk, " if o and o.get("disk_id") else "")
                                    + f"{o['brand']} {o['vram_gib']} GB, {money(o['cost_per_hour_cents'])}/h" if o
                                    else "a saved disk that is not available now" if choice.startswith("disk:")
                                    else choice.replace("|", " in "))})
        if path == "/api/on":
            if body.get("gpu"):
                g = str(body["gpu"])
                if not GPU_CHOICE.match(g):
                    return self._send(400, {"ok": False, "message": "bad GPU choice"})
                set_state(gpu_choice=g)
            RT.switching = None
            preload = [str(x) for x in (body.get("preload") or C["default_preload"])][:40]
            ok, msg = start_worker(preload, body.get("models") or [])
            return self._send(200 if ok else 409, {"ok": ok, "message": msg})
        if path == "/api/switch":
            ok, msg = switch_worker(str(body.get("choice")), float(body.get("max_cents") or 0))
            return self._send(200 if ok else 409, {"ok": ok, "message": msg})
        if path == "/api/workflow":          # the workflow open in ComfyUI: how big are its models? null forgets it
            wf = body.get("workflow")
            RT.need = workflow_need(wf) if isinstance(wf, dict) else None
            return self._send(200, {"ok": True, "need": RT.need})
        if path == "/api/off":
            RT.switching = None
            ok, msg = stop_worker("turned off")
            return self._send(200, {"ok": ok, "message": msg})
        if path == "/api/idle":
            m = max(0.0, min(24 * 60.0, float(body.get("minutes", C["idle_minutes"]))))
            set_state(idle_minutes=m, last_activity=time.time())
            RT.warned.discard("idle")
            return self._send(200, {"ok": True, "message": f"Idle guard: {m:g} min" if m else "Idle guard off"})
        if path == "/api/floor":
            ok, msg = set_floor(body.get("dollars"))
            return self._send(200 if ok else 400, {"ok": ok, "message": msg})
        if path == "/api/settings/key":
            kind, key = body.get("id"), body.get("key") or ""
            if kind != "provider" and kind not in TOKENS:
                return self._send(400, {"ok": False, "message": "Unknown key."})
            key = key.strip() if isinstance(key, str) else "?"
            if not key and body.get("remove") is not True:
                return self._send(400, {"ok": False, "message": "Paste the key first."})
            if key and not KEY_TEXT.match(key):
                return self._send(400, {"ok": False, "message": "That does not look like a key: it is too short or has spaces in it."})
            ok, msg = save_provider_key(key) if kind == "provider" else save_token(kind, key)
            return self._send(200 if ok else 400, {"ok": ok, "message": msg})
        if path == "/api/creator":
            on = body.get("on") is True
            set_state(creator_mode=on)
            return self._send(200, {"ok": True, "message": "Creator mode is on: your balance is hidden." if on else "Creator mode is off."})
        if path == "/api/settings/limits":
            ok, msg = save_limits(body)
            return self._send(200 if ok else 400, {"ok": ok, "message": msg})
        if path == "/api/settings/password":
            ok, msg = change_password(body.get("current"), body.get("new"))
            return self._send(200 if ok else 400, {"ok": ok, "message": msg}, headers=self._login_cookie() if ok else ())
        if path == "/api/hold":
            m = max(0.0, min(12 * 60.0, float(body.get("minutes", 60))))
            set_state(hold_until=time.time() + m * 60 if m else 0, last_activity=time.time())
            RT.warned.discard("idle")
            return self._send(200, {"ok": True, "message": f"Idle guard paused for {m:g} min" if m else "Hold cleared"})
        if path == "/api/models/ensure":
            items = list(body.get("items") or [])
            for name in body.get("templates") or []:
                items += template_models(str(name))
            if body.get("workflow"):
                items += extract_models(body["workflow"])
            ok, bad = validate_models(items)
            if not ok:
                return self._send(400, {"ok": False, "message": "no downloadable models found", "rejected": bad})
            if st_get("phase") != "on":
                return self._send(409, {"ok": False, "message": "The GPU worker is not on."})
            job = new_download_job(ok, str(body.get("source") or "api"), bad)
            return self._send(200, {"ok": True, "job": job})
        if path == "/api/nodes/sync":
            if st_get("phase") != "on":
                return self._send(409, {"ok": False, "message": "The GPU worker is not on."})
            threading.Thread(target=sync_nodes_job, daemon=True).start()
            return self._send(200, {"ok": True, "message": "Syncing custom nodes to the worker."})
        if path == "/api/alerts/clear":
            set_state(alerts=[])
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})


def watch_certificate():
    """A new one is made by setup.sh, so say so in time. It lasts over two years and every update looks at it."""
    while True:
        cert = DATA / "tls" / "cert.pem"
        if cert.exists() and subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-checkend", str(30 * 86400)],
                                            capture_output=True).returncode:
            alert("warn", "The https certificate runs out soon", "Run the install line again (or ./setup.sh) on the server. It makes a new one.")
        time.sleep(7 * 86400)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    for d in (DATA / "state", DATA / "logs", SECRETS):
        d.mkdir(parents=True, exist_ok=True)
    os.chmod(SECRETS, 0o700)
    load_log_history()
    init_state()
    ensure_ssh_key()
    panel_password()
    bridge_token()
    log(f"controller starting; phase {STATE['phase']}, instance {STATE.get('instance_id') or '-'}; "
        f"cutoff {money(floor_cents())}, warn {money(warn_cents())}, idle {C['idle_minutes']:g} min")
    if not PROVIDER.key_present():
        log("no API key yet: add it under Settings in the control panel")
    log("no password chosen yet: open the control panel and log in with the one in the README, under Install" if first_password()
        else "the control panel password is in the data folder: controller/secrets/panel_password")
    threading.Thread(target=guard_loop, daemon=True, name="guard").start()
    threading.Thread(target=download_loop, daemon=True, name="downloads").start()
    if C["https"]:
        threading.Thread(target=watch_certificate, daemon=True, name="certificate").start()
    srv = Server(("0.0.0.0", int(_env("PORT", "8190"))), Handler)
    log("panel on :8190")
    srv.serve_forever()


if __name__ == "__main__":
    main()
