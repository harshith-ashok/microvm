"""Step 7: what happens when a boot hangs, fails halfway, or cannot be cleaned up.

The key idea: FakeDriver.resources models what really exists on the host while a VM boots
(the Firecracker process, the copied disk). A leak is any entry left there that does not
belong to a running VM.
"""
import asyncio
import random
import time
import uuid

import main
import pytest

pytestmark = pytest.mark.anyio


def new_key() -> str:
    return uuid.uuid4().hex


async def test_hung_boot_times_out_and_is_marked_failed(env, monkeypatch):
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 0.2)
    env.driver.hang_boots = True
    t0 = time.perf_counter()
    r = await env.client.post("/vms", {}, key=new_key())
    elapsed = time.perf_counter() - t0

    vm = r.json()
    assert r.status_code == 502 and vm["state"] == "failed"
    assert "timed out" in vm["error"]
    # the caller is NOT held hostage
    assert elapsed < 1.0
    assert [h["state"] for h in vm["history"]] == [
        "pending", "starting", "failed"]


async def test_hung_boot_leaves_nothing_behind(env, monkeypatch):
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 0.2)
    env.driver.hang_boots = True
    await env.client.post("/vms", {}, key=new_key())
    # process + disk were cleaned up
    assert env.driver.resources == set()


async def test_failed_boot_cleans_up_what_it_created(env):
    env.driver.fail_next = True
    await env.client.post("/vms", {}, key=new_key())
    assert env.driver.resources == set()
    assert env.driver.stop_calls == 1                     # cleanup ran exactly once


async def test_if_cleanup_also_fails_the_vm_is_failed_and_says_so(env):
    env.driver.fail_next = True
    env.driver.fail_stops = True
    r = await env.client.post("/vms", {}, key=new_key())
    vm = r.json()
    assert r.status_code == 502 and vm["state"] == "failed"
    # a possible leak is visible, not hidden
    assert "cleanup also failed" in vm["error"]


async def test_a_late_boot_cannot_resurrect_a_failed_vm(env, monkeypatch):
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 0.1)
    # would finish AFTER the timeout
    env.driver.latency = 0.3
    r = await env.client.post("/vms", {}, key=new_key())
    assert r.json()["state"] == "failed"
    # give the slow boot every chance to finish
    await asyncio.sleep(0.5)
    assert (await env.client.get(f"/vms/{r.json()['id']}")).json()["state"] == "failed"
    assert env.driver.resources == set()


async def test_duplicates_waiting_on_a_hung_boot_also_get_the_failure(env, monkeypatch):
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 0.2)
    env.driver.hang_boots = True
    key = new_key()
    t0 = time.perf_counter()
    rs = await asyncio.gather(*(env.client.post("/vms", {}, key=key) for _ in range(10)))
    assert time.perf_counter() - t0 < 1.0                 # nobody waits forever
    assert len({r.json()["id"] for r in rs}) == 1
    # failure is replayed to every duplicate
    assert all(r.status_code == 502 for r in rs)
    assert {r.json()["state"] for r in rs} == {"failed"}
    assert env.driver.boot_calls == 1


async def test_a_hung_boot_does_not_block_other_requests(env, monkeypatch):
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 0.5)
    env.driver.hang_boots = True
    slow = asyncio.create_task(env.client.post("/vms", {}, key=new_key()))
    await asyncio.sleep(0.05)
    env.driver.hang_boots = False
    t0 = time.perf_counter()
    fast = await env.client.post("/vms", {}, key=new_key())
    assert fast.status_code == 201 and time.perf_counter() - t0 < 0.3
    await slow


async def test_no_leaks_under_mixed_success_failure_and_hangs(env, monkeypatch):
    """After 150 concurrent creates, the host holds resources for running VMs and nothing else."""
    random.seed(3)
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 0.15)
    env.driver.fail_rate = 0.25
    original_boot = env.driver.boot

    # ~15% of boots hang past the timeout
    async def sometimes_hang(*args):
        if random.random() < 0.15:
            env.driver.hang_boots = True
        try:
            await original_boot(*args)
        finally:
            env.driver.hang_boots = False

    monkeypatch.setattr(env.driver, "boot", sometimes_hang)
    rs = await asyncio.gather(*(env.client.post("/vms", {}, key=new_key()) for _ in range(150)))

    states = [r.json()["state"] for r in rs]
    assert set(states) == {"running", "failed"}
    running_ids = {r.json()["id"]
                   for r in rs if r.json()["state"] == "running"}
    assert env.driver.resources == running_ids            # the leak check
    stats = (await env.client.get("/stats")).json()
    assert stats["pending"] == stats["starting"] == 0
