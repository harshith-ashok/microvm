"""Step 8: delete, capacity, graceful shutdown, restart recovery."""
import asyncio
import random
import time
import uuid

import main
import pytest

pytestmark = pytest.mark.anyio

HISTORY_AT_REST = ["pending", "starting", "running", "stopping", "stopped"]


def new_key() -> str:
    return uuid.uuid4().hex


def plant(env, state: str, *, leave_orphan: bool = True) -> str:
    """Insert a VM row directly, as if a previous process had left it in `state`."""
    vm_id = uuid.uuid4().hex[:12]
    vm = {"id": vm_id, "state": state, "vcpus": 1, "mem_mib": 128, "idempotency_key": None,
          "boot_ms": None, "error": None, "history": [{"state": state, "at": time.time(), "note": None}]}
    env.store.insert(vm, 10**9)
    if leave_orphan:
        # the process / disk it left behind
        env.driver.resources.add(vm_id)
    return vm_id


# ---- DELETE -------------------------------------------------------------------------

async def test_delete_stops_a_running_vm_and_records_the_path(env):
    vm = (await env.client.post("/vms", {}, key=new_key())).json()
    r = await env.client.delete(f"/vms/{vm['id']}")
    out = r.json()
    assert r.status_code == 200 and out["state"] == "stopped"
    assert [h["state"] for h in out["history"]] == HISTORY_AT_REST
    assert env.driver.resources == set()


async def test_delete_is_idempotent(env):
    vm = (await env.client.post("/vms", {}, key=new_key())).json()
    first = await env.client.delete(f"/vms/{vm['id']}")
    second = await env.client.delete(f"/vms/{vm['id']}")
    assert first.status_code == second.status_code == 200
    assert second.json()["state"] == "stopped"
    # the second delete did nothing
    assert env.driver.stop_calls == 1


async def test_concurrent_deletes_stop_the_vm_once(env):
    vm = (await env.client.post("/vms", {}, key=new_key())).json()
    rs = await asyncio.gather(*(env.client.delete(f"/vms/{vm['id']}") for _ in range(10)))
    assert all(r.status_code == 200 and r.json()[
               "state"] == "stopped" for r in rs)
    assert env.driver.stop_calls == 1


async def test_delete_unknown_vm_is_404(env):
    assert (await env.client.delete("/vms/nope")).status_code == 404


async def test_delete_of_a_failed_vm_is_a_no_op(env):
    env.driver.fail_next = True
    vm = (await env.client.post("/vms", {}, key=new_key())).json()
    calls = env.driver.stop_calls
    r = await env.client.delete(f"/vms/{vm['id']}")
    assert r.status_code == 200 and r.json()["state"] == "failed"
    assert env.driver.stop_calls == calls


async def test_delete_during_boot_cancels_it_and_leaks_nothing(env):
    env.driver.latency = 0.3
    key = new_key()
    create = asyncio.create_task(env.client.post("/vms", {}, key=key))
    await asyncio.sleep(0.05)                          # mid-boot
    vm_id = env.store.get_by_key(key)["id"]
    deleted = await env.client.delete(f"/vms/{vm_id}")
    # the waiting POST must not hang or crash
    created = await create

    assert deleted.json()["state"] == "stopped"
    # POST reports the final state
    assert created.json()["state"] == "stopped"
    assert "running" not in [h["state"] for h in created.json()["history"]]
    assert env.driver.resources == set()


async def test_failed_stop_is_recorded_not_hidden(env):
    vm = (await env.client.post("/vms", {}, key=new_key())).json()
    env.driver.fail_stops = True
    out = (await env.client.delete(f"/vms/{vm['id']}")).json()
    assert out["state"] == "failed" and "stop failed" in out["error"]


async def test_delete_racing_the_end_of_a_boot_never_leaves_a_ghost(env):
    """The lost-update race: delete lands in the same instant a boot finishes."""
    random.seed(5)
    env.driver.latency = 0.02
    ids = []
    for _ in range(60):
        key = new_key()
        create = asyncio.create_task(env.client.post("/vms", {}, key=key))
        # straddles the 20 ms boot
        await asyncio.sleep(random.uniform(0.012, 0.028))
        vm_id = env.store.get_by_key(key)["id"]
        ids.append(vm_id)
        await env.client.delete(f"/vms/{vm_id}")
        await create

    for vm_id in ids:
        vm = env.store.get(vm_id)
        states = [h["state"] for h in vm["history"]]
        assert vm["state"] == "stopped", states
        assert "running" not in states[states.index(
            "stopping"):], states   # nothing revived it
    assert env.driver.resources == set()


