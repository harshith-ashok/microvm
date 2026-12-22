"""Tests for running commands inside a VM.

The first tests check the rules of the endpoint. They do not start a VM.
The last tests start real microVMs. They need /dev/kvm and the agent image.
They do not run if the shell has no settings for the agent image:

    source env.sh
    export MICROVM_ROOTFS=<agent image> MICROVM_VSOCK=1 MICROVM_READY_MARKER=microvm-ready
"""
import asyncio
import os
import time
import uuid

import main
import pytest
from firecracker_driver import DriverError, FirecrackerDriver

pytestmark = pytest.mark.anyio


def new_key() -> str:
    # A new idempotency key for each request.
    return uuid.uuid4().hex


async def running_vm(env) -> str:
    # Create a VM with the fake driver. Return its id.
    r = await env.client.post("/vms", {}, key=new_key())
    assert r.status_code == 201
    return r.json()["id"]


async def test_exec_unknown_vm(env):
    # The VM id does not exist. The service returns 404.
    assert (await env.client.post("/vms/nope/exec", {"cmd": "true"})).status_code == 404


async def test_exec_needs_running_vm(env):
    # A stopped VM and a failed VM cannot run commands. The service returns 409.
    stopped = await running_vm(env)
    await env.client.delete(f"/vms/{stopped}")
    r = await env.client.post(f"/vms/{stopped}/exec", {"cmd": "true"})
    assert r.status_code == 409 and "stopped" in r.json()["detail"]

    env.driver.fail_next = True
    failed = (await env.client.post("/vms", {}, key=new_key())).json()
    assert (await env.client.post(f"/vms/{failed['id']}/exec", {"cmd": "true"})).status_code == 409


@pytest.mark.parametrize("body", [{}, {"cmd": ""}, {"cmd": "true", "timeout": 0}, {"cmd": "true", "timeout": 61}])
async def test_exec_bad_input(env, body):
    # A missing command, an empty command, and a timeout outside 0-60 seconds return 422.
    vm = await running_vm(env)
    assert (await env.client.post(f"/vms/{vm}/exec", body)).status_code == 422


async def test_exec_guest_unreachable(env):
    # The fake driver has no guest, so the command fails. The service returns 502.
    # The VM stays in the running state.
    vm = await running_vm(env)
    r = await env.client.post(f"/vms/{vm}/exec", {"cmd": "true"})
    assert r.status_code == 502 and "exec failed" in r.json()["detail"]
    assert (await env.client.get(f"/vms/{vm}")).json()["state"] == "running"


def _real_vm_possible() -> bool:
    # True when the shell has /dev/kvm and the settings for the agent image.
    needed = ("FIRECRACKER_BIN", "MICROVM_KERNEL", "MICROVM_ROOTFS")
    return (os.access("/dev/kvm", os.R_OK | os.W_OK) and all(os.environ.get(k) for k in needed)
            and os.environ.get("MICROVM_VSOCK") == "1")


real = pytest.mark.skipif(not _real_vm_possible(
), reason="needs /dev/kvm and the agent image settings")


def make_real_driver(workdir) -> FirecrackerDriver:
    # Build a driver that starts real microVMs. It reads the settings from the shell.
    e = os.environ
    return FirecrackerDriver(
        binary=e["FIRECRACKER_BIN"], kernel=e["MICROVM_KERNEL"], rootfs=e["MICROVM_ROOTFS"], workdir=str(
            workdir),
        boot_args=e.get(
            "MICROVM_BOOT_ARGS", "console=ttyS0 reboot=k panic=1 quiet loglevel=0 init=/init"),
        ready_marker=e.get("MICROVM_READY_MARKER", "microvm-ready"), ready_timeout=30.0, vsock=True)


@pytest.fixture
async def vm(tmp_path):
    # Start one real VM for the test. Stop it when the test ends.
    # The fixture gives the driver, the VM id and the work folder.
    work = tmp_path / "work"
    drv = make_real_driver(work)
    vm_id = uuid.uuid4().hex[:12]
    await drv.boot(vm_id, 1, 256)
    yield drv, vm_id, work
    await drv.stop(vm_id)


@real
async def test_exec_returns_output(vm):
    # The command writes to stdout and stderr and exits with code 3.
    # The result has the same text and the same exit code.
    drv, vm_id, _ = vm
    out = await drv.exec(vm_id, "echo hello; echo oops >&2; exit 3")
    assert out["stdout"] == "hello\n" and out["stderr"] == "oops\n"
    assert out["exit_code"] == 3 and out["timed_out"] is False


@real
async def test_exec_runs_in_guest(vm):
    # The guest runs Alpine Linux. The host does not. A match proves the command ran in the guest.
    drv, vm_id, _ = vm
    out = await drv.exec(vm_id, "cat /etc/os-release")
    assert out["exit_code"] == 0
    assert "ID=alpine" in out["stdout"].splitlines()


@real
async def test_exec_timeout_kills_group(vm):
    # The command starts a background job and then waits too long.
    # The agent stops the command at the timeout. The background job must also stop.
    drv, vm_id, _ = vm
    started = time.monotonic()
    out = await drv.exec(vm_id, "(sleep 2; touch /tmp/survivor) & sleep 60", timeout=1)
    assert out["timed_out"] is True and time.monotonic() - started < 5
    await asyncio.sleep(3)
    assert (await drv.exec(vm_id, "test -e /tmp/survivor"))["exit_code"] == 1


