"""Behaviour tests. Each stress scenario from the earlier script is one test here."""
import asyncio
import random
import uuid
from collections import defaultdict

import pytest
from store import InsertResult, Store

pytestmark = pytest.mark.anyio


def new_key() -> str:
    return uuid.uuid4().hex


async def all_vms(client) -> list[dict]:
    """Walk every page of GET /vms."""
    vms, after = [], 0
    while True:
        page = (await client.get(f"/vms?limit=1000&after={after}")).json()
        vms += page["vms"]
        if page["next"] is None:
            return vms
        after = page["next"]


# ---- basics ---------------------------------------------------------------------

async def test_create_returns_running_vm_with_full_history(env):
    r = await env.client.post("/vms", {"vcpus": 2}, key=new_key())
    assert r.status_code == 201
    vm = r.json()
    assert vm["state"] == "running" and vm["boot_ms"] < 500
    assert [h["state"] for h in vm["history"]] == [
        "pending", "starting", "running"]


async def test_get_returns_what_post_created(env):
    created = (await env.client.post("/vms", {}, key=new_key())).json()
    fetched = await env.client.get(f"/vms/{created['id']}")
    assert fetched.status_code == 200 and fetched.json()["id"] == created["id"]


async def test_unknown_vm_is_404(env):
    assert (await env.client.get("/vms/nope")).status_code == 404


@pytest.mark.parametrize("body", [{"vcpus": 0}, {"vcpus": 99}, {"mem_mib": 1}, {"vcpus": "two"}])
async def test_invalid_input_is_rejected_with_422(env, body):
    assert (await env.client.post("/vms", body, key=new_key())).status_code == 422
    assert env.driver.boot_calls == 0          # rejected before any work


# ---- scenario 1: many distinct VMs at once ------------------------------------------

async def test_many_distinct_creates(env):
    n = 100
    rs = await asyncio.gather(*(env.client.post("/vms", {"vcpus": 1 + i % 4}, key=new_key()) for i in range(n)))
    assert all(r.status_code == 201 for r in rs)
    assert len({r.json()["id"] for r in rs}) == n
    assert env.driver.boot_calls == n
    assert (await env.client.get("/stats")).json()["running"] == n


# ---- scenario 2: duplicate storm ------------------------------------------------------

async def test_duplicate_storm_creates_exactly_one_vm_per_key(env):
    keys, repeats = [new_key() for _ in range(30)], 10
    order = [k for k in keys for _ in range(repeats)]
    random.shuffle(order)
    rs = await asyncio.gather(*(env.client.post("/vms", {"vcpus": 2}, key=k) for k in order))

    by_key = defaultdict(list)
    for k, r in zip(order, rs):
        by_key[k].append(r)
    for group in by_key.values():
        # same VM for every repeat
        assert len({r.json()["id"] for r in group}) == 1
        # exactly one "created"
        assert sum(r.status_code == 201 for r in group) == 1
        assert sum(r.status_code == 200 for r in group) == repeats - 1
    # booted once per key, not per request
    assert env.driver.boot_calls == 30
    assert (await env.client.get("/stats")).json()["total"] == 30


async def test_duplicate_arriving_while_first_is_still_booting(env):
    env.driver.latency = 0.3
    key = new_key()
    first = asyncio.create_task(env.client.post("/vms", {}, key=key))
    # first is mid-boot now
    await asyncio.sleep(0.05)
    second = await env.client.post("/vms", {}, key=key)
    first = await first
    assert first.status_code == 201 and second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    # waited for the same boot
    assert second.json()["state"] == "running"
    assert env.driver.boot_calls == 1


# ---- scenario 3: same key, different body -------------------------------------------

async def test_key_reuse_with_different_body_is_409(env):
    key = new_key()
    assert (await env.client.post("/vms", {"vcpus": 1}, key=key)).status_code == 201
    assert (await env.client.post("/vms", {"vcpus": 4}, key=key)).status_code == 409
    assert env.driver.boot_calls == 1


async def test_requests_without_a_key_are_independent(env):
    rs = await asyncio.gather(env.client.post("/vms", {}), env.client.post("/vms", {}))
    assert rs[0].json()["id"] != rs[1].json()["id"]


# ---- failures -----------------------------------------------------------------------

async def test_boot_failure_is_recorded_and_returns_502(env):
    env.driver.fail_next = True
    r = await env.client.post("/vms", {}, key=new_key())
    vm = r.json()
    assert r.status_code == 502 and vm["state"] == "failed"
    assert "simulated boot failure" in vm["error"]
    assert [h["state"] for h in vm["history"]] == [
        "pending", "starting", "failed"]


async def test_retry_with_same_key_replays_the_failure_without_rebooting(env):
    env.driver.fail_next = True
    key = new_key()
    first = await env.client.post("/vms", {}, key=key)
    again = await env.client.post("/vms", {}, key=key)
    assert again.status_code == 502 and again.json()["id"] == first.json()[
        "id"]
    assert env.driver.boot_calls == 1


async def test_retry_with_new_key_after_failure_gets_a_fresh_attempt(env):
    env.driver.fail_next = True
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 502
    assert (await env.client.post("/vms", {}, key=new_key())).status_code == 201


# ---- scenario 4: invariants under mixed success and failure ---------------------------

async def test_invariants_hold_under_load_with_failures(env):
    random.seed(7)
    env.driver.fail_rate = 0.3
    rs = await asyncio.gather(*(env.client.post("/vms", {}, key=new_key()) for _ in range(200)))
    codes = {r.status_code for r in rs}
    # both outcomes occurred; nothing else
    assert codes == {201, 502}

    vms = await all_vms(env.client)
    assert len(vms) == 200
    assert not [v for v in vms if v["state"] in (
        "pending", "starting")]      # nothing stuck mid-boot
    assert all(v["error"] for v in vms if v["state"] == "failed")
    assert all(v["history"][0]["state"] == "pending" and v["history"]
               [-1]["state"] == v["state"] for v in vms)
    assert len({v["id"] for v in vms}) == 200
    stats = (await env.client.get("/stats")).json()
    assert stats["running"] + stats["failed"] == stats["total"] == 200


# ---- persistence -------------------------------------------------------------------

async def test_state_survives_a_restart(env):
    key = new_key()
    created = (await env.client.post("/vms", {"vcpus": 3}, key=key)).json()
    # a "new process" on the same file
    reopened = Store(env.db_path)
    again = reopened.get_by_key(key)
    assert again["id"] == created["id"] and again["state"] == "running" and again["vcpus"] == 3


async def test_database_itself_rejects_a_duplicate_key(env):
    vm = {"id": "a", "state": "running", "vcpus": 1, "mem_mib": 128, "idempotency_key": "k",
          "boot_ms": 1.0, "error": None, "history": []}
    assert env.store.insert(vm, 100) is InsertResult.OK
    # the UNIQUE constraint is the referee
    assert env.store.insert(
        {**vm, "id": "b"}, 100) is InsertResult.DUPLICATE_KEY


# ---- pagination ---------------------------------------------------------------------

async def test_list_is_paginated_without_gaps_or_repeats(env):
    for i in range(25):
        await env.client.post("/vms", {}, key=f"p{i}")
    seen, after = [], 0
    while True:
        page = (await env.client.get(f"/vms?limit=10&after={after}")).json()
        assert len(page["vms"]) <= 10
        seen += [v["id"] for v in page["vms"]]
        if page["next"] is None:
            break
        after = page["next"]
    assert len(seen) == 25 and len(set(seen)) == 25
