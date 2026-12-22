"""The management page. One self-contained HTML file: no external script, font or image.

The page lists live VMs, creates and stops them, and opens a terminal (xterm.js) in one VM. It uses only the
public API. xterm.js comes from this server (/static), never from another site.
Every text from the server goes into the page with textContent, never as HTML.
"""

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>microVM</title>
<link rel="stylesheet" href="/static/xterm.css">
<style>
  :root { --bg:#f6f7f9; --card:#fff; --text:#1c2330; --muted:#5d6879; --line:#dde1e8;
          --ok:#1a7f4b; --warn:#a86400; --bad:#b3261e; --accent:#3b6fd4; --term:#10141a; --termtext:#d8dee9; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#12161d; --card:#1a2029; --text:#e6e9ee; --muted:#9aa4b2; --line:#2b3340;
            --ok:#4cc38a; --warn:#e0a03c; --bad:#ff7b72; --accent:#6c9bf0; --term:#0b0e13; --termtext:#d8dee9; } }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:14px/1.45 system-ui, sans-serif; }
  header { display:flex; justify-content:space-between; align-items:baseline; padding:16px 24px 0; }
  h1 { font-size:18px; margin:0; }
  a { color:var(--accent); }
  main { display:grid; gap:16px; padding:16px 24px 32px; max-width:1100px; }
  section { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
  h2 { font-size:13px; margin:0 0 10px; color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:.04em; }
  label { color:var(--muted); font-size:12px; margin-right:4px; }
  input, button { font:inherit; color:var(--text); background:var(--card); border:1px solid var(--line); border-radius:6px; padding:5px 9px; }
  input[type=number] { width:80px; }
  button { cursor:pointer; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
  button:disabled { opacity:.5; cursor:default; }
  button.danger { color:var(--bad); }
  .row { display:flex; flex-wrap:wrap; gap:12px; align-items:center; }
  table { width:100%; border-collapse:collapse; font-variant-numeric:tabular-nums; }
  th, td { text-align:left; padding:6px 6px; border-bottom:1px solid var(--line); vertical-align:middle; }
  th { color:var(--muted); font-weight:500; font-size:12px; }
  td.num, th.num { text-align:right; }
  tr.picked td { background:rgba(59,111,212,.10); }
  code { font:12px ui-monospace, monospace; }
  .muted { color:var(--muted); } .bad { color:var(--bad); } .ok { color:var(--ok); }
  .badge { display:inline-block; padding:1px 8px; border-radius:10px; font-size:12px; border:1px solid var(--line); }
  .badge.running { color:var(--ok); border-color:var(--ok); }
  .badge.pending, .badge.starting, .badge.stopping { color:var(--warn); border-color:var(--warn); }
  #term { background:#0b0e13; border-radius:8px; padding:8px; height:460px; }
  #term .xterm-viewport { background:#0b0e13 !important; }
</style>
</head>
<body>
<header><h1>microVM</h1><span><a href="/dashboard">dashboard</a></span></header>
<main>
  <section>
    <h2>New VM</h2>
    <div class="row">
      <span><label for="vcpus">vCPUs</label><input id="vcpus" type="number" min="1" max="8" value="1"></span>
      <span><label for="mem">memory MiB</label><input id="mem" type="number" min="64" max="4096" step="64" value="128"></span>
      <span><label for="count">how many</label><input id="count" type="number" min="1" max="20" value="1"></span>
      <button id="create" class="primary">Create</button>
      <span id="createStatus" class="muted"></span>
    </div>
  </section>
  <section>
    <h2>VMs</h2>
    <div id="banner" class="bad" role="alert"></div>
    <div id="vms"></div>
  </section>
  <section>
    <h2>Terminal <span id="target" class="muted">no VM chosen</span> <span id="termState" class="muted"></span></h2>
    <div id="termNote" class="bad"></div>
    <div id="term"></div>
  </section>
</main>
<script src="/static/xterm.js"></script>
<script src="/static/addon-fit.js"></script>
<script>
"use strict";
const $ = (id) => document.getElementById(id);
const LIVE = "pending,starting,running,stopping";
let vms = [];
let picked = null;
let term = null, fit = null, socket = null, watcher = null;

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = String(text);
  if (cls) e.className = cls;
  return e;
}
function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); return node; }
function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }
function ago(seconds) {
  if (seconds < 90) return Math.round(seconds) + " s";
  if (seconds < 5400) return Math.round(seconds / 60) + " min";
  return Math.round(seconds / 3600) + " h";
}

