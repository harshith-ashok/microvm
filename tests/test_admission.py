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
    first = asyncio.create_task(env.client.post(
        f"/vms/{vm}/exec", {"cmd": "true"}))
    await started.wait()
    second = await env.client.post(f"/vms/{vm}/exec", {"cmd": "true"})
    assert second.status_code == 503 and second.headers["retry-after"] == "1"
    assert main.COUNTERS["refused_exec_busy"] >= 1
    release.set()
    assert (await first).status_code == 200
    after = await env.client.post(f"/vms/{vm}/exec", {"cmd": "true"})
    assert after.status_code == 200 and gate.running == 0
