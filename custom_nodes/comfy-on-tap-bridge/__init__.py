# Copyright (C) 2026 thebattlewithin
# SPDX-License-Identifier: AGPL-3.0-only
"""comfy-on-tap bridge: runs this ComfyUI's workflows on the rented GPU worker.

While the controller's SSH tunnel to the worker is up, workflows queued in this
ComfyUI run on the remote GPU instead:

* the frontend's POST /prompt is redirected to /cloudrift/prompt (see web/bridge.js)
* input files the workflow references are uploaded to the worker first
* the worker's progress, previews and results are relayed to this browser tab
* every output file is downloaded into this ComfyUI's output folder (output/cloudrift/...)
  and the finished job is added to the local queue history
* /cloudrift/object_info merges the worker's node definitions and model lists into the
  local ones, so models that exist only on the worker can be picked in the UI
* before a workflow runs, model files it embeds download links for (official templates do) and that
  the worker lacks are downloaded onto the worker by the controller, then the workflow is submitted
"""
import asyncio
import copy
import json
import logging
import mimetypes
import os
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

import folder_paths
from server import PromptServer

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
WEB_DIRECTORY = "./web"

log = logging.getLogger("cloudrift")
STATE_DIR = Path(os.environ.get("COMFY_ON_TAP_STATE", "/state"))      # the controller's state folder, read-only
STATE_FILE = STATE_DIR / "state.json"
DEFAULT_PORT = int(os.environ.get("CLOUDRIFT_LOCAL_PORT", "8189"))
WORKER_HOST = os.environ.get("CLOUDRIFT_WORKER_HOST", "127.0.0.1")
CONTROLLER_URL = os.environ.get("CONTROLLER_URL", "").rstrip("/")
OUTPUT_PREFIX = "cloudrift"          # remote outputs land in output/cloudrift/<remote subfolder>/
RELAY = {"execution_start", "execution_cached", "executing", "progress", "progress_state",
         "executed", "execution_success", "execution_error", "execution_interrupted", "progress_text"}


def read_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _safe_join(base, *parts):
    """Join remote-supplied path parts under base; refuse anything that escapes it."""
    base = os.path.realpath(base)
    p = os.path.realpath(os.path.join(base, *[x for x in parts if x]))
    if os.path.commonpath([base, p]) != base:
        raise ValueError(f"unsafe path from worker: {parts}")
    return p


