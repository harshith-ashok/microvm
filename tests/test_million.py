"""Load test: create AND delete N VMs (default 1,000,000) and check the service holds up.

Each worker creates a VM and then deletes it, so a million VMs pass through the service
over its lifetime while the number alive at once stays small (as it must under a capacity cap).
Keeping a million VMs alive at once is not a realistic setup: the capacity check counts live
VMs on every create, so it would get slower with every VM that is still running.

Slow, so it is skipped by default. Run it with:

    uv run pytest -m slow -s                    # the full million
    MILLION_N=20000 uv run pytest -m slow -s    # a quick rehearsal

This exercises the CONTROL PLANE with the fake driver. It says nothing about how many real
microVMs a host can run (a million 128 MiB VMs would need ~128 TB of RAM).
"""
import asyncio
import itertools
import os
import random
import resource
import sys
import time
from array import array

import main
import pytest

pytestmark = [pytest.mark.anyio, pytest.mark.slow]

N = int(os.environ.get("MILLION_N", "1000000"))
WORKERS = int(os.environ.get("MILLION_WORKERS", "200"))


def pct(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * p / 100))]


def rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # bytes on macOS, KiB on Linux
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


async def test_a_million_vm_lifecycles(env, capsys, monkeypatch):
    env.driver.latency = 0                      # measure the service, not the sleep
    # a realistic cap, above the worker count
    monkeypatch.setattr(main, "MAX_LIVE", WORKERS * 2)
    counter = itertools.count()
    latencies = array("d")
    delete_latencies = array("d")
    # (key, id) pairs kept to re-check later
    sample_keys: list[tuple[str, str]] = []
    errors: list[int] = []

    async def worker():
        while (i := next(counter)) < N:
            key = f"m-{i}"
            t0 = time.perf_counter()
            r = await env.client.post("/vms", {"vcpus": 1 + i % 4}, key=key)
            latencies.append((time.perf_counter() - t0) * 1000)
            if r.status_code != 201:
                errors.append(r.status_code)
                continue
            vm_id = r.json()["id"]
            if i % 1000 == 0:
                sample_keys.append((key, vm_id))
            t0 = time.perf_counter()
            d = await env.client.delete(f"/vms/{vm_id}")
            delete_latencies.append((time.perf_counter() - t0) * 1000)
            if d.status_code != 200 or d.json()["state"] != "stopped":
                errors.append(d.status_code)

    rss_before = rss_mb()
    started = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(WORKERS)))
    elapsed = time.perf_counter() - started

    # ---- the service must be correct at this size ------------------------------------
    assert not errors, f"{len(errors)} non-201 responses, e.g. {errors[:5]}"
    stats = (await env.client.get("/stats")).json()
    assert stats["total"] == N and stats["stopped"] == N and stats["running"] == 0
    # one boot per VM, no duplicates
    assert env.driver.boot_calls == N
    # nothing leaked across a million cycles
    assert env.driver.resources == set()

    # ---- lookups must stay fast: primary-key reads and unique-key replays -------------
    random.shuffle(sample_keys)
    get_ms, replay_ms = [], []
    for key, vm_id in sample_keys[:500]:
        t0 = time.perf_counter()
        got = await env.client.get(f"/vms/{vm_id}")
        get_ms.append((time.perf_counter() - t0) * 1000)
        assert got.status_code == 200 and got.json()["id"] == vm_id

        t0 = time.perf_counter()
        replay = await env.client.post("/vms", {"vcpus": 1 + int(key.split("-")[1]) % 4}, key=key)
        replay_ms.append((time.perf_counter() - t0) * 1000)
        assert replay.status_code == 200 and replay.json()["id"] == vm_id
        assert replay.json()["state"] == "stopped"
    # replays booted nothing
    assert env.driver.boot_calls == N

    # ---- paging through the list stays cheap per page (keyset, not OFFSET) ------------
    t0 = time.perf_counter()
    page = (await env.client.get(f"/vms?limit=1000&after={max(0, N - 1000)}")).json()
    last_page_ms = (time.perf_counter() - t0) * 1000
    assert len(page["vms"]) == min(1000, N)

    db_mb = sum(os.path.getsize(env.db_path + s)
                for s in ("", "-wal") if os.path.exists(env.db_path + s)) / 1e6
    report = (
        f"\n=== {N:,} VMs, {WORKERS} concurrent workers ===\n"
        f"total time           {elapsed:,.1f} s   ({N / elapsed:,.0f} create+delete cycles/s)\n"
        f"create latency ms    p50={pct(latencies, 50):.1f}  p95={pct(latencies, 95):.1f}  "
        f"p99={pct(latencies, 99):.1f}  max={max(latencies):.0f}\n"
        f"delete latency ms    p50={pct(delete_latencies, 50):.1f}  p95={pct(delete_latencies, 95):.1f}  "
        f"p99={pct(delete_latencies, 99):.1f}  max={max(delete_latencies):.0f}\n"
        f"GET by id ms         p50={pct(get_ms, 50):.2f}  p99={pct(get_ms, 99):.2f}   (at {N:,} rows)\n"
        f"replay by key ms     p50={pct(replay_ms, 50):.2f}  p99={pct(replay_ms, 99):.2f}\n"
        f"last list page ms    {last_page_ms:.1f}\n"
        f"peak memory          {rss_mb():.0f} MB  (was {rss_before:.0f} MB)\n"
        f"database size        {db_mb:,.0f} MB  (~{db_mb * 1e6 / N:,.0f} bytes per VM)\n"
    )
    with capsys.disabled():
        print(report)

    # Loose guards: they catch a missing index or a collapse, not normal hardware variation.
    assert pct(
        get_ms, 99) < 50, "lookup by id got slow: is the primary key being used?"
    assert pct(
        replay_ms, 99) < 50, "lookup by idempotency key got slow: is the UNIQUE index in place?"
    assert last_page_ms < 500, "deep page is slow: pagination is scanning instead of seeking"