# ---- capacity -------------------------------------------------------------------------

async def test_capacity_cap_is_never_exceeded_under_a_race(env, monkeypatch):
    monkeypatch.setattr(main, "MAX_LIVE", 10)
    rs = await asyncio.gather(*(env.client.post("/vms", {}, key=new_key()) for _ in range(30)))
    codes = sorted(r.status_code for r in rs)
    assert codes.count(201) == 10 and codes.count(503) == 20
    assert env.driver.boot_calls == 10
    assert (await env.client.get("/stats")).json()["running"] == 10
    assert all(r.headers.get("retry-after")
               for r in rs if r.status_code == 503)


async def test_a_replay_still_works_when_the_service_is_full(env, monkeypatch):
    monkeypatch.setattr(main, "MAX_LIVE", 1)
    key = new_key()
    first = await env.client.post("/vms", {}, key=key)
    # same key: not a new VM
    again = await env.client.post("/vms", {}, key=key)
    # new key: rejected
    other = await env.client.post("/vms", {}, key=new_key())
    assert (first.status_code, again.status_code,
            other.status_code) == (201, 200, 503)


async def test_deleting_frees_capacity(env, monkeypatch):
    monkeypatch.setattr(main, "MAX_LIVE", 1)
    vm = (await env.client.post("/vms", {}, key=new_key())).json()
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 503
    await env.client.delete(f"/vms/{vm['id']}")
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 201


async def test_failed_boots_do_not_use_up_capacity(env, monkeypatch):
    monkeypatch.setattr(main, "MAX_LIVE", 1)
    env.driver.fail_next = True
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 502
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 201


# ---- graceful shutdown ----------------------------------------------------------------

async def test_shutdown_stops_every_vm_including_ones_mid_boot(env):
    running = await asyncio.gather(*(env.client.post("/vms", {}, key=new_key()) for _ in range(20)))
    assert all(r.status_code == 201 for r in running)
    env.driver.latency = 0.3
    booting = [asyncio.create_task(env.client.post(
        "/vms", {}, key=new_key())) for _ in range(10)]
    await asyncio.sleep(0.05)

    await main.shutdown_all()
    await asyncio.gather(*booting)

    stats = (await env.client.get("/stats")).json()
    assert stats["running"] == stats["starting"] == stats["pending"] == stats["stopping"] == 0
    assert stats["stopped"] == 30
    assert env.driver.resources == set()


async def test_shutdown_with_nothing_running_is_fine(env):
    await main.shutdown_all()
    assert (await env.client.get("/stats")).json()["total"] == 0


# ---- restart recovery -----------------------------------------------------------------

async def test_recovery_settles_vms_left_behind_by_a_crash(env):
    ids = {s: plant(env, s)
           for s in ("pending", "starting", "running", "stopping")}
    done = plant(env, "stopped", leave_orphan=False)
    calls = env.driver.stop_calls

    assert await main.recover() == 4

    for state in ("pending", "starting", "running"):
        vm = env.store.get(ids[state])
        assert vm["state"] == "failed" and "restart" in vm["error"], state
    # the stop it was doing is finished
    assert env.store.get(ids["stopping"])["state"] == "stopped"
    # untouched
    assert env.store.get(done)["state"] == "stopped"
    assert env.driver.resources == set()                             # orphans removed
    assert env.driver.stop_calls - calls == 4


async def test_recovery_reports_orphans_it_could_not_remove(env):
    vm_id = plant(env, "running")
    env.driver.fail_stops = True
    await main.recover()
    vm = env.store.get(vm_id)
    assert vm["state"] == "failed" and "cleanup also failed" in vm["error"]


async def test_recovery_frees_capacity_taken_by_dead_vms(env, monkeypatch):
    monkeypatch.setattr(main, "MAX_LIVE", 2)
    plant(env, "running")
    plant(env, "starting")
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 503
    await main.recover()
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 201


async def test_lifespan_recovers_on_startup_and_stops_everything_on_exit(env):
    orphan = plant(env, "running")
    async with main.lifespan(main.app):
        # recovered on the way in
        assert env.store.get(orphan)["state"] == "failed"
        vm = (await env.client.post("/vms", {}, key=new_key())).json()
        assert vm["state"] == "running"
    # stopped on the way out
    assert env.store.get(vm["id"])["state"] == "stopped"
    assert env.driver.resources == set()