class Bridge:
    def __init__(self, server):
        self.server = server
        self.client_id = f"cloudrift-bridge-{uuid.uuid4().hex[:12]}"
        self.session = None
        self.connected = False
        self.stats = None
        self.instance_id = None
        self.last_error = None
        self.jobs = {}            # prompt_id -> job dict
        self.current = None       # prompt_id currently executing on the worker
        self.uploaded = {}        # (type, subfolder, name) -> (size, mtime), per instance
        self.file_map = {}        # (type, subfolder, name) on worker -> local output item
        self.remote_defs = None
        self.remote_defs_at = 0.0
        self.connected_event = asyncio.Event()
        self.task = None

    # ---------------------------------------------------------------- connection
    def base(self):
        return f"http://{WORKER_HOST}:{int(read_state().get('local_port') or DEFAULT_PORT)}"

    def configured(self):
        return bool(read_state().get("instance_id"))

    def status(self):
        st = read_state()
        dev = ((self.stats or {}).get("devices") or [{}])[0]
        return {
            "configured": bool(st.get("instance_id")),
            "connected": self.connected,
            "instance_id": st.get("instance_id"),
            "instance_type": st.get("instance_type"),
            "cost_per_hour_cents": st.get("cost_per_hour_cents"),
            "rented_at": st.get("rented_at"),
            "idle_minutes": st.get("idle_minutes"),
            "idle_action": st.get("idle_action"),
            "gpu": dev.get("name"),
            "vram_total": dev.get("vram_total"),
            "vram_free": dev.get("vram_free"),
            "comfyui_version": ((self.stats or {}).get("system") or {}).get("comfyui_version"),
            "jobs": [{"prompt_id": k, "status": v["status"]} for k, v in self.jobs.items() if not v.get("final")],
            "last_error": self.last_error,
        }

    async def broadcast_status(self):
        await self.server.send_json("cloudrift.status", self.status())

    def start(self):
        """Called from the server's running event loop (startup hook or a request)."""
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=5))
        if self.task is None:
            self.task = asyncio.get_event_loop().create_task(self.run())

    async def run(self):
        while True:
            try:
                if self.configured():
                    await self.connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # tunnel down, worker restarting, ...
                msg = f"{e.__class__.__name__}: {e}"
                if msg != self.last_error:
                    log.info("[cloudrift] worker not reachable: %s", msg)
                self.last_error = msg
            if self.connected:
                self.connected = False
                self.connected_event.clear()
                log.warning("[cloudrift] worker disconnected")
                await self.broadcast_status()
            await asyncio.sleep(3)

    async def connect_once(self):
        base = self.base()
        async with self.session.get(base + "/system_stats", timeout=aiohttp.ClientTimeout(total=5)) as r:
            r.raise_for_status()
            self.stats = await r.json()
        st = read_state()
        if st.get("instance_id") != self.instance_id:
            # A new worker: nothing was uploaded to it yet, and its output counters restart at
            # _00001, so earlier remote->local file mappings no longer apply.
            self.instance_id = st.get("instance_id")
            self.uploaded.clear()
            self.file_map.clear()
            self.remote_defs = None
        ws_url = base.replace("http://", "ws://") + f"/ws?clientId={self.client_id}"
        async with self.session.ws_connect(ws_url, heartbeat=30, max_msg_size=0) as ws:
            self.connected = True
            self.last_error = None
            self.connected_event.set()
            dev = (self.stats.get("devices") or [{}])[0]
            log.info("[cloudrift] connected to worker: %s", dev.get("name"))
            await self.broadcast_status()
            asyncio.get_event_loop().create_task(self.reconcile())
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        await self.on_json(json.loads(msg.data))
                    except Exception:
                        log.exception("[cloudrift] failed to relay a message")
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    await self.on_binary(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break

    # ---------------------------------------------------------------- relay
    async def send_to(self, sid, event, data):
        if sid in self.server.sockets:
            await self.server.send_json(event, data, sid)
        else:                                   # the tab reconnected under a new id
            await self.server.send_json(event, data)

    async def on_json(self, m):
        t, d = m.get("type"), m.get("data") or {}
        if t == "status":
            if any(not j.get("final") for j in self.jobs.values()):
                await self.server.send_json("status", d)
            return
        if t not in RELAY:
            return
        pid = d.get("prompt_id")
        job = self.jobs.get(pid)
        if job is None:
            return
        if t == "execution_start":
            job["status"] = "running"
            self.current = pid
            await self.broadcast_status()
        elif t == "executed":
            d = dict(d)
            d["output"] = await self.localize_outputs(d.get("output") or {})
        elif t in ("execution_success", "execution_error", "execution_interrupted"):
            await self.finalize(pid, "success" if t == "execution_success" else "error")
        await self.send_to(job["sid"], t, d)
        if t in ("execution_success", "execution_error", "execution_interrupted"):
            await self.broadcast_status()

    async def on_binary(self, raw):
        job = self.jobs.get(self.current)
        sid = job["sid"] if job else None
        targets = [self.server.sockets[sid]] if sid in self.server.sockets else list(self.server.sockets.values())
        for ws in targets:
            try:
                await ws.send_bytes(raw)
            except Exception:
                pass

    # ---------------------------------------------------------------- files
    async def localize_outputs(self, outputs):
        """Download every file in a node's output dict and point the entries at the local copies."""
        out = {}
        for key, items in outputs.items():
            if isinstance(items, list):
                new = []
                for it in items:
                    if isinstance(it, dict) and it.get("filename") and it.get("type", "output") in ("output", "temp"):
                        try:
                            it = await self.fetch_file(it)
                        except Exception as e:
                            log.error("[cloudrift] could not download %s: %s", it.get("filename"), e)
                    new.append(it)
                out[key] = new
            else:
                out[key] = items
        return out

    async def fetch_file(self, item):
        typ, sub, name = item.get("type", "output"), item.get("subfolder") or "", item["filename"]
        k = (typ, sub, name)
        if k in self.file_map:
            return {**item, **self.file_map[k]}
        root = folder_paths.get_output_directory() if typ == "output" else folder_paths.get_temp_directory()
        local_sub = os.path.join(OUTPUT_PREFIX, sub) if typ == "output" else sub
        dest_dir = _safe_join(root, local_sub)
        os.makedirs(dest_dir, exist_ok=True)
        stem, ext = os.path.splitext(os.path.basename(name))
        local_name, i = stem + ext, 1
        while os.path.exists(os.path.join(dest_dir, local_name)):   # a new worker restarts its counters
            local_name, i = f"{stem}_{i}{ext}", i + 1
        dest = _safe_join(dest_dir, local_name)
        url = self.base() + "/view?" + urlencode({"filename": name, "subfolder": sub, "type": typ})
        tmp = dest + ".part"
        async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=3600)) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 20):
                    f.write(chunk)
        os.replace(tmp, dest)
        mapped = {"filename": local_name, "subfolder": local_sub.replace(os.sep, "/").strip("/"), "type": typ}
        self.file_map[k] = mapped
        log.info("[cloudrift] saved %s", os.path.relpath(dest, root))
        return {**item, **mapped}

    def referenced_files(self, prompt):
        found = set()
        for node in prompt.values():
            for v in (node.get("inputs") or {}).values():
                if not isinstance(v, str) or not v or len(v) > 400 or "\n" in v or "://" in v:
                    continue
                try:
                    if folder_paths.exists_annotated_filepath(v) and os.path.isfile(folder_paths.get_annotated_filepath(v)):
                        found.add(v)
                except Exception:
                    pass
        return found

    async def upload_inputs(self, prompt):
        for ref in self.referenced_files(prompt):
            path = folder_paths.get_annotated_filepath(ref)
            name, _ = folder_paths.annotated_filepath(ref)
            typ = "output" if ref.endswith("[output]") else "temp" if ref.endswith("[temp]") else "input"
            sub, fname = os.path.split(name.replace("\\", "/"))
            st = os.stat(path)
            k = (typ, sub, fname)
            if self.uploaded.get(k) == (st.st_size, st.st_mtime):
                continue
            form = aiohttp.FormData(quote_fields=False)      # or "my image.png" arrives as "my%20image.png" and is not found
            ctype = mimetypes.guess_type(fname)[0] or "application/octet-stream"
            with open(path, "rb") as f:
                form.add_field("image", f.read(), filename=fname, content_type=ctype)
            form.add_field("subfolder", sub)
            form.add_field("type", typ)
            form.add_field("overwrite", "true")
            async with self.session.post(self.base() + "/upload/image", data=form,
                                         timeout=aiohttp.ClientTimeout(total=1800)) as r:
                if r.status != 200:
                    raise RuntimeError(f"upload of {ref} failed: HTTP {r.status} {await r.text()}")
                saved = (await r.json()).get("name")
                if saved != fname:
                    raise RuntimeError(f"upload of {ref} failed: the worker saved it as {saved!r}")
            self.uploaded[k] = (st.st_size, st.st_mtime)
            log.info("[cloudrift] uploaded %s (%d KB)", ref, st.st_size // 1024)

    # ---------------------------------------------------------------- history
    async def finalize(self, pid, status_str):
        job = self.jobs.get(pid)
        if not job or job.get("final"):
            return
        job["final"] = True
        job["status"] = status_str
        if self.current == pid:
            self.current = None
        entry = None
        try:
            async with self.session.get(f"{self.base()}/history/{pid}", timeout=aiohttp.ClientTimeout(total=30)) as r:
                entry = (await r.json()).get(pid)
        except Exception as e:
            log.warning("[cloudrift] could not read worker history for %s: %s", pid, e)
        outputs = {}
        if entry:
            for node_id, out in (entry.get("outputs") or {}).items():
                outputs[node_id] = await self.localize_outputs(out) if isinstance(out, dict) else out
        prompt = tuple(entry["prompt"][:5]) if entry and entry.get("prompt") else \
            (job["number"], pid, job["prompt"], job["extra_data"], [])
        status = (entry or {}).get("status") or {"status_str": status_str, "completed": status_str == "success",
                                                  "messages": []}
        q = self.server.prompt_queue
        with q.mutex:
            q.history[pid] = {"prompt": prompt, "outputs": outputs, "status": status,
                              "meta": (entry or {}).get("meta", {}),
                              "cloudrift": {"instance_id": self.instance_id}}
        self.server.queue_updated()

    async def reconcile(self):
        """After a reconnect: finish jobs that completed while the tunnel was down, and fail
        jobs the worker no longer knows (it restarted, or it is a different worker)."""
        queued = None
        for pid, job in list(self.jobs.items()):
            if job.get("final") or job.get("status") == "downloading":   # not on the worker yet
                continue
            try:
                async with self.session.get(f"{self.base()}/history/{pid}", timeout=aiohttp.ClientTimeout(total=30)) as r:
                    entry = (await r.json()).get(pid)
                if not entry:
                    if queued is None:
                        async with self.session.get(f"{self.base()}/queue", timeout=aiohttp.ClientTimeout(total=30)) as r:
                            q = await r.json()
                        queued = {item[1] for item in q.get("queue_running", []) + q.get("queue_pending", [])}
                    if pid not in queued:
                        log.warning("[cloudrift] worker lost job %s (restarted?); marking it failed", pid)
                        await self.finalize(pid, "error")
                        await self.send_to(job["sid"], "execution_error", {
                            "prompt_id": pid, "node_id": None, "node_type": "", "executed": [],
                            "exception_message": "The GPU worker lost this job (it restarted or was replaced).",
                            "exception_type": "CloudRiftWorkerLost", "traceback": [],
                            "current_inputs": {}, "current_outputs": {}, "timestamp": int(time.time() * 1000)})
                    continue
                for node_id, out in (entry.get("outputs") or {}).items():
                    if isinstance(out, dict):
                        await self.send_to(job["sid"], "executed", {"node": node_id, "display_node": node_id,
                                                                    "output": await self.localize_outputs(out),
                                                                    "prompt_id": pid})
                ok = (entry.get("status") or {}).get("status_str") == "success"
                await self.finalize(pid, "success" if ok else "error")
                await self.send_to(job["sid"], "execution_success" if ok else "execution_error",
                                   {"prompt_id": pid, "timestamp": int(time.time() * 1000)})
            except Exception as e:
                log.warning("[cloudrift] reconcile %s: %s", pid, e)
        await self.broadcast_status()

    # ---------------------------------------------------------------- node definitions
    async def remote_object_info(self, refresh=False):
        if not self.connected:
            return None
        if self.remote_defs is None or refresh or time.time() - self.remote_defs_at > 15:
            async with self.session.get(self.base() + "/object_info", timeout=aiohttp.ClientTimeout(total=60)) as r:
                r.raise_for_status()
                self.remote_defs = await r.json()
                self.remote_defs_at = time.time()
        return self.remote_defs


def _combo_values(spec):
    """Returns (list, setter) for a combo input spec, old or new style, else (None, None)."""
    if not isinstance(spec, list) or not spec:
        return None, None
    if isinstance(spec[0], list):
        return spec[0], lambda v: spec.__setitem__(0, v)
    if spec[0] == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict) and isinstance(spec[1].get("options"), list):
        return spec[1]["options"], lambda v: spec[1].__setitem__("options", v)
    return None, None


