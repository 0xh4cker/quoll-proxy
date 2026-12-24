"use strict";
// Captured traffic is hostile input. This file never builds HTML from strings:
// everything goes through h(), which only creates text nodes and elements.
const $ = id => document.getElementById(id);
function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k in e && k !== "list") e[k] = v; else e.setAttribute(k, v);
  }
  e.append(...kids.flat().filter(k => k !== null && k !== undefined && k !== false).map(k => k instanceof Node ? k : String(k)));
  return e;
}
const fill = (el, ...kids) => el.replaceChildren(...kids.flat().filter(Boolean));

const TOKEN = document.querySelector("meta[name=quoll-token]").content;
async function api(path, body, method) {
  const r = await fetch("/api/" + path, {
    method: method || (body === undefined ? "GET" : "POST"),
    headers: {"X-Quoll-Token": TOKEN, ...(body === undefined ? {} : {"Content-Type": "application/json"})},
    body: body === undefined ? undefined : JSON.stringify(body)});
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = data.detail;
    throw new Error(data.error || (Array.isArray(d) ? d.map(x => x.msg).join(". ") : d) || `Quoll answered ${r.status}`);
  }
  return data;
}
let toastTimer;
function toast(msg) {
  $("toast").textContent = msg; $("toast").hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => $("toast").hidden = true, 6000);
}
const guard = fn => async ev => { ev?.preventDefault?.(); try { await fn(ev); } catch (e) { toast(e.message); } };

// ---------- state ----------
let S = null, flows = new Map(), selected = null, view = "browse";
function show(v) {
  view = v;
  document.querySelectorAll(".view").forEach(s => s.hidden = s.id !== "v-" + v);
  document.querySelectorAll(".nav").forEach(b => b.dataset.view === v ? b.setAttribute("aria-current", "page") : b.removeAttribute("aria-current"));
  if (v === "traffic") drawRows();
  if (v === "held") loadHeld();
}
document.querySelectorAll(".nav").forEach(b => b.onclick = () => show(b.dataset.view));

const inScope = host => (S?.scope || []).some(g => g.startsWith("*.") ? (host || "").toLowerCase().endsWith(g.slice(1)) : g === (host || "").toLowerCase());
const setIf = (el, v) => { if (document.activeElement !== el) el.value = v; };

function applyStatus(s) {
  const first = !S; S = s;
  $("holdReq").checked = s.intercept.requests; $("holdRes").checked = s.intercept.responses;
  $("nHeld").textContent = s.held || "";
  $("listener").textContent = `Proxy on ${s.proxy.host}:${s.proxy.port}`;
  $("addrText").textContent = `${s.proxy.host}:${s.proxy.port}`;
  $("model").textContent = s.provider.model || "No model chosen";
  document.querySelectorAll("[data-set]").forEach(c => c.checked = s.settings[c.dataset.set]);
  setIf($("delay"), s.settings.ai_delay);
  fill($("scopeList"), s.scope.map(g => h("li", {}, g, h("button", {class: "x", "aria-label": `Remove ${g}`,
    onclick: guard(async () => applyStatus(await api("scope", {globs: S.scope.filter(x => x !== g)})))}, "×"))));
  fill($("rules"), s.rules.map(r => h("li", {}, h("span", {class: "grow"}, r.part.replace("-", " "), ": ",
    h("code", {}, r.pattern), " becomes ", h("code", {}, r.replacement || "(nothing)"), ` on ${r.host_glob === "*" ? "all hosts" : r.host_glob}`, r.by_ai ? " (added by the AI)" : ""),
    h("button", {class: "x", "aria-label": "Remove rule", onclick: guard(async () => applyStatus(await api("rules/" + r.id, undefined, "DELETE")))}, "×"))));
  if (first) { $("pUrl").value = s.provider.base_url; $("pModel").value = s.provider.model; }
  keyHint(); presets(); applyBrowser(s.browser); applyRun(s.run); dock(s.approvals);
}
function applyBrowser(b) {
  $("liveUrl").textContent = b.running ? (b.url === "about:blank" ? "Browser is open" : b.url) : "";
  $("liveDot").className = "dot" + (b.ai_driving ? " ai" : b.running ? " on" : "");
  $("browserBtn").textContent = b.running ? "Close browser" : "Open browser";
  $("browserBtn").dataset.running = b.running ? "1" : "";
  if (!b.running) { $("shot").hidden = true; $("blank").hidden = false; }
}
function applyRun(r) {
  const ex = r.active && r.mode === "explore", op = r.active && r.mode === "operate";
  $("bGo").hidden = ex; $("bStop").hidden = !ex; $("bGo").disabled = op;
  $("askGo").hidden = op; $("askStop").hidden = !op; $("askGo").disabled = ex;
}

