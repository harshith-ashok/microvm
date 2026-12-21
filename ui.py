"""The management page. One self-contained HTML file: no external script, font or image.

The page lists live VMs, creates and stops them, and runs a command in one VM. It uses only the public API.
Every text from the server goes into the page with textContent, never as HTML.
"""

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>microVM</title>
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
  #screen { background:var(--term); color:var(--termtext); font:13px/1.4 ui-monospace, monospace; border-radius:8px;
            padding:10px 12px; height:320px; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere; margin:10px 0; }
  #screen .cmd { color:#7fb2ff; } #screen .err { color:#ff9a93; } #screen .meta { color:#8a94a6; }
  #cmd { flex:1; min-width:240px; font:13px ui-monospace, monospace; }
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
    <h2>Console <span id="target" class="muted">no VM chosen</span></h2>
    <div id="screen" role="log"></div>
    <div class="row">
      <input id="cmd" type="text" placeholder="command, for example: uname -a" autocomplete="off" spellcheck="false" disabled>
      <span><label for="timeout">timeout s</label><input id="timeout" type="number" min="1" max="60" value="10"></span>
      <button id="run" disabled>Run</button>
      <button id="clear">Clear</button>
    </div>
  </section>
</main>
<script>
"use strict";
const $ = (id) => document.getElementById(id);
const LIVE = "pending,starting,running,stopping";
let vms = [];
let picked = null;
let busy = false;
const sent = [];
let sentAt = 0;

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

function say(text, cls) {
  const line = el("div", text, cls);
  $("screen").appendChild(line);
  $("screen").scrollTop = $("screen").scrollHeight;
  return line;
}

async function detail(r) {
  try { const body = await r.json(); return typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail); }
  catch (e) { return "HTTP " + r.status; }
}

async function createOne(body) {
  // One key for every retry of this click, so a lost answer or a busy service can never make two VMs.
  const key = crypto.randomUUID();
  let last = "no answer";
  for (let attempt = 0; attempt < 10; attempt++) {
    try {
      const r = await fetch("/vms", { method: "POST", cache: "no-store",
        headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body: JSON.stringify(body) });
      if (r.status === 200 || r.status === 201) return { ok: true, vm: await r.json() };
      if (r.status === 503) { last = await detail(r); await sleep(1000 * (Number(r.headers.get("Retry-After")) || 1)); continue; }
      if (r.status === 502) { const vm = await r.json(); return { ok: false, vm: vm, text: vm.error || "the VM failed to boot" }; }
      return { ok: false, text: await detail(r) };
    } catch (e) {
      last = String(e.message || e);
      await sleep(1000);
    }
  }
  return { ok: false, text: "gave up after 10 tries: " + last };
}

async function create() {
  const body = { vcpus: Number($("vcpus").value), mem_mib: Number($("mem").value) };
  const count = Math.max(1, Math.min(20, Number($("count").value) || 1));
  $("create").disabled = true;
  $("createStatus").textContent = "creating " + count + (count === 1 ? " VM" : " VMs") + " ...";
  const results = await Promise.all(Array.from({ length: count }, () => createOne(body)));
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
    if (!r.ok) say("stop " + id + " failed: " + await detail(r), "err");
  } catch (e) { say("stop " + id + " failed: " + e.message, "err"); }
  await refresh();
}

function pick(id) {
  picked = id;
  draw();
}

function draw() {
  const box = clear($("vms"));
  const live = vms.slice().reverse();                 // newest first
  if (!live.length) { box.appendChild(el("p", "no live VMs", "muted")); }
  else {
    const t = el("table"), head = el("tr");
    ["VM", "state", "vCPUs", "MiB", "boot ms", "age", ""].forEach((h, i) => head.appendChild(el("th", h, i >= 2 && i <= 5 ? "num" : "")));
    const thead = el("thead"); thead.appendChild(head); t.appendChild(thead);
    const body = el("tbody");
    const now = Date.now() / 1000;
    live.forEach((vm) => {
      const row = el("tr", undefined, vm.id === picked ? "picked" : "");
      const idCell = el("td"); idCell.appendChild(el("code", vm.id)); row.appendChild(idCell);
      const stateCell = el("td"); stateCell.appendChild(el("span", vm.state, "badge " + vm.state)); row.appendChild(stateCell);
      row.appendChild(el("td", vm.vcpus, "num"));
      row.appendChild(el("td", vm.mem_mib, "num"));
      row.appendChild(el("td", vm.boot_ms === null ? "" : Math.round(vm.boot_ms), "num"));
      row.appendChild(el("td", ago(now - vm.history[0].at), "num"));
      const actions = el("td", undefined, "num");
      const use = el("button", "Console"); use.disabled = vm.state !== "running"; use.addEventListener("click", () => pick(vm.id));
      const off = el("button", "Stop", "danger"); off.disabled = vm.state === "stopping"; off.addEventListener("click", () => stop(vm.id, off));
      actions.appendChild(use); actions.appendChild(document.createTextNode(" ")); actions.appendChild(off);
      row.appendChild(actions);
      body.appendChild(row);
    });
    t.appendChild(body); box.appendChild(t);
  }
  const current = vms.find((v) => v.id === picked);
  const usable = !!current && current.state === "running";
  $("target").textContent = !picked ? "no VM chosen" : usable ? picked : picked + " is not running";
  $("cmd").disabled = !usable || busy;
  $("run").disabled = !usable || busy;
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

async function run() {
  const cmd = $("cmd").value;
  if (!cmd.trim() || !picked || busy) return;
  const id = picked;
  sent.push(cmd); sentAt = sent.length;
  $("cmd").value = "";
  busy = true; draw();
  say(id + " $ " + cmd, "cmd");
  try {
    const timeout = Math.max(1, Math.min(60, Number($("timeout").value) || 10));
    const r = await fetch("/vms/" + encodeURIComponent(id) + "/exec", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ cmd: cmd, timeout: timeout }) });
    if (!r.ok) { say(await detail(r), "err"); }
    else {
      const out = await r.json();
      if (out.stdout) say(out.stdout.replace(/\n$/, ""));
      if (out.stderr) say(out.stderr.replace(/\n$/, ""), "err");
      say(out.timed_out ? "timed out after " + timeout + " s" : "exit " + out.exit_code + " in " + Math.round(out.duration_ms) + " ms",
          out.exit_code === 0 && !out.timed_out ? "meta" : "err");
    }
  } catch (e) { say("request failed: " + e.message, "err"); }
  busy = false; draw();
  $("cmd").focus();
}

$("create").addEventListener("click", create);
$("run").addEventListener("click", run);
$("clear").addEventListener("click", () => clear($("screen")));
$("cmd").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { run(); }
  else if (e.key === "ArrowUp" && sentAt > 0) { sentAt--; $("cmd").value = sent[sentAt]; e.preventDefault(); }
  else if (e.key === "ArrowDown" && sentAt < sent.length) { sentAt++; $("cmd").value = sent[sentAt] || ""; e.preventDefault(); }
});
refresh(); setInterval(refresh, 2000);
</script>
</body>
</html>
"""
