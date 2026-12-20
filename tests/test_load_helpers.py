"""Tests for the helpers of the load test: the Fleet and the audit. No VM is started.

The load test is only as good as these checks. So each check must be able to fail:
the audit tests damage a good database in one way at a time and expect the audit to see it.
"""
import asyncio
import sqlite3
import uuid
import urllib.error
from pathlib import Path

import main
import pytest
from load_helpers import Fleet, audit

pytestmark = pytest.mark.anyio


def new_key() -> str:
    return uuid.uuid4().hex


class ScriptedCall:
    # A stand-in for the service. It answers with the next item of the script.
    def __init__(self, *answers):
        self.answers = list(answers)
        self.keys: list[str] = []

    def __call__(self, method, path, body, key):
        self.keys.append(key)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def fleet_with(*answers) -> tuple[Fleet, ScriptedCall]:
    call = ScriptedCall(*answers)
    return Fleet(call, sleep=lambda s: None), call


def test_fleet_retries_a_503_with_the_same_key():
    fleet, call = fleet_with((503, {"detail": "at capacity (3 VMs)"}), (503, {"detail": "too many VMs are starting"}),
                             (201, {"id": "a", "state": "running"}))
    assert fleet.create("k1")["id"] == "a"
    assert call.keys == ["k1", "k1", "k1"]
    assert dict(fleet.refused) == {"capacity": 1, "overloaded": 1}
    assert fleet.seen_running == {"a"} and fleet.keys == {"k1": "a"}


def test_fleet_gives_up_after_the_deadline():
    fleet, _ = fleet_with(*[(503, {"detail": "at capacity"})] * 5)
    with pytest.raises(AssertionError, match="refused"):
        fleet.create("k1", deadline=-1)


def test_fleet_keeps_a_failed_vm_apart_from_running_ones():
    fleet, _ = fleet_with((502, {"id": "bad", "state": "failed"}))
    assert fleet.create("k1")["state"] == "failed"
    assert fleet.seen_running == set() and fleet.keys == {"k1": "bad"}


def test_fleet_notes_an_unknown_outcome():
    fleet, _ = fleet_with(urllib.error.URLError("connection refused"))
    assert fleet.create("k1") is None
    assert fleet.unknown == ["k1"] and fleet.keys == {}


def test_fleet_stops_on_an_answer_that_is_not_allowed():
    fleet, _ = fleet_with((500, {"detail": "boom"}))
    with pytest.raises(AssertionError, match="HTTP 500"):
        fleet.create("k1")


def test_fleet_create_many_uses_one_key_per_client():
    answers = [(201, {"id": f"vm{i}", "state": "running"}) for i in range(20)]
    fleet, call = fleet_with(*answers)
    assert len(fleet.create_many(20)) == 20
    assert len(set(call.keys)) == 20 and len(fleet.seen_running) == 20


async def make_workload(env) -> set[str]:
    # A mixed history in the database: stopped VMs, a failed boot, a dead VM, a restart.
    # Return the ids that a client saw running.
    seen = set()
    for _ in range(3):
        r = await env.client.post("/vms", {}, key=new_key())
        seen.add(r.json()["id"])
    ids = sorted(seen)
    env.driver.fail_next = True
    await env.client.post("/vms", {}, key=new_key())                       # a failed boot: no charge
    await env.client.delete(f"/vms/{ids[0]}")
    env.driver.resources.discard(ids[1])
    await main.reconcile_once()                                            # a dead VM: charged, kind process_died
    await main.recover()                                                   # the restart ends the last VM
    return seen


async def test_audit_accepts_a_good_database(env):
    seen = await make_workload(env)
    assert audit(Path(env.db_path), seen) == []


def sql(statement: str):
    def damage(db: Path) -> None:
        conn = sqlite3.connect(db)
        conn.execute(statement)
        conn.commit()
        conn.close()
    return damage


DAMAGE = [
    ("a missing charge", sql("DELETE FROM charges WHERE rowid = (SELECT MIN(rowid) FROM charges)"), "has no charge"),
    ("a wrong amount", sql("UPDATE charges SET amount_micros = amount_micros + 1"), "the rule gives"),
    ("wrong billed seconds", sql("UPDATE charges SET billed_seconds = billed_seconds + 5, "
                                 "amount_micros = (billed_seconds + 5) * (vcpus * 1000 + mem_mib * 10)"), "billed"),
    ("a charge for a VM that never ran", sql("INSERT INTO charges SELECT v.id, 1, 128, 1, 2, 1, 1280, 'died' FROM vms v "
                                              "WHERE v.history NOT LIKE '%running%' LIMIT 1"), "never ran"),
    ("a missing event", sql("DELETE FROM events WHERE id = (SELECT MAX(id) FROM events)"), "differ from history"),
    ("a failure without a kind", sql("UPDATE events SET kind = 'unknown' WHERE to_state = 'failed'"), "kind"),
    ("a failure without a note", sql("UPDATE events SET note = NULL WHERE to_state = 'failed'"), "without a note"),
    ("a VM that is not finished", sql("UPDATE vms SET state = 'running' WHERE id = (SELECT MIN(id) FROM vms)"), "not finished"),
    ("a step that is not allowed", sql("UPDATE vms SET history = REPLACE(history, 'starting', 'stopped') "
                                       "WHERE id = (SELECT MIN(id) FROM vms)"), "went"),
]


@pytest.mark.parametrize("name, damage, expected", DAMAGE, ids=[d[0] for d in DAMAGE])
async def test_audit_sees_damage(env, name, damage, expected):
    seen = await make_workload(env)
    damage(Path(env.db_path))
    problems = audit(Path(env.db_path), seen)
    assert any(expected in p for p in problems), problems


async def test_audit_sees_a_client_that_saw_a_vm_without_a_charge(env):
    seen = await make_workload(env)
    problems = audit(Path(env.db_path), seen | {"a-vm-the-service-never-charged"})
    assert any("a client saw a-vm-the-service-never-charged running" in p for p in problems), problems


async def test_audit_sees_files_left_behind(env, tmp_path):
    seen = await make_workload(env)
    work = tmp_path / "work"
    (work / "snapshots").mkdir(parents=True)
    assert audit(Path(env.db_path), seen, work) == []                      # the snapshot folder is allowed
    (work / "abc.ext4").write_text("x")
    assert any("files remain" in p for p in audit(Path(env.db_path), seen, work))