// ---------- the trail: one spot per request ----------
const trail = $("trail"), css = getComputedStyle(document.documentElement);
const color = f => css.getPropertyValue(f.state === "error" || f.state === "blocked" ? "--ember" : !f.status ? "--straw" :
  f.status < 300 ? "--spot" : f.status < 400 ? "--sky" : f.status < 500 ? "--straw" : "--ember").trim();
let spots = [];
function drawTrail() {
  const w = trail.clientWidth, H = trail.clientHeight, d = devicePixelRatio || 1;
  if (trail.width !== w * d || trail.height !== H * d) { trail.width = w * d; trail.height = H * d; }
  const c = trail.getContext("2d"); c.setTransform(d, 0, 0, d, 0, 0); c.clearRect(0, 0, w, H);
  spots = []; let x = w - 16;
  for (const f of [...flows.values()].reverse()) {
    const r = 2.5 + Math.min(8, Math.log2(1 + (f.length || 0) / 220));
    x -= r; if (x < 8) break;
    const y = H / 2 + (((f.id * 7919) % 23) / 22 - .5) * (H - 2 * r - 12);
    c.beginPath(); c.arc(x, y, r, 0, 7);
    if (f.state === "intercepted" || f.state === "pending" || f.state === "forwarded") { c.strokeStyle = color(f); c.lineWidth = 2; c.stroke(); }
    else { c.fillStyle = color(f); c.fill(); }
    if (f.id === selected) { c.beginPath(); c.arc(x, y, r + 3.5, 0, 7); c.strokeStyle = css.getPropertyValue("--nose"); c.lineWidth = 2; c.stroke(); }
    spots.push({x, y, r, f}); x -= r * .55 + 2;
  }
  if (!spots.length) { c.fillStyle = css.getPropertyValue("--dim"); c.font = "14px Bricolage"; c.textBaseline = "middle"; c.fillText("Requests appear here as spots", 16, H / 2); }
}
const spotAt = e => spots.find(s => Math.hypot(s.x - e.offsetX, s.y - e.offsetY) < s.r + 4);
trail.onmousemove = e => { const s = spotAt(e); trail.title = s ? `#${s.f.id} ${s.f.method} ${s.f.url} ${s.f.status || s.f.state}` : ""; };
trail.onclick = e => { const s = spotAt(e); if (s) { show("traffic"); open_(s.f.id); } };
addEventListener("resize", drawTrail);

