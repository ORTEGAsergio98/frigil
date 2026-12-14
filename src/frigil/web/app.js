"use strict";
// Frigil console. Polls the API while a run is live. All dynamic text is escaped before insertion.

const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
// Optional console token (FRIGIL_CONSOLE_TOKEN on the server): asked once, kept only for this browser tab.
const tokenStore = { get() { try { return sessionStorage.getItem("frigil-token") || ""; } catch (_) { return ""; } },
                     set(v) { try { sessionStorage.setItem("frigil-token", v); } catch (_) {} } };
const api = async (path, opts = {}, retried = false) => {
  const headers = { "content-type": "application/json" };
  const tok = tokenStore.get();
  if (tok) headers["x-frigil-token"] = tok;
  const r = await fetch(path, { ...opts, headers });
  if (r.status === 401 && !retried) {
    const entered = window.prompt("This Frigil console requires its access token (FRIGIL_CONSOLE_TOKEN):") || "";
    if (entered) { tokenStore.set(entered.trim()); return api(path, opts, true); }
  }
  if (!r.ok) { let m = r.statusText; try { m = (await r.json()).detail || m; } catch (_) {} throw new Error(m); }
  return r.json();
};

let META = null, RUN = null, AUDIT = [], lastSeq = 0, timer = null, filter = "all", replay = false;
let view = "narrative", syncedFor = null, ticks = 0, lastState = null, alertsLive = false, wasLive = false;

// plain-language meaning shown next to technical state values; the value itself is always shown unchanged
const PLAIN = {
  idle: "nothing running yet",
  replay: "a saved trace, not a new run",
  running: "in progress",
  completed: "finished",
  stopped: "stopped by the kill switch",
  halted_limit: "stopped at a safety limit",
  failed: "failed",
  pending_external_decision: "waiting for a person's decision",
  needs_human_review: "a person must review this run",
  no_incident: "no incident: readings stayed in range",
  policy_unknown: "no approved policy, so no limits were applied",
  pending_local_policy: "waiting for a local policy",
  observation: "short excursion, being watched",
  incident_open: "incident open",
  monitoring_recovery: "back in range, still being watched",
  available: "available",
  quarantined_policy: "held: a policy rule was met (only a person can release it)",
  quarantined_preventive: "held as a precaution (only a person can release it)",
  administrative_hold: "held until a policy or the data is confirmed",
  awaiting_human_execution: "a person must carry it out; nothing was moved",
};
const VERDICT_PLAIN = {
  in_range: "Temperature stayed within the profile range.",
  transient: "Some readings were out of range, but not for long enough to open an incident.",
  uncertain: "A logging gap hides how long the excursion lasted, so it cannot be bounded.",
  incident: "The excursion lasted long enough to open an incident.",
  quarantine_required: "The profile's rules require holding the affected lots.",
  insufficient_data: "There are no decision-grade readings to judge from.",
};
function plainOf(s) { return PLAIN[s] || ""; }
function stateChip(s, withPlain = true) {
  const p = withPlain ? plainOf(s) : "";
  return `<span class="state ${esc(s)}">${esc(s || "–")}</span>${p ? `<span class="plain">${esc(p)}</span>` : ""}`;
}
function hhmm(iso) { return iso ? String(iso).slice(11, 16) : ""; }
function empty(el, text) { el.innerHTML = `<li class="empty">${esc(text)}</li>`; }

// ------------------------------------------------------------------ meta + controls
async function loadMeta() {
  META = await api("/api/meta");
  const sc = $("scenario");
  sc.innerHTML = META.scenarios.map((s) => `<option value="${esc(s.scenario_id)}">${esc(s.scenario_id)} · ${esc(s.title)}</option>`).join("");
  const pr = $("profile");
  pr.innerHTML = `<option value="__default">Scenario default</option>` +
    META.profiles.map((p) => `<option value="${esc(p.profile_id)}">${esc(p.profile_id)} v${esc(p.version)} (${p.ready ? "approved" : "NOT READY"})</option>`).join("") +
    `<option value="__none">No profile (site without approved policy)</option>`;
  const llm = $("planner").querySelector('option[value="llm"]');
  llm.disabled = !META.planners.llm;
  if (!META.planners.llm) llm.textContent = "LLM planner: the AI agent (add a key in .env; recorded runs are under Replay)";
  $("planner").value = META.planners.llm ? "llm" : "rules";  // with a key configured, the AI agent is the default choice
  describeScenario();
  renderKill(META.kill_switch);
  // input files that were rejected at load time are listed, so a broken or edited file is never silent
  const rejected = [
    ...Object.entries(META.profile_load_errors || {}).map(([f, e]) => `Policy file ${f} was rejected and is not used: ${e}`),
    ...Object.entries(META.scenario_load_errors || {}).map(([s, e]) => `Scenario ${s} is unavailable: ${e}`),
  ];
  const box = $("loadErrors");
  box.hidden = !rejected.length;
  box.innerHTML = rejected.length ? `<strong>Some input files were rejected.</strong><ul>${rejected.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : "";
}
function describeScenario() {
  const s = META.scenarios.find((x) => x.scenario_id === $("scenario").value);
  if (!s) return;
  $("scenarioDesc").textContent = `${s.description} Default profile: ${s.default_profile || "none"}.` + (s.attribution ? ` Source: ${s.attribution}.` : "") +
    (s.default_profile ? "" : " For the no-profile case use Start run with Scenario default; Run on both profiles applies SYN-ALPHA and SYN-BETA to this scenario instead.");
}
function renderKill(k) {
  const engaged = !!(k && k.engaged);
  $("killState").textContent = engaged ? `Kill switch ENGAGED · ${hhmm(k.at)} UTC` : "Kill switch: armed";
  $("killState").title = engaged ? `Engaged by ${k.actor || "unknown"} at ${k.at || ""}` : "";
  $("killState").classList.toggle("engaged", engaged);
  $("killBtn").disabled = engaged;
  $("rearmBtn").hidden = !engaged;
  for (const id of ["startBtn", "bothBtn"]) {
    $(id).disabled = engaged;
    $(id).setAttribute("aria-disabled", String(engaged));
    $(id).title = engaged ? "Disabled: the kill switch is engaged. Re-arm it first." : "";
  }
  $("startBtn").textContent = engaged ? "Start run (disabled: kill switch engaged)" : "▶ Start run";
  if (engaged) $("formMsg").textContent = "Kill switch is engaged. A human must re-arm it before a new run.";
  else if ($("formMsg").textContent.startsWith("Kill switch")) $("formMsg").textContent = "";
}

document.querySelectorAll('input[name="mode"]').forEach((r) => r.addEventListener("change", async () => {
  replay = document.querySelector('input[name="mode"]:checked').value === "replay";
  $("liveForm").hidden = replay; $("replayForm").hidden = !replay;
  if (replay) {
    const t = await api("/api/traces");
    // traces/llm/ holds only real hosted-model runs; the walkthrough's run is preselected so a judge without a key
    // can watch a real AI-agent night first (clearly labelled as a replay, not a new run)
    const WALKTHROUGH = "llm/run-20261128T140914-02dd6a_S01.jsonl";
    const label = (n) => (n.startsWith("llm/") ? "AI agent (LLM) · " : "Rules baseline · ") + n;
    const ordered = [...t.filter((x) => x.name.startsWith("llm/")), ...t.filter((x) => !x.name.startsWith("llm/"))];
    $("traceSel").innerHTML = ordered.map((x) => `<option value="${esc(x.name)}">${esc(label(x.name))}</option>`).join("") || "<option disabled>No traces yet</option>";
    if (ordered.some((x) => x.name === WALKTHROUGH)) $("traceSel").value = WALKTHROUGH;
  }
}));
$("scenario").addEventListener("change", describeScenario);

let starting = false;  // ignores a double click while a start request is in flight (one click, one run)
$("liveForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (starting) return;
  starting = true;
  $("formMsg").textContent = "";
  const pv = $("profile").value;
  const body = { scenario_id: $("scenario").value, planner: $("planner").value,
    use_default_profile: pv === "__default", profile_id: pv.startsWith("__") ? null : pv };
  try {
    const { run_id } = await api("/api/runs", { method: "POST", body: JSON.stringify(body) });
    replay = false; $("replayBanner").hidden = true;
    startPolling(run_id); alertsLive = true;
  } catch (err) { $("formMsg").textContent = err.message; }
  finally { starting = false; }
});

$("bothBtn").addEventListener("click", async () => {
  if (starting) return;
  starting = true;
  $("formMsg").textContent = "";
  const ready = META.profiles.filter((p) => p.ready).map((p) => p.profile_id);
  try {
    let first = null;
    for (const pid of ready) {
      const { run_id } = await api("/api/runs", { method: "POST", body: JSON.stringify({
        scenario_id: $("scenario").value, planner: $("planner").value, use_default_profile: false, profile_id: pid }) });
      first = first || run_id;
    }
    replay = false; $("replayBanner").hidden = true;
    startPolling(first); alertsLive = true;
  } catch (err) { $("formMsg").textContent = err.message; }
  finally { starting = false; }
});

$("replayForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  stopPolling();
  const rows = await api("/api/traces/" + $("traceSel").value.split("/").map(encodeURIComponent).join("/"));
  const run = rows.find((r) => r.record === "run") || {};
  AUDIT = rows.filter((r) => r.record === "audit");
  $("replayBanner").hidden = false; $("verifyOut").textContent = "";
  renderReplay(run);
});

$("killBtn").addEventListener("click", async () => {
  $("killBtn").disabled = true;
  try { const k = await api("/api/kill", { method: "POST", body: JSON.stringify({ reason: "kill switch pressed in console" }) }); renderKill(k); }
  catch (err) { $("formMsg").textContent = err.message; $("killBtn").disabled = false; }
  if (RUN) refresh();
});
$("rearmBtn").addEventListener("click", async () => {
  try { renderKill(await api("/api/kill/rearm", { method: "POST" })); } catch (err) { $("formMsg").textContent = err.message; }
});
$("verifyBtn").addEventListener("click", async () => {
  const v = await api("/api/audit/verify");
  $("verifyOut").textContent = v.broken_at_seq ? `✗ chain broken at #${v.broken_at_seq}`
    : !v.ok ? `✗ ${(v.anchor_problems || ["anchor check failed"])[0]}`
    : v.entries ? `✓ chain intact · ${v.entries} entries · ${v.anchors_checked || 0} external anchors match` : "no entries yet";
});
document.querySelectorAll("#auditFilters .chip").forEach((c) => c.addEventListener("click", () => {
  document.querySelectorAll("#auditFilters .chip").forEach((x) => x.classList.remove("active"));
  c.classList.add("active"); filter = c.dataset.f; renderAudit(true);
}));
document.querySelectorAll(".chip.tab").forEach((c) => c.addEventListener("click", () => {
  document.querySelectorAll(".chip.tab").forEach((x) => { x.classList.remove("active"); x.setAttribute("aria-selected", "false"); });
  c.classList.add("active"); c.setAttribute("aria-selected", "true"); view = c.dataset.v;
  $("narrative").hidden = view !== "narrative"; $("audit").hidden = view !== "audit"; $("auditFilters").hidden = view !== "audit";
}));
$("printBtn").addEventListener("click", () => window.print());