def merge_object_info(local, remote):
    merged = dict(local)
    for name, rdef in remote.items():
        ldef = merged.get(name)
        if ldef is None:                                    # node that only the worker has
            rdef = copy.deepcopy(rdef)
            rdef["description"] = ((rdef.get("description") or "") + " (on the GPU worker only)").strip()
            merged[name] = rdef
            continue
        ldef = copy.deepcopy(ldef)
        for section in ("required", "optional"):
            lin = (ldef.get("input") or {}).get(section) or {}
            rin = (rdef.get("input") or {}).get(section) or {}
            for inp, lspec in lin.items():
                lvals, setter = _combo_values(lspec)
                rvals, _ = _combo_values(rin.get(inp))
                if lvals is not None and rvals is not None:
                    seen = set(map(str, lvals))
                    setter(list(lvals) + [v for v in rvals if str(v) not in seen])
        merged[name] = ldef
    return merged


bridge = Bridge(PromptServer.instance)
routes = PromptServer.instance.routes


def _error(status, message, details=""):
    return web.json_response({"error": {"type": "cloudrift", "message": message, "details": details,
                                        "extra_info": {}}, "node_errors": {}}, status=status)


@routes.get("/cloudrift/status")
async def cloudrift_status(request):
    bridge.start()
    return web.json_response(bridge.status())