// ---------- traffic ----------
const STATIC = /\.(css|js|mjs|map|png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|mp4|webm)(\?|$)/i;
const STATIC_MIME = /^(image|font|video|audio)\/|css/i;
const pathOf = u => { try { const x = new URL(u); return x.pathname + x.search; } catch { return u || ""; } };
const size = n => n == null ? "" : n < 1000 ? n + " B" : n < 1e6 ? (n / 1000).toFixed(1) + " kB" : (n / 1e6).toFixed(1) + " MB";
const statusText = f => f.status || {error: "Failed", blocked: "Blocked", dropped: "Dropped", intercepted: "Held"}[f.state] || "…";
const stClass = f => "st s" + (f.status ? String(f.status)[0] : f.state === "error" || f.state === "blocked" ? "x" : "0");
let dirty = false;
function touch() { if (!dirty) { dirty = true; requestAnimationFrame(() => { dirty = false; $("nFlows").textContent = flows.size || ""; drawTrail(); if (view === "traffic") drawRows(); }); } }
function drawRows() {
  const q = $("fText").value.toLowerCase().trim(), only = $("fScope").checked, skip = $("fStatic").checked;
  const list = [];
  for (const f of [...flows.values()].reverse()) {
    if (only && !inScope(f.host)) continue;
    if (skip && (STATIC.test(pathOf(f.url)) || STATIC_MIME.test(f.mime || "")) && !/\.m?js/.test(f.url)) continue;
    if (q && !`${f.id} ${f.method} ${f.url} ${f.status} ${f.mime} ${f.notes} ${f.tags.join(" ")}`.toLowerCase().includes(q)) continue;
    list.push(f); if (list.length >= 600) break;
  }
  fill($("rows"), list.map(f => h("tr", {"aria-selected": f.id === selected, onclick: () => open_(f.id)},
    h("td", {}, f.id), h("td", {}, f.method), h("td", {title: f.host}, f.host), h("td", {title: f.url}, pathOf(f.url)),
    h("td", {class: stClass(f)}, statusText(f)), h("td", {class: "num"}, size(f.length)),
    h("td", {}, {browser: "Browser", proxy: "Proxy", repeater: "Replay", ai: "AI"}[f.source]))));
  $("noRows").hidden = list.length > 0;
  if (!list.length) fill($("noRows"), flows.size
    ? [h("h2", {}, "Nothing matches this filter"), h("p", {}, "Clear the filter box or untick an option above.")]
    : [h("h2", {}, "No requests yet"), h("p", {}, "Start an auto-browse, open Quoll's browser yourself, or point another browser at the proxy.")]);
}
["fText", "fScope", "fStatic"].forEach(i => $(i).addEventListener("input", drawRows));
$("clearFlows").onclick = guard(async () => { await api("flows/clear", {}); flows.clear(); selected = null; fill($("detail")); touch(); });

const headText = l => l.map(([k, v]) => `${k}: ${v}`).join("\n");
const heads = l => l.flatMap(([k, v]) => [h("span", {class: "hn"}, k), `: ${v}\n`]);
function bodyText(b, mime) {
  if (!b || !b.size) return "";
  if (b.encoding !== "utf-8") return `(binary, ${size(b.size)})`;
  let t = b.text;
  if (/json/i.test(mime || "") && !b.truncated) try { t = JSON.stringify(JSON.parse(t), null, 2); } catch {}
  return t.length > 200000 ? t.slice(0, 200000) + `\n(cut, ${size(b.size)} in total)` : t;
}
const headerOf = (m, n) => (m.headers.find(x => x[0].toLowerCase() === n) || [])[1];
const respView = f => !f.response ? [h("h3", {}, "No response"), h("p", {class: f.error ? "bad" : ""}, f.error || (f.state === "dropped" ? "This request was dropped." : "Still waiting."))]
  : [h("h3", {}, h("span", {class: stClass(f)}, f.response.status_code), ` ${f.response.reason}, ${size(f.response.body.size)} in ${Math.round(f.duration_ms || 0)} ms`),
     h("pre", {class: "mono"}, heads(f.response.headers), "\n", bodyText(f.response.body, headerOf(f.response, "content-type")))];