async function detail(r) {
  try { const body = await r.json(); return typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail); }
  catch (e) { return "HTTP " + r.status; }
}

function newKey() {
  // Not the built-in UUID function: browsers offer it only on HTTPS or localhost, and this page is often opened by IP address.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

async function createOne(body, progress) {
  // One key for every retry of this click, so a lost answer or a busy service can never make two VMs.
  const key = newKey();
  let last = "no answer";
  for (let attempt = 0; attempt < 10; attempt++) {
    try {
      const r = await fetch("/vms", { method: "POST", cache: "no-store",
        headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(body) });
      if (r.status === 200 || r.status === 201) return { ok: true, vm: await r.json() };
      if (r.status === 503) {
        last = await detail(r);
        progress("waiting: " + last + " (try " + (attempt + 1) + " of 10)");
        await sleep(1000 * (Number(r.headers.get("Retry-After")) || 1));
        continue;
      }
      if (r.status === 502) { const vm = await r.json(); return { ok: false, vm: vm, text: vm.error || "the VM failed to boot" }; }
      return { ok: false, text: await detail(r) };
    } catch (e) {
      last = String(e.message || e);
      progress("waiting: " + last + " (try " + (attempt + 1) + " of 10)");
      await sleep(1000);
    }
  }
  return { ok: false, text: "gave up after 10 tries: " + last };
}

async function create() {
  const body = { vcpus: Number($("vcpus").value), mem_mib: Number($("mem").value) };
  const count = Math.max(1, Math.min(20, Number($("count").value) || 1));
  $("create").disabled = true;
  $("createStatus").className = "muted";
  $("createStatus").textContent = "creating " + count + (count === 1 ? " VM" : " VMs") + " ...";
  const progress = (text) => { $("createStatus").textContent = text; };
  let results;
  try {
    results = await Promise.all(Array.from({ length: count }, () => createOne(body, progress)));
  } catch (e) {                                       // a bug in this page must show up, not leave the button stuck
    results = [{ ok: false, text: "the page failed: " + (e.message || e) }];
  }
  const good = results.filter((r) => r.ok);
  const bad = results.filter((r) => !r.ok);
  $("createStatus").textContent = good.length + " running" + (bad.length ? ", " + bad.length + " failed: " + bad[0].text : "");
  $("createStatus").className = bad.length ? "bad" : "ok";
  $("create").disabled = false;
  if (good.length === 1 && count === 1) pick(good[0].vm.id);
  await refresh();
}

let sure = null;
async function stop(id, button) {
  if (sure !== id) {                                  // the first click asks. The second one stops.
    sure = id; button.textContent = "Sure?";
    setTimeout(() => { if (sure === id) { sure = null; button.textContent = "Stop"; } }, 3000);
    return;
  }
  sure = null; button.disabled = true;
  try {
    const r = await fetch("/vms/" + encodeURIComponent(id), { method: "DELETE" });
    if (!r.ok) $("banner").textContent = "stop " + id + " failed: " + await detail(r);
  } catch (e) { $("banner").textContent = "stop " + id + " failed: " + e.message; }
  await refresh();
}

function pick(id) { picked = id; draw(); }

function plain(text) { return String(text).replace(/[\u0000-\u001f\u007f]/g, " "); }

function closeTerminal() {
  if (socket) { socket.onclose = null; socket.close(); socket = null; }
  if (watcher) { watcher.disconnect(); watcher = null; }
  if (term) { term.dispose(); term = null; }
  fit = null;
  clear($("term"));
  $("termState").textContent = "";
}

function control(message) {
  const grey = (text) => term.write("\r\n\u001b[90m[" + plain(text) + "]\u001b[0m\r\n");
  if ("exit" in message) grey("shell exited with code " + message.exit);
  else if (message.closed) grey(message.closed);
  else if (message.error) term.write("\r\n\u001b[31m" + plain(message.error) + "\u001b[0m\r\n");
}

function openTerminal(id) {
  closeTerminal();
  pick(id);
  $("termNote").textContent = "";
  if (!window.Terminal || !window.FitAddon) {
    $("termNote").textContent = "The terminal files are missing. Put xterm.js, xterm.css and addon-fit.js in the static folder.";
    return;
  }
  term = new Terminal({ cursorBlink: true, scrollback: 5000, fontSize: 13,
                        fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
                        theme: { background: "#0b0e13", foreground: "#d8dee9" } });
  fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open($("term"));
  fit.fit();
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(scheme + "://" + location.host + "/vms/" + encodeURIComponent(id) + "/shell?cols=" + term.cols + "&rows=" + term.rows);
  socket = ws;
  ws.binaryType = "arraybuffer";
  const encoder = new TextEncoder();
  ws.onopen = () => { $("termState").textContent = "connected"; term.focus(); };
  ws.onmessage = (e) => {
    if (typeof e.data === "string") control(JSON.parse(e.data));
    else term.write(new Uint8Array(e.data));
  };
  ws.onclose = () => { $("termState").textContent = "closed"; };
  term.onData((text) => { if (ws.readyState === 1) ws.send(encoder.encode(text)); });
  term.onBinary((text) => { if (ws.readyState === 1) ws.send(Uint8Array.from(text, (c) => c.charCodeAt(0))); });
  term.onResize((size) => { if (ws.readyState === 1) ws.send(JSON.stringify({ resize: [size.cols, size.rows] })); });
  watcher = new ResizeObserver(() => { if (fit) fit.fit(); });
  watcher.observe($("term"));
}

function draw() {
  const box = clear($("vms"));
  const live = vms.slice().reverse();                 // newest first
  if (!live.length) { box.appendChild(el("p", "no live VMs", "muted")); }
  else {
    const t = el("table"), head = el("tr");
    ["VM", "state", "address", "vCPUs", "MiB", "boot ms", "age", ""].forEach((h, i) => head.appendChild(el("th", h, i >= 3 && i <= 6 ? "num" : "")));
    const thead = el("thead"); thead.appendChild(head); t.appendChild(thead);
    const body = el("tbody");
    const now = Date.now() / 1000;
    live.forEach((vm) => {
      const row = el("tr", undefined, vm.id === picked ? "picked" : "");
      const idCell = el("td"); idCell.appendChild(el("code", vm.id)); row.appendChild(idCell);
      const stateCell = el("td"); stateCell.appendChild(el("span", vm.state, "badge " + vm.state)); row.appendChild(stateCell);
      const addressCell = el("td"); if (vm.net) addressCell.appendChild(el("code", vm.net.ip)); row.appendChild(addressCell);
      row.appendChild(el("td", vm.vcpus, "num"));
      row.appendChild(el("td", vm.mem_mib, "num"));
      row.appendChild(el("td", vm.boot_ms === null ? "" : Math.round(vm.boot_ms), "num"));
      row.appendChild(el("td", ago(now - vm.history[0].at), "num"));
      const actions = el("td", undefined, "num");
      const use = el("button", "Terminal"); use.disabled = vm.state !== "running"; use.addEventListener("click", () => openTerminal(vm.id));
      const off = el("button", "Stop", "danger"); off.disabled = vm.state === "stopping"; off.addEventListener("click", () => stop(vm.id, off));
      actions.appendChild(use); actions.appendChild(document.createTextNode(" ")); actions.appendChild(off);
      row.appendChild(actions);
      body.appendChild(row);
    });
    t.appendChild(body); box.appendChild(t);
  }
  const current = vms.find((v) => v.id === picked);
  $("target").textContent = !picked ? "no VM chosen" : current && current.state === "running" ? picked : picked + " is not running";
}

async function refresh() {
  try {
    const r = await fetch("/vms?limit=1000&states=" + LIVE, { cache: "no-store" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    vms = (await r.json()).vms;
    $("banner").textContent = "";
  } catch (e) {
    $("banner").textContent = "The service does not answer: " + e.message;
  }
  draw();
}

$("create").addEventListener("click", create);
refresh(); setInterval(refresh, 2000);
</script>
</body>
</html>
"""