@routes.post("/cloudrift/prompt")
async def cloudrift_prompt(request):
    bridge.start()
    if not bridge.connected and bridge.configured():
        try:
            await asyncio.wait_for(bridge.connected_event.wait(), 8)
        except asyncio.TimeoutError:
            pass
    if not bridge.connected:
        return _error(503, "The GPU worker is not on",
                      "Turn it on with the power button in the top bar (or the control panel on port 8190) "
                      "and wait until it is green, or switch Settings > comfy-on-tap > Run workflows on to 'local' "
                      "(a server without a GPU is slow).")
    body = await request.json()
    prompt = body.get("prompt")
    if not isinstance(prompt, dict):
        return _error(400, "no prompt in request")
    try:
        await bridge.upload_inputs(prompt)
    except Exception as e:
        return _error(502, "could not upload input files to the GPU worker", str(e))
    pid = str(uuid.uuid4())
    extra = body.get("extra_data") or {}
    extra.setdefault("create_time", int(time.time() * 1000))
    payload = {"prompt": prompt, "prompt_id": pid, "client_id": bridge.client_id, "extra_data": extra}
    for k in ("front", "number", "partial_execution_targets"):
        if k in body:
            payload[k] = body[k]
    bridge.jobs[pid] = {"sid": body.get("client_id"), "status": "pending", "created": time.time(),
                        "prompt": prompt, "extra_data": extra, "number": body.get("number", 0)}
    # Models the workflow links to but the worker lacks are downloaded first, then it is submitted.
    try:
        missing = await missing_models(prompt, extra) if CONTROLLER_URL else []
    except Exception as e:
        log.warning("[cloudrift] model check failed, submitting anyway: %s", e)
        missing = []
    if missing:
        try:
            res = await controller("POST", "/api/models/ensure", {"items": missing, "source": "run"})
            job_id = res["job"]["id"]
        except Exception as e:
            bridge.jobs.pop(pid, None)
            return _error(502, "Could not start downloading this workflow's models on the worker", str(e))
        bridge.jobs[pid]["status"] = "downloading"
        log.info("[cloudrift] %s waits for %d model download(s) (job %s)", pid, len(missing), job_id)
        asyncio.get_event_loop().create_task(submit_after_download(pid, payload, job_id, body.get("client_id"), missing))
        await bridge.broadcast_status()
        return web.json_response({"prompt_id": pid, "number": body.get("number", 0), "node_errors": {}})
    try:
        async with bridge.session.post(bridge.base() + "/prompt", json=payload,
                                       timeout=aiohttp.ClientTimeout(total=60)) as r:
            text, code = await r.text(), r.status
    except Exception as e:
        bridge.jobs.pop(pid, None)
        return _error(502, "The GPU worker did not accept the prompt", str(e))
    if code != 200:
        bridge.jobs.pop(pid, None)
    else:
        await bridge.broadcast_status()
    return web.Response(text=text, status=code, content_type="application/json")


