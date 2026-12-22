"""Tests for the limit on concurrent commands."""
import asyncio

import main
import pytest
from admission import Busy, ExecGate

from test_exec import new_key, running_vm

pytestmark = pytest.mark.anyio


async def hold(gate, release, seen):
    # Take a slot. Keep it until the test sets `release`.
    async with gate:
        seen.append(gate.running)
        await release.wait()


async def settle():
    # Let every task reach its next wait.
    for _ in range(5):
        await asyncio.sleep(0)


async def test_gate_limits_running():
    gate, release, seen = ExecGate(2, 10), asyncio.Event(), []
    tasks = [asyncio.create_task(hold(gate, release, seen)) for _ in range(5)]
    await settle()
    assert (gate.running, gate.waiting) == (2, 3)
    release.set()
    await asyncio.gather(*tasks)
    assert max(seen) == 2 and (gate.running, gate.waiting) == (0, 0)


async def test_gate_refuses_when_line_full():
    gate, release, seen = ExecGate(1, 2), asyncio.Event(), []
    tasks = [asyncio.create_task(hold(gate, release, seen)) for _ in range(3)]
    await settle()
    with pytest.raises(Busy):
        async with gate:
            pass
    release.set()
    await asyncio.gather(*tasks)


async def test_gate_zero_line_refuses_at_once():
    gate, release, seen = ExecGate(1, 0), asyncio.Event(), []
    task = asyncio.create_task(hold(gate, release, seen))
    await settle()
    with pytest.raises(Busy):
        async with gate:
            pass
    release.set()
    await task


async def test_gate_frees_slot_after_error():
    gate = ExecGate(1, 0)
    with pytest.raises(RuntimeError):
        async with gate:
            raise RuntimeError("command failed")
    async with gate:
        assert gate.running == 1


async def test_gate_cancelled_waiter_gives_nothing_back():
    gate, release, seen = ExecGate(1, 5), asyncio.Event(), []
    holder = asyncio.create_task(hold(gate, release, seen))
    await settle()
    waiter = asyncio.create_task(hold(gate, release, seen))
    await settle()
    assert gate.waiting == 1
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    assert (gate.running, gate.waiting) == (1, 0)
    release.set()
    await holder
    async with gate:                                  # the slot is still usable
        assert gate.running == 1


async def test_gate_cancelled_runner_frees_slot():
    gate, release, seen = ExecGate(1, 5), asyncio.Event(), []
    runner = asyncio.create_task(hold(gate, release, seen))
    await settle()
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)
    assert gate.running == 0
    async with gate:
        assert gate.running == 1


@pytest.mark.parametrize("limit, waiting", [(0, 1), (1, -1)])
def test_gate_bad_settings(limit, waiting):
    with pytest.raises(ValueError):
        ExecGate(limit, waiting)


async def test_endpoint_returns_503_when_line_full(env, monkeypatch):
    # One command runs and the line is empty. The next command gets 503 and a counter goes up.
    vm = await running_vm(env)
    gate = ExecGate(1, 0)
    monkeypatch.setattr(main, "EXEC_GATE", gate)
    release, started = asyncio.Event(), asyncio.Event()

    async def slow_exec(vm_id, cmd, timeout=10.0):
        started.set()
        await release.wait()
        return {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False, "duration_ms": 1.0}

    monkeypatch.setattr(env.driver, "exec", slow_exec)
    first = asyncio.create_task(env.client.post(f"/vms/{vm}/exec", {"cmd": "true"}))
    await started.wait()
    second = await env.client.post(f"/vms/{vm}/exec", {"cmd": "true"})
    assert second.status_code == 503 and second.headers["retry-after"] == "1"
    assert main.COUNTERS["refused_exec_busy"] >= 1
    release.set()
    assert (await first).status_code == 200
    after = await env.client.post(f"/vms/{vm}/exec", {"cmd": "true"})
    assert after.status_code == 200 and gate.running == 0


async def test_a_burst_cannot_get_past_the_limit_on_starting_vms(env, monkeypatch):
    # 40 requests come at the same moment and each boot takes a while. Only 10 may be accepted. The others get 503.
    # The limit counts accepted boots. A counter that moves later, when a boot reaches its queue, lets the whole burst in.
    env.driver.latency = 0.3
    monkeypatch.setattr(env.driver, "max_boots", lambda vcpus, mem: 10, raising=False)
    answers = await asyncio.gather(*(env.client.post("/vms", {}, key=new_key()) for _ in range(40)))
    codes = sorted(a.status_code for a in answers)
    assert codes.count(201) == 10 and codes.count(503) == 30
    assert len((await env.client.get("/vms")).json()["vms"]) == 10         # a refused request stored nothing
    again = await asyncio.gather(*(env.client.post("/vms", {}, key=new_key()) for _ in range(10)))
    assert all(a.status_code == 201 for a in again)                         # the slots are free again


async def test_the_same_key_after_a_refusal_makes_a_vm(env, monkeypatch):
    env.driver.latency = 0.2
    limit = {"n": 0}
    monkeypatch.setattr(env.driver, "max_boots", lambda vcpus, mem: limit["n"], raising=False)
    refused = await env.client.post("/vms", {}, key="retry-me")
    assert refused.status_code == 503
    limit["n"] = 5
    retried = await env.client.post("/vms", {}, key="retry-me")
    assert retried.status_code == 201 and retried.json()["state"] == "running"


def test_the_driver_allows_slots_plus_queue_for_a_snapshot_size_only(tmp_path):
    from pathlib import Path
    from firecracker_driver import FirecrackerDriver
    drv = FirecrackerDriver(binary="x", kernel="x", rootfs="x", workdir=str(tmp_path), vsock=True,
                            snapshot_sizes=((1, 128),), restore_concurrency=2, restore_queue=5)
    assert drv.max_boots(1, 128) is None                  # no snapshot yet: the VM boots from the kernel
    drv._snapshots[(1, 128)] = Path(".")
    assert drv.max_boots(1, 128) == 7 and drv.max_boots(1, 256) is None
