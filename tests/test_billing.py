"""Tests for the charge records.

A VM that reached the running state is charged once, when it leaves that state.
A VM that never ran is not charged. No test starts a real VM.
"""
import asyncio
import sqlite3
import threading
import time
import uuid

import main
import pytest
from main import State
from store import PRICE_MIB_SECOND_MICROS, PRICE_VCPU_SECOND_MICROS

pytestmark = pytest.mark.anyio


def new_key() -> str:
    # A new idempotency key for each request.
    return uuid.uuid4().hex


async def running_vm(env, body=None) -> str:
    # Create a VM with the fake driver. Return its id.
    r = await env.client.post("/vms", body or {}, key=new_key())
    assert r.status_code == 201
    return r.json()["id"]


async def summary(env) -> dict:
    return (await env.client.get("/charges/summary")).json()


def price(seconds: int, vcpus: int = 1, mem_mib: int = 128) -> int:
    # The amount that the rules give. The tests do not copy the code: they apply the rule.
    return seconds * (vcpus * PRICE_VCPU_SECOND_MICROS + mem_mib * PRICE_MIB_SECOND_MICROS)


async def test_delete_charges_once(env):
    # A running VM is deleted. It has one charge with the reason "stopped".
    vm = await running_vm(env, {"vcpus": 2, "mem_mib": 256})
    assert (await env.client.get(f"/vms/{vm}/charge")).status_code == 404     # still running
    await env.client.delete(f"/vms/{vm}")
    charge = (await env.client.get(f"/vms/{vm}/charge")).json()
    assert charge["reason"] == "stopped" and charge["billed_seconds"] == 1
    assert charge["amount_micros"] == price(1, vcpus=2, mem_mib=256)
    assert await summary(env) == {"charged_vms": 1, "billed_seconds": 1, "total_micros": charge["amount_micros"]}


async def test_started_second_is_billed(env, monkeypatch):
    # The VM runs for 2.4 seconds. It pays for 3 seconds.
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    vm = await running_vm(env)
    now[0] += 2.4
    await env.client.delete(f"/vms/{vm}")
    charge = (await env.client.get(f"/vms/{vm}/charge")).json()
    assert charge["billed_seconds"] == 3 and charge["amount_micros"] == price(3)


async def test_many_deletes_charge_once(env):
    # Fifty callers delete the same VM at the same time. One charge.
    vm = await running_vm(env)
    await asyncio.gather(*[env.client.delete(f"/vms/{vm}") for _ in range(50)])
    await env.client.delete(f"/vms/{vm}")
    assert (await summary(env))["charged_vms"] == 1


async def test_failed_boot_is_free(env):
    # The VM never ran. It has no charge, also after a delete.
    env.driver.fail_next = True
    r = await env.client.post("/vms", {}, key=new_key())
    assert r.status_code == 502
    vm = r.json()["id"]
    await env.client.delete(f"/vms/{vm}")
    assert (await env.client.get(f"/vms/{vm}/charge")).status_code == 404
    assert (await summary(env))["charged_vms"] == 0


async def test_delete_during_boot_is_free(env):
    # A delete arrives while the VM boots. The VM never ran, so it has no charge.
    env.driver.latency = 0.3
    create = asyncio.create_task(env.client.post("/vms", {}, key=new_key()))
    await asyncio.sleep(0.05)
    vm = env.store.list()[0][0]["id"]
    await env.client.delete(f"/vms/{vm}")
    await create
    assert (await summary(env))["charged_vms"] == 0


async def test_dead_vm_is_charged_once(env):
    # The process dies. The reconciler marks the VM failed. The VM ran, so it has one charge.
    # A delete and more reconciler passes add nothing.
    vm = await running_vm(env)
    env.driver.resources.discard(vm)
    assert (await main.reconcile_once())["dead"] == [vm]
    assert (await env.client.get(f"/vms/{vm}/charge")).json()["reason"] == "died"
    await env.client.delete(f"/vms/{vm}")
    await main.reconcile_once()
    assert (await summary(env))["charged_vms"] == 1


async def test_restart_charges_once(env):
    # The service restarts. The VM was running, so recovery ends it and charges it.
    # A second restart finds nothing to do and adds nothing.
    vm = await running_vm(env)
    assert await main.recover() == 1
    assert (await env.client.get(f"/vms/{vm}/charge")).json()["reason"] == "died"
    assert await main.recover() == 0
    assert (await summary(env))["charged_vms"] == 1


async def test_charge_and_state_change_are_one_step(env, monkeypatch):
    # The charge fails inside the transaction. The state does not change, and no charge remains.
    # After the fault goes away, the same transition works and writes one charge.
    vm = await running_vm(env)

    def broken(*args, **kwargs):
        raise RuntimeError("simulated failure while writing the charge")

    monkeypatch.setattr(env.store, "_charge", broken)
    with pytest.raises(RuntimeError):
        env.store.transition(vm, {State.RUNNING}, State.STOPPING)
    assert env.store.get(vm)["state"] == "running" and env.store.get_charge(vm) is None

    monkeypatch.undo()
    assert env.store.transition(vm, {State.RUNNING}, State.STOPPING) is True
    assert env.store.get_charge(vm) is not None


def test_database_refuses_a_second_charge(env):
    # The code is not the only guard. The database itself refuses a second row for one VM.
    env.store.insert({"id": "vm1", "state": "running", "vcpus": 1, "mem_mib": 128, "idempotency_key": None,
                      "boot_ms": None, "error": None,
                      "history": [{"state": "running", "at": time.time(), "note": None}]}, 10)
    row = ("vm1", 1, 128, 1.0, 2.0, 1, 1, "stopped")
    sql = "INSERT INTO charges VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
    env.store.db.execute(sql, row)
    with pytest.raises(sqlite3.IntegrityError):
        env.store.db.execute(sql, row)


async def test_threads_race_for_one_charge(env):
    # Twenty threads try to end the same running VM. One wins and there is one charge.
    vm = await running_vm(env)
    wins: list[bool] = []

    def end():
        wins.append(env.store.transition(vm, {State.RUNNING}, State.STOPPING))

    threads = [threading.Thread(target=end) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) == 1
    assert env.store.charge_summary()["charged_vms"] == 1


async def test_charge_list_and_summary(env):
    # Five VMs run and stop. The list pages through all charges. The summary equals their sum.
    ids = [await running_vm(env, {"vcpus": 1 + i % 2}) for i in range(5)]
    await asyncio.gather(*[env.client.delete(f"/vms/{i}") for i in ids])
    first = (await env.client.get("/charges?limit=3")).json()
    rest = (await env.client.get(f"/charges?limit=3&after={first['next']}")).json()
    charges = first["charges"] + rest["charges"]
    assert sorted(c["vm_id"] for c in charges) == sorted(ids) and rest["next"] is None
    assert (await summary(env))["total_micros"] == sum(c["amount_micros"] for c in charges)


async def test_charge_of_unknown_vm(env):
    assert (await env.client.get("/vms/nope/charge")).status_code == 404