def bridge_token():
    """Lets the controller recognise this container. It allows model downloads, not turning the GPU on."""
    try:
        return (STATE_DIR / "bridge_token").read_text().strip()
    except OSError:
        return ""


async def controller(method, path, body=None, timeout=30):
    async with bridge.session.request(method, CONTROLLER_URL + path, json=body,
                                      headers={"X-Comfy-On-Tap": "1", "X-Bridge-Token": bridge_token()},
                                      timeout=aiohttp.ClientTimeout(total=timeout)) as r:
        j = await r.json(content_type=None)
        if r.status != 200:
            raise RuntimeError(j.get("message") or j.get("error") or f"HTTP {r.status}")
        return j


def _workflow_models(extra):
    """(directory, file name) -> download URL, from the workflow's node.properties.models (and subgraphs)."""
    wf = ((extra or {}).get("extra_pnginfo") or {}).get("workflow") or {}
    found = {}

    def walk(g, depth=0):
        if depth > 8 or not isinstance(g, dict):
            return
        for n in g.get("nodes") or []:
            for m in ((n.get("properties") or {}).get("models") or []):
                if isinstance(m, dict) and m.get("name") and m.get("url") and m.get("directory"):
                    found[(m["directory"], m["name"])] = m["url"]
        for sg in ((g.get("definitions") or {}).get("subgraphs") or []):
            walk(sg, depth + 1)
    walk(wf)
    return found


async def missing_models(prompt, extra):
    """Linked model files that this prompt actually uses and the worker does not have."""
    wanted = _workflow_models(extra)
    if not wanted:
        return []
    used = set()
    for node in prompt.values():
        for v in (node.get("inputs") or {}).values():
            if isinstance(v, str) and len(v) < 400:
                used.add(v)
                used.add(v.replace("\\", "/").rsplit("/", 1)[-1])
    have, out = {}, []
    for (d, name), url in wanted.items():
        if name not in used:
            continue
        if d not in have:
            try:
                async with bridge.session.get(f"{bridge.base()}/models/{d}", timeout=aiohttp.ClientTimeout(total=15)) as r:
                    have[d] = ({x.replace("\\", "/").rsplit("/", 1)[-1] for x in await r.json()}
                               if r.status == 200 else None)
            except Exception:
                have[d] = None              # unknown folder: let the controller check the disk
        if have[d] is None or name not in have[d]:
            out.append({"directory": d, "name": name, "url": url})
    return out


