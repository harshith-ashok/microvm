"""Helpers for the load test. They need no VM, so tests/test_load_helpers.py runs them everywhere.

The load test does not trust the service. Two things check it from outside:

- the Fleet: what the clients saw. A VM that a client saw running must have a charge.
- the audit: a read of the database file, with its own rules, after the service has stopped.
"""
import collections
import http.client
import json
import math
import random
import sqlite3
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from store import PRICE_MIB_SECOND_MICROS, PRICE_VCPU_SECOND_MICROS

# The states a VM may move to. The history of every VM must follow these steps.
ALLOWED_STEPS = {
    "pending": {"starting", "stopping", "failed"},
    "starting": {"running", "stopping", "failed"},
    "running": {"stopping", "failed"},
    "stopping": {"stopped", "failed"},
}

FAILURE_KINDS = {"boot_failed", "boot_timeout", "process_died", "orphaned_by_restart", "stop_failed"}
CONNECTION_ERRORS = (urllib.error.URLError, ConnectionError, OSError, http.client.HTTPException, json.JSONDecodeError)


class Fleet:
    """The clients of the load test. Every create goes through here, so it knows what the service said."""

    def __init__(self, call, sleep=time.sleep, body: dict | None = None) -> None:
        self.call = call                                   # call(method, path, body, key) -> (status, data)
        self.sleep = sleep
        self.body = body or {"vcpus": 1, "mem_mib": 128}
        self.lock = threading.Lock()
        self.keys: dict[str, str] = {}                     # idempotency key -> the VM that the service gave
        self.seen_running: set[str] = set()                # VMs that a client saw in the running state
        self.refused: collections.Counter = collections.Counter()
        self.unknown: list[str] = []                       # keys whose outcome the client never learned
        self.latency: list[float] = []                     # seconds from the first try to the answer

    def create(self, key: str, deadline: float = 300.0) -> dict | None:
        """Create one VM, as a careful client does. A 503 means "try again": the same key is safe,
        because the service refuses before it stores anything. A broken connection means that the
        outcome is unknown. Returns the VM, or None when the outcome is unknown."""
        started = time.monotonic()
        while True:
            try:
                status, vm = self.call("POST", "/vms", self.body, key)
            except CONNECTION_ERRORS:
                with self.lock:
                    self.unknown.append(key)
                return None
            if status == 503:
                reason = "capacity" if "capacity" in str(vm.get("detail", "")) else "overloaded"
                with self.lock:
                    self.refused[reason] += 1
                if time.monotonic() - started > deadline:
                    raise AssertionError(f"create {key[:6]} was refused for {deadline}s")
                self.sleep(random.uniform(0.5, 1.5))       # a random pause: 100 clients must not come back together
                continue
            if status not in (200, 201, 502):
                raise AssertionError(f"create {key[:6]} returned HTTP {status}: {vm}")
            with self.lock:
                self.keys[key] = vm["id"]
                self.latency.append(time.monotonic() - started)
                if vm["state"] == "running":
                    self.seen_running.add(vm["id"])
            return vm

    def create_many(self, count: int) -> list[dict | None]:
        keys = [f"{time.time_ns():x}{i:04x}" for i in range(count)]
        with ThreadPoolExecutor(max_workers=count) as pool:
            return list(pool.map(self.create, keys))


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def audit(db: Path, seen_running: set[str], work: Path | None = None) -> list[str]:
    """Read the database file and check every rule again, without the service.
    Call it when the service has stopped. An empty list is good."""
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=1")
    vms = {r["id"]: r for r in conn.execute("SELECT * FROM vms")}
    charges = {r["vm_id"]: r for r in conn.execute("SELECT * FROM charges")}
    events: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
    for r in conn.execute("SELECT * FROM events ORDER BY id"):
        events[r["vm_id"]].append(r)
    conn.close()

    problems = []
    for vm_id, vm in vms.items():
        history = json.loads(vm["history"])
        states = [entry["state"] for entry in history]
        if vm["state"] not in ("stopped", "failed"):
            problems.append(f"{vm_id} is {vm['state']}, not finished")
        for before, after in zip(states, states[1:]):
            if after not in ALLOWED_STEPS.get(before, set()):
                problems.append(f"{vm_id} went {before} -> {after}")
        if [e["to_state"] for e in events[vm_id]] != states:
            problems.append(f"{vm_id}: events {[e['to_state'] for e in events[vm_id]]} differ from history {states}")
        for e in events[vm_id]:
            if e["to_state"] == "failed" and e["kind"] not in FAILURE_KINDS:
                problems.append(f"{vm_id} failed with the kind {e['kind']!r}")
            if e["to_state"] == "failed" and not e["note"]:
                problems.append(f"{vm_id} failed without a note")
        ran = "running" in states
        if ran and vm_id not in charges:
            problems.append(f"{vm_id} ran and has no charge")
        if not ran and vm_id in charges:
            problems.append(f"{vm_id} never ran and has a charge")

    for vm_id in seen_running:
        if vm_id not in charges:
            problems.append(f"a client saw {vm_id} running, but it has no charge")
    for vm_id, c in charges.items():
        if vm_id not in vms:
            problems.append(f"the charge {vm_id} belongs to no VM")
            continue
        wanted = c["billed_seconds"] * (c["vcpus"] * PRICE_VCPU_SECOND_MICROS + c["mem_mib"] * PRICE_MIB_SECOND_MICROS)
        if c["amount_micros"] != wanted:
            problems.append(f"{vm_id} is charged {c['amount_micros']}, the rule gives {wanted}")
        if c["billed_seconds"] != max(1, math.ceil(c["ended_at"] - c["started_at"])):
            problems.append(f"{vm_id} billed {c['billed_seconds']}s for {c['ended_at'] - c['started_at']:.2f}s")
    if work is not None and work.exists():
        leftovers = sorted(p.name for p in work.iterdir() if p.name != "snapshots")
        if leftovers:
            problems.append(f"files remain in the work folder: {leftovers}")
    return problems