@real
async def test_exec_output_limit(vm):
    # The command writes 3 MB to stdout and 2 MB to stderr. The agent keeps 1 MiB of each stream.
    drv, vm_id, _ = vm
    out = await drv.exec(vm_id, "head -c 3000000 /dev/zero | tr '\\0' x; head -c 2000000 /dev/zero | tr '\\0' y >&2")
    assert len(out["stdout"]) == 1 << 20 and len(out["stderr"]) == 1 << 20


@real
async def test_exec_parallel(vm):
    # Eight commands run at the same time. They finish in about the time of one command.
    drv, vm_id, _ = vm
    started = time.monotonic()
    results = await asyncio.gather(*(drv.exec(vm_id, "sleep 0.5; echo ok") for _ in range(8)))
    assert all(r["stdout"] ==
               "ok\n" for r in results) and time.monotonic() - started < 2.5


@real
async def test_exec_gate_limits_real_commands(vm):
    # Six commands of one second each pass a gate with two slots. They need about three seconds, not one.
    from admission import ExecGate
    drv, vm_id, _ = vm
    gate = ExecGate(2, 10)

    async def run():
        async with gate:
            return await drv.exec(vm_id, "sleep 1; echo ok")

    started = time.monotonic()
    results = await asyncio.gather(*(run() for _ in range(6)))
    elapsed = time.monotonic() - started
    assert all(r["stdout"] == "ok\n" for r in results)
    assert 2.9 <= elapsed < 8


@real
async def test_vms_have_separate_disks(tmp_path):
    # Write a file in VM a. VM a can read the file. VM b cannot see it.
    drv = make_real_driver(tmp_path / "work")
    a, b = uuid.uuid4().hex[:12], uuid.uuid4().hex[:12]
    try:
        await asyncio.gather(drv.boot(a, 1, 256), drv.boot(b, 1, 256))
        await drv.exec(a, "echo secret > /tmp/only-in-a")
        assert (await drv.exec(a, "cat /tmp/only-in-a"))["stdout"] == "secret\n"
        assert (await drv.exec(b, "test -e /tmp/only-in-a"))["exit_code"] == 1
    finally:
        await asyncio.gather(drv.stop(a), drv.stop(b))


@real
async def test_stop_removes_files(vm):
    # The work folder has the vsock socket while the VM runs. After the stop, the folder is empty.
    # A command on the stopped VM raises an error.
    drv, vm_id, work = vm
    assert any(p.name.startswith(vm_id)
               and ".vsock" in p.name for p in work.iterdir())
    await drv.stop(vm_id)
    assert list(work.iterdir()) == []
    with pytest.raises(DriverError):
        await drv.exec(vm_id, "true")


@real
async def test_exec_through_service(env, tmp_path, monkeypatch):
    # Use the service from start to end: create a VM, run a command, delete the VM.
    # After the delete, a command returns 409 and the work folder is empty.
    drv = make_real_driver(tmp_path / "work")
    monkeypatch.setattr(main, "driver", drv)
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 40.0)
    created = await env.client.post("/vms", {"vcpus": 1, "mem_mib": 256}, key=new_key())
    assert created.status_code == 201
    vm_id = created.json()["id"]
    r = await env.client.post(f"/vms/{vm_id}/exec", {"cmd": "echo from the guest; exit 7"})
    assert r.status_code == 200
    assert r.json()["stdout"] == "from the guest\n" and r.json()[
        "exit_code"] == 7
    assert (await env.client.delete(f"/vms/{vm_id}")).json()["state"] == "stopped"
    assert (await env.client.post(f"/vms/{vm_id}/exec", {"cmd": "true"})).status_code == 409
    assert list((tmp_path / "work").iterdir()) == []


def test_hint_names_a_guest_reset():
    # Firecracker prints this line when the guest asks for a reset. The hint names the usual cause.
    from firecracker_driver import guest_reset_hint
    line = "[anonymous-instance:fc_vcpu 0] Received KVM_SYSTEM_EVENT: type: 2, event: [0]"
    assert "MICROVM_ROOTFS" in guest_reset_hint(line)
    assert guest_reset_hint("login: ") == ""
    assert "MICROVM_ROOTFS" in guest_reset_hint("", 0)       # x86 has no KVM_SYSTEM_EVENT line
    assert guest_reset_hint("", 1) == ""


@real
async def test_image_without_agent_fails_with_a_hint(tmp_path):
    # An empty disk has no /init. The kernel panics and resets. The error must say what to check.
    import shutil
    import subprocess
    if shutil.which("mkfs.ext4") is None:
        pytest.skip("mkfs.ext4 is not installed")
    empty = tmp_path / "empty.ext4"
    subprocess.run(["truncate", "-s", "16M", str(empty)], check=True)
    subprocess.run(["mkfs.ext4", "-q", str(empty)], check=True)
    drv = make_real_driver(tmp_path / "work")
    drv._rootfs = str(empty)
    drv._ready_timeout = 20.0
    with pytest.raises(DriverError, match="MICROVM_ROOTFS"):
        await drv.boot(uuid.uuid4().hex[:12], 1, 128)