async def submit_after_download(pid, payload, job_id, sid, items):
    try:
        while True:
            await asyncio.sleep(3)
            j = await controller("GET", f"/api/models/jobs/{job_id}")
            await bridge.send_to(sid, "ontap.download", {
                "prompt_id": pid, "state": j.get("state"), "bytes_done": j.get("bytes_done"),
                "bytes_total": j.get("bytes_total"), "done_files": j.get("done_files"), "files": len(items),
                "names": [m["name"] for m in items], "error": j.get("error")})
            if j.get("state") == "done":
                break
            if j.get("state") == "error":
                raise RuntimeError(j.get("error") or "download failed")
        bridge.remote_defs = None                   # the worker has new model files now
        async with bridge.session.post(bridge.base() + "/prompt", json=payload,
                                       timeout=aiohttp.ClientTimeout(total=60)) as r:
            text, code = await r.text(), r.status
        if code != 200:
            raise RuntimeError(f"the worker rejected the workflow: {text[:800]}")
        if pid in bridge.jobs:
            bridge.jobs[pid]["status"] = "pending"
        log.info("[cloudrift] %s submitted after the downloads", pid)
        await bridge.broadcast_status()
    except Exception as e:
        log.error("[cloudrift] %s: %s", pid, e)
        await bridge.finalize(pid, "error")
        await bridge.send_to(sid, "execution_error", {
            "prompt_id": pid, "node_id": None, "node_type": "", "executed": [],
            "exception_message": f"Model download for this workflow failed: {e}",
            "exception_type": "ModelDownloadFailed", "traceback": [],
            "current_inputs": {}, "current_outputs": {}, "timestamp": int(time.time() * 1000)})


async def _forward(path, body):
    if not bridge.connected:
        return web.json_response({"forwarded": False})
    async with bridge.session.post(bridge.base() + path, json=body, timeout=aiohttp.ClientTimeout(total=30)) as r:
        return web.Response(text=await r.text(), status=r.status, content_type="application/json")


@routes.post("/cloudrift/interrupt")
async def cloudrift_interrupt(request):
    body = await request.json() if request.can_read_body else {}
    return await _forward("/interrupt", body or {})


@routes.post("/cloudrift/queue")
async def cloudrift_queue(request):
    return await _forward("/queue", await request.json())


@routes.post("/cloudrift/jobs/{job_id}/cancel")
async def cloudrift_cancel(request):
    return await _forward(f"/api/jobs/{request.match_info['job_id']}/cancel", {})


@routes.post("/cloudrift/object_info/invalidate")
async def cloudrift_object_info_invalidate(request):
    """The page calls this when models were downloaded to the worker (the GPU button's download),
    so its next /object_info lists them without waiting for the cache to expire."""
    bridge.remote_defs = None
    return web.json_response({"ok": True})


@routes.get("/cloudrift/object_info")
async def cloudrift_object_info(request):
    bridge.start()
    if not bridge.connected and bridge.configured():
        try:
            await asyncio.wait_for(bridge.connected_event.wait(), 4)
        except asyncio.TimeoutError:
            pass
    # Local definitions: ask this same server, with the caller's headers (user, auth).
    headers = {k: v for k, v in request.headers.items() if k.lower() in ("cookie", "authorization", "comfy-user")}
    local_url = f"{request.scheme}://{request.host}/api/object_info"
    async with bridge.session.get(local_url, headers=headers, timeout=aiohttp.ClientTimeout(total=120)) as r:
        local = await r.json()
    try:
        remote = await bridge.remote_object_info(refresh=request.query.get("refresh") == "1")
    except Exception as e:
        log.warning("[cloudrift] could not read worker node definitions: %s", e)
        remote = None
    if remote:
        return web.json_response(merge_object_info(local, remote), headers={"X-CloudRift-Merged": "1"})
    return web.json_response(local)


# Start the worker connection once the server's event loop runs.
async def _on_startup(_app):
    bridge.start()

try:
    PromptServer.instance.app.on_startup.append(_on_startup)
except RuntimeError:                  # app already frozen (late load)
    PromptServer.instance.loop.call_soon_threadsafe(bridge.start)

log.info("[cloudrift] bridge loaded; state file %s", STATE_FILE)
