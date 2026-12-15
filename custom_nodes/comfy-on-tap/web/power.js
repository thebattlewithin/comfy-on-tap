// Copyright (C) 2026 thebattlewithin
// SPDX-License-Identifier: AGPL-3.0-only
// comfy-on-tap: a power button in ComfyUI's top bar for the rented GPU worker.
// Click it for status, balance, on/off, hold, and "download this workflow's models".
// The controller (port 8190) does the work; these calls go through /ontap/* on this server.
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const LABEL = "GPU worker";
let S = null;                 // last controller status
let seenAlerts = null;        // alert ids already shown (null until the first status)
let panelUrl = `${location.protocol}//${location.hostname}:8190`;
let pop = null;
let dlBox = null;
let startBox = null;          // the small card that shows a start while the menu is closed
let startHidden = false;      // the user closed it for this start

const money = (c) => (c == null ? "?" : "$" + (c / 100).toFixed(2));
const bal = (c) => (S?.creator_mode ? "$*****.**" : money(c));          // every amount that gives the balance away
const dur = (s) => {
  s = Math.max(0, Math.round(s || 0));
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  return h ? `${h} h ${m} min` : `${m} min`;
};
const clock = (s) => { s = Math.max(0, Math.round(s || 0)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const gb = (b) => (b == null ? "?" : (b / 1e9).toFixed(1) + " GB");

function toast(severity, summary, detail, life = 6000) {
  try {
    app.extensionManager.toast.add({ severity, summary, detail, life });
  } catch {
    console.log(`[comfy-on-tap] ${summary}: ${detail}`);
  }
}

async function call(action, body = {}) {
  const r = await api.fetchApi(`/ontap/${action}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const j = await r.json().catch(() => ({}));
  toast(r.ok && j.ok !== false ? "info" : "error", "GPU worker", j.message || (r.ok ? "Done" : `HTTP ${r.status}`));
  poll();
  return j;
}

function button() {
  return document.querySelector(`button[aria-label="${LABEL}"]`);
}

function paint() {
  const b = button();
  if (!b || !S) return;
  if (S.login_required) {
    b.style.color = { on: "#3fb950", starting: "#d29922", stopping: "#d29922", error: "#f85149" }[S.phase] || "";
    b.title = `${LABEL}: ${S.phase}. Log in to control it.`;
    return;
  }
  const low = S.balance?.effective_cents != null && S.balance.effective_cents < S.balance.warn_cents;
  const color = { on: "#3fb950", starting: "#d29922", stopping: "#d29922", error: "#f85149" }[S.phase] || "";
  b.style.color = color || (low ? "#f85149" : "");
  b.title = summaryLine();
}

function summaryLine() {
  if (!S) return LABEL;
  const g = S.progress;
  if (g) return `GPU worker starting · step ${g.step} of ${g.steps.length}: ${g.name} · ${clock(g.elapsed_s)} so far`;
  const p = { on: "on", off: "off", starting: "starting", stopping: "stopping", error: "setup failed" }[S.phase];
  return `GPU worker ${p} · balance ${bal(S.balance?.effective_cents ?? S.balance?.cents)}${S.instance ? ` · ${money(S.instance.cost_per_hour_cents)}/h` : ""}`;
}

// A start takes minutes and is silent for much of that: show the steps, the time and what to expect, so it does not look stuck.
function progressHtml(g) {
  return `<div class="ontap-start">
      <div><b>Starting your GPU</b> · ${clock(g.elapsed_s)} so far</div>
      <div class="dim">${esc(g.expect)}</div>
      <ol>${g.steps.map((s) => `<li class="${esc(s.state)}"${s.state === "now" ? ' aria-current="step"' : ""}><span class="mark" aria-hidden="true">${{ done: "✓", now: "●", next: "○" }[s.state]}</span>
        <div>${esc(s.name)}${s.state === "now" ? ` <span class="dim">${clock(g.step_s)}</span>
          <div class="dim">${esc(g.hint)}${g.setup_bytes >= 1e8 ? ` <b>${gb(g.setup_bytes)}</b> on its disk so far.` : ""}</div>
          ${g.note ? `<div class="${g.silent ? "ontap-warn" : "note"}">${esc(g.note)}</div>` : ""}
          ${g.switch ? `<button data-switch>Switch to ${esc(g.switch.label)} · ${money(g.switch.cents)}/h</button>` : ""}` : ""}</div></li>`).join("")}</ol>
      <ul class="dim">${g.tips.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>
    </div>`;
}

// The menu closes at the first click elsewhere, so keep a small card on screen until the GPU is ready.
function renderStartBox() {
  const g = S && !S.login_required ? S.progress : null;
  if (!g) startHidden = false;
  if (!g || pop || startHidden) {
    startBox?.remove();
    startBox = null;
    return;
  }
  if (!startBox) {
    startBox = document.createElement("div");
    startBox.className = "ontap-dl ontap-startbox";
    startBox.innerHTML = `<button class="open"></button><button class="close" aria-label="Hide" title="Hide">×</button>`;
    startBox.querySelector(".open").onclick = () => { if (!pop) togglePopover(); };
    startBox.querySelector(".close").onclick = () => { startHidden = true; renderStartBox(); };
    document.body.appendChild(startBox);
  }
  startBox.querySelector(".open").innerHTML = `<b>Starting your GPU</b> · ${clock(g.elapsed_s)}<br>Step ${g.step} of ${g.steps.length}: ${esc(g.name)}
    ${g.note ? `<br>${esc(g.note)}` : ""}<br><small>${esc(g.expect)} Click for details.</small>`;
}

// A disk that an earlier worker left on its machine: starting from it skips what is already installed and downloaded.
const timeOf = (ts) => new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
function diskLabel(d) {
  return `Resume: ${d.brand}${d.vram_gib ? ` · ${d.vram_gib} GB · ${money(d.cost_per_hour_cents)}/h` : ""}${d.place ? ` · ${d.place}` : ""} · saved ${timeOf(d.saved_at)}${d.unfinished ? " · setup was not finished" : ""}${offerNotes({ ...d, ready_min: null })}`;
}
// What is known about an offer besides its price: how setting up went there, and whether the open workflow suits it.
function offerNotes(o) {
  return (o.slow ? " · slow setup last time" : o.ready_min ? ` · ready in ${Math.max(1, Math.round(o.ready_min))} min last time` : "")
    + (o.fit === "tight" ? ` · too small: ≈ ${o.spill_gib} GB spills over` : o.fit === "no" ? " · disk too small for this workflow" : "")
    + (o.old ? " · old, slow for this workflow" : "") + failedNote(o.failed);
}
function fitText(o, need) {
  if (!o || !need) return "";
  if (o.fit === "no") return `The workflow's models (${gb(need.bytes)}) do not fit on this machine's disk.`;
  return o.fit === "tight" ? `This workflow needs about ${need.peak_gib} GB of GPU memory and this GPU has ${o.vram_gib} GB. About ${o.spill_gib} GB would spill over into the machine's normal memory, which is much slower.` : "";
}
const keyOf = (o) => `${o.name}|${o.datacenter}`;
// Which GPU suits the open workflow: the cheapest on which no model spills out of the GPU's memory. [text, choice, button] per line.
function adviceLines(s) {
  const r = s.recommend, find = (k) => s.offers.find((o) => keyOf(o) === k);
  const best = r && find(r.choice), all = r && find(r.all_choice), say = (o) => `${o.brand} (${o.vram_gib} GB), ${o.place}, ${money(o.cost_per_hour_cents)}/h`;
  if (!best) return [];
  const why = r.spill_gib ? `none under ${money(s.config.max_price)}/h is big enough; here the least spills over, ≈ ${r.spill_gib} GB`
    : r.holds_all ? "all models fit in its memory together" : "every step fits in its memory";
  return [[`${say(best)}: ${why}`, r.choice]].concat(all ? [[`${say(all)}: also keeps all models loaded, so nothing is reloaded between runs`, r.all_choice]] : []);
}
// The models of the workflow that is open in ComfyUI. The time is a guess: 80 MB/s is usual on a fast machine.
function needText(need, cents) {
  if (!need) return "";
  const parts = [], mins = need.bytes / 80e6 / 60, n = need.files.length;
  if (n) parts.push(`${n} model${n === 1 ? "" : "s"}, ${need.unknown === n ? "size unknown" : gb(need.bytes) + (need.unknown ? ` plus ${need.unknown} of unknown size` : "")}`);
  if (need.bytes) parts.push(`about ${mins < 1 ? "a minute" : `${Math.round(mins)} min`} to download on a fast machine${cents ? ` (≈ ${money(Math.max(1, mins / 60 * cents))})` : ""}`);
  if (need.peak_gib) parts.push(`needs about ${need.peak_gib} GB of GPU memory${need.unknown || need.unlinked.length ? " or more" : ""}`);
  if (need.unlinked.length) parts.push(`${need.unlinked.length} without a download link: ${need.unlinked.slice(0, 3).join(", ")}${need.unlinked.length > 3 ? ", …" : ""}`);
  return parts.join(" · ");
}
// Only what can be rented now is in the GPU list. When the saved choice is not, the list shows a prompt instead of quietly
// showing another GPU, and turning on waits for a new choice.
const diskSoon = (s) => s.now - (s.last_session?.ended || 0) < 180;
const choiceName = (c, s) => (c === "auto" ? s.config.gpu_match : c === "cheapest" ? "cheapest GPU" : c.startsWith("disk:") ? "saved disk" : c.replace("|", " in "));
function whyNoOffer(s) {
  const c = s.gpu_choice, cap = money(s.config.max_price);
  if (s.offers_error) return `Could not load the GPU list: ${s.offers_error}`;
  if (c.startsWith("disk:")) return diskSoon(s) ? `${s.provider.label} is still saving that disk. It should be back in this list in a minute or two.`
    : "The saved disk you chose cannot be used right now. Choose a GPU for a normal start.";
  if (c === "cheapest") return s.offers.some((o) => o.cheap_ok) ? "No free GPU has room on its disk for this workflow's models." : `No GPU is free under ${cap}/h right now.`;
  if (!s.offers.length) return "No GPU is free right now. Try again later.";
  if (c === "auto" && s.offers.some((o) => o.auto_ok)) return `No free ${s.config.gpu_match} has room on its disk for this workflow's models.`;
  return `Your last choice, ${choiceName(c, s)}, is not free${c === "auto" ? ` under ${cap}/h` : ""} right now. Choose another.`;
}
function gpuOptions(s, label) {
  const list = (s.disks || []).filter((d) => d.free).map((d) => [`disk:${d.disk_id}`, diskLabel(d)]);
  if (s.offers.some((o) => o.cheap_ok && o.fit !== "no")) list.push(["cheapest", "Auto: cheapest available"]);
  if (s.offers.some((o) => o.auto_ok && o.fit !== "no")) list.push(["auto", `Auto: ${s.config.gpu_match}`]);
  const star = s.recommend && !s.recommend.spill_gib ? s.recommend.choice : "";
  list.push(...s.offers.map((o) => [keyOf(o), (keyOf(o) === star ? "★ " : "") + label(o)]));
  if (!list.some(([v]) => v === s.gpu_choice)) list.unshift(["", list.length ? "Choose a GPU" : "No GPU available"]);
  return list;
}

function render() {
  if (!pop || !S || listInUse()) return;
  if (S.login_required) return renderLogin();
  const p = S.phase, i = S.instance, b = S.balance, w = S.worker;
  const on = p === "on" || p === "starting" || p === "error";
  const rows = [];
  const state = { on: "On", off: "Off", starting: "Starting", stopping: "Stopping", error: "Setup failed" }[p] || p;
  const detail = S.detail || "";
  if (!S.progress) rows.push(["State", `<b>${esc(state)}</b> ${esc(detail.startsWith(state) ? detail.slice(state.length).trim() : detail)}`]);
  if (i) {
    rows.push(["Worker", `${esc(i.type)} · ${money(i.cost_per_hour_cents)}/h`]);
    rows.push(["Up", `${dur(i.uptime_s)} · ≈ ${money(i.cost_so_far_cents)}`]);
  }
  if (w) rows.push(["GPU", `${esc(w.gpu || "")} · queue ${w.queue_running + w.queue_pending}`]);
  rows.push(["Balance", `${bal(b.effective_cents ?? b.cents)}${b.runway_minutes != null && !S.creator_mode ? ` · ≈ ${dur(b.runway_minutes * 60)} to auto-off at ${money(b.floor_cents)}` : ` · auto-off at ${money(b.floor_cents)}`}
    <button data-a="floor" class="ontap-link">Change</button><br><label class="dim"><input type="checkbox" data-creator ${S.creator_mode ? "checked" : ""}> Creator mode: hide my balance</label>`]);
  if (p === "on") {
    const hold = S.idle.hold_until && S.idle.hold_until > S.now ? ` · hold until ${new Date(S.idle.hold_until * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}` : "";
    rows.push(["Idle", S.idle.minutes ? `${dur(S.idle.idle_for_s)} of ${S.idle.minutes} min${hold}` : "guard off"]);
  }
  const dls = (S.downloads || []).filter((d) => d.state === "running" || d.state === "queued");
  for (const d of dls) rows.push(["Download", `${d.done_files}/${d.items.length} files · ${gb(d.bytes_done)} of ${gb(d.bytes_total)}`]);
  const wf = measuring ? "checking the models…" : needText(S.need, p === "off" ? S.offer?.cost_per_hour_cents : S.instance?.cost_per_hour_cents);
  if (wf && (p === "off" || p === "on")) rows.push(["This workflow", esc(wf)]);
  const over = p === "on" && S.need?.peak_gib && w?.vram_total ? S.need.peak_gib - w.vram_total / 2 ** 30 : 0;
  if (over > 0.1) rows.push(["", `<span class="ontap-note">About ${over.toFixed(1)} GB more than this GPU has: that part spills over into the machine's normal memory, which is much slower.</span>`]);
  if (p === "off" && !measuring) adviceLines(S).forEach(([text, choice], n) => rows.push([n ? "" : "Suits it", `${esc(text)} ${S.offer && keyOf(S.offer) === choice && !S.offer.disk_id ? "✓" : `<button data-use="${esc(choice)}" class="ontap-link">Use it</button>`}`]));
  const lowBlock = b.effective_cents != null && b.effective_cents < b.floor_cents;
  let gpuSel = "";
  if (p === "off") {
    const opts = gpuOptions(S, (o) => `${o.brand} · ${o.vram_gib} GB · ${money(o.cost_per_hour_cents)}/h · ${o.place}${offerNotes(o)}`);
    gpuSel = `<div class="ontap-gpu-row">
        <button class="ontap-refresh${refreshingOffers ? " spin" : ""}" title="Refresh the GPU list" aria-label="Refresh the GPU list" ${refreshingOffers ? "disabled" : ""}>${REFRESH_SVG}</button>
        <select class="ontap-gpu" aria-label="GPU">${opts.map(([v, l]) => `<option value="${esc(v)}" ${v === S.gpu_choice ? "selected" : v ? "" : "selected disabled"}>${esc(l)}</option>`).join("")}</select>
      </div>
      ${S.offer ? (fitText(S.offer, S.need) ? `<div class="ontap-note">${esc(fitText(S.offer, S.need))}</div>` : "") : `<div class="ontap-warn">${esc(whyNoOffer(S))}</div>`}
      ${S.need?.files.length ? `<label class="ontap-with"><input type="checkbox" ${withModels ? "checked" : ""}> Download this workflow's models during the setup</label>` : ""}`;
  }
  pop.innerHTML = `
    ${S.progress ? progressHtml(S.progress) : ""}
    <div class="ontap-rows">${rows.map(([k, v]) => `<div class="k">${esc(k)}</div><div>${v}</div>`).join("")}</div>
    ${gpuSel}
    ${!S.api_key_present ? `<div class="ontap-warn">No ${esc(S.provider.label)} API key yet. Add it in the control panel, under Settings.</div>` : ""}
    ${lowBlock ? `<div class="ontap-warn">Balance below ${money(b.floor_cents)}: top up or lower the cutoff to turn the GPU on.</div>` : ""}
    <div class="ontap-btns">
      ${p === "off" ? `<button data-a="on" class="primary" ${lowBlock || !S.api_key_present || !S.offer ? "disabled" : ""}>Turn on</button>` : ""}
      ${p === "error" ? `<button data-a="on" class="primary">Retry setup</button>` : ""}
      ${on ? `<button data-a="off" class="danger">Turn off</button>` : ""}
      ${p === "on" ? `<button data-a="hold">Hold 1 h</button><button data-a="models">Get this workflow's models</button>` : ""}
      <a href="${esc(panelUrl)}" target="_blank" rel="noopener">Control panel ↗</a>
    </div>`;
  pop.querySelectorAll("button[data-a]").forEach((el) => (el.onclick = () => act(el.dataset.a)));
  pop.querySelector("[data-creator]").onchange = (e) => call("creator", { on: e.target.checked });
  pop.querySelectorAll("[data-use]").forEach((el) => (el.onclick = () => call("gpu", { choice: el.dataset.use })));
  const sw = pop.querySelector("[data-switch]");
  if (sw) sw.onclick = () => switchGpu(S.progress.switch);
  const cb = pop.querySelector(".ontap-with input");
  if (cb) cb.onchange = () => (withModels = cb.checked);
  const sel = pop.querySelector(".ontap-gpu");
  if (sel) {
    sel.onchange = async () => { sel.blur(); await call("gpu", { choice: sel.value }); };
  }
  const rb = pop.querySelector(".ontap-refresh");
  if (rb) rb.onclick = refreshOffers;
}

// How big are the models of the workflow that is open? Asked when the menu opens, so that the Auto choices can take it into account.
let withModels = true, measuring = false;
async function measureWorkflow() {
  if (measuring || !S || S.login_required) return;
  measuring = true;
  render();
  try {
    const { workflow } = await app.graphToPrompt();
    await api.fetchApi("/ontap/workflow", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ workflow }) });
  } catch (e) {
    console.warn("[comfy-on-tap] could not read the workflow's models", e);
  } finally {
    measuring = false;
    poll();
  }
}

async function switchGpu(g) {
  if (await ask(`Switch to ${g.label} at ${money(g.cents)}/h? This ends the current machine. What it has downloaded so far is lost, and the setup starts again on the new one.`, "Switch", true)) await call("switch", { choice: g.choice, max_cents: g.cents });
}

// ComfyUI has no login of its own, so the parts that cost money ask for the control panel password.
// Logging in here also logs in to the control panel on the same host name, and the other way round.
function renderLogin() {
  if (S.first_password) {           // nothing opens until the owner has chosen a password, and that is done in the panel
    pop.innerHTML = `<div>Almost ready. Open the control panel once to choose your password and add your API key.</div>
      <div class="ontap-btns"><a href="${esc(panelUrl)}" target="_blank" rel="noopener">Control panel ↗</a></div>`;
    return;
  }
  if (pop.querySelector(".ontap-login")) return;   // keep what is being typed
  pop.innerHTML = `
    <form class="ontap-login">
      <div>The GPU worker is <b>${esc(S.phase)}</b>. Log in to control it.</div>
      <input type="password" placeholder="Control panel password" autocomplete="current-password" aria-label="Control panel password">
      <div class="ontap-btns"><button type="submit" class="primary">Log in</button>
      <a href="${esc(panelUrl)}" target="_blank" rel="noopener">Control panel ↗</a></div>
    </form>`;
  const form = pop.querySelector("form"), input = pop.querySelector("input");
  input.focus();
  input.addEventListener("keydown", (e) => e.stopPropagation());   // not a ComfyUI shortcut
  form.onsubmit = async (e) => {
    e.preventDefault();
    await call("login", { password: input.value });
    poll().then(measureWorkflow);
    input.value = "";
  };
}
// Do not redraw the menu while its GPU list is in use: that would close the list. Ask the page each time instead of
// keeping track with focus and blur events: Firefox and Safari send no blur when the menu is closed with the list
// focused, and the menu then stayed blank until the page was reloaded.
function listInUse() {
  const sel = pop?.querySelector(".ontap-gpu");
  return !!sel && document.activeElement === sel;
}
let refreshingOffers = false;
const REFRESH_SVG = `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/></svg>`;

function failedNote(f) {
  if (!f) return "";
  const n = f.good_needed ?? 0;
  return ` ⚠ failed ${new Date(f.ts * 1000).toLocaleDateString([], { month: "short", day: "numeric" })} · clears after ${n} more good session${n === 1 ? "" : "s"}`;
}

// Ask the controller for a fresh list of free GPUs (the list otherwise refreshes every 90 s).
async function refreshOffers() {
  if (refreshingOffers) return;
  refreshingOffers = true;
  render();
  try {
    const r = await api.fetchApi("/ontap/offers");
    const j = await r.json().catch(() => ({}));
    await poll();
    toast(r.ok && !j.error ? "info" : "error", "GPU list", j.error || (r.ok ? `Updated: ${(j.offers || []).length} free` : `HTTP ${r.status}`), 3000);
  } catch (e) {
    toast("error", "GPU list", String(e));
  } finally {
    refreshingOffers = false;
    render();
  }
}

// The example is 10% of the reported balance; it is left out when that is not lower than the current cutoff.
function cutoffHint(b) {
  const example = b.cents == null || S.creator_mode ? 0 : Math.round(b.cents * 0.1);
  return `Minimum $0.01. A lower cutoff ${example >= 1 && example < b.floor_cents ? `(e.g. ${money(example)}) ` : ""}allows for longer runtime, `
    + `but leaves less room if ${S.provider.label}'s figures lag behind.`;
}
// What to ask before saving a cutoff that leaves too little to work with: [text, button] or null.
function cutoffCaution(dollars) {
  const b = S.balance, left = b.effective_cents, cutoff = Math.round(dollars * 100);
  if (left == null) return null;
  if (S.instance && left - b.margin_cents < cutoff) return [`About ${bal(left)} is left, so a cutoff of ${money(cutoff)} turns the GPU off now.`, "Save and turn off"];
  if (left <= cutoff) return [`Caution: your balance (${bal(left)}) is not above this cutoff, so the GPU cannot be turned on until you top up or lower the cutoff.`, "Save anyway"];
  if (left - cutoff < 50) return [`Caution: this cutoff is only ${bal(left - cutoff)} below your balance (${bal(left)}). It may stop the GPU worker before any work can be performed.`, "Save anyway"];
  return null;
}

// Asks inside the page: embedded browsers and some apps answer the browser's own confirm() with "Cancel" without showing it.
// With `dollars`, it asks for the low-balance cutoff and answers with it, or with null.
function ask(text, okLabel, danger, dollars) {
  return new Promise((resolve) => {
    const d = document.createElement("dialog");
    d.className = "ontap-ask";
    d.innerHTML = `<form method="dialog">${dollars == null ? "" : `<label>Turn off before balance falls below $ <input type="number" min="0.01" step="0.01" required value="${esc(dollars)}"></label>`}<p></p>
      <div class="ontap-btns"><button value="ok" class="${danger ? "danger" : "primary"}"></button>
      <button value="cancel" formnovalidate ${dollars == null ? "autofocus" : ""}>Cancel</button></div></form>`;
    d.querySelector("p").textContent = text;
    d.querySelector("button").textContent = okLabel;
    d.addEventListener("keydown", (e) => e.stopPropagation());
    const input = d.querySelector("input");
    d.addEventListener("close", () => {
      const ok = d.returnValue === "ok";
      resolve(input ? (ok ? Number(input.value) : null) : ok);
      d.remove();
    });
    document.body.appendChild(d);
    d.showModal();
    input?.select();
  });
}

let lastModels = [];           // for "Retry setup"
const START_TIME = (o) => (o?.disk_id ? "It usually takes a few minutes until it is ready." :
  "It usually takes 3 to 5 minutes until it is ready, on a slow machine up to half an hour. You can see each step meanwhile.");

async function act(a) {
  if (a === "on") {
    const o = S?.offer;
    const what = o ? `${o.brand} (${o.vram_gib} GB) in ${o.place} at ${money(o.cost_per_hour_cents)}/h` : "the chosen GPU";
    const models = withModels && S.need?.files.length ? S.need.files.map(({ directory, name, url }) => ({ directory, name, url })) : [];
    const notes = [START_TIME(o), o?.slow ? "Setting up was slow there last time." : "", fitText(o, S.need), models.length ? `This workflow's models (${gb(S.need.bytes)}) are downloaded too.` : ""].filter(Boolean).join("\n\n");
    if (S.phase === "off" && !(await ask(`${o?.disk_id ? "Resume the saved" : "Rent"} ${what}? It bills until it is turned off; the idle guard turns it off after ${S.idle.minutes} min without work.\n\n${notes}`, o?.disk_id ? "Resume it" : "Rent it"))) return;
    if (S.phase === "off") lastModels = models;
    await call("on", { models: lastModels });
  } else if (a === "off") {
    if (!(await ask("Terminate the GPU worker? Your outputs on the server are kept. " + (S.provider.keeps_disks
      ? `${S.provider.label} may keep its disk for a while, so you can resume from it later, but do not count on that.` : "The models on it are erased."), "Terminate", true))) return;
    await call("off", {});
  } else if (a === "floor") {
    const dollars = await ask(cutoffHint(S.balance), "Save", false, (S.balance.floor_cents / 100).toFixed(2));
    if (dollars == null) return;
    const caution = cutoffCaution(dollars);
    if (caution && !(await ask(...caution, true))) return;
    await call("floor", { dollars });
  } else if (a === "hold") {
    await call("hold", { minutes: 60 });
  } else if (a === "models") {
    try {
      const { workflow } = await app.graphToPrompt();
      const j = await call("models", { workflow, source: "button" });
      if (j.rejected?.length) toast("warn", "Some models were skipped", j.rejected.map((r) => `${r.item?.name}: ${r.why}`).join("; "), 10000);
    } catch (e) {
      toast("error", "GPU worker", String(e));
    }
  }
}

// Under the button, but always fully on screen: in a narrow window ComfyUI's toolbar can cut the button off.
function place() {
  if (!pop) return;
  const r = button()?.getBoundingClientRect();
  const right = window.innerWidth - (r?.right || window.innerWidth - 8);
  pop.style.top = `${(r?.bottom || 48) + 6}px`;
  pop.style.right = `${Math.max(8, Math.min(right, window.innerWidth - pop.offsetWidth - 8))}px`;
}
window.addEventListener("resize", place);

function togglePopover() {
  if (pop) {
    pop.remove();
    pop = null;
    renderStartBox();
    return;
  }
  pop = document.createElement("div");
  pop.className = "ontap-pop";
  document.body.appendChild(pop);
  renderStartBox();
  render();
  place();
  poll().then(measureWorkflow);
  setTimeout(() => document.addEventListener("pointerdown", outside, { capture: true }), 0);
}

function outside(e) {
  if (pop && !pop.contains(e.target) && !button()?.contains(e.target) && !e.target.closest?.(".ontap-ask")) {
    pop.remove();
    pop = null;
    document.removeEventListener("pointerdown", outside, { capture: true });
    renderStartBox();
  }
}

function showAlerts(alerts) {
  if (seenAlerts === null) {
    seenAlerts = new Set(alerts.map((a) => a.id));
    return;
  }
  for (const a of alerts) {
    if (seenAlerts.has(a.id)) continue;
    seenAlerts.add(a.id);
    toast(a.level === "error" ? "error" : a.level === "warn" ? "warn" : "success", a.title, a.text, a.level === "info" ? 6000 : 20000);
  }
}

// New model files on the worker: reload the model lists so the dropdowns (and the missing-model check,
// which goes by them) include them. Without this the open workflow kept calling them missing.
async function refreshModels(files) {
  try {
    if (window.cloudriftReloadDefs) await window.cloudriftReloadDefs();
    else await app.refreshComboInNodes?.();
    toast("success", "Models ready on the GPU worker", `${files} file(s) downloaded; the model lists are updated.`, 6000);
  } catch (e) {
    console.warn("[comfy-on-tap] could not reload the model lists", e);
  }
}

const dlStates = new Map();   // download job id -> last state seen (to notice when one finishes)
function watchDownloads(list) {
  const first = dlStates.size === 0 && !watchDownloads.primed;
  watchDownloads.primed = true;
  for (const d of list || []) {
    const before = dlStates.get(d.id);
    dlStates.set(d.id, d.state);
    const wasActive = first ? false : before === undefined || before === "running" || before === "queued";
    if (wasActive && (d.state === "done" || d.state === "error") && d.done_files > 0 && d.source !== "run") {
      refreshModels(d.done_files);   // downloads that a Run started are handled by the ontap.download event
    }
  }
}

let timer = null;
async function poll() {
  clearTimeout(timer);
  try {
    const r = await api.fetchApi("/ontap/status");
    if (r.ok) {
      S = await r.json();
      if (!S.login_required) {
        showAlerts(S.alerts || []);
        watchDownloads(S.downloads);
      }
      paint();
      render();
      renderStartBox();
    }
  } catch {}
  const fast = pop || (S && (S.phase === "starting" || S.phase === "stopping"));
  timer = setTimeout(poll, fast ? 2000 : 6000);
}

// Progress of model downloads that a Run started (sent by the bridge).
api.addEventListener("ontap.download", (e) => {
  const d = e.detail || {};
  if (!dlBox) {
    dlBox = document.createElement("div");
    dlBox.className = "ontap-dl";
    document.body.appendChild(dlBox);
  }
  const pct = d.bytes_total ? Math.min(100, (100 * (d.bytes_done || 0)) / d.bytes_total) : 0;
  dlBox.innerHTML = `<b>Downloading models to the GPU worker</b><br>${d.done_files || 0}/${d.files} files · ${gb(d.bytes_done)} of ${gb(d.bytes_total)}
    <div class="bar"><div style="width:${pct}%"></div></div><small>${esc((d.names || []).join(", "))}</small>`;
  if (d.state === "done" || d.state === "error") {
    toast(d.state === "done" ? "success" : "error", d.state === "done" ? "Models ready: running the workflow" : "Model download failed", d.error || (d.names || []).join(", "), 8000);
    setTimeout(() => { dlBox?.remove(); dlBox = null; }, 1500);
    if (d.done_files > 0 && window.cloudriftReloadDefs) window.cloudriftReloadDefs();
  }
});

const style = document.createElement("style");
style.textContent = `
.ontap-pop { position: fixed; z-index: 10000; width: min(420px, calc(100vw - 16px)); background: var(--comfy-menu-bg, #202020);
  color: var(--fg-color, #ddd); border: 1px solid var(--border-color, #444); border-radius: 10px; padding: 12px 14px;
  box-shadow: 0 8px 30px rgba(0,0,0,.35); font-size: 13px; line-height: 1.45; }
.ontap-ask { max-width: 380px; margin: auto; background: var(--comfy-menu-bg, #202020); color: var(--fg-color, #ddd);
  border: 1px solid var(--border-color, #444); border-radius: 10px; padding: 16px 18px; font-size: 14px; line-height: 1.5; }
.ontap-ask::backdrop { background: rgba(0,0,0,.5); }
.ontap-ask p { margin: 0; white-space: pre-line; }
.ontap-ask label { display: block; margin-bottom: 10px; }
.ontap-ask input { width: 90px; font: inherit; padding: 5px 8px; border-radius: 6px; border: 1px solid var(--border-color, #555);
  background: var(--comfy-input-bg, #333); color: inherit; }
.ontap-link { font: inherit; padding: 0; border: 0; background: none; color: #58a6ff; text-decoration: underline; cursor: pointer; }
.ontap-rows { display: grid; grid-template-columns: max-content 1fr; gap: 3px 12px; }
.ontap-rows .k { opacity: .65; }
.ontap-gpu-row { display: flex; gap: 6px; align-items: stretch; margin-top: 10px; }
.ontap-gpu { flex: 1; min-width: 0; font: inherit; padding: 5px 6px; border-radius: 6px;
  border: 1px solid var(--border-color, #555); background: var(--comfy-input-bg, #333); color: inherit; }
.ontap-refresh { display: inline-flex; align-items: center; justify-content: center; padding: 0 8px; border-radius: 6px;
  border: 1px solid var(--border-color, #555); background: var(--comfy-input-bg, #333); color: inherit; cursor: pointer; }
.ontap-refresh:disabled { opacity: .6; cursor: default; }
.ontap-refresh.spin svg { animation: ontap-spin .8s linear infinite; }
@keyframes ontap-spin { to { transform: rotate(360deg); } }
.ontap-warn { margin-top: 8px; padding: 6px 8px; border-radius: 6px; background: rgba(248,81,73,.15); color: #f85149; }
.ontap-login input { width: 100%; box-sizing: border-box; margin-top: 10px; font: inherit; padding: 6px 8px; border-radius: 6px;
  border: 1px solid var(--border-color, #555); background: var(--comfy-input-bg, #333); color: inherit; }
.ontap-btns { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 12px; }
.ontap-btns button { font: inherit; padding: 5px 12px; border-radius: 6px; border: 1px solid var(--border-color, #555);
  background: var(--comfy-input-bg, #333); color: inherit; cursor: pointer; }
.ontap-btns button:disabled { opacity: .45; cursor: default; }
.ontap-btns button.primary { background: #238636; border-color: #238636; color: #fff; font-weight: 600; }
.ontap-btns button.danger { background: #b62324; border-color: #b62324; color: #fff; }
.ontap-btns a { color: #58a6ff; margin-left: auto; }
.ontap-dl { position: fixed; right: 16px; bottom: 16px; z-index: 10000; width: 320px; background: var(--comfy-menu-bg, #202020);
  color: var(--fg-color, #ddd); border: 1px solid var(--border-color, #444); border-radius: 8px; padding: 10px 12px; font-size: 12px; }
.ontap-dl .bar { height: 6px; background: rgba(127,127,127,.3); border-radius: 3px; margin: 6px 0; overflow: hidden; }
.ontap-dl .bar div { height: 100%; background: #58a6ff; }
.ontap-dl small { opacity: .7; overflow-wrap: anywhere; }
.ontap-start { margin-bottom: 10px; padding-bottom: 10px; border-bottom: 1px solid var(--border-color, #444); }
.ontap-start .dim { opacity: .75; }
.ontap-start ol { list-style: none; margin: 10px 0; padding: 0; }
.ontap-start ol li { display: flex; gap: 8px; margin: 3px 0; }
.ontap-start ol li.next { opacity: .55; }
.ontap-start ol li.done .mark { color: #3fb950; }
.ontap-start ol li.now .mark, .ontap-start .note { color: #d29922; }
.ontap-start ul { margin: 0; padding-left: 18px; font-size: 12px; }
.ontap-start button { font: inherit; margin: 6px 0; padding: 4px 10px; border-radius: 6px; border: 1px solid #d29922; background: none; color: inherit; cursor: pointer; }
.ontap-note { color: #d29922; margin-top: 6px; }
.ontap-rows label.dim { opacity: .75; cursor: pointer; }
.ontap-with { display: flex; gap: 6px; align-items: center; margin-top: 8px; cursor: pointer; }
.ontap-startbox { display: flex; align-items: flex-start; gap: 6px; border-left: 3px solid #d29922; box-sizing: border-box; max-width: calc(100vw - 32px); }
.ontap-startbox button { font: inherit; line-height: 1.45; color: inherit; background: none; border: 0; padding: 0; cursor: pointer; text-align: left; }
.ontap-startbox .open { flex: 1; min-width: 0; }
.ontap-startbox .close { font-size: 16px; line-height: 1; padding: 0 4px; opacity: .7; }`;
document.head.appendChild(style);

app.registerExtension({
  name: "comfy-on-tap.power",
  actionBarButtons: [
    {
      icon: "pi pi-power-off",   // PrimeIcons come with ComfyUI in full; of the lucide icons, only those it uses itself
      label: "GPU",
      tooltip: LABEL,
      onClick: () => togglePopover(),
    },
  ],
  // The same menu without the button, for windows too narrow to show it: Extensions > GPU worker.
  commands: [{ id: "comfy-on-tap.power", label: LABEL, icon: "pi pi-power-off", function: () => togglePopover() }],
  menuCommands: [{ path: ["Extensions"], commands: ["comfy-on-tap.power"] }],
  async setup() {
    try {
      const c = await (await api.fetchApi("/ontap/config")).json();
      if (c.panel_url) panelUrl = c.panel_url;
    } catch {}
    poll();
    setTimeout(paint, 800);
  },
});
