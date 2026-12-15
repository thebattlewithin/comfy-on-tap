# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""comfy-on-tap: GPU power button for an always-on ComfyUI server.

Adds a power button to ComfyUI's top bar (web/power.js) and proxies a few routes to the
controller container, which rents, sets up and terminates the GPU worker:

  GET  /ontap/status                 -> controller /api/status
  POST /ontap/login                  -> controller /api/login (sets the login cookie)
  POST /ontap/on|off|hold|idle|gpu|floor -> controller /api/<same>
  POST /ontap/models                 -> controller /api/models/ensure (download a workflow's models)

The browser's login cookie is passed on, and the controller decides what it allows. ComfyUI itself has no
login, so everything here that costs money needs the control panel password.
"""
import os

import aiohttp
from aiohttp import web
from server import PromptServer

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
WEB_DIRECTORY = "./web"

CONTROLLER = os.environ.get("CONTROLLER_URL", "http://controller:8190").rstrip("/")
PANEL = os.environ.get("CONTROLLER_PUBLIC_URL", "")
COOKIE = "comfy_on_tap"               # the controller's login cookie (see controller.py)
routes = PromptServer.instance.routes


async def _proxy(request, method, path, body=None, timeout=30):
    headers = {"X-Comfy-On-Tap": "1"}
    cookie = request.cookies.get(COOKIE)
    if cookie:
        headers["Cookie"] = f"{COOKIE}={cookie}"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.request(method, CONTROLLER + path, json=body, headers=headers) as r:
                data = await r.read()
                out = web.Response(body=data, status=r.status, content_type="application/json")
                for c in r.headers.getall("Set-Cookie", []):
                    out.headers.add("Set-Cookie", c)
                return out
    except Exception as e:
        return web.json_response({"ok": False, "message": f"controller not reachable: {e}"}, status=502)


@routes.get("/ontap/status")
async def ontap_status(request):
    return await _proxy(request, "GET", "/api/status", timeout=10)


@routes.get("/ontap/offers")
async def ontap_offers(request):
    """A fresh list of free GPUs (the refresh button next to the GPU dropdown)."""
    return await _proxy(request, "GET", "/api/offers?refresh=1", timeout=60)


@routes.get("/ontap/config")
async def ontap_config(request):
    return web.json_response({"panel_url": PANEL})


def _same_origin(request):
    """ComfyUI only checks Origin for loopback hosts, and these routes cost money: require a JSON
    body (cross-site forms cannot send one without a CORS preflight) and a matching Origin."""
    if not request.content_type.startswith("application/json"):
        return False
    origin = request.headers.get("Origin")
    if origin:
        from urllib.parse import urlparse
        return urlparse(origin).netloc.lower() == request.host.lower()
    return True


@routes.post("/ontap/{action}")
async def ontap_action(request):
    if not _same_origin(request):
        return web.json_response({"ok": False, "message": "cross-site request refused"}, status=403)
    action = request.match_info["action"]
    path = {"on": "/api/on", "off": "/api/off", "hold": "/api/hold", "idle": "/api/idle",
            "models": "/api/models/ensure", "nodes": "/api/nodes/sync", "gpu": "/api/gpu",
            "floor": "/api/floor", "workflow": "/api/workflow", "switch": "/api/switch", "creator": "/api/creator", "login": "/api/login"}.get(action)
    if not path:
        return web.json_response({"ok": False, "message": "unknown action"}, status=404)
    body = await request.json() if request.can_read_body else {}
    return await _proxy(request, "POST", path, body, timeout=60)