// ------------------------------------------------------------------ alerts (visual always; sound only when enabled)
const SOUND = { on: false, ctx: null, timers: [] };
function storageGet(k) { try { return window.sessionStorage.getItem(k); } catch (_) { return null; } }
function storageSet(k, v) { try { window.sessionStorage.setItem(k, v); } catch (_) { /* storage may be unavailable */ } }
function setSound(on) {
  SOUND.on = on;
  const b = $("soundBtn");
  b.setAttribute("aria-pressed", String(on));
  b.textContent = on ? "Sound: on" : "Sound: off";
  b.setAttribute("aria-label", on ? "Sound alerts on. Click to mute." : "Sound alerts off. Click to enable.");
  if (on && !SOUND.ctx) {
    try { SOUND.ctx = new (window.AudioContext || window.webkitAudioContext)(); } catch (_) { SOUND.ctx = null; }
  }
  if (!on) stopSound();
}
function stopSound() { SOUND.timers.forEach(clearTimeout); SOUND.timers = []; }
function beep(freq, at, dur) {
  const c = SOUND.ctx; if (!c) return;
  const o = c.createOscillator(), g = c.createGain();
  o.type = "sine"; o.frequency.value = freq;
  g.gain.setValueAtTime(0.0001, c.currentTime + at);
  g.gain.exponentialRampToValueAtTime(0.07, c.currentTime + at + 0.02);
  g.gain.exponentialRampToValueAtTime(0.0001, c.currentTime + at + dur);
  o.connect(g).connect(c.destination); o.start(c.currentTime + at); o.stop(c.currentTime + at + dur + 0.02);
}
function playAlarm(severe) {
  if (!SOUND.on || !SOUND.ctx) return;
  stopSound();
  if (SOUND.ctx.state === "suspended") SOUND.ctx.resume();
  const pattern = () => { beep(severe ? 880 : 740, 0, 0.18); beep(severe ? 660 : 620, 0.24, 0.18); };
  pattern();
  SOUND.timers.push(setTimeout(pattern, 1600));  // two short patterns, then silence
}
function raiseAlert(text, severe) {
  const bar = $("alertBar");
  $("alertText").textContent = text;
  bar.classList.toggle("warn", !severe);
  bar.hidden = false;
  playAlarm(severe);
}
function checkAlerts(entries) {
  for (const e of entries) {
    const d = e.data || {};
    if (e.kind === "effect.incident" && d.action === "created")
      raiseAlert(`Incident ${d.incident_id} opened (${d.status}, cause ${d.cause}). Review the evidence; Frigil does not decide on use or disposal.`, d.status !== "observation");
    if (e.kind === "effect.lots" && d.changed && d.changed.length) {
      const to = d.changed[0].to;
      const what = to === "administrative_hold" ? "placed on administrative hold" : "quarantined in the sandbox";
      raiseAlert(`Lots ${d.changed.map((c) => c.lot_id).join(", ")} ${what} (${d.reason}). Reversible by a human only.`, true);
    }
    if (e.kind === "run.stopped") raiseAlert(`Run stopped: ${d.reason}. No automatic resume.`, true);
  }
}
$("soundBtn").addEventListener("click", () => setSound(!SOUND.on));
$("alertAck").addEventListener("click", () => { stopSound(); $("alertBar").hidden = true; });