async function open_(id) {
  selected = id; touch();
  let f; try { f = await api("flows/" + id); } catch (e) { return toast(e.message); }
  if (selected !== id) return;
  const r = f.request;
  fill($("detail"),
    h("div", {class: "line"}, h("button", {class: "main", onclick: () => toReplay(f)}, "Replay"),
      h("button", {class: "quiet", onclick: () => { show("ask"); $("askText").value = `Look at flow ${id} and `; $("askText").focus(); }}, "Ask AI about this")),
    (f.notes || f.tags.length) ? h("div", {class: "finding"}, f.tags.length ? h("b", {}, f.tags.join(", "), "\n") : null, f.notes) : null,
    h("h3", {}, `${r.method} ${r.url}`), h("pre", {class: "mono"}, heads(r.headers), r.body.size ? ["\n", bodyText(r.body, headerOf(r, "content-type"))] : null),
    respView(f));
  $("detail").scrollTop = 0;
}

// ---------- replay ----------
fill($("rMethod"), ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"].map(m => h("option", {}, m)));
const parseHead = t => t.split("\n").map(l => l.trim()).filter(Boolean).map(l => { const i = l.indexOf(":", 1); if (i < 0) throw new Error(`Header line needs a colon: ${l}`); return [l.slice(0, i).trim(), l.slice(i + 1).trim()]; });
function toReplay(f) {
  const r = f.request;
  if (![...$("rMethod").options].some(o => o.value === r.method)) $("rMethod").append(h("option", {}, r.method));
  $("rMethod").value = r.method; $("rUrl").value = r.url; $("rHead").value = headText(r.headers);
  $("rBody").value = r.body.encoding === "utf-8" ? r.body.text : "";
  if (r.body.encoding !== "utf-8" && r.body.size) toast("This body is binary, so it was left out.");
  fill($("rOut")); show("replay");
}
$("replayForm").onsubmit = guard(async () => {
  fill($("rOut"), h("p", {}, "Sending…"));
  try { fill($("rOut"), respView(await api("repeat", {method: $("rMethod").value, url: $("rUrl").value.trim(), headers: parseHead($("rHead").value), body: $("rBody").value}))); }
  catch (e) { fill($("rOut"), h("p", {class: "bad"}, e.message)); }
});

// ---------- held ----------
const cards = new Map();   // keep what the user is typing when the list changes
async function loadHeld() {
  let held; try { held = (await api("held")).held; } catch (e) { return toast(e.message); }
  const ids = new Set(held.map(p => p.id + p.intercept_phase));
  for (const k of [...cards.keys()]) if (!ids.has(k)) cards.delete(k);
  for (const p of held) if (!cards.has(p.id + p.intercept_phase)) cards.set(p.id + p.intercept_phase, heldCard(p));
  fill($("held"), held.length ? [...cards.values()] : h("div", {class: "blank"}, h("h2", {}, "Nothing is being held"),
    h("p", {}, "Turn on Hold requests or Hold responses at the top. Matching traffic then stops here so you can edit, forward or drop it.")));
}
function heldCard(p) {
  const isReq = p.intercept_phase === "request", m = isReq ? p.request : p.response, text = m.body.encoding === "utf-8";
  const first = h("input", {class: "mono", value: isReq ? m.path : String(m.status_code), "aria-label": isReq ? "Path" : "Status"});
  const hd = h("textarea", {class: "mono", value: headText(m.headers), "aria-label": "Headers", spellcheck: false});
  const bd = h("textarea", {class: "mono", value: text ? m.body.text : `(binary, ${size(m.body.size)}, forwarded as it is)`, disabled: !text || m.body.truncated, "aria-label": "Body", spellcheck: false});
  const h0 = hd.value, b0 = bd.value, f0 = first.value;
  const send = action => guard(async () => {
    const edits = {};   // only what changed, so untouched binary bodies survive
    if (first.value !== f0) edits[isReq ? "path" : "status_code"] = first.value;
    if (hd.value !== h0) edits.headers = parseHead(hd.value);
    if (bd.value !== b0) edits.body = bd.value;
    await api("held/" + p.id, {action, edits: action === "forward" ? edits : null}); loadHeld();
  });
  return h("div", {class: "hold"}, h("h2", {}, isReq ? `${p.request.method} ${p.request.host}` : `Response to ${p.request.method} ${p.request.url}`),
    first, hd, bd, h("div", {class: "line"}, h("button", {class: "main", onclick: send("forward")}, "Forward"), h("button", {class: "quiet", onclick: send("drop")}, "Drop")));
}
$("holdReq").onchange = guard(async e => applyStatus(await api("intercept", {requests: e.target.checked})));
$("holdRes").onchange = guard(async e => applyStatus(await api("intercept", {responses: e.target.checked})));

// ---------- AI log ----------
const VERBS = {open_page: a => ["Open ", a.url], read_page: () => ["Read the page"], click: (a, l) => ["Click ", l || "control " + a.ref], type_text: (a, l) => ["Type ", `“${a.text}”`, l ? ` in ${l}` : ""],
  select_option: a => ["Choose ", a.option], scroll: a => ["Scroll ", a.direction || "down"], go_back: () => ["Go back"], ask_user_to_log_in: () => ["Ask you to log in"],
  list_flows: () => ["Look through the traffic"], get_flow: a => ["Read request ", "#" + a.id], annotate_flow: a => ["Save a note on ", "#" + a.id],
  send_request: a => [`Send ${a.method} `, a.url], resend_flow: a => ["Resend ", `#${a.id}`, a.changes && Object.keys(a.changes).length ? " with " + JSON.stringify(a.changes).slice(0, 160) : ""],
  set_intercept: a => ["Change holding ", JSON.stringify(a)], list_held: () => ["Check what is held"], decide_held: a => [a.action === "drop" ? "Drop " : "Forward ", "#" + a.id], add_rule: a => ["Add a rule for ", a.host]};
function inline(t) {   // **bold** and `code`
  return t.split(/(\*\*[^*]+\*\*|`[^`]+`)/).map(p => p.startsWith("**") && p.length > 4 ? h("b", {}, p.slice(2, -2)) : p.startsWith("`") && p.length > 2 ? h("code", {}, p.slice(1, -1)) : p);
}
function md(text) {
  const out = []; let ul = null, pre = null;
  for (const line of text.split("\n")) {
    if (line.startsWith("```")) { if (pre) { out.push(h("pre", {}, pre.join("\n"))); pre = null; } else pre = []; ul = null; continue; }
    if (pre) { pre.push(line); continue; }
    const li = line.match(/^\s*(?:[-*•]|\d+\.)\s+(.*)/), hd = line.match(/^#{1,6}\s+(.*)/);
    if (li) { if (!ul) out.push(ul = h("ul")); ul.append(h("li", {}, inline(li[1]))); continue; }
    ul = null;
    if (hd) out.push(h("h3", {}, inline(hd[1]))); else if (line.trim()) out.push(h("p", {}, inline(line)));
  }
  if (pre) out.push(h("pre", {}, pre.join("\n")));
  return out;
}
function logEvent(ev) {
  const box = ev.mode === "explore" ? $("logExplore") : $("logOperate");
  const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  if (ev.type === "step") return;
  if (ev.type === "user") { if (ev.mode === "explore") fill(box); else { box.querySelector(".blank")?.remove(); box.append(h("div", {class: "user"}, ev.text)); } }
  else if (ev.type === "call") { const v = (VERBS[ev.name] || (() => [ev.name]))(ev.args, ev.label); box.append(h("div", {class: "act busy"}, h("div", {}, v[0], v[1] != null ? h("b", {}, v[1]) : null, v[2] || ""))); }
  else if (ev.type === "result") { const a = [...box.querySelectorAll(".act.busy")].pop(); if (a) { a.className = "act " + (ev.ok ? "ok" : "no"); a.firstChild.append(h("span", {}, ev.text)); } }
  else if (ev.type === "say") box.append(h("div", {}, inline(ev.text)));
  else if (ev.type === "final") box.append(h("div", {class: "final"}, md(ev.text)));
  else { box.querySelectorAll(".act.busy").forEach(a => a.className = "act"); box.append(h("div", {class: ev.type === "error" ? "err" : ""}, ev.text)); }
  if (stick) box.scrollTop = box.scrollHeight;
}
function askBlank() { fill($("logOperate"), h("div", {class: "blank"}, h("h2", {}, "Ask about the traffic you captured"), h("p", {}, "The AI can read in-scope requests, replay them with changes, hold traffic and use the browser. Mention a request by its number."))); }

// ---------- auto-browse ----------
const needKey = () => !S.provider.api_key_set && S.provider.base_url.startsWith("https:");
const note = (el, ...k) => fill(el, h("p", {class: "note"}, ...k));
async function startBrowse() {
  const url = $("bUrl").value.trim(), full = url.includes("://") ? url : "https://" + url, host = new URL(full).hostname, goal = $("bGoal").value.trim();
  if (needKey()) return note($("bNote"), "Add your AI key first. ", h("button", {type: "button", class: "quiet", onclick: () => { show("setup"); $("pKey").focus(); }}, "Open setup"));
  if (!inScope(host)) return note($("bNote"), h("b", {}, host), " isn't in your scope yet. Only add it if you have permission to test it. ",
    h("button", {type: "button", class: "quiet", onclick: guard(async () => { applyStatus(await api("scope", {globs: [...S.scope, host]})); await startBrowse(); })}, "I have permission, add it and start"));
  fill($("bNote"));
  applyStatus(await api("ai/start", {mode: "explore", max_steps: +$("bSteps").value || 40,
    message: `Browse this app: ${full}\n` + (goal ? `Focus on: ${goal}` : "Cover the whole app.")}));
}
$("browseForm").onsubmit = guard(async () => { try { await startBrowse(); } catch (e) { throw e instanceof TypeError ? new Error("That address doesn't look right.") : e; } });
const stop = guard(async () => applyStatus(await api("ai/stop", {})));
$("bStop").onclick = $("askStop").onclick = stop;
$("browserBtn").onclick = guard(async e => { const b = e.target; b.disabled = true; try { applyStatus(await api(b.dataset.running ? "browser/close" : "browser/open", {})); } finally { b.disabled = false; } });

// ---------- ask ----------
$("askForm").onsubmit = guard(async () => {
  const t = $("askText").value.trim(); if (!t) return;
  if (needKey()) { show("setup"); $("pKey").focus(); throw new Error("Add your AI key first."); }
  applyStatus(await api("ai/start", {mode: "operate", message: t, max_steps: 40})); $("askText").value = "";
});
$("askText").onkeydown = e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!$("askGo").hidden) $("askForm").requestSubmit(); } };
$("askNew").onclick = guard(async () => { await api("ai/reset", {}); askBlank(); });

