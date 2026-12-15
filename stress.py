#!/usr/bin/env python3
"""Stress test for the microVM service. Standard library only.

    python stress.py --base http://localhost:8000 --n 100

Run it against a FRESH database (rm microvm.db, restart the server) so the
counts line up. To include failures, start the server with FAKE_FAIL_RATE=0.2.
"""
import argparse
import json
import random
import statistics
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

failures: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" +
          (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        failures.append(label)


def call(base, method, path, body=None, key=None):
    data = None if body is None else json.dumps(body).encode()
    headers = {"content-type": "application/json"}
    if key:
        headers["Idempotency-Key"] = key
    req = urllib.request.Request(
        base + path, data=data, method=method, headers=headers)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except Exception as e:  # connection reset, timeout...
        return {"status": 0, "body": {"error": repr(e)}, "ms": (time.perf_counter() - t0) * 1000}
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = {"raw": raw[:200].decode(errors="replace")}
    return {"status": status, "body": parsed, "ms": (time.perf_counter() - t0) * 1000}


def pct(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * p / 100))] if values else 0.0


def run_parallel(jobs, workers):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda f: f(), jobs))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--n", type=int, default=100,
                    help="distinct VMs in scenario 1")
    ap.add_argument("--keys", type=int, default=30,
                    help="distinct keys in scenario 2")
    ap.add_argument("--repeats", type=int, default=10,
                    help="requests per key in scenario 2")
    a = ap.parse_args()
    base = a.base

    health = call(base, "GET", "/vms")
    if health["status"] != 200:
        sys.exit(f"server not reachable at {base}: {health}")
    before = len(health["body"]["vms"])

    # 1. many distinct VMs at once
    print(f"\n1) {a.n} distinct create requests, all at once")
    res = run_parallel([lambda i=i: call(base, "POST", "/vms", {"vcpus": 1 + i % 4}, f"s1-{uuid.uuid4().hex}")
                        for i in range(a.n)], a.n)
    codes = defaultdict(int)
    for r in res:
        codes[r["status"]] += 1
    lat = [r["ms"] for r in res]
    boots = [r["body"].get("boot_ms") for r in res if r["status"]
             == 201 and r["body"].get("boot_ms")]
    print(f"     status codes: {dict(codes)}")
    print(
        f"     request latency ms: p50={pct(lat,50):.0f} p95={pct(lat,95):.0f} max={max(lat):.0f}")
    if boots:
        print(
            f"     boot_ms (driver only): median={statistics.median(boots):.0f} max={max(boots):.0f}")
    check(set(codes) <= {
          201, 502}, "only 201/502 returned (no 5xx crashes, no connection errors)", str(dict(codes)))
    check(len({r["body"].get("id") for r in res})
          == a.n, "every request got its own VM id")
    check(all(r["body"].get("state") in {"running", "failed"}
          for r in res), "every response is a final state")

    # 2. duplicate storm
    print(
        f"\n2) duplicate storm: {a.keys} keys x {a.repeats} concurrent repeats")
    keys = [f"s2-{uuid.uuid4().hex}" for _ in range(a.keys)]
    jobs = [lambda k=k: (k, call(
        base, "POST", "/vms", {"vcpus": 2}, k)) for k in keys for _ in range(a.repeats)]
    random.shuffle(jobs)
    per_key = defaultdict(list)
    for k, r in run_parallel(jobs, len(jobs)):
        per_key[k].append(r)
    same_id = all(len({r["body"].get("id") for r in rs})
                  == 1 for rs in per_key.values())
    one_created = all(sum(r["status"] == 201 for r in rs)
                      <= 1 for rs in per_key.values())
    all_ok = all(r["status"] in {200, 201, 502}
                 for rs in per_key.values() for r in rs)
    check(all_ok, "no unexpected status codes")
    check(same_id, "all repeats of a key returned the SAME vm id")
    check(one_created, "at most one 201 per key")
    now = len(call(base, "GET", "/vms")["body"]["vms"])
    check(now - before == a.n + a.keys, f"database holds exactly {a.n + a.keys} new VMs (no duplicates created)",
          f"got {now - before}")

    # 3. key reuse with a different body
    print("\n3) same key, different request body")
    r = call(base, "POST", "/vms", {"vcpus": 4}, keys[0])
    check(r["status"] == 409, "returns 409 Conflict", f"got {r['status']}")

    # 4. invariants over everything stored
    print("\n4) invariants over all stored VMs")
    time.sleep(0.5)
    vms = call(base, "GET", "/vms")["body"]["vms"]
    stuck = [v["id"] for v in vms if v["state"] in {"pending", "starting"}]
    check(not stuck, "no VM stuck in pending/starting", f"{len(stuck)} stuck")
    check(all(v["error"] for v in vms if v["state"] == "failed"),
          "every failed VM records an error")
    check(all(v["history"][0]["state"] == "pending" and v["history"][-1]["state"] == v["state"] for v in vms),
          "history starts at pending and ends at the current state")
    check(len({v["id"] for v in vms}) == len(vms), "ids are unique")
    k = [v["idempotency_key"] for v in vms if v["idempotency_key"]]
    check(len(k) == len(set(k)), "idempotency keys are unique")
    states = defaultdict(int)
    for v in vms:
        states[v["state"]] += 1
    print(f"     final states: {dict(states)}")

    print(
        "\n" + ("ALL CHECKS PASSED" if not failures else f"{len(failures)} CHECK(S) FAILED: {failures}"))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
