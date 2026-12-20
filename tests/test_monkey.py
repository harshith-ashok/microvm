"""Random chaos against real microVMs.

The monkey picks a random action at each step: create, replay a create, delete, run a command,
kill a microVM, or kill the service. After the last step it stops, waits, and checks that the
host and the database agree. Run it with:

    MONKEY_SEED=1 MONKEY_STEPS=40 RUN_CHAOS=1 MICROVM_ROOTFS=~/agent.ext4 uv run pytest tests/test_monkey.py -s

The seed repeats the choice of actions. It does not repeat the timing. A failure may need a few runs to repeat.
"""

import collections
import http.client
import json
import os
import random
import signal
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid

import pytest
from load_helpers import ALLOWED_STEPS
from test_chaos import (Service, _chaos_possible, _image_is_small, firecracker_processes, host_problems,
                        in_thread, wait_until)

pytestmark = [
    pytest.mark.skipif(not _chaos_possible(), reason="set RUN_CHAOS=1 and use a shell with /dev/kvm and env.sh"),
    pytest.mark.skipif(_chaos_possible() and not _image_is_small(),
                       reason="MICROVM_ROOTFS must be the agent image (about 128 MB), for example ~/agent.ext4"),
]

MAX_LIVE = 5                                    # small, so that the capacity limit is reached
OCCUPYING = ("pending", "starting", "running", "stopping")

# The status codes each action may return. Any other code is a bug. 500 is never allowed.
ALLOWED_STATUS = {"create": {201, 502, 503}, "replay": {200, 502}, "delete": {200}, "exec": {200, 409, 502}}


def label(text: str) -> str:
    # The name that the tally uses for a step.
    if text.startswith("kill the service"):
        return "kill service"
    if text.startswith("kill microVM"):
        return "kill microVM"
    return text.split()[0]