// ---------- approvals ----------
let docked = 0;
function dock(list) {
  const a = list[0], d = $("dock");
  if (!a) { d.hidden = true; docked = 0; return; }
  if (docked === a.id) return; docked = a.id;
  const login = a.kind === "login", ans = ok => guard(() => api("approvals/" + a.id, {ok}));
  fill(d, h("h2", {}, login ? a.title : `The AI wants to: ${a.title}`), a.detail ? h("p", {}, a.detail) : null,
    h("div", {class: "line"}, h("button", {class: "main", onclick: ans(true)}, login ? "Continue" : "Allow once"), h("button", {class: "quiet", onclick: ans(false)}, login ? "Skip login" : "Don't allow")));
  d.hidden = false;
}

// ---------- setup ----------
const PRESETS = [["DeepSeek", "https://api.deepseek.com", "deepseek-flash"], ["OpenAI", "https://api.openai.com/v1", ""], ["Claude", "https://api.anthropic.com/v1", ""],
  ["Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", ""], ["OpenRouter", "https://openrouter.ai/api/v1", ""], ["Groq", "https://api.groq.com/openai/v1", ""],
  ["Ollama", "http://localhost:11434/v1", ""], ["LM Studio", "http://localhost:1234/v1", ""]];
const presets = () => fill($("presets"), PRESETS.map(([n, u, m]) => h("button", {type: "button", class: "quiet", "aria-pressed": $("pUrl").value === u,
  onclick: () => { $("pUrl").value = u; $("pModel").value = m; $("pKey").value = ""; fill($("models")); keyHint(); presets(); note($("pNote"), m ? "" : "Paste your key, then load models."); }}, n)));
