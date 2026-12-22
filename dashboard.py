"""The dashboard page. One self-contained HTML file: no external script, font or image.

The page reads /dashboard/data every 2 seconds and draws it. It writes every server text with
textContent, never as HTML, so a failure note cannot add markup to the page.
"""

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>microVM dashboard</title>
<style>
  :root { --bg:#f6f7f9; --card:#fff; --text:#1c2330; --muted:#5d6879; --line:#dde1e8;
          --ok:#1a7f4b; --warn:#a86400; --bad:#b3261e; --bar:#3b6fd4; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#12161d; --card:#1a2029; --text:#e6e9ee; --muted:#9aa4b2; --line:#2b3340;
            --ok:#4cc38a; --warn:#e0a03c; --bad:#ff7b72; --bar:#6c9bf0; } }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:14px/1.45 system-ui, sans-serif; }
  header { display:flex; justify-content:space-between; align-items:baseline; padding:16px 24px 0; }
  h1 { font-size:18px; margin:0; }
  #stamp { color:var(--muted); font-size:12px; }
  #banner { margin:12px 24px 0; padding:10px 14px; border-radius:8px; background:var(--bad); color:#fff; display:none; }
  main { display:grid; grid-template-columns:repeat(auto-fit,minmax(340px,1fr)); gap:16px; padding:16px 24px 32px; }
  section { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
  section.wide { grid-column:1 / -1; }
  h2 { font-size:13px; margin:0 0 10px; color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:.04em; }
  .tiles { display:grid; grid-template-columns:repeat(3,1fr); gap:8px; }
  .tile { border:1px solid var(--line); border-radius:8px; padding:8px 10px; }
  .tile b { display:block; font-size:22px; font-variant-numeric:tabular-nums; }
  .tile span { color:var(--muted); font-size:12px; }
  .tile.failed b { color:var(--bad); } .tile.running b { color:var(--ok); }
  table { width:100%; border-collapse:collapse; font-variant-numeric:tabular-nums; }
  th, td { text-align:left; padding:5px 6px; border-bottom:1px solid var(--line); vertical-align:top; }
  th { color:var(--muted); font-weight:500; font-size:12px; }
  td.num, th.num { text-align:right; }
  .bar { height:8px; background:var(--line); border-radius:4px; overflow:hidden; min-width:80px; }
  .bar > i { display:block; height:100%; background:var(--bar); }
  .bad { color:var(--bad); } .muted { color:var(--muted); }
  code { font:12px ui-monospace, monospace; }
  td.note { max-width:520px; overflow-wrap:anywhere; }
</style>
</head>
<body>
<header><h1>microVM dashboard</h1><span id="stamp">loading</span></header>
<div id="banner" role="alert"></div>
<main>
  <section><h2>VMs now</h2><div class="tiles" id="states"></div>
    <p class="muted" id="capacity"></p></section>
  <section><h2>Boot time (last 1000 boots, ms)</h2><div id="boot"></div></section>
  <section><h2>Failures by kind</h2><div id="kinds"></div></section>
  <section><h2>Charges and queue</h2><div id="money"></div></section>
  <section class="wide"><h2>Last failures</h2><div id="recent"></div></section>
</main>
<script>
"use strict";
const $ = (id) => document.getElementById(id);
const fmt = (v) => (v === null || v === undefined) ? "n/a" : (Math.round(v * 10) / 10).toLocaleString();

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = String(text);
  if (cls) e.className = cls;
  return e;
}
function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); return node; }

function table(head, rows, numeric) {
  const t = el("table"), thead = el("thead"), tr = el("tr");
  head.forEach((h, i) => tr.appendChild(el("th", h, numeric.includes(i) ? "num" : "")));
  thead.appendChild(tr); t.appendChild(thead);
  const body = el("tbody");
  rows.forEach((r) => {
    const row = el("tr");
    r.forEach((cell, i) => {
      const td = el("td", cell instanceof Node ? undefined : cell, numeric.includes(i) ? "num" : "");
      if (cell instanceof Node) td.appendChild(cell);
      row.appendChild(td);
    });
    body.appendChild(row);
  });
  t.appendChild(body);
  return t;
}