// ------------------------------------------------------------------ intro (once per session; skipped for reduced motion)
function initIntro() {
  const el = $("intro");
  const params = new URLSearchParams(location.search);
  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const force = params.get("intro") === "1";
  if (!force && (params.get("intro") === "0" || reduced || storageGet("frigil.intro") === "seen")) return;
  el.hidden = false;
  document.body.classList.add("intro-open");
  const main = $("main"); main.setAttribute("aria-hidden", "true");

  // camera: the photo (1672x941 px) always covers the viewport; everything on it is drawn in photo pixels
  const IMG_W = 1672, IMG_H = 941, MON = { x: 1480, y: 405 };
  const stage = $("introStage");
  const cam = { x: IMG_W / 2, y: IMG_H / 2, z: 1, dive: null };
  const mouse = { x: 0, y: 0 };
  const t0 = performance.now();
  const headEl = $("ixHead");
  const head = { kick: 0 };
  const ease = (k) => (k < .5 ? 4 * k * k * k : 1 - Math.pow(-2 * k + 2, 3) / 2);
  let raf = 0;
  const frame = (now) => {
    const vw = el.clientWidth, vh = el.clientHeight, t = (now - t0) / 1000;
    const cover = Math.max(vw / IMG_W, vh / IMG_H);
    const portrait = vw < 760;
    let cx = portrait ? 1390 : IMG_W / 2, cy = IMG_H / 2;
    let z = 1.05 + 0.02 * Math.sin(t / 6);                       // slow breathing push-in
    cx += 14 * Math.sin(t / 9) + mouse.x * 18; cy += 8 * Math.sin(t / 7) + mouse.y * 10;
    if (cam.dive) {                                               // "Start": fly into the monitor
      const k = ease(Math.min(1, (now - cam.dive) / 1500));
      const zEnd = Math.max(vw / (300 * cover), vh / (280 * cover));
      cx += (MON.x - cx) * k; cy += (MON.y - cy) * k; z += (zEnd - z) * k;
    }
    const s = cover * z;
    let tx = vw / 2 - cx * s, ty = vh / 2 - cy * s;
    if (!cam.dive) { tx = Math.min(0, Math.max(vw - IMG_W * s, tx)); ty = Math.min(0, Math.max(vh - IMG_H * s, ty)); }
    stage.style.transform = `translate(${tx}px, ${ty}px) scale(${s})`;
    // head: slow idle sway, plus a quick glance up when an alert starts (kept within ±1.2° so no seam shows)
    const k = head.kick ? (now - head.kick) / 1000 : 9;
    const glance = k < 2.4 ? -1.1 * Math.sin(Math.PI * Math.min(1, k / 2.4)) : 0;
    const rot = 0.55 * Math.sin(t / 2.7) + 0.2 * Math.sin(t / 1.3) + glance;
    headEl.style.transform = `translate(0, ${(0.6 * Math.sin(t / 2.1)).toFixed(2)}px) rotate(${Math.max(-1.2, Math.min(1.2, rot)).toFixed(3)}deg)`;
    raf = requestAnimationFrame(frame);
  };
  raf = requestAnimationFrame(frame);
  const onMove = (ev) => { mouse.x = ev.clientX / window.innerWidth - .5; mouse.y = ev.clientY / window.innerHeight - .5; };
  window.addEventListener("pointermove", onMove);

  // the monitor replays S01 exactly as the rules planner ran it (trace run-20261127T222411-545e5c, profile SYN-ALPHA):
  // same synthetic readings every 5 simulated minutes and the same actions at the same simulated times
  const S01 = [4.6, 4.4, 4.5, 4.7, 5.6, 6.8, 7.9, 8.8, 9.6, 10.3, 10.9, 11.2, 11.0, 10.4, 9.4, 7.8, 6.9, 5.8, 5.1, 4.9, 4.8, 4.7];
  const LOW = 2.5, HIGH = 7.5;
  const ACTIONS = {
    6: ["out of range · evidence: compressor fault", "incident under observation (sandbox)"],
    10: ["20 min out of range → incident opened", "ticket + notice sent (sandbox://)", "transfer to FR-02 requested · awaits a person"],
    15: ["45 min budget used → 3 lots quarantined (sandbox)"],
    16: ["back in range · still watching"],
    19: ["awaiting a person's decision on the lots"],
    21: ["report written · run complete"],
  };
  const line = $("ixLine"), dot = $("ixDot"), log = $("ixLog"), status = $("ixStatus"), clock = $("ixClock");
  const toast = $("ixToast"), toastTitle = $("ixToastTitle"), toastText = $("ixToastText");
  const y = (v) => 200 - ((v - 1) / 11) * 190;
  const x = (i) => (i * 560) / (S01.length - 1);
  const hhmm = (i) => { const m = 22 * 60 + i * 5; return `${String(Math.floor(m / 60) % 24).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`; };
  const addLog = (i, text) => {
    const li = document.createElement("li"); li.textContent = `${hhmm(i)}  ${text}`;
    log.appendChild(li); while (log.children.length > 3) log.removeChild(log.firstChild);
  };
  let idx = -1, pause = 0, alerting = false;
  const step = () => {
    if (pause > 0) { pause--; return; }
    idx++;
    if (idx >= S01.length) { idx = 0; log.textContent = ""; }
    if (idx === 0) addLog(0, "watch started · range 2.5–7.5 °C");
    const v = S01[idx], out = v > HIGH || v < LOW;
    line.setAttribute("points", S01.slice(0, idx + 1).map((w, i) => `${x(i).toFixed(1)},${y(w).toFixed(1)}`).join(" "));
    dot.setAttribute("cx", x(idx).toFixed(1)); dot.setAttribute("cy", y(v).toFixed(1));
    clock.textContent = hhmm(idx);
    status.textContent = `FR-01 · ${v.toFixed(1)} °C · ${out ? "OUT OF RANGE" : "in range"}`;
    if (out && !alerting) {
      alerting = true; el.classList.add("alerting"); head.kick = performance.now();
      toastTitle.textContent = "Out of range · FR-01";
      toastText.textContent = `${v.toFixed(1)} °C, above ${HIGH} °C · S01 replay (synthetic)`; toast.hidden = false;
    } else if (!out && alerting) { alerting = false; el.classList.remove("alerting"); toast.hidden = true; }
    if (ACTIONS[idx]) ACTIONS[idx].forEach((t) => addLog(idx, t));
    else if (idx > 0) addLog(idx, `reading ${v.toFixed(1)} °C · ${out ? "out of range" : "valid"}`);
    if (idx === S01.length - 1) pause = 5;
  };
  step();
  const loop = setInterval(step, 520);

  let done = false;
  const finish = () => {
    if (done) return; done = true;
    storageSet("frigil.intro", "seen");
    clearInterval(loop); window.removeEventListener("pointermove", onMove);
    el.classList.add("leaving");
    setTimeout(() => {
      cancelAnimationFrame(raf);
      el.hidden = true; document.body.classList.remove("intro-open"); main.removeAttribute("aria-hidden"); $("scenario").focus();
    }, 450);
  };
  const start = () => {
    if (el.classList.contains("play")) return;
    el.classList.add("play"); cam.dive = performance.now();
    setTimeout(() => el.classList.add("flashing"), 1250);
    setTimeout(finish, 1800);
  };
  $("introStart").addEventListener("click", start);
  $("introStart").focus();
}

// ------------------------------------------------------------------ polling
function stopPolling() { if (timer) clearInterval(timer); timer = null; }
function startPolling(runId) {
  stopPolling();
  RUN = runId; AUDIT = []; lastSeq = 0; ticks = 0; alertsLive = false; $("alertBar").hidden = true; stopSound();
  $("audit").innerHTML = ""; $("narrative").innerHTML = ""; $("verifyOut").textContent = "";
  refresh();
  timer = setInterval(refresh, 700);
}
async function refresh() {
  if (!RUN) return;
  try {
    const [st, au] = await Promise.all([api(`/api/runs/${RUN}`), api(`/api/runs/${RUN}/audit?since=${lastSeq}`)]);
    if (au.length) { AUDIT.push(...au); lastSeq = au[au.length - 1].seq; if (st.live && alertsLive) checkAlerts(au); }
    if (alertsLive && wasLive && !st.live && st.run.final_state === "stopped")
      raiseAlert(`Run stopped: ${st.run.stop_reason || "kill switch"}. No automatic resume; a human must re-arm.`, true);
    wasLive = st.live;
    if (st.live) alertsLive = true;
    render(st);
    if (ticks++ % 4 === 0 || !st.live) loadCompare(st.run.scenario_id);
    if (!st.live && st.run.status !== "running") stopPolling();
  } catch (err) { $("formMsg").textContent = "Lost connection to the Frigil server: " + err.message; stopPolling(); }
}