const keyHint = () => $("pKey").placeholder = S.provider.api_key_set && S.provider.base_url === $("pUrl").value ? "Saved. Type to replace it" : "Paste your key";
$("pUrl").oninput = () => { keyHint(); presets(); };
async function saveProvider() {
  applyStatus(await api("provider", {base_url: $("pUrl").value.trim(), model: $("pModel").value.trim(), api_key: $("pKey").value || null}));
  $("pKey").value = ""; keyHint();
}
async function tryProvider(busy, fn) { fill($("pNote"), busy); try { fill($("pNote"), h("span", {class: "good"}, await fn())); } catch (e) { fill($("pNote"), h("span", {class: "bad"}, e.message)); } }
$("provForm").onsubmit = e => { e.preventDefault(); tryProvider("Testing…", async () => { await saveProvider(); await api("provider/test", {}); return "It works. The model answered."; }); };
$("pList").onclick = () => tryProvider("Loading…", async () => { await saveProvider(); const m = (await api("provider/models")).models; fill($("models"), m.map(x => h("option", {value: x}))); $("pModel").focus(); return `${m.length} models. Pick one in the Model box.`; });
document.querySelectorAll("[data-set]").forEach(c => c.onchange = guard(async () => applyStatus(await api("settings", {[c.dataset.set]: c.checked}))));
$("delay").onchange = guard(async e => applyStatus(await api("settings", {ai_delay: +e.target.value})));
$("scopeForm").onsubmit = guard(async () => { applyStatus(await api("scope", {globs: [...S.scope, $("scopeIn").value]})); $("scopeIn").value = ""; });
$("ruleForm").onsubmit = guard(async () => { applyStatus(await api("rules", {part: $("ruPart").value, pattern: $("ruPat").value, replacement: $("ruRep").value, host_glob: $("ruHost").value.trim() || "*"})); $("ruPat").value = $("ruRep").value = ""; });