function bar(value, max) {
  const b = el("div", undefined, "bar"), i = el("i");
  i.style.width = (max ? Math.max(2, 100 * value / max) : 0) + "%";
  b.appendChild(i); return b;
}

function draw(d) {
  $("stamp").textContent = "updated " + new Date(d.generated_at * 1000).toLocaleTimeString();
  const states = clear($("states"));
  Object.entries(d.states).forEach(([name, n]) => {
    const t = el("div", undefined, "tile " + name);
    t.appendChild(el("b", n)); t.appendChild(el("span", name)); states.appendChild(t);
  });
  $("capacity").textContent = d.capacity.occupied + " of " + d.capacity.max_live + " slots in use";

  const boot = clear($("boot"));
  if (d.boot.count === 0) { boot.appendChild(el("p", "no boots yet", "muted")); }
  else {
    boot.appendChild(table(["p50", "p95", "p99", "max", "boots"],
      [[fmt(d.boot.p50), fmt(d.boot.p95), fmt(d.boot.p99), fmt(d.boot.max), d.boot.count]], [0, 1, 2, 3, 4]));
    const phases = Object.entries(d.boot.phases);
    if (phases.length) {
      boot.appendChild(el("p", "by phase", "muted"));
      boot.appendChild(table(["phase", "p50", "p95"], phases.map(([n, v]) => [n, fmt(v.p50), fmt(v.p95)]), [1, 2]));
    }
  }

  const kinds = clear($("kinds"));
  const all = d.failures.all_time, win = d.failures.in_window;
  const names = Object.keys(all);
  if (!names.length) { kinds.appendChild(el("p", "no failures", "muted")); }
  else {
    const top = Math.max(...Object.values(all));
    kinds.appendChild(table(["kind", "last hour", "all time", ""],
      names.map((k) => [k, win[k] || 0, all[k], bar(all[k], top)]), [1, 2]));
  }

  const money = clear($("money"));
  const rows = [["VMs charged", d.charges.charged_vms], ["billed seconds", d.charges.billed_seconds],
                ["total (micros)", d.charges.total_micros],
                ["refused: full", d.counters.refused_capacity || 0], ["refused: too many starting", d.counters.refused_overloaded || 0],
                ["refused: too many commands", d.counters.refused_exec_busy || 0],
                ["reconciler: dead VMs", d.counters.reconciler_dead || 0], ["reconciler: stray", d.counters.reconciler_stray || 0]];
  if (d.driver) {
    rows.push(["restores waiting", d.driver.restore_queue_depth], ["restores running", d.driver.restores_running]);
  }
  money.appendChild(table(["", ""], rows, [1]));
  money.appendChild(el("p", "refused and reconciler counts restart at zero with the service", "muted"));

  const recent = clear($("recent"));
  if (!d.failures.recent.length) { recent.appendChild(el("p", "nothing has failed", "muted")); }
  else {
    recent.appendChild(table(["time", "VM", "was", "kind", "what happened"],
      d.failures.recent.map((f) => [new Date(f.at * 1000).toLocaleTimeString(), el("code", f.vm_id), f.from_state || "",
        el("span", f.kind || "unknown", "bad"), el("span", f.note || f.error || "")]), []));
  }
}

async function tick() {
  try {
    const r = await fetch("/dashboard/data", { cache: "no-store" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    draw(await r.json());
    $("banner").style.display = "none";
  } catch (e) {
    $("banner").textContent = "The service does not answer: " + e.message;
    $("banner").style.display = "block";
  }
}
tick(); setInterval(tick, 2000);
</script>
</body>
</html>
"""
