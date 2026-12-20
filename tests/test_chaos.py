"""Chaos tests: break things on purpose and check that the service recovers.

Each test starts the real service as its own process and uses real microVMs.
The faults come from outside the service: kill -9 and a limit on file size.
After each fault, host_problems() compares the database with the host.

These tests need /dev/kvm. They take a few minutes. They do not run by default. To run them:

    source env.sh
    RUN_CHAOS=1 uv run pytest tests/test_chaos.py -v
"""
import json
import os
import resource
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ACTIVE = ("pending", "starting", "running", "stopping")   # states that hold something on the host
FINISHED = ("stopped", "failed")


def _chaos_possible() -> bool:
    # True when the shell has /dev/kvm, the Firecracker settings and RUN_CHAOS=1.
    needed = ("FIRECRACKER_BIN", "MICROVM_KERNEL", "MICROVM_ROOTFS")
    return (os.environ.get("RUN_CHAOS") == "1" and os.access("/dev/kvm", os.R_OK | os.W_OK)
            and all(os.environ.get(k) for k in needed))


def _image_is_small() -> bool:
    # The tests boot many VMs at once. Each VM copies the image. The image must be the small agent image.
    path = os.environ.get("MICROVM_ROOTFS")
    return bool(path) and os.path.exists(path) and os.path.getsize(path) <= 256 << 20


pytestmark = [
    pytest.mark.skipif(not _chaos_possible(), reason="set RUN_CHAOS=1 and use a shell with /dev/kvm and env.sh"),
    pytest.mark.skipif(_chaos_possible() and not _image_is_small(),
                       reason="MICROVM_ROOTFS must be the agent image (about 128 MB), for example ~/agent.ext4"),
]


# Helpers that look at the host.

def firecracker_processes(workdir: Path) -> dict[str, int]:
    # Return the running Firecracker processes of this work folder, as {vm id: pid}.
    # A process belongs to the folder when its command line names a .sock file inside it.
    found = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        for arg in argv:
            if arg.startswith(str(workdir).encode()) and arg.endswith(b".sock"):
                found[Path(arg.decode()).stem] = int(entry.name)
    return found


def host_problems(workdir: Path, db: Path, running_must_be_alive: bool = True) -> list[str]:
    # Compare the database with the host. Return a list of problems. An empty list is good.
    # Call this only when no request is in progress.
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA query_only=1")
    states = dict(conn.execute("SELECT id, state FROM vms"))
    conn.close()
    processes = firecracker_processes(workdir)
    problems = []
    for vm_id in processes:
        if states.get(vm_id) not in ACTIVE:
            problems.append(f"process {processes[vm_id]} runs for {vm_id}, state is {states.get(vm_id)}")
    for path in workdir.iterdir() if workdir.exists() else []:
        vm_id = path.name.split(".")[0]
        if path.name == "snapshots":                     # the saved snapshots belong to the driver, not to a VM
            continue
        if vm_id not in states:
            problems.append(f"file {path.name} belongs to no VM")
        elif states[vm_id] in FINISHED:
            problems.append(f"file {path.name} remains for a {states[vm_id]} VM")
    if running_must_be_alive:
        for vm_id, state in states.items():
            if state == "running" and vm_id not in processes:
                problems.append(f"{vm_id} is running in the database, but its process is gone")
    return problems


def wait_until(check, seconds: float, what: str):
    # Call check() until it returns a true value. Fail the test after the time limit.
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    pytest.fail(f"timeout after {seconds}s: {what}")


# Helpers that run the service.

class Service:
    # The real service in its own process, with its own database and work folder.

    def __init__(self, tmp_path: Path, file_size_limit: int | None = None, max_live: int = 100,
                 extra_env: dict | None = None) -> None:
        self.work = tmp_path / "work"
        self.db = tmp_path / "chaos.db"
        self.log = tmp_path / "service.log"
        self.file_size_limit = file_size_limit
        self.max_live = max_live
        self.extra_env = extra_env or {}                 # settings that one test adds, for example snapshots
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        # Set every driver setting here. Do not depend on what the shell has.
        # MICROVM_KEEP_LOGS=0 makes the driver remove the console log of each VM.
        # MICROVM_VSOCK=1 adds the device that exec needs.
        env = dict(os.environ, MICROVM_DRIVER="firecracker", MICROVM_DB=str(self.db),
                   MICROVM_WORKDIR=str(self.work), MICROVM_READY_TIMEOUT="30", BOOT_TIMEOUT="40", MAX_LIVE=str(self.max_live),
                   MICROVM_KEEP_LOGS="0", MICROVM_VSOCK="1", RECONCILE_INTERVAL="1",
                   MICROVM_BOOT_ARGS=os.environ.get("MICROVM_BOOT_ARGS", "console=ttyS0 reboot=k panic=1 quiet loglevel=0 init=/init"),
                   MICROVM_READY_MARKER=os.environ.get("MICROVM_READY_MARKER", "microvm-ready"))
        env.update(self.extra_env)

        def limit_file_size():
            if self.file_size_limit:
                resource.setrlimit(resource.RLIMIT_FSIZE, (self.file_size_limit, self.file_size_limit))

        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "main:app", "--port", str(self.port), "--log-level", "warning"],
            cwd=ROOT, env=env, stdout=open(self.log, "a"), stderr=subprocess.STDOUT,
            start_new_session=True, preexec_fn=limit_file_size)

        def answers() -> bool:
            if self.proc.poll() is not None:
                pytest.fail(f"the service exited with code {self.proc.returncode}: {self.log.read_text()[-500:]}")
            return self.call("GET", "/stats")[0] == 200

        wait_until(lambda: _quiet(answers), 30, "the service answers")

    def call(self, method: str, path: str, body: dict | None = None, key: str | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        request.add_header("content-type", "application/json")
        if key:
            request.add_header("Idempotency-Key", key)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    def create_vm(self) -> tuple[int, dict]:
        return self.call("POST", "/vms", {"vcpus": 1, "mem_mib": 256}, key=uuid.uuid4().hex)

    def create_running_vm(self) -> dict:
        # Create a VM. Fail the test with the error text if the VM does not start.
        status, vm = self.create_vm()
        assert status == 201, f"the VM did not start: HTTP {status}, {vm.get('error') or vm}"
        return vm

    def kill(self) -> None:
        # Stop the service at once, as a crash does. Its microVMs keep running.
        os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc.wait()

    def stop(self) -> None:
        # Stop the service the normal way. It stops its microVMs.
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)


