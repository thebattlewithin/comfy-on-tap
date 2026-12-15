#!/usr/bin/env python3
# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""Makes the certificate for https (setup.sh runs this in the controller's container) and prints its fingerprint.

Nobody but this server vouches for it, so a browser asks once whether to go on. It stays the same for as long as possible,
because browsers remember that answer for exactly this certificate: a new one is made only when there is none, when it
runs out within 60 days, or when the server got another name. Two years and a bit is the longest that Apple accepts.
"""
import ipaddress
import os
import pathlib
import re
import subprocess
import sys
import urllib.parse

DIR = pathlib.Path(os.environ.get("DATA_DIR", "/data")) / "tls"
DAYS = 820


def names(env=os.environ):
    """Every name and address the pages can be opened under, sorted."""
    found = {"localhost", "127.0.0.1"}
    for k in ("COMFY_PUBLIC_URL", "CONTROLLER_PUBLIC_URL"):
        found.add(urllib.parse.urlparse(env.get(k, "").strip("\"' ")).hostname or "localhost")
    found |= {x.strip().lower() for x in (env.get("ALLOWED_HOSTS", "") + "," + env.get("BIND_IP", "")).strip("\"' ").split(",")}
    return sorted(x for x in found if re.match(r"^[a-z0-9.:\-]+\Z", x) and x != "0.0.0.0")


def is_ip(name):
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def openssl(*args):
    return subprocess.run(["openssl", *args], capture_output=True, text=True)


def still_good(folder, wanted):
    cert = folder / "cert.pem"
    try:
        known = (folder / "names").read_text().split()
    except OSError:
        return False
    return (folder / "key.pem").exists() and set(wanted) <= set(known) and \
        openssl("x509", "-in", str(cert), "-noout", "-checkend", str(60 * 86400)).returncode == 0


def fingerprint(folder):
    return openssl("x509", "-in", str(folder / "cert.pem"), "-noout", "-fingerprint", "-sha256").stdout.strip().partition("=")[2]


def make(folder, wanted):
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    os.umask(0o077)
    alt = ",".join(("IP:" if is_ip(n) else "DNS:") + n for n in wanted)
    r = openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-sha256", "-days", str(DAYS),
                "-subj", "/CN=comfy-on-tap", "-keyout", str(folder / "key.new"), "-out", str(folder / "cert.new"),
                "-addext", f"subjectAltName={alt}", "-addext", "basicConstraints=critical,CA:FALSE",
                "-addext", "keyUsage=critical,digitalSignature", "-addext", "extendedKeyUsage=serverAuth")
    if r.returncode:
        sys.exit("could not make a certificate: " + r.stderr.strip()[-400:])
    for f in ("key", "cert"):
        (folder / f"{f}.new").replace(folder / f"{f}.pem")
    (folder / "names").write_text("\n".join(wanted) + "\n")


if __name__ == "__main__":
    wanted = names()
    if still_good(DIR, wanted):
        print("certificate kept")
    else:
        make(DIR, wanted)
        print("new certificate for " + ", ".join(wanted))
    print("fingerprint " + fingerprint(DIR))
