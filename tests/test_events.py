"""Tests for the events, /metrics and the dashboard.

Every change of state writes one event, in the same transaction. The dashboard and /metrics read
the events, so they can never disagree with the history of a VM. No test starts a real VM.
"""
import asyncio
import re
import uuid

import main
import metrics
import pytest
from dashboard import PAGE
from main import State

pytestmark = pytest.mark.anyio


def new_key() -> str:
    # A new idempotency key for each request.
    return uuid.uuid4().hex


async def running_vm(env) -> str:
    # Create a VM with the fake driver. Return its id.
    r = await env.client.post("/vms", {}, key=new_key())
    assert r.status_code == 201
    return r.json()["id"]


async def events_of(env, vm: str) -> list[dict]:
    return (await env.client.get(f"/events?vm_id={vm}&limit=1000")).json()["events"]


async def failure_kinds(env) -> dict:
    return (await env.client.get("/dashboard/data")).json()["failures"]["all_time"]


async def test_events_follow_the_history(env):
    # The events of a VM name the same states, in the same order, as its history.
    vm = await running_vm(env)
    await env.client.delete(f"/vms/{vm}")
    history = [entry["state"] for entry in (await env.client.get(f"/vms/{vm}")).json()["history"]]
    events = await events_of(env, vm)
    assert [e["to_state"] for e in events] == history == ["pending", "starting", "running", "stopping", "stopped"]
    assert [e["from_state"] for e in events] == [None, "pending", "starting", "running", "stopping"]


async def test_boot_failure_has_a_kind(env):
    env.driver.fail_next = True
    r = await env.client.post("/vms", {}, key=new_key())
    assert r.status_code == 502
    failed = [e for e in await events_of(env, r.json()["id"]) if e["to_state"] == "failed"]
    assert len(failed) == 1 and failed[0]["kind"] == "boot_failed"
    assert "simulated boot failure" in failed[0]["note"]


async def test_boot_timeout_has_a_kind(env, monkeypatch):
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 0.2)
    env.driver.hang_boots = True
    r = await env.client.post("/vms", {}, key=new_key())
    assert r.status_code == 502
    assert await failure_kinds(env) == {"boot_timeout": 1}


async def test_dead_vm_has_a_kind(env):
    vm = await running_vm(env)
    env.driver.resources.discard(vm)
    await main.reconcile_once()
    assert await failure_kinds(env) == {"process_died": 1}


async def test_restart_has_a_kind(env):
    await running_vm(env)
    await main.recover()
    assert await failure_kinds(env) == {"orphaned_by_restart": 1}


async def test_failed_stop_has_a_kind(env):
    vm = await running_vm(env)
    env.driver.fail_stops = True
    await env.client.delete(f"/vms/{vm}")
    assert await failure_kinds(env) == {"stop_failed": 1}


def test_failure_without_a_kind_is_unknown(env):
    # The code that fails a VM forgot the kind. The dashboard still has a name for it.
    env.store.insert({"id": "x", "state": "starting", "vcpus": 1, "mem_mib": 128, "idempotency_key": None,
                      "boot_ms": None, "error": None, "history": []}, 10)
    env.store.transition("x", {State.STARTING}, State.FAILED, error="e", note="n")
    assert env.store.failure_counts() == {"unknown": 1}


async def test_event_and_state_change_are_one_step(env, monkeypatch):
    # The event cannot be written. The state does not change.
    vm = await running_vm(env)

    def broken(*args, **kwargs):
        raise RuntimeError("simulated failure while writing the event")

    monkeypatch.setattr(env.store, "_event", broken)
    with pytest.raises(RuntimeError):
        env.store.transition(vm, {State.RUNNING}, State.STOPPING)
    assert env.store.get(vm)["state"] == "running"
    assert env.store.get_charge(vm) is None


async def test_events_paging_and_filters(env):
    ids = [await running_vm(env) for _ in range(4)]
    await env.client.delete(f"/vms/{ids[0]}")
    first = (await env.client.get("/events?limit=5")).json()
    seen, page = list(first["events"]), first
    while page["next"]:
        page = (await env.client.get(f"/events?limit=5&after={page['next']}")).json()
        seen += page["events"]
    assert [e["id"] for e in seen] == sorted({e["id"] for e in seen})            # no gap, no repeat
    assert len(seen) == 4 * 3 + 2                                                 # three each, two more for the delete
    only = (await env.client.get("/events?to_state=stopped")).json()["events"]
    assert [e["vm_id"] for e in only] == [ids[0]]


def test_percentile():
    assert metrics.percentile([], 50) is None
    assert metrics.percentile([5], 99) == 5
    values = list(range(1, 101))
    assert [metrics.percentile(values, p) for p in (50, 95, 99, 100)] == [50, 95, 99, 100]
    assert metrics.percentile([3, 1, 2], 50) == 2                                 # sorts first