class Monkey:
    def __init__(self, service: Service, seed: int) -> None:
        self.service = service
        self.seed = seed
        self.random = random.Random(seed)
        self.trace: list[str] = []
        self.tally: collections.Counter = collections.Counter()   # how many times each thing happened
        self.started: dict[str, dict] = {}       # idempotency key -> the thread box of its create
        self.lock = threading.Lock()

    # Helpers.

    def note(self, text: str) -> None:
        self.trace.append(text)
        self.tally[label(text)] += 1

    def fail(self, text: str) -> None:
        # Stop the test. Show the seed and the last steps.
        tail = "\n".join(self.trace[-15:])
        pytest.fail(f"seed={self.seed}: {text}\nlast steps:\n{tail}", pytrace=False)

    def call(self, action: str, method: str, path: str, body: dict | None = None, key: str | None = None):
        # Call the service. Return (status, data). A broken connection returns (0, {}).
        # The service may be killed by the monkey, so a broken connection is not an error.
        try:
            status, data = self.service.call(method, path, body, key)
        except (urllib.error.URLError, ConnectionError, OSError, http.client.HTTPException, json.JSONDecodeError):
            return 0, {}
        if action and status not in ALLOWED_STATUS[action]:
            self.fail(f"{action} returned HTTP {status}: {data}")
        return status, data

    def all_vms(self) -> list[dict]:
        status, data = self.call("", "GET", "/vms?limit=1000")
        return data.get("vms", []) if status == 200 else []

    def pick(self, states: tuple[str, ...] | None = None) -> dict | None:
        vms = [vm for vm in self.all_vms() if states is None or vm["state"] in states]
        return self.random.choice(vms) if vms else None

    # Actions.

    def create(self) -> None:
        key = uuid.uuid4().hex
        self.note(f"create key={key[:6]}")
        # The thread does not check the status. A failed check in a thread would not stop the test.
        # finish() checks every result.
        box = in_thread(lambda: self.call("", "POST", "/vms", {"vcpus": 1, "mem_mib": 128}, key))
        with self.lock:
            self.started[key] = box

    def replay(self) -> None:
        # Send a create again with a key that was used. The service must return the same VM.
        with self.lock:
            done = [(k, b["result"]) for k, b in self.started.items() if "result" in b and b["result"][0] in (201, 502)]
        if not done:
            return
        key, (_, first) = self.random.choice(done)
        self.note(f"replay key={key[:6]} vm={first['id']}")
        status, again = self.call("replay", "POST", "/vms", {"vcpus": 1, "mem_mib": 128}, key)
        if status and again.get("id") != first["id"]:
            self.fail(f"replay of key {key[:6]} returned VM {again.get('id')}, the first create made {first['id']}")

    def delete(self) -> None:
        vm = self.pick()
        if vm is None:
            return
        self.note(f"delete {vm['id']} (was {vm['state']})")
        status, data = self.call("delete", "DELETE", f"/vms/{vm['id']}")
        if status and data["state"] not in ("stopped", "failed"):
            self.fail(f"delete of {vm['id']} returned state {data['state']}")

    def run_command(self) -> None:
        vm = self.pick(("running",))
        if vm is None:
            return
        self.note(f"exec {vm['id']}")
        status, data = self.call("exec", "POST", f"/vms/{vm['id']}/exec", {"cmd": "echo hi", "timeout": 5})
        if status == 200 and (data["stdout"], data["exit_code"]) != ("hi\n", 0):
            self.fail(f"exec on {vm['id']} returned {data}")

    def kill_microvm(self) -> None:
        processes = firecracker_processes(self.service.work)
        if not processes:
            return
        vm_id = self.random.choice(sorted(processes))
        self.note(f"kill microVM {vm_id}")
        try:
            os.kill(processes[vm_id], signal.SIGKILL)
        except ProcessLookupError:
            pass

    def kill_service(self) -> None:
        self.note("kill the service, then start it again")
        self.service.kill()
        self.service.start()

    # The run.

    def step(self, number: int) -> None:
        if number < 3:
            self.create()                       # start with some VMs, so that there is something to break
        else:
            action = self.random.choices(
                [self.create, self.delete, self.run_command, self.replay, self.kill_microvm, self.kill_service],
                weights=[30, 20, 15, 10, 20, 5])[0]
            action()
        self.check_capacity()
        time.sleep(self.random.uniform(0, 0.7))

    def check_capacity(self) -> None:
        status, data = self.call("", "GET", "/stats")
        if status == 200:
            occupied = sum(data[state] for state in OCCUPYING)
            if occupied > MAX_LIVE:
                self.fail(f"{occupied} VMs hold a slot, the limit is {MAX_LIVE}")

    def finish(self) -> None:
        # Stop the chaos. Wait for the service to settle. Then check everything.
        self.note("end of chaos")
        for key, box in self.started.items():
            box["thread"].join(120)
            if "error" in box or "result" not in box:
                self.fail(f"create {key[:6]} ended with {box.get('error', 'no result')}")
            status = box["result"][0]
            self.tally[f"create HTTP {status}"] += 1
            if status != 0 and status not in ALLOWED_STATUS["create"]:      # 0 means the service was killed
                self.fail(f"create {key[:6]} returned HTTP {status}: {box['result'][1]}")

        def settled() -> bool:
            return not any(vm["state"] in ("pending", "starting", "stopping") for vm in self.all_vms())
        wait_until(settled, 90, "no VM is pending, starting or stopping")
        wait_until(lambda: host_problems(self.service.work, self.service.db) == [], 30, "the host matches the database")

        # Every VM that the service calls running must answer.
        for vm in [vm for vm in self.all_vms() if vm["state"] == "running"]:
            status, data = self.call("", "POST", f"/vms/{vm['id']}/exec", {"cmd": "echo ok", "timeout": 5})
            if status != 200 or data.get("stdout") != "ok\n":
                self.fail(f"VM {vm['id']} is running in the database but exec returned {status} {data}")

        # The history of every VM follows the allowed steps.
        for vm in self.all_vms():
            states = [entry["state"] for entry in vm["history"]]
            for before, after in zip(states, states[1:]):
                if after not in ALLOWED_STEPS.get(before, set()):
                    self.fail(f"VM {vm['id']} went {before} -> {after}. History: {states}")

        # Delete everything. Nothing may remain on the host.
        for vm in self.all_vms():
            self.call("delete", "DELETE", f"/vms/{vm['id']}")
        wait_until(lambda: not firecracker_processes(self.service.work), 30, "no microVM process remains")
        leftovers = sorted(path.name for path in self.service.work.iterdir() if path.name != "snapshots")
        if leftovers:
            self.fail(f"files remain in the work folder: {leftovers}")
        counts = self.call("", "GET", "/stats")[1]
        if any(counts[state] for state in OCCUPYING):
            self.fail(f"VMs still hold slots: {counts}")

        # Billing. A VM that ran has one charge. A VM that never ran has none.
        vms = self.all_vms()
        status, data = self.call("", "GET", "/charges?limit=1000")
        if status != 200:
            self.fail(f"GET /charges returned {status}")
        charged = [charge["vm_id"] for charge in data["charges"]]
        if len(charged) != len(set(charged)):
            self.fail(f"a VM has more than one charge: {sorted(charged)}")
        for vm in vms:
            ran = any(entry["state"] == "running" for entry in vm["history"])
            if ran != (vm["id"] in charged):
                self.fail(f"VM {vm['id']} ran={ran} but charged={vm['id'] in charged}. "
                          f"History: {[e['state'] for e in vm['history']]}")
        if set(charged) - {vm["id"] for vm in vms}:
            self.fail("a charge belongs to a VM that does not exist")
        summary = self.call("", "GET", "/charges/summary")[1]
        if summary["total_micros"] != sum(charge["amount_micros"] for charge in data["charges"]):
            self.fail(f"the summary {summary} does not match the charges")

        # Events. The events of a VM name the same states as its history. A failure always has a kind.
        for vm in vms:
            status, data = self.call("", "GET", f"/events?vm_id={vm['id']}&limit=1000")
            if status != 200:
                self.fail(f"GET /events returned {status}")
            from_events = [event["to_state"] for event in data["events"]]
            from_history = [entry["state"] for entry in vm["history"]]
            if from_events != from_history:
                self.fail(f"VM {vm['id']}: events {from_events} differ from history {from_history}")
            for event in data["events"]:
                if event["to_state"] == "failed" and not event["kind"]:
                    self.fail(f"VM {vm['id']} failed without a kind: {event}")
        failures = self.call("", "GET", "/dashboard/data")[1]["failures"]["all_time"]
        if sum(failures.values()) != sum(1 for vm in vms if vm["state"] == "failed"):
            self.fail(f"the dashboard counts {failures}, the VMs say otherwise")


@pytest.fixture
def monkey_service(tmp_path):
    svc = Service(tmp_path, max_live=MAX_LIVE)
    yield svc
    svc.stop()
    for pid in firecracker_processes(svc.work).values():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_monkey(monkey_service):
    seed = int(os.environ.get("MONKEY_SEED", "1"))
    steps = int(os.environ.get("MONKEY_STEPS", "40"))
    print(f"\nmonkey seed={seed} steps={steps}")
    monkey_service.start()
    monkey = Monkey(monkey_service, seed)
    for number in range(steps):
        monkey.step(number)
    monkey.finish()
    print("\n".join(monkey.trace))
    print("what happened:", dict(sorted(monkey.tally.items())))