def _quiet(check) -> bool:
    # Treat a refused connection as "not yet".
    try:
        return check()
    except (urllib.error.URLError, ConnectionError, OSError):
        return False


def in_thread(function) -> dict:
    # Run function() in a thread. The returned dict gets "result" or "error" when it ends.
    box: dict = {}

    def run():
        try:
            box["result"] = function()
        except Exception as error:
            box["error"] = error

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    box["thread"] = thread
    return box


@pytest.fixture
def service(tmp_path):
    # Make a service object. After the test, stop it and kill every microVM it left.
    svc = Service(tmp_path)
    yield svc
    svc.stop()
    for pid in firecracker_processes(svc.work).values():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# The tests.

def test_service_crash_then_restart(service):
    # Start three VMs. Start a fourth, and kill the service while the fourth boots.
    # The four microVM processes keep running. This is the problem the restart must fix.
    service.start()
    boots = [in_thread(service.create_vm) for _ in range(3)]
    for box in boots:
        box["thread"].join(120)
        status, vm = box["result"]
        assert status == 201, f"the VM did not start: HTTP {status}, {vm.get('error') or vm}"
    in_thread(service.create_vm)
    wait_until(lambda: len(firecracker_processes(service.work)) == 4, 30, "the fourth process starts")
    service.kill()
    assert len(firecracker_processes(service.work)) >= 3

    # The new service runs recovery before it answers. Recovery kills the old microVMs.
    service.start()
    assert firecracker_processes(service.work) == {}
    assert host_problems(service.work, service.db) == []
    status, body = service.call("GET", "/vms")
    assert [vm["state"] for vm in body["vms"]] == ["failed"] * 4
    assert all("orphaned" in vm["error"] for vm in body["vms"])

    # The service works as before. A new VM starts and stops.
    vm = service.create_running_vm()
    assert service.call("DELETE", f"/vms/{vm['id']}")[1]["state"] == "stopped"
    assert host_problems(service.work, service.db) == []


def test_firecracker_killed_during_boot(service):
    # Kill the Firecracker process when it appears. The boot fails. The service removes every file.
    service.start()
    boot = in_thread(service.create_vm)
    pid = wait_until(lambda: next(iter(firecracker_processes(service.work).values()), None), 30, "a process starts")
    os.kill(pid, signal.SIGKILL)
    boot["thread"].join(60)
    status, vm = boot["result"]
    assert status == 502 and vm["state"] == "failed"
    assert host_problems(service.work, service.db) == []

    # The failed boot does not use a capacity slot. A new VM starts.
    service.create_running_vm()


def test_disk_full_during_copy(tmp_path):
    # Limit the file size to 10 MB. The disk image is larger, so the copy fails.
    # The boot fails with a clear message. The service removes the partial copy.
    svc = Service(tmp_path, file_size_limit=10 * 1024 * 1024)
    svc.start()
    try:
        status, vm = svc.create_vm()
        assert status == 502 and vm["state"] == "failed"
        assert "copying the disk failed" in vm["error"]
        assert host_problems(svc.work, svc.db) == []
    finally:
        svc.stop()


def test_firecracker_killed_while_running(service):
    # Kill the Firecracker process of a running VM. The reconciler marks the VM failed and removes its files.
    service.start()
    vm = service.create_running_vm()
    os.kill(firecracker_processes(service.work)[vm["id"]], signal.SIGKILL)
    wait_until(lambda: service.call("GET", f"/vms/{vm['id']}")[1]["state"] == "failed", 15, "the VM becomes failed")
    assert "died" in service.call("GET", f"/vms/{vm['id']}")[1]["error"]
    assert host_problems(service.work, service.db) == []

    # The dead VM does not use a capacity slot. A new VM starts.
    assert service.call("GET", "/stats")[1]["running"] == 0
    service.create_running_vm()


def test_reconciler_leaves_healthy_vms_alone(service):
    # Run the reconciler for several passes. A healthy VM must stay running.
    service.start()
    vm = service.create_running_vm()
    time.sleep(5)
    assert service.call("GET", f"/vms/{vm['id']}")[1]["state"] == "running"
    assert vm["id"] in firecracker_processes(service.work)


def test_reconciler_kills_a_stray_process(service):
    # A process runs for a VM that the database calls stopped. Nobody owns it. The reconciler kills it.
    service.start()
    vm = service.create_running_vm()
    with sqlite3.connect(service.db) as db:
        db.execute("UPDATE vms SET state = 'stopped' WHERE id = ?", (vm["id"],))
    wait_until(lambda: vm["id"] not in firecracker_processes(service.work), 15, "the stray process is killed")
    wait_until(lambda: host_problems(service.work, service.db) == [], 15, "the host is clean")