def test_boot_summary_percentiles():
    samples = [{"boot_ms": float(ms), "phases": {}} for ms in range(1, 101)]
    summary = metrics.boot_summary(samples)
    assert (summary["p50"], summary["p95"], summary["p99"], summary["max"]) == (50, 95, 99, 100)
    assert metrics.boot_summary([])["p50"] is None


def test_boot_summary_by_phase():
    samples = [{"boot_ms": 100.0, "phases": {"copy_disk": 10.0}}, {"boot_ms": 300.0, "phases": {"copy_disk": 30.0}}]
    summary = metrics.boot_summary(samples)
    assert summary["count"] == 2 and summary["max"] == 300.0
    assert summary["phases"]["copy_disk"] == {"p50": 10.0, "p95": 30.0}


async def test_phases_reach_the_dashboard(env, monkeypatch):
    # A driver that reports phases. The dashboard shows them.
    async def boot(vm_id, vcpus=1, mem_mib=128):
        env.driver.resources.add(vm_id)
        return {"copy_disk": 12.5, "guest_ready": 300.0}

    monkeypatch.setattr(env.driver, "boot", boot)
    await running_vm(env)
    data = (await env.client.get("/dashboard/data")).json()
    assert data["boot"]["count"] == 1
    assert data["boot"]["phases"]["guest_ready"]["p50"] == 300.0


async def test_dashboard_data_matches_stats(env):
    ok, gone = await running_vm(env), await running_vm(env)
    env.driver.fail_next = True
    await env.client.post("/vms", {}, key=new_key())
    await env.client.delete(f"/vms/{gone}")
    data = (await env.client.get("/dashboard/data")).json()
    stats = (await env.client.get("/stats")).json()
    assert data["states"] == {s: stats[s] for s in data["states"]}
    assert data["capacity"]["occupied"] == 1
    assert data["failures"]["all_time"] == {"boot_failed": 1} and data["failures"]["in_window"] == {"boot_failed": 1}
    assert [f["kind"] for f in data["failures"]["recent"]] == ["boot_failed"]
    assert data["charges"]["charged_vms"] == 1 and ok


async def test_window_limits_the_failures_in_window(env):
    env.driver.fail_next = True
    await env.client.post("/vms", {}, key=new_key())
    data = (await env.client.get("/dashboard/data?window=1")).json()
    assert data["failures"]["in_window"] == {"boot_failed": 1}
    await asyncio.sleep(1.2)
    data = (await env.client.get("/dashboard/data?window=1")).json()
    assert data["failures"]["in_window"] == {} and data["failures"]["all_time"] == {"boot_failed": 1}


async def test_refusals_are_counted(env, monkeypatch):
    monkeypatch.setattr(main, "MAX_LIVE", 1)
    monkeypatch.setattr(main, "COUNTERS", main.collections.Counter())
    await running_vm(env)
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 503
    monkeypatch.setattr(env.driver, "max_boots", lambda vcpus, mem: 0, raising=False)
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 503
    counters = (await env.client.get("/dashboard/data")).json()["counters"]
    assert counters == {"refused_capacity": 1, "refused_overloaded": 1}


async def test_reconciler_repairs_are_counted(env, monkeypatch):
    monkeypatch.setattr(main, "COUNTERS", main.collections.Counter())
    vm = await running_vm(env)
    env.driver.resources.discard(vm)
    env.driver.resources.add("stray")
    await main.reconcile_once()
    assert dict(main.COUNTERS) == {"reconciler_dead": 1, "reconciler_stray": 1}


PROM_LINE = re.compile(r'^[a-z_]+(\{[a-z_]+="[^"]*"(,[a-z_]+="[^"]*")*\})? -?\d+(\.\d+)?$')


async def test_metrics_text_is_valid(env):
    # Prometheus rejects a line that does not follow the format.
    await running_vm(env)
    env.driver.fail_next = True
    await env.client.post("/vms", {}, key=new_key())
    r = await env.client.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    lines = r.text.splitlines()
    assert lines and r.text.endswith("\n")
    for line in lines:
        assert line.startswith("# ") or PROM_LINE.match(line), line
    typed = {line.split()[2] for line in lines if line.startswith("# TYPE")}
    helped = {line.split()[2] for line in lines if line.startswith("# HELP")}
    assert typed == helped
    assert 'microvm_vms{state="running"} 1' in lines and 'microvm_vms{state="failed"} 1' in lines
    assert 'microvm_failures_total{kind="boot_failed"} 1' in lines
    assert 'microvm_transitions_total{to_state="running"} 1' in lines


async def test_dashboard_page(env):
    r = await env.client.get("/dashboard")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.text == PAGE


def test_dashboard_page_is_self_contained():
    # No script, style or font comes from another site. The page writes server text as text.
    assert not re.search(r"https?://", PAGE)
    assert "innerHTML" not in PAGE and "insertAdjacentHTML" not in PAGE and "document.write" not in PAGE
