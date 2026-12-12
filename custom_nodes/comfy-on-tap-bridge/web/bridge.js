// CloudRift remote worker: sends this ComfyUI's Run button to the remote GPU.
// The routing happens in api.fetchApi, which every frontend call goes through:
//   POST /prompt        -> /cloudrift/prompt   (runs on the worker; results come back here)
//   GET  /object_info   -> /cloudrift/object_info (adds the worker's models and nodes)
//   POST /interrupt, /queue, /jobs/{id}/cancel are also sent to the worker.
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const SETTING = "CloudRift.Mode";
let status = { configured: false, connected: false };
const remoteJobs = new Set();
let defsMerged = false; // did the last node-definition load include the worker's?
let setupDone = false;

function mode() {
  try {
    return app.extensionManager?.setting?.get(SETTING) ?? "auto";
  } catch {
    return "auto";
  }
}

// auto: use the worker whenever it is connected. remote: always (errors if it is down). local: never.
function useRemote() {
  const m = mode();
  return m === "remote" || (m === "auto" && status.connected);
}

const origFetchApi = api.fetchApi.bind(api);
// The first node-definition load happens during startup: wait (briefly) for the first status
// so a connected worker's models are included, and stay out of the way when there is none.
let firstStatus;
const statusReady = new Promise((r) => (firstStatus = r));
api.fetchApi = async function (route, options = {}) {
  const method = (options.method || "GET").toUpperCase();
  if (method === "GET" && route === "/object_info" && mode() !== "local") {
    await Promise.race([statusReady, new Promise((r) => setTimeout(r, 3000))]);
    if (status.connected) {
      const res = await origFetchApi("/cloudrift/object_info", options);
      defsMerged = res.headers.get("X-CloudRift-Merged") === "1";
      return res;
    }
    defsMerged = false;
  }
  if (method === "POST" && useRemote()) {
    if (route === "/prompt") {
      const res = await origFetchApi("/cloudrift/prompt", options);
      if (res.ok) {
        res.clone().json().then((j) => j?.prompt_id && remoteJobs.add(j.prompt_id)).catch(() => {});
      }
      return res;
    }
    if (route === "/interrupt" || route === "/queue") {
      origFetchApi("/cloudrift" + route, { ...options }).catch(() => {});
    }
    const m = route.match(/^\/jobs\/([^/]+)\/cancel$/);
    if (m && remoteJobs.has(decodeURIComponent(m[1]))) {
      return origFetchApi(`/cloudrift/jobs/${m[1]}/cancel`, options);
    }
  }
  return origFetchApi(route, options);
};

function describe(s) {
  if (!s.configured) return "The GPU worker is off. Turn it on with the power button.";
  if (!s.connected) return `Worker ${s.instance_type ?? ""} is starting or not reachable yet.`;
  const gb = s.vram_total ? `${Math.round(s.vram_total / 2 ** 30)} GiB` : "";
  const cost = s.cost_per_hour_cents ? `$${(s.cost_per_hour_cents / 100).toFixed(2)}/h` : "";
  const hrs = s.rented_at ? ((Date.now() / 1000 - s.rented_at) / 3600).toFixed(1) + " h up" : "";
  const run = s.jobs?.length ? `${s.jobs.length} job(s) in flight` : "idle";
  const idle = s.idle_minutes ? `idle guard: ${s.idle_action} after ${s.idle_minutes} min` : "idle guard off";
  return [s.gpu, gb, cost, hrs, run, idle].filter(Boolean).join(" · ");
}

function toast(severity, summary, detail, life = 5000) {
  try {
    app.extensionManager.toast.add({ severity, summary, detail, life });
  } catch {
    console.log(`[cloudrift] ${summary}: ${detail}`);
  }
}

function paintButton() {
  const btn = document.querySelector('button[aria-label="CloudRift worker"]');
  if (!btn) return;
  const on = status.connected && mode() !== "local";
  btn.style.color = on ? "#3fb950" : status.configured && mode() !== "local" ? "#d29922" : "";
  btn.title = describe(status);
}

// Pull in the worker's node definitions and model lists without reloading the page, then re-run the
// frontend's missing-model check: it calls a model missing when it is not in the node's dropdown, so
// models that reached the worker after the workflow was opened stayed "missing" until this ran.
async function reloadDefs() {
  try {
    await origFetchApi("/cloudrift/object_info/invalidate", { method: "POST" }).catch(() => {});
    if (app.refreshMissingModels) await app.refreshMissingModels({ reloadDefs: true, silent: true });
    else await (app.reloadNodeDefs ? app.reloadNodeDefs() : app.refreshComboInNodes());
  } catch (e) {
    console.warn("[cloudrift] could not reload node definitions", e);
  }
}
window.cloudriftReloadDefs = reloadDefs; // called by the power button (comfy-on-tap) when a model download finishes

let wasConnected = null;
let lastInstance = null;
function onStatus(s) {
  status = s;
  paintButton();
  // A new worker (or the same one after a dropped connection) can have different models: load them again.
  if (!s.connected || (s.instance_id && lastInstance && s.instance_id !== lastInstance)) defsMerged = false;
  if (s.instance_id) lastInstance = s.instance_id;
  if (setupDone && s.connected && !defsMerged && mode() !== "local") {
    defsMerged = true; // set before the reload so a slow reload is not started twice
    reloadDefs();
  }
  if (wasConnected !== null && s.connected !== wasConnected) {
    if (s.connected) {
      toast("success", "CloudRift worker connected", describe(s));
    } else {
      toast("warn", "CloudRift worker disconnected", describe(s), 8000);
    }
  }
  wasConnected = s.connected;
}

async function refreshStatus() {
  try {
    const r = await origFetchApi("/cloudrift/status");
    if (r.ok) onStatus(await r.json());
  } catch {}
  firstStatus();
}

api.addEventListener("cloudrift.status", (e) => onStatus(e.detail));
api.addEventListener("reconnected", refreshStatus);
refreshStatus();
setInterval(refreshStatus, 30000);

app.registerExtension({
  name: "cloudrift.remote-worker",
  settings: [
    {
      id: SETTING,
      category: ["CloudRift", "Worker", "Mode"],
      name: "Run workflows on",
      type: "combo",
      options: ["auto", "remote", "local"],
      defaultValue: "auto",
      tooltip:
        "auto: on the CloudRift GPU whenever it is connected, otherwise here. " +
        "remote: always on CloudRift (fails if it is down). local: always here.",
      onChange: () => paintButton(),
    },
  ],
  // The comfy-on-tap extension's power button shows the worker's state; there is no second button here.
  async setup() {
    setupDone = true;
    setTimeout(paintButton, 500);
    refreshStatus();
  },
});
