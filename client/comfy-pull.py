#!/usr/bin/env python3
# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""comfy-pull: copies finished ComfyUI outputs from the server to a folder on this Mac and shows the GPU
controller's alerts (low balance, idle shutdown, ...) as macOS notifications.

launchd runs it every minute (see install-mac.sh). Each file is copied once: a ledger remembers
what was copied, so files you delete or move after importing into a video editor do not come back.
Files appear in the destination only when complete (they are copied to a hidden folder first).

  comfy-pull.py            one pass (what launchd runs)
  comfy-pull.py --list     show what would be copied
  comfy-pull.py --reset    forget the ledger (the next pass copies everything again)

Settings in ~/.config/comfy-on-tap/client.conf as KEY=value lines (install-mac.sh writes HOST and
CONTROLLER); defaults below. Alerts need the password that `gustav-tap login` saves.
Standard library only; works with the macOS python3 (3.9).
"""
import fcntl
import json
import os
import pathlib
import shlex
import subprocess
import sys
import time

CONF_DIR = pathlib.Path("~/.config/comfy-on-tap").expanduser()
DEFAULTS = {
    "HOST": "",                       # user@server, reached with an SSH key
    "REMOTE_DIR": "comfy-on-tap/data/output",   # on the server; relative to the home folder, or absolute
    "DEST": "~/ComfyUI Exports",
    "CONTROLLER": "",                 # https://server:8190
    "SETTLE_SECONDS": "20",           # skip files changed in the last N seconds (still being written)
    "EXTENSIONS": "",                 # e.g. mp4,mov,webm,png  (empty = everything)
    "STRIP_PREFIX": "cloudrift/",     # the bridge saves worker outputs under output/cloudrift/
    "NOTIFY_NEW_FILES": "1",
    "NOTIFY_ALERTS": "1",
}


def conf():
    c = dict(DEFAULTS)
    f = CONF_DIR / "client.conf"
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                c[k.strip()] = v.strip().strip('"')
    return c


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


def notify(title, text, sound=False):
    script = "display notification %s with title %s%s" % (
        json.dumps(text[:240]), json.dumps(title[:120]), ' sound name "Submarine"' if sound else "")
    subprocess.run(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def ssh(c, remote, **kw):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
                           c["HOST"], remote], **kw)


# ----------------------------------------------------------------------------- alerts
def check_alerts(c):
    try:
        pw = (CONF_DIR / "password").read_text().strip()
    except OSError:
        pw = ""
    if not c["CONTROLLER"] or not pw:
        return                                              # no `gustav-tap login` yet: copy files only
    seen_f = CONF_DIR / "alerts-seen.json"
    # /usr/bin/curl, not urllib: macOS Local Network privacy blocks python3 started by launchd from
    # reaching LAN hosts ("No route to host"); Apple's own binaries (curl, ssh) are exempt.
    pem = CONF_DIR / "server.pem"                           # the server's own certificate, accepted at gustav-tap login
    own = ["--cacert", str(pem)] if pem.exists() else []
    p = subprocess.run(["/usr/bin/curl", "-fsS", "-m", "8", *own, "-K", "-", c["CONTROLLER"].rstrip("/") + "/api/status"],
                       input='header = "Authorization: Bearer %s"\n' % pw.replace("\\", "\\\\").replace('"', '\\"'),
                       capture_output=True, text=True)     # on stdin, so the password is not in the process list
    if p.returncode != 0:
        log("controller not reachable: %s" % (p.stderr.strip() or "curl exit %d" % p.returncode))
        return
    try:
        st = json.loads(p.stdout)
    except ValueError:
        log("controller sent no JSON (does the server use https now? then run gustav-tap login again)")
        return
    if st.get("login_required"):
        log("the controller refused the saved password; run gustav-tap login again")
        return
    alerts = st.get("alerts") or []
    try:
        seen = set(json.loads(seen_f.read_text()))
        first = False
    except (OSError, ValueError):
        seen, first = set(), True
    for a in alerts:
        if a["id"] in seen:
            continue
        seen.add(a["id"])
        if first or c["NOTIFY_ALERTS"] != "1":
            continue
        if a.get("level") in ("warn", "error") or "terminated" in a.get("title", "").lower() or "is on" in a.get("title", ""):
            notify("ComfyUI GPU: " + a["title"], a.get("text") or "", sound=a.get("level") in ("warn", "error"))
    ids = [a["id"] for a in alerts]
    seen_f.write_text(json.dumps([i for i in seen if i in ids] or ids))


# ----------------------------------------------------------------------------- files
def ledger_path():
    return CONF_DIR / "pulled.tsv"


def read_ledger():
    led = {}
    try:
        for line in ledger_path().read_text().splitlines():
            p = line.split("\t")
            if len(p) == 4:
                led[p[0]] = (int(p[1]), p[2], p[3])
    except OSError:
        pass
    return led


def write_ledger(led):
    tmp = ledger_path().with_suffix(".tmp")
    tmp.write_text("".join("%s\t%d\t%s\t%s\n" % (k, v[0], v[1], v[2]) for k, v in sorted(led.items())))
    tmp.replace(ledger_path())


def remote_files(c):
    q = shlex.quote(c["REMOTE_DIR"])
    p = ssh(c, "date +%%s; cd %s 2>/dev/null && find . -type f ! -name '*.part' ! -name '.*' -printf '%%P\\t%%s\\t%%T@\\n'" % q,
            capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError("listing on the server failed: %s" % p.stderr.strip()[-300:])
    lines = p.stdout.splitlines()
    now = float(lines[0])
    out = []
    for line in lines[1:]:
        parts = line.rsplit("\t", 2)
        if len(parts) == 3:
            out.append((parts[0], int(parts[1]), parts[2]))
    return now, out


def local_name(c, rel):
    pre = c["STRIP_PREFIX"]
    return rel[len(pre):] if pre and rel.startswith(pre) else rel


def unique(dest):
    if not dest.exists():
        return dest
    stem, suf, i = dest.stem, dest.suffix, 1
    while True:
        cand = dest.with_name("%s_%d%s" % (stem, i, suf))
        if not cand.exists():
            return cand
        i += 1


def pull(c, list_only=False):
    dest_root = pathlib.Path(c["DEST"]).expanduser()
    exts = {e.strip().lower().lstrip(".") for e in c["EXTENSIONS"].split(",") if e.strip()}
    now, files = remote_files(c)
    led = read_ledger()
    settle = float(c["SETTLE_SECONDS"])
    todo = []
    for rel, size, mtime in files:
        if exts and rel.rsplit(".", 1)[-1].lower() not in exts:
            continue
        if now - float(mtime) < settle:
            continue
        old = led.get(rel)
        if old and old[0] == size and old[1] == mtime:
            continue
        todo.append((rel, size, mtime))
    if list_only:
        for rel, size, _ in todo:
            print("%10.1f MB  %s" % (size / 1e6, rel))
        print("%d file(s) to copy into %s" % (len(todo), dest_root))
        return
    if not todo:
        return
    dest_root.mkdir(parents=True, exist_ok=True)
    incoming = dest_root / ".incoming"
    incoming.mkdir(exist_ok=True)
    done = []
    for i in range(0, len(todo), 100):
        batch = todo[i:i + 100]
        names = b"".join(rel.encode() + b"\0" for rel, _, _ in batch)
        q = shlex.quote(c["REMOTE_DIR"])
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", c["HOST"],
               "cd %s && tar -cf - --null -T -" % q]
        src = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        tar = subprocess.Popen(["tar", "-xf", "-", "-C", str(incoming)], stdin=src.stdout)
        src.stdout.close()
        src.stdin.write(names)
        src.stdin.close()
        tar.wait()
        src.wait()
        if src.returncode != 0 or tar.returncode != 0:
            log("copy batch failed (ssh %s, tar %s); will retry next run" % (src.returncode, tar.returncode))
            break
        for rel, size, mtime in batch:
            got = incoming / rel
            if not got.is_file() or got.stat().st_size != size:
                log("incomplete copy of %s; will retry" % rel)
                continue
            target = dest_root / local_name(c, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target = unique(target)
            os.replace(got, target)
            led[rel] = (size, mtime, time.strftime("%Y-%m-%dT%H:%M:%S"))
            done.append((rel, size, target))
    write_ledger(led)
    for p in sorted(incoming.rglob("*"), reverse=True):          # tidy empty folders
        try:
            p.rmdir()
        except OSError:
            pass
    if done:
        total = sum(s for _, s, _ in done)
        log("copied %d file(s), %.1f MB" % (len(done), total / 1e6))
        for rel, _, target in done:
            log("  %s -> %s" % (rel, target))
        if c["NOTIFY_NEW_FILES"] == "1":
            vids = sum(1 for _, _, t in done if t.suffix.lower() in (".mp4", ".mov", ".webm", ".mkv", ".gif"))
            what = "%d video(s), %d other file(s)" % (vids, len(done) - vids) if vids else "%d file(s)" % len(done)
            notify("ComfyUI: new output", "%s copied to %s" % (what, dest_root.name))


def main():
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    c = conf()
    if "--reset" in sys.argv:
        try:
            ledger_path().unlink()
        except OSError:
            pass
        print("ledger cleared")
        return
    lock = open(CONF_DIR / "pull.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return                                              # a previous run is still copying
    if not c["HOST"]:
        sys.exit("set HOST=user@server in %s" % (CONF_DIR / "client.conf"))
    if "--list" in sys.argv:
        pull(c, list_only=True)
        return
    check_alerts(c)
    try:
        pull(c)
    except PermissionError as e:
        log("macOS refused access to %s (%s). Allow python3 under System Settings > Privacy & Security > "
            "Files and Folders, or set DEST in %s to a folder outside Desktop/Documents/Downloads."
            % (c["DEST"], e, CONF_DIR / "client.conf"))
    except Exception as e:
        log("pull failed: %s" % e)


if __name__ == "__main__":
    main()