// ---------- live events ----------
function connect() {
  const ws = new WebSocket(`ws://${location.host}/ws?token=${TOKEN}`);
  ws.onmessage = e => {
    const {event, data} = JSON.parse(e.data);
    if (event === "flow") { flows.set(data.flow.id, data.flow); touch(); }
    else if (event === "status") applyStatus(data);
    else if (event === "browser") { if (S) { S.browser = data; applyBrowser(data); } }
    else if (event === "shot") { $("shot").src = "data:image/jpeg;base64," + data.image; $("shot").hidden = false; $("blank").hidden = true; $("liveUrl").textContent = data.url; }
    else if (event === "intercept") { $("nHeld").textContent = data.count || ""; if (view === "held") loadHeld(); }
    else if (event === "ai") { logEvent(data); if (data.type === "call" && S?.run.mode === "explore") $("liveDot").className = "dot ai"; }
    else if (event === "approvals") dock(data.pending);
  };
  ws.onclose = () => setTimeout(connect, 1500);
}
(async () => {
  askBlank(); show("browse");
  applyStatus(await api("status"));
  for (const f of (await api("flows")).flows.reverse()) flows.set(f.id, f);
  const logs = await api("ai/log"); [...logs.explore, ...logs.operate].forEach(logEvent);
  await document.fonts.ready; touch(); connect();
})().catch(e => toast(e.message));