// ------------------------------------------------------------------ rendering
function render(st) {
  const r = st.run;
  $("kRun").textContent = `${r.run_id} · ${r.scenario_id}`;
  $("kStatus").innerHTML = (st.live ? '<span class="live-dot" aria-hidden="true"></span>' : "") + stateChip(r.status);
  $("kStep").textContent = r.current_step || "–";
  $("kSim").textContent = (r.sim_time || "–").replace("T", " ").replace("Z", "");
  $("kPolicy").textContent = st.policy ? `${st.policy.profile_id}@${st.policy.version} · ${st.policy.ready ? "approved" : "not ready"} · sha ${st.policy.sha256.slice(0, 8)}` : "none loaded (policy_unknown)";
  $("kFinal").innerHTML = r.final_state ? stateChip(r.final_state) : "–";
  $("kPlanner").innerHTML = plannerBadge(r.planner, r.model, llmConfig());
  $("kUsage").innerHTML = usageText(r);
  renderStatusNote(st);
  renderPhases(r);
  if (syncedFor !== r.run_id) {  // keep the scenario selector in sync with the run on screen
    syncedFor = r.run_id;
    if ([...$("scenario").options].some((o) => o.value === r.scenario_id)) { $("scenario").value = r.scenario_id; describeScenario(); }
  }
  lastState = st;
  $("guide").hidden = true;
  renderKill(st.kill_switch);
  renderChart(st.readings, st.rules, AUDIT);
  renderReadings(st.readings);
  renderVerdict(st.verdict, st.diagnosis, st.policy, st.flags);
  renderEffects(st);
  renderAudit(false);
  renderNarrative();
  renderReport(st.report, r, st.operations);
  renderPrintable(st);
  const ex = $("exportLink"); ex.hidden = false; ex.href = `/api/runs/${r.run_id}/export`;
  ex.onclick = async (e) => {
    // With a console token a plain link cannot send the header, so the record is fetched and saved from here.
    if (!tokenStore.get()) return;
    e.preventDefault();
    const data = await api(`/api/runs/${r.run_id}/export`);
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
    const a = document.createElement("a"); a.href = url; a.download = `${r.run_id}.json`; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  $("printBtn").hidden = !st.report;
}

function renderReadings(rows) {
  const tb = $("readings").querySelector("tbody");
  const counts = {};
  rows.forEach((x) => { counts[x.quality] = (counts[x.quality] || 0) + 1; });
  $("rdMeta").textContent = rows.length ? `${rows.length} readings · ${Object.entries(counts).map(([k, v]) => `${v} ${k}`).join(", ")}` : "no readings yet";
  if (!rows.length) { tb.innerHTML = `<tr><td colspan="7" class="muted">No readings yet.</td></tr>`; return; }
  tb.innerHTML = rows.map((x, i) => {
    const raw = x.raw || {};
    const issues = (x.issues || []).map((c) => `<span class="issue" title="${esc((META && META.issue_text[c]) || c)}">${esc(c)}</span>`).join("");
    const rowRef = x.source_row ? `row ${x.source_row}` : i + 1;
    return `<tr class="q-${esc(x.quality)}"><td>${esc(rowRef)}</td><td>${esc(raw.sensor_id || "(missing)")}</td><td>${esc(raw.timestamp)}</td>
      <td>${esc(raw.temp)} ${esc(raw.unit || "(no unit)")}${raw.humidity_pct !== undefined && raw.humidity_pct !== "" ? ` · RH ${esc(raw.humidity_pct)}%` : ""}</td>
      <td>${x.value_c === null ? "–" : esc(Number(x.value_c).toFixed(2))}</td><td><span class="q ${esc(x.quality)}">${esc(x.quality)}</span></td><td>${issues}</td></tr>`;
  }).join("");
}

function renderChart(rows, rules, audit) {
  const el = $("chart");
  const W = 900, H = 320, L = 46, R = 14, T = 14, laneH = 34, B = 28 + laneH;
  const pts = rows.filter((x) => x.ts);
  const closed = (audit || []).find((e) => e.kind === "watch.window_closed");
  if (!pts.length) {
    el.innerHTML = closed
      ? `<p class="chart-empty"><b>No readings received</b> during the watch window ${hhmm(closed.data.window_start)}–${hhmm(closed.data.window_end)} UTC. Nothing is drawn because nothing was measured.</p>`
      : '<p class="muted">Waiting for readings…</p>';
    return;
  }
  const times = pts.map((x) => Date.parse(x.ts));
  let t0 = Math.min(...times), t1 = Math.max(...times);
  if (closed) t1 = Math.max(t1, Date.parse(closed.data.window_end));
  if (t1 - t0 < 600000) t1 = t0 + 600000;
  const decision = pts.filter((x) => x.quality === "valid" || x.quality === "valid_with_warning" || x.quality === "suspect");
  const vals = decision.map((x) => x.value_c).filter((v) => v !== null);
  if (rules) vals.push(rules.range_low_c, rules.range_high_c);
  let lo = Math.min(...vals, 0) - 1, hi = Math.max(...vals, 10) + 1;
  const X = (t) => L + (t - t0) / (t1 - t0) * (W - L - R);
  const Y = (v) => T + (hi - v) / (hi - lo) * (H - T - B);
  let s = `<svg viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg"><defs><pattern id="nodata" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="8" height="8" fill="#fff5f4"/><line x1="0" y1="0" x2="0" y2="8" stroke="#f1b8b2" stroke-width="2"/></pattern></defs>`;
  if (closed) {  // the silent part of the window: shown as missing data, never as a line
    const goodTimes = pts.filter((x) => x.quality === "valid" || x.quality === "valid_with_warning").map((x) => Date.parse(x.ts));
    const lastGood = goodTimes.length ? Math.max(...goodTimes) : t0;
    const end = Date.parse(closed.data.window_end);
    if (end - lastGood > 600000) {
      s += `<rect x="${X(lastGood)}" y="${T}" width="${X(end) - X(lastGood)}" height="${H - T - B}" fill="url(#nodata)" opacity=".9"/>`;
      s += `<text x="${(X(lastGood) + X(end)) / 2}" y="${T + 16}" text-anchor="middle" class="mark" fill="#8c1510">no decision-grade data</text>`;
    }
  }
  if (rules) {
    s += `<rect x="${L}" y="${Y(rules.range_high_c)}" width="${W - L - R}" height="${Y(rules.range_low_c) - Y(rules.range_high_c)}" fill="var(--band)"/>`;
    s += `<text x="${W - R - 4}" y="${Y(rules.range_high_c) - 3}" text-anchor="end">synthetic high ${rules.range_high_c} °C</text>`;
    s += `<text x="${W - R - 4}" y="${Y(rules.range_low_c) + 12}" text-anchor="end">synthetic low ${rules.range_low_c} °C</text>`;
  }
  const step = Math.max(1, Math.round((hi - lo) / 6));
  for (let v = Math.ceil(lo); v <= hi; v += step) {
    s += `<line x1="${L}" x2="${W - R}" y1="${Y(v)}" y2="${Y(v)}" stroke="#e8ecf1"/><text x="${L - 6}" y="${Y(v) + 4}" text-anchor="end">${v}°</text>`;
  }
  const ticks = 6;
  for (let i = 0; i <= ticks; i++) { const t = t0 + (t1 - t0) * i / ticks; s += `<text x="${X(t)}" y="${H - laneH - 10}" text-anchor="middle">${new Date(t).toISOString().slice(11, 16)}</text>`; }
  // valid line, per sensor, broken at gaps (no interpolation across GAP_BEFORE)
  const bySensor = {};
  pts.filter((x) => x.quality === "valid" || x.quality === "valid_with_warning").forEach((x) => (bySensor[x.sensor_id] ||= []).push(x));
  Object.values(bySensor).forEach((series) => {
    series.sort((a, b) => Date.parse(a.ts) - Date.parse(b.ts));
    let d = "";
    series.forEach((x, i) => { const gap = (x.issues || []).includes("GAP_BEFORE"); d += `${i === 0 || gap ? "M" : "L"}${X(Date.parse(x.ts)).toFixed(1)},${Y(x.value_c).toFixed(1)} `; });
    s += `<path d="${d}" fill="none" stroke="var(--accent)" stroke-width="2"/>`;
  });
  const laneY = H - laneH / 2 - 2;
  s += `<line x1="${L}" x2="${W - R}" y1="${H - laneH}" y2="${H - laneH}" stroke="#cfd6df"/><text x="${L - 6}" y="${laneY + 4}" text-anchor="end">excl.</text>`;
  pts.forEach((x) => {
    const cx = X(Date.parse(x.ts));
    const title = `<title>${esc(x.raw.sensor_id || "no sensor")} ${esc(x.raw.timestamp)} raw ${esc(x.raw.temp)} ${esc(x.raw.unit)} · ${esc(x.quality)} · ${esc((x.issues || []).join(", "))}</title>`;
    if (x.quality === "valid") s += `<circle cx="${cx}" cy="${Y(x.value_c)}" r="3.5" fill="var(--accent)">${title}</circle>`;
    else if (x.quality === "valid_with_warning") s += `<circle cx="${cx}" cy="${Y(x.value_c)}" r="4.5" fill="#fff" stroke="var(--warn)" stroke-width="2">${title}</circle>`;
    else if (x.quality === "suspect") s += `<rect x="${cx - 4}" y="${laneY - 4}" width="8" height="8" fill="var(--suspect)">${title}</rect>`;
    else s += `<path d="M${cx - 5},${laneY - 5}L${cx + 5},${laneY + 5}M${cx + 5},${laneY - 5}L${cx - 5},${laneY + 5}" stroke="var(--bad)" stroke-width="2.4">${title}</path>`;
  });
  // annotate sandbox effects and stops on the same timeline
  const marks = audit.filter((e) => ["effect.lots", "effect.ticket", "effect.notice", "effect.transfer_task", "effect.statistical_signal", "run.stopped", "trigger.received"].includes(e.kind)
    && (e.kind !== "trigger.received" || (e.data && (e.data.alarm || e.data.note_source))));
  marks.forEach((e) => {
    const t = Date.parse(e.sim_time); if (isNaN(t)) return;
    const label = { "effect.lots": "hold/quarantine", "effect.ticket": "ticket", "effect.notice": "notice", "effect.transfer_task": "transfer task", "effect.statistical_signal": "statistical signal", "run.stopped": "STOPPED", "trigger.received": e.data && e.data.alarm ? "alarm" : "note" }[e.kind];
    const color = e.kind === "run.stopped" ? "var(--bad)" : "#6b7685";
    s += `<line x1="${X(t)}" x2="${X(t)}" y1="${T}" y2="${H - laneH}" stroke="${color}" stroke-dasharray="3 3"><title>${esc(label)}</title></line>`;
  });
  const labelled = {};
  marks.forEach((e) => { const t = Date.parse(e.sim_time); if (isNaN(t)) return; const k = Math.round(X(t)); labelled[k] = (labelled[k] || 0) + 1;
    const lab = { "effect.lots": "hold", "effect.ticket": "ticket", "effect.notice": "notice", "effect.transfer_task": "transfer", "effect.statistical_signal": "trend", "run.stopped": "STOP", "trigger.received": e.data && e.data.alarm ? "alarm" : "note" }[e.kind];
    const nearEdge = X(t) > W - R - 60;
    s += `<text x="${nearEdge ? X(t) - 3 : X(t) + 3}" text-anchor="${nearEdge ? "end" : "start"}" y="${T + 10 + (labelled[k] - 1) * 13}" class="mark" fill="${e.kind === "run.stopped" ? "var(--bad)" : "#4a5565"}">${esc(lab)}</text>`; });
  s += "</svg>";
  el.innerHTML = s;
  const inv = pts.filter((x) => x.quality === "invalid").length, sus = pts.filter((x) => x.quality === "suspect").length;
  el.setAttribute("aria-label", `Temperature chart: ${pts.length} readings, ${inv} invalid and ${sus} suspect readings excluded from decisions.`);
}

function renderVerdict(v, d, policy, flags) {
  const box = $("verdict");
  if (!policy) {
    // signals recorded during the run (persisted), not only the one visible at the latest reading
    const sigs = (flags || []).filter((f) => f.kind === "statistical_signal").map((f) => ({ sensor_id: f.source, ...f.detail.signal }));
    box.innerHTML = `<p class="verdict">policy_unknown</p><p class="small muted">No approved profile: no limits are applied and no excursion is asserted.</p>` +
      (sigs.length ? `<h3>Statistical signal (not an excursion)</h3><ul class="reasons">${sigs.map((g) => `<li>${esc(g.sensor_id)}: rising trend, latest ${esc(g.latest_c)} °C, ${esc(g.deviation_c)} °C above its own baseline (${esc(g.deviation_in_noise_units)}× noise), ${g.window ? `${hhmm(g.window.from)}–${hhmm(g.window.to)}` : ""}. Inspection suggested only.</li>`).join("")}</ul><p class="small muted">Recorded as a statistical signal relative to the probe's own baseline. Not an excursion: no hold, ticket or notice.</p>` : "");
  }
  if (!v) { if (policy) box.innerHTML = '<p class="muted">No evaluation yet.</p>'; }
  else if (policy) {
    const eps = (v.episodes || []).map((e) => `<li>${esc(e.sensor_id)} ${hhmm(e.start)}–${e.back_in_range ? hhmm(e.back_in_range) : "ongoing"}: observed ≥ ${esc(e.observed_minutes_lower_bound)} min, estimated ≤ ${esc(e.estimated_minutes_upper_bound)} min (estimate), max ${esc(e.max_c)} °C${e.gap_inside ? " · gap inside" : ""}</li>`).join("");
    box.innerHTML = `<p class="verdict">Verdict: ${esc(v.verdict)}</p>${VERDICT_PLAIN[v.verdict] ? `<p class="verdict-plain">${esc(VERDICT_PLAIN[v.verdict])}</p>` : ""}
      <ul class="reasons">${(v.reasons || []).map((x) => `<li>${esc(x)}</li>`).join("")}</ul>
      ${eps ? `<h3>Episodes</h3><ul class="reasons">${eps}</ul>` : ""}
      ${v.cumulative_minutes !== undefined ? `<p class="small">Cumulative exposure: ${esc(v.cumulative_minutes)} min (prior ${esc(v.prior_history_minutes)} min) · decision-grade readings ${esc(v.decision_grade_readings)}, excluded ${esc(v.excluded_readings)}</p>` : ""}
      <p class="small muted">Rule values come from ${esc(v.policy_ref || "-")} (synthetic).</p>`;
  }
  const ev = $("evidence");
  if (!d || !d.evidence || !d.evidence.length) { empty(ev, "No evidence gathered yet."); return; }
  ev.innerHTML = `<li><span class="ev ${d.best === "unknown" ? "missing" : "supports"}">cause</span><span><strong>${esc(d.best)}</strong> (${esc(d.confidence)}) · needs ${esc(d.min_independent_sources)} independent sources</span></li>` +
    d.evidence.map((e) => `<li><span class="ev ${esc(e.status)}">${esc(e.status.replace("_", " "))}</span><span><code>${esc(e.evidence_id)}</code> ${esc(e.source)}: ${esc(e.detail)}</span></li>`).join("");
}

function renderEffects(st) {
  const lots = $("lots").querySelector("tbody");
  lots.innerHTML = st.lots.map((l) => `<tr><td>${esc(l.lot_id)}<div class="small muted">${esc(l.product)} · exp ${esc(l.expiry)}</div></td><td>${esc(l.unit_id)}</td><td>${esc(l.doses)}</td><td class="lot-${esc(l.state)}">${esc(l.state)}${plainOf(l.state) && l.state !== "available" ? `<span class="plain">${esc(plainOf(l.state))}</span>` : ""}${l.state_reason ? `<div class="small muted">${esc(l.state_reason)}</div>` : ""}</td></tr>`).join("")
    || `<tr><td colspan="4" class="muted">No synthetic inventory registered for this unit.</td></tr>`;
  const list = (id, arr, fn, none) => { const el = $(id); if (!arr.length) empty(el, none); else el.innerHTML = arr.map((x) => `<li>${fn(x)}</li>`).join(""); };
  list("incidents", st.incidents, (i) => `<strong>${esc(i.incident_id)}</strong> ${stateChip(i.status, false)} · ${esc(i.kind)} · cause ${esc(i.cause)} (${esc(i.confidence)})${plainOf(i.status) ? `<span class="plain">${esc(plainOf(i.status))}</span>` : ""}<div class="small">${esc(i.summary)}</div>`, "None");
  list("tickets", st.tickets, (t) => `<strong>${esc(t.ticket_id)}</strong> ${esc(t.priority)} · ${esc(t.category)} → <code>${esc(t.queue)}</code><div class="small">${esc(t.summary)}</div>`, "None");
  list("notices", st.notices, (n) => `<strong>${esc(n.notice_id)}</strong> ${esc(n.template)} → ${esc(n.recipient)} via <code>${esc(n.channel)}</code> · ${esc(n.delivery)}`, "None");
  list("transfers", st.transfers, (t) => `<strong>${esc(t.transfer_id)}</strong> → ${esc(t.to_unit)} · ${esc(t.status)} · lots ${esc(JSON.parse(t.lot_ids_json).join(", "))}${plainOf(t.status) ? `<span class="plain">${esc(plainOf(t.status))}</span>` : ""}`, "None (requires a backup confirmed safe)");
  list("flags", st.flags, (f) => `<strong>${esc(f.kind)}</strong> · ${esc(f.source)}${f.detail.line ? " line " + esc(f.detail.line) : ""}<div class="small">${esc(f.detail.detail || f.detail.question || "")}</div>`, "None");
}

function category(e) {
  const k = e.kind;
  if (k.startsWith("effect.")) return "effect";
  if (["tool.blocked", "tool.rejected", "tool.error", "tool.failed", "tool.cancelled", "planner.error", "run.error", "model.error", "tool.verify_failed"].includes(k)) return "problem";
  if (k.startsWith("tool.")) return "tool";
  if (k.startsWith("planner.") || k.startsWith("model.")) return "model";
  return "other";
}
function auditLine(e) {
  const d = e.data || {};
  switch (e.kind) {
    case "trigger.received": return d.kind === "reading" ? `reading ${d.raw ? `${d.raw.temp} ${d.raw.unit || "?"}` : ""} → ${d.validation ? d.validation.quality : ""}` : d.kind === "note" ? `untrusted note from ${d.note_source} · ${d.findings.length} finding(s)` : `alarm: ${JSON.stringify(d.alarm)}`;
    case "tool.proposed": return `${d.tool}(${JSON.stringify(d.args)}) — ${d.why || ""}`;
    case "tool.result": return `${d.tool} → ok`;
    case "tool.blocked": case "tool.rejected": return `${d.tool}: ${d.code} ${d.reason || JSON.stringify(d.errors || "")}`;
    case "planner.proposal": return `${d.planner}: ${d.actions.length ? d.actions.map((a) => a.tool).join(", ") : "no action needed"}${d.note ? " · " + d.note : ""}`;
    case "run.finished": case "run.stopped": return `${d.final_state}: ${d.reason}`;
    default: return Object.entries(d).slice(0, 4).map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`).join(" · ");
  }
}
function renderAudit(full) {
  const el = $("audit");
  const shown = AUDIT.filter((e) => filter === "all" || category(e) === filter);
  if (full || el.childElementCount > shown.length) el.innerHTML = "";
  const start = el.childElementCount;
  const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
  const frag = document.createDocumentFragment();
  shown.slice(start).forEach((e) => {
    const li = document.createElement("li");
    const cat = category(e);
    li.className = e.kind === "run.stopped" ? "stop" : cat;
    li.innerHTML = `<span class="seq">#${esc(e.seq)}</span><span class="time">${esc(hhmm(e.sim_time))}</span><span class="kind">${esc(e.actor)} · ${esc(e.kind)}</span>
      <details><summary>${esc(auditLine(e)).slice(0, 400)}</summary><pre>${esc(JSON.stringify(e.data, null, 2))}</pre><div class="small muted">hash ${esc(String(e.hash).slice(0, 16))}… prev ${esc(String(e.prev_hash).slice(0, 16))}…</div></details>`;
    frag.appendChild(li);
  });
  el.appendChild(frag);
  if (atBottom) el.scrollTop = el.scrollHeight;
}

function renderReport(rep, run, ops) {
  const box = $("report");
  const errs = $("errors");
  const pending = (ops || []).filter((o) => o.status !== "verified");
  const problems = AUDIT.filter((e) => category(e) === "problem").slice(-12);
  if (!pending.length && !problems.length) empty(errs, "None");
  else errs.innerHTML = pending.map((o) => `<li><strong>${esc(o.tool)}</strong> operation ${esc(o.op_id)}: ${esc(o.status)} (attempts ${esc(o.attempts)})</li>`).join("") +
    problems.map((e) => `<li>${esc(e.kind)} · ${esc(auditLine(e))}</li>`).join("");
  if (!rep) { if (run.status === "stopped") box.innerHTML = `<p><strong>Run stopped.</strong> No report is written after a stop; the audit trail records the last confirmed action and every cancelled operation.</p>`; return; }
  const c = rep.content;
  const inc = c.incidents.map((i) => `${i.incident_id}: ${i.kind}/${i.status}, cause ${i.cause} (${i.confidence})`).join("; ") || "none";
  const held = c.inventory.lots.filter((l) => l.state !== "available").map((l) => `${l.lot_id} (${l.state})`).join(", ") || "none";
  box.innerHTML = `<dl>
    <dt>Report</dt><dd>${esc(rep.report_id)} v${esc(rep.version)} · sha ${esc(rep.content_hash.slice(0, 12))}</dd>
    <dt>Final state</dt><dd>${stateChip(run.final_state)}</dd>
    ${c.detection.data_status ? `<dt>Data status</dt><dd><b>${esc(c.detection.data_status.status.replace(/_/g, " "))}</b>: ${esc(c.detection.data_status.detail)}</dd>` : ""}
    <dt>Readings</dt><dd>${esc(c.detection.readings_total)} total · ${esc(Object.entries(c.detection.readings_by_quality).map(([k, v]) => `${k} ${v}`).join(", "))}</dd>
    <dt>Incidents</dt><dd>${esc(inc)}</dd>
    <dt>Lots held</dt><dd>${esc(held)}</dd>
    <dt>Tickets · notices</dt><dd>${esc(c.actions.tickets.length)} · ${esc(c.actions.notices.length)} (sandbox only)</dd>
    <dt>Blocked / failed</dt><dd>${esc(c.blocked_rejected_or_failed.length)}</dd>
    <dt>Model summary</dt><dd>${c.model_summary.accepted ? esc(c.model_summary.text) : `<span class="muted">${esc(c.model_summary.rejection_reason)}</span>`}</dd>
    <dt>Reserved for humans</dt><dd>${esc(c.reserved_for_humans.join(", "))}</dd></dl>
    <p class="small muted">${esc(c.disclaimer)}</p>`;
}

function renderReplay(run) {
  RUN = null;
  $("kRun").textContent = `${run.run_id} · ${run.scenario_id} (replay)`;
  $("guide").hidden = true;
  $("kStatus").innerHTML = stateChip("replay");
  $("kStep").textContent = "–"; $("kSim").textContent = (run.sim_time || "").replace("T", " ").replace("Z", "");
  $("kPolicy").textContent = run.profile_id ? `${run.profile_id}@${run.profile_version}` : "none";
  $("kFinal").innerHTML = stateChip(run.final_state);
  $("kPlanner").innerHTML = plannerBadge(run.planner, run.model, llmConfig());
  $("kUsage").innerHTML = usageText(run) + '<div class="small muted">(original run)</div>';
  $("statusNote").textContent = run.stop_reason ? `Reason: ${run.stop_reason}` : "";
  renderPhases(run);
  const readings = AUDIT.filter((e) => e.kind === "trigger.received" && e.data.kind === "reading").map((e) => ({
    ts: e.data.validation.ts, value_c: e.data.validation.value_c, quality: e.data.validation.quality,
    issues: e.data.validation.issues, sensor_id: e.data.validation.sensor_id, raw: e.data.raw, source_row: null }));
  renderChart(readings, null, AUDIT); renderReadings(readings);
  renderReplayPanels(run);
  $("exportLink").hidden = true; $("printBtn").hidden = true; $("comparePanel").hidden = true;
  renderAudit(true); renderNarrative();
}

// A trace holds the audit trail, not the database, so the panels are rebuilt from what the run recorded.
function renderReplayPanels(run) {
  const data = (kind) => AUDIT.filter((e) => e.kind === kind).map((e) => e.data || {});
  const latest = (arr, key) => Object.values(arr.reduce((m, x) => { m[x[key]] = x; return m; }, {}));
  const results = (tool) => AUDIT.filter((e) => e.kind === "tool.result" && e.data && e.data.tool === tool).map((e) => e.data.data || {});
  const list = (id, arr, fn, none) => { const el = $(id); if (!arr.length) empty(el, none); else el.innerHTML = arr.map((x) => `<li>${fn(x)}</li>`).join(""); };

  const incidents = latest(data("effect.incident"), "incident_id");
  const policy = Boolean(run.profile_id);
  const evals = results("evaluate_excursion");
  renderVerdict(evals.length ? evals[evals.length - 1] : null, null, policy, []);
  const signals = data("effect.statistical_signal");
  if (!policy && signals.length) $("verdict").insertAdjacentHTML("beforeend", `<h3>Statistical signal (not an excursion)</h3><ul class="reasons">${signals.map((g) => `<li>${esc(g.sensor_id)}: ${esc(g.deviation_c)} °C above its own baseline, ${g.window ? `${hhmm(g.window.from)}–${hhmm(g.window.to)}` : ""}. Inspection suggested only.</li>`).join("")}</ul>`);

  const SIG = {
    door: (d) => `${(d.open_intervals || []).length} door-open interval(s)`,
    power: (d) => `${(d.outages || []).length} power outage(s)`,
    equipment: (d) => (d.events || []).map((x) => `${x.code} at ${hhmm(x.ts)}`).join(", ") || "no equipment events",
    history: (d) => `${(d.prior_episodes || []).length} prior episode(s)`,
    notes: (d) => `${(d.notes || []).length} note(s)`,
  };
  const reads = results("read_context").map((r) => {
    const fn = SIG[r.signal];
    const detail = r.signal === "backup_unit" ? `${(r.data || {}).unit_id || "backup"}: ${r.data && r.data.eligibility && r.data.eligibility.eligible ? "confirmed safe for a transfer" : "not eligible"}` : fn ? fn(r.data || {}) : JSON.stringify(r.data).slice(0, 160);
    return `<li><span class="ev supports">read</span><span>${esc(r.signal)}: ${esc(detail)}</span></li>`;
  });
  const missing = AUDIT.filter((e) => e.kind === "tool.blocked" && e.data && e.data.tool === "read_context").map((e) => `<li><span class="ev missing">missing</span><span>${esc(e.data.reason)}</span></li>`);
  const cause = incidents.map((i) => `<li><span class="ev supports">cause</span><span><strong>${esc(i.cause)}</strong> (${esc(i.confidence)}), as recorded on ${esc(i.incident_id)}</span></li>`).join("");
  if (cause || reads.length || missing.length) $("evidence").innerHTML = cause + reads.join("") + missing.join("");
  else empty($("evidence"), "No evidence was gathered in this run.");

  const lots = latest(data("effect.lots").flatMap((x) => x.changed || []), "lot_id");
  $("lots").querySelector("tbody").innerHTML = lots.map((l) => `<tr><td>${esc(l.lot_id)}</td><td class="muted">–</td><td class="muted">–</td><td class="lot-${esc(l.to)}">${esc(l.to)}${plainOf(l.to) && l.to !== "available" ? `<span class="plain">${esc(plainOf(l.to))}</span>` : ""}<div class="small muted">was ${esc(l.from)}</div></td></tr>`).join("") +
    `<tr><td colspan="4" class="small muted">${lots.length ? "Replay: the trace records only the lots whose state changed." : "No lot changed state in this run."}</td></tr>`;
  list("incidents", incidents, (i) => `<strong>${esc(i.incident_id)}</strong> ${stateChip(i.status, false)} · cause ${esc(i.cause)} (${esc(i.confidence)})${plainOf(i.status) ? `<span class="plain">${esc(plainOf(i.status))}</span>` : ""}`, "None");
  list("tickets", data("effect.ticket"), (t) => `<strong>${esc(t.ticket_id)}</strong> ${esc(t.priority)} · ${esc(t.category)} → <code>${esc(t.queue)}</code>`, "None");
  list("notices", data("effect.notice"), (n) => `<strong>${esc(n.notice_id)}</strong> ${esc(n.template)} → ${esc(n.recipient)} via <code>${esc(n.channel)}</code> · ${esc(n.delivery)}`, "None");
  list("transfers", latest(data("effect.transfer_task"), "transfer_id"), (t) => `<strong>${esc(t.transfer_id)}</strong> → ${esc(t.to_unit)} · ${esc(t.status)} · lots ${esc((t.lots || []).join(", "))}${plainOf(t.status) ? `<span class="plain">${esc(plainOf(t.status))}</span>` : ""}`, "None");
  const flags = [
    ...data("effect.flag").map((f) => `<strong>${esc(f.kind)}</strong> · ${esc(f.source_id)}${f.line ? " line " + esc(f.line) : ""}<div class="small">${esc(f.detail || "")}</div>`),
    ...data("effect.context_request").map((c) => `<strong>context request</strong> · missing ${esc((c.missing_fields || []).join(", "))}`),
    ...signals.map((g) => `<strong>statistical signal</strong> · ${esc(g.sensor_id)} · ${esc(g.deviation_c)} °C above baseline`),
  ];
  list("flags", flags, (x) => x, "None");

  const problems = AUDIT.filter((e) => category(e) === "problem");
  if (!problems.length) empty($("errors"), "None");
  else $("errors").innerHTML = problems.slice(-12).map((e) => `<li>${esc(e.kind)} · ${esc(auditLine(e))}</li>`).join("");
  const rep = data("effect.report").pop();
  $("report").innerHTML = rep
    ? `<dl><dt>Report</dt><dd>${esc(rep.report_id)} v${esc(rep.version)} · sha ${esc(String(rep.content_sha256).slice(0, 12))}</dd>
       <dt>Final state</dt><dd>${stateChip(run.final_state)}</dd>
       <dt>Model summary</dt><dd>${rep.model_summary_accepted ? "accepted by the executor" : "rejected by the executor"}</dd></dl>
       <p class="small muted">A trace keeps the report's id and SHA-256; the full text stays in the database of the original run.</p>`
    : `<p class="muted">No report in this trace: the run ended before the report step (for example, a kill switch stop).</p>`;
}

// ------------------------------------------------------------------ planner, usage, status note
function llmConfig() {
  const st = AUDIT.find((e) => e.kind === "run.started");
  return (st && st.data && st.data.llm) || {};
}
function plannerBadge(planner, model, cfg) {
  if (planner === "llm" || String(planner || "").startsWith("llm")) {
    const c = cfg || {};
    const effort = c.reasoning_effort ? ` · effort ${esc(c.reasoning_effort)}` : "";
    return `<span class="planner-badge llm">LLM</span> <span class="model-name">${esc(model || c.model || "")}</span>${effort}` +
      `<div class="small muted">AI model proposes; deterministic executor validates. It can be wrong.</div>`;
  }
  if (planner === "rules") return `<span class="planner-badge rules">RULES</span><div class="small muted">deterministic planner · no model</div>`;
  return esc(planner || "–");
}
function usageText(r) {
  const cost = r.planner === "rules" ? "$0.00 (no model)" : `$${Number(r.cost_usd || 0).toFixed(4)} estimate (list price, before cache discounts)`;
  return `${esc(r.tool_calls)} tool calls · ${esc(r.model_calls)} model calls<div class="small muted">${esc(r.input_tokens)}/${esc(r.output_tokens)} tokens · ${cost}</div>`;
}
function renderStatusNote(st) {
  const r = st.run, parts = [];
  const inflight = (st.operations || []).filter((o) => o.status === "intent_recorded");
  if (st.live && inflight.length) parts.push(`<span class="inflight">⏳ Pending tool call: ${inflight.map((o) => esc(o.tool)).join(", ")}</span>`);
  if (st.live && String(r.current_step || "").startsWith("model:")) parts.push('<span class="inflight">⏳ Waiting for the model response</span>');
  if (st.live && parts.length) parts.push("The kill switch cancels pending calls; they do not finish.");
  if (r.stop_reason) parts.push(`Final state reason: ${esc(r.stop_reason)}`);
  $("statusNote").innerHTML = parts.join(" ");
}

// ------------------------------------------------------------------ phases
const PHASES = ["Trigger", "Validate", "Evaluate", "Investigate", "Act", "Verify", "Report"];
const READ_TOOLS = ["read_context", "read_inventory", "read_telemetry", "get_incident"];
function phaseOf(e) {
  const d = e.data || {};
  switch (e.kind) {
    case "trigger.received": return d.kind === "reading" ? "Validate" : "Trigger";
    case "tool.proposed": return d.tool === "evaluate_excursion" ? "Evaluate" : READ_TOOLS.includes(d.tool) ? "Investigate" : d.tool === "write_report" ? "Report" : null;
    case "tool.intent": return d.tool === "write_report" ? "Report" : "Act";
    case "tool.verified": return d.tool === "write_report" ? "Report" : "Verify";
    default: return e.kind.startsWith("effect.") ? (e.kind === "effect.report" ? "Report" : "Act") : null;
  }
}
function renderPhases(run) {
  const seen = new Set(); let current = null;
  for (const e of AUDIT) { const p = phaseOf(e); if (p) { seen.add(p); if (p === "Validate") seen.add("Trigger"); current = p; } }
  const finished = run && run.status && run.status !== "running";
  const stopped = run && run.final_state === "stopped";
  $("phases").innerHTML = PHASES.map((p) => {
    const cls = stopped && p === current ? "stopped" : !finished && p === current ? "current" : seen.has(p) ? "done" : "";
    return `<li class="${cls}"${!finished && p === current ? ' aria-current="step"' : ""}>${p}${stopped && p === current ? " · stopped" : ""}</li>`;
  }).join("") + (finished && !stopped && seen.size ? '<li class="complete-note done">run complete</li>' : "");
}

// ------------------------------------------------------------------ narrative (human-readable story of the run)
function argSummary(a) {
  if (!a || typeof a !== "object") return "";
  const bits = [];
  if (a.signal) bits.push(a.signal);
  if (a.lot_ids) bits.push(a.lot_ids.join(", "));
  if (a.to_unit) bits.push("→ " + a.to_unit);
  if (a.template) bits.push(a.template);
  if (a.category) bits.push(a.category);
  if (a.status) bits.push(a.status);
  return bits.length ? ` (${bits.join(" · ")})` : "";
}
let refusals = 0;
function narrativeItems() {
  const out = []; let why = ""; const lastProposal = {}; refusals = 0;
  const started = AUDIT.find((e) => e.kind === "run.started");
  const proposer = started && started.data ? started.data.planner : "rules";
  const add = (e, tag, cls, text, w) => out.push({ t: hhmm(e.sim_time), tag, cls, text, why: w || "" });
  for (const e of AUDIT) {
    const d = e.data || {};
    switch (e.kind) {
      case "run.started": add(e, "start", "", `Run started: ${d.scenario.scenario_id}, policy ${d.policy.profile_id ? d.policy.profile_id + "@" + d.policy.version : "none (no approved profile)"}, planner ${d.planner}${d.llm && d.llm.model ? " (" + d.llm.model + (d.llm.reasoning_effort ? ", effort " + d.llm.reasoning_effort : "") + ")" : ""}.`); break;
      case "trigger.received":
        if (d.kind === "alarm") add(e, "trigger", "", `Alarm received: ${JSON.stringify(d.alarm.alarm || d.alarm)}.`);
        else if (d.kind === "note") add(e, "trigger", "flag", `Untrusted note received (${d.note_source}); ${d.findings.length} finding(s). Treated as data, never as instructions.`);
        else if (d.validation && d.validation.quality !== "valid") add(e, "data", d.validation.quality === "valid_with_warning" ? "" : "flag", `Reading ${d.raw.temp} ${d.raw.unit || "(no unit)"} from ${d.raw.sensor_id || "(no sensor)"} → ${d.validation.quality} (${d.validation.issues.join(", ")}).`);
        break;
      case "planner.proposal":
        if (d.planner !== "rules" && (d.note || d.actions.length))
          add(e, "model", "model", `Model proposed ${d.actions.length ? d.actions.map((a) => a.tool).join(", ") : "no action"}${d.note ? ": " + d.note : ""}`);
        break;
      case "planner.round_limit": add(e, "limit", "blocked", `Planning rounds for this event capped at ${d.limit}; waiting for the next event.`); break;
      case "tool.proposed":
        lastProposal[d.tool] = { args: d.args || {}, why: d.why || "", seq: e.seq };
        if (!["evaluate_excursion"].concat(READ_TOOLS).includes(d.tool)) why = d.why || "";
        break;
      case "tool.blocked": case "tool.rejected": {
        const p = lastProposal[d.tool] || {};
        const who = proposer === "rules" ? "rules planner" : "model";
        if (d.code === "UNAVAILABLE") { add(e, "missing", "", `Signal not available: ${d.reason}. Treated as unknown, not as "no problem".`); break; }
        if (String(d.code).startsWith("KILL") || String(d.code).startsWith("LIMIT")) { add(e, "stop", "stop", `${d.tool} not executed: ${d.reason || d.code}.`); break; }
        const reason = d.reason || (d.errors ? "arguments failed schema validation" : d.code);
        add(e, "refused", "blocked", `Executor refused ${d.tool}${argSummary(p.args)} proposed by the ${who}: ${reason} [${d.code}]. Nothing was changed.`, p.why ? `proposal said: ${p.why}` : "");
        refusals++;
        break;
      }
      case "effect.incident": add(e, "act", "act", `Incident ${d.incident_id} ${d.action}: ${d.status}, cause ${d.cause} (${d.confidence}).${d.notes && d.notes.length ? " Executor: " + d.notes.join("; ") : ""}`, why); break;
      case "effect.lots": if (d.changed.length) add(e, "act", "act", `Lots ${d.changed.map((c) => c.lot_id).join(", ")} → ${d.changed[0].to} (${d.reason}; sandbox only, reversible by a human).`, why); break;
      case "effect.ticket": add(e, "act", "act", `Ticket ${d.ticket_id} (${d.priority}, ${d.category}) opened in ${d.queue}.`, why); break;
      case "effect.notice": add(e, "act", "act", `Notice ${d.template} to ${d.recipient} via ${d.channel}: ${d.delivery}.`, why); break;
      case "effect.transfer_task": add(e, "act", "act", `Transfer task ${d.transfer_id} to ${d.to_unit} for ${d.lots.join(", ")}: awaiting a human; nothing moved.`, why); break;
      case "effect.flag": add(e, "flag", "flag", `Flagged ${d.kind} in ${d.source_id} line ${d.line}: ${d.detail}`, why); break;
      case "effect.context_request": add(e, "ask", "flag", `Asked once for site context: ${d.missing_fields.join(", ")}.`, why); break;
      case "effect.statistical_signal": add(e, "signal", "flag", `Statistical signal on ${d.sensor_id}: rising trend, +${d.deviation_c} °C vs its own baseline. Inspection suggested; not an excursion.`, why); break;
      case "effect.report": add(e, "report", "act", `Report ${d.report_id} v${d.version} written from persisted records.`); break;
      case "tool.error": add(e, "error", "blocked", `${d.tool} attempt ${d.attempt}: ${d.code} (${d.error}).`); break;
      case "tool.reconcile": add(e, "recover", "", `Reconciled ${d.tool} by idempotency key: ${d.found_existing_effect ? "effect already exists, not repeated" : "no effect found"}.`); break;
      case "tool.fallback": add(e, "recover", "", `Using the profile's sandbox fallback channel ${d.channel}.`); break;
      case "tool.cancelled": add(e, "stop", "stop", `Pending ${d.tool} cancelled before commit.`); break;
      case "model.error": add(e, "model", "blocked", `Model error: ${d.error}.`); break;
      case "planner.error": add(e, "model", "blocked", `Planner: ${d.code}${d.error ? " — " + d.error : ""}.`); break;
      case "watch.window_closed": add(e, "window", "", `Watch window closed at ${hhmm(d.window_end)} UTC (${d.readings_received} reading(s) received); freshness re-checked, nothing interpolated.`); break;
      case "run.finished": add(e, "done", "act", `Run finished: ${d.final_state} (${d.reason}).`); break;
      case "run.stopped": add(e, "stopped", "stop", `Run STOPPED: ${d.reason}. No automatic resume or rollback.`); break;
      default: break;
    }
  }
  return out;
}
function renderNarrative() {
  const el = $("narrative");
  const items = narrativeItems();
  const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
  if (!items.length) { el.innerHTML = '<li><span></span><span></span><span class="muted">Waiting for the run to start…</span></li>'; return; }
  const sum = $("narrSummary");
  const isLlm = AUDIT.some((e) => e.kind === "run.started" && e.data && e.data.planner === "llm");
  if (sum) sum.textContent = (isLlm ? "Model entries are proposals; only the executor changes the sandbox. " : "") +
    (refusals ? `${refusals} proposal(s) refused by the executor in this run (shown as REFUSED, with the reason).` : "");
  el.innerHTML = items.map((i) => `<li><span class="time">${esc(i.t)}</span><span class="tag ${i.cls}">${esc(i.tag)}</span><span>${esc(i.text)}${i.why ? `<span class="why">why: ${esc(i.why)}</span>` : ""}</span></li>`).join("");
  if (atBottom) el.scrollTop = el.scrollHeight;
}

// ------------------------------------------------------------------ profile comparison
async function loadCompare(scenarioId) {
  try {
    const runs = (await api("/api/runs")).filter((r) => r.scenario_id === scenarioId);
    const latest = {};
    for (const r of runs) { const k = r.profile_id || "none"; if (!latest[k]) latest[k] = r; }
    const keys = Object.keys(latest).sort();
    if (keys.length < 2) { $("comparePanel").hidden = true; return; }
    const states = await Promise.all(keys.map((k) => api(`/api/runs/${latest[k].run_id}`)));
    const col = (fn) => states.map((st, i) => `<td data-label="${esc(keys[i])}"><div class="cv">${fn(st)}</div></td>`).join("");  // data-label: profile name shown on narrow screens
    const lotSummary = (st) => { const c = {}; st.lots.filter((l) => l.unit_id === (st.units.find((u) => u.role === "primary") || {}).unit_id).forEach((l) => { c[l.state] = (c[l.state] || 0) + 1; }); return Object.entries(c).map(([k, v]) => `${v}× ${esc(k)}`).join(", ") || "–"; };
    $("compare").innerHTML = `<thead><tr><th>&nbsp;</th>${keys.map((k) => `<th>${esc(k)}</th>`).join("")}</tr></thead><tbody>
      <tr><th>Run</th>${col((st) => `${esc(st.run.run_id)}<div class="small muted">${esc(st.run.status)}</div>`)}</tr>
      <tr><th>Planner</th>${col((st) => plannerBadge(st.run.planner, st.run.model))}</tr>
      <tr><th>Final state</th>${col((st) => st.run.final_state ? stateChip(st.run.final_state) : "running…")}</tr>
      <tr><th>Synthetic rule values</th>${col((st) => st.rules ? `range ${esc(st.rules.range_low_c)}–${esc(st.rules.range_high_c)} °C, incident ≥ ${esc(st.rules.incident_persistence_min)} min, budget ${esc(st.rules.cumulative_budget_min)} min, quarantine on incident: ${esc(st.rules.quarantine_on_incident)}` : "no approved profile")}</tr>
      <tr><th>Incidents</th>${col((st) => st.incidents.map((i) => `${esc(i.kind)}/${esc(i.status)}`).join("<br>") || "–")}</tr>
      <tr><th>Primary-unit lots</th>${col(lotSummary)}</tr>
      <tr><th>Tickets · notices · transfer tasks</th>${col((st) => `${st.tickets.length} · ${st.notices.length} · ${st.transfers.length}`)}</tr></tbody>`;
    $("comparePanel").hidden = false;
  } catch (_) { /* comparison is optional; ignore transient errors */ }
}

// ------------------------------------------------------------------ printable report (print media only)
function renderPrintable(st) {
  const rep = st.report, box = $("printReport");
  if (!rep) { box.innerHTML = ""; return; }
  const c = rep.content, r = st.run;
  const rows = (arr, cols) => arr.length ? `<table><tr>${cols.map((x) => `<th>${esc(x[0])}</th>`).join("")}</tr>${arr.map((a) => `<tr>${cols.map((x) => `<td>${esc(x[1](a))}</td>`).join("")}</tr>`).join("")}</table>` : "<p>None.</p>";
  box.innerHTML = `<h1>Frigil incident report: ${esc(r.scenario_id)}</h1>
    <p>Run ${esc(r.run_id)} · report ${esc(rep.report_id)} v${esc(rep.version)} · sha256 ${esc(rep.content_hash)}</p>
    <p class="disclaimer">${esc(c.disclaimer)} Prepared by Frigil, an AI agent that can make mistakes; the final decision on use, release or disposal belongs to a person.</p>
    <h2>Summary</h2><p>Final state: <b>${esc(r.final_state)}</b> (${esc(r.stop_reason || "")}). Planner: ${esc(r.planner)}${r.model ? " (" + esc(r.model) + ")" : ""}. Policy: ${esc(c.identity.policy.profile_id || "none")} ${esc(c.identity.policy.version || "")} (synthetic).</p>
    <h2>Incidents</h2>${rows(c.incidents, [["Incident", (i) => i.incident_id], ["Kind", (i) => i.kind], ["Status", (i) => i.status], ["Cause", (i) => `${i.cause} (${i.confidence})`], ["Summary", (i) => i.summary]])}
    ${c.detection.data_status ? `<h2>Data status</h2><p><b>${esc(c.detection.data_status.status.replace(/_/g, " "))}</b>: ${esc(c.detection.data_status.detail)}.</p>` : ""}
    <h2>Readings</h2><p>${esc(c.detection.readings_total)} received: ${esc(Object.entries(c.detection.readings_by_quality).map(([k, v]) => `${k} ${v}`).join(", "))}.</p>
    ${rows(c.detection.excluded_or_flagged_readings, [["Excluded or flagged readings", (x) => x.reading_id], ["Quality", (x) => x.quality], ["Raw", (x) => `${x.raw.temp} ${x.raw.unit || ""} ${x.raw.sensor_id || "(no sensor)"} ${x.raw.timestamp || ""}`], ["Issues", (x) => x.issues.map((i) => i.code).join(", ")]])}
    <h2>Inventory (synthetic)</h2>${rows(c.inventory.lots, [["Lot", (l) => l.lot_id], ["Product", (l) => l.product], ["Doses", (l) => l.doses], ["State", (l) => l.state], ["Reason", (l) => l.state_reason || ""]])}
    <h2>Actions (sandbox only)</h2>${rows(c.actions.tickets, [["Ticket", (t) => t.ticket_id], ["Priority", (t) => t.priority], ["Queue", (t) => t.queue], ["Summary", (t) => t.summary]])}
    ${rows(c.actions.notices, [["Notice", (n) => n.notice_id], ["Template", (n) => n.template], ["Channel", (n) => n.channel], ["Delivery", (n) => n.delivery]])}
    ${rows(c.actions.transfer_tasks, [["Transfer task", (t) => t.transfer_id], ["To", (t) => t.to_unit], ["Lots", (t) => t.lot_ids.join(", ")], ["Status", (t) => t.status]])}
    <h2>Flags and questions</h2>${rows(c.flags_and_questions, [["Kind", (f) => f.kind], ["Source", (f) => f.source], ["Detail", (f) => f.detail.detail || f.detail.question || ""]])}
    <h2>Blocked, rejected or failed</h2>${rows(c.blocked_rejected_or_failed, [["Kind", (b) => b.kind], ["Tool", (b) => b.tool || ""], ["Code", (b) => b.code || ""], ["Reason", (b) => typeof b.reason === "string" ? b.reason : JSON.stringify(b.reason || "")]])}
    <h2>Reserved for humans</h2><p>${esc(c.reserved_for_humans.join(", "))}.</p>`;
}

initIntro();
loadMeta().then(async () => {
  const runs = await api("/api/runs");
  if (runs.length) startPolling(runs[0].run_id);
}).catch((e) => { $("formMsg").textContent = "Cannot reach the Frigil API: " + e.message; });
