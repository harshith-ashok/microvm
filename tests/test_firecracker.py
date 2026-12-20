"""The real Firecracker driver, tested against fake_firecracker.py (no KVM needed).

The fake is a separate process that creates the socket, answers the same PUT requests and
prints a login prompt, so these tests exercise the real code paths: spawning, sockets, HTTP,
the console, disk copies, killing, and orphan recovery.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import main
import pytest
from firecracker_driver import DriverError, FirecrackerDriver

pytestmark = pytest.mark.anyio

_FAKE_SCRIPT = Path(__file__).resolve().parent.parent / "fake_firecracker.py"


def _make_launcher() -> str:
    """A tiny executable that runs the fake with THIS python. Files that arrive by download or copy
    often lose their executable bit; building the launcher here means the tests never depend on it."""
    import stat
    import tempfile
    folder = Path(tempfile.mkdtemp(prefix="fakefc-"))
    launcher = folder / "firecracker"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{_FAKE_SCRIPT}" "$@"\n')
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(launcher)


FAKE = _make_launcher()


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def new_key() -> str:
    return uuid.uuid4().hex


@pytest.fixture
def fc_paths(tmp_path, monkeypatch):
    kernel, rootfs = tmp_path / "vmlinux", tmp_path / "base.ext4"
    kernel.write_bytes(b"kernel")
    rootfs.write_bytes(b"R" * 4096)
    work = tmp_path / "work"
    log = tmp_path / "requests.jsonl"
    monkeypatch.setenv("FAKE_FC_LOG", str(log))
    monkeypatch.setenv("FAKE_FC_BOOT_MS", "20")
    return {"kernel": str(kernel), "rootfs": str(rootfs), "work": work, "log": log}


def make_driver(fc_paths, **kw) -> FirecrackerDriver:
    opts = dict(binary=FAKE, kernel=fc_paths["kernel"], rootfs=fc_paths["rootfs"],
                workdir=str(fc_paths["work"]), socket_wait=5.0, ready_timeout=5.0, term_grace=0.5)
    opts.update(kw)
    return FirecrackerDriver(**opts)


@pytest.fixture
def driver(fc_paths):
    return make_driver(fc_paths)


def requests_seen(fc_paths) -> list[dict]:
    return [json.loads(line) for line in fc_paths["log"].read_text().splitlines()]


def leftovers(fc_paths) -> list[str]:
    return sorted(p.name for p in fc_paths["work"].iterdir())


async def died(proc, within=3.0) -> bool:
    try:
        await asyncio.wait_for(proc.wait(), within)
    except asyncio.TimeoutError:
        return False
    return True


# ---- a good boot ----------------------------------------------------------------------

async def test_boot_sends_the_four_requests_in_a_valid_order(driver, fc_paths):
    vm_id = new_id()
    phases = await driver.boot(vm_id, vcpus=3, mem_mib=256)
    try:
        seen = {r["path"]: r["body"] for r in requests_seen(fc_paths)}
        assert seen["/machine-config"] == {"vcpu_count": 3, "mem_size_mib": 256}
        assert seen["/boot-source"]["kernel_image_path"] == fc_paths["kernel"]
        assert "console=ttyS0" in seen["/boot-source"]["boot_args"]
        assert seen["/drives/rootfs"]["is_root_device"] is True
        assert [r["path"] for r in requests_seen(fc_paths)][-1] == "/actions"   # start comes last
        assert set(phases) >= {"copy_disk", "spawn", "socket", "configure", "instance_start", "guest_ready"}
    finally:
        await driver.stop(vm_id)


async def test_every_vm_gets_its_own_disk_and_the_base_image_is_untouched(driver, fc_paths):
    a, b = new_id(), new_id()
    await asyncio.gather(driver.boot(a), driver.boot(b))
    try:
        disks = {r["body"]["path_on_host"] for r in requests_seen(fc_paths) if r["path"] == "/drives/rootfs"}
        assert len(disks) == 2 and fc_paths["rootfs"] not in disks
        assert all(Path(d).read_bytes() == b"R" * 4096 for d in disks)
    finally:
        await asyncio.gather(driver.stop(a), driver.stop(b))
    assert Path(fc_paths["rootfs"]).read_bytes() == b"R" * 4096


async def test_boot_returns_only_after_the_guest_prints_its_login_prompt(fc_paths, monkeypatch):
    monkeypatch.setenv("FAKE_FC_BOOT_MS", "300")
    driver = make_driver(fc_paths)
    vm_id = new_id()
    t0 = time.perf_counter()
    await driver.boot(vm_id)
    try:
        assert time.perf_counter() - t0 >= 0.28
    finally:
        await driver.stop(vm_id)


async def test_login_prompt_that_arrives_one_character_at_a_time_is_still_recognised(fc_paths, monkeypatch):
    monkeypatch.setenv("FAKE_FC_MODE", "slow_chars")        # a real serial console does this
    driver = make_driver(fc_paths)
    vm_id = new_id()
    phases = await driver.boot(vm_id)
    try:
        assert "guest_ready" in phases
    finally:
        await driver.stop(vm_id)


async def test_the_ready_marker_and_boot_args_are_configurable(fc_paths):
    driver = make_driver(fc_paths, ready_marker="fake-vm login", boot_args="console=ttyS0 quiet loglevel=0")
    vm_id = new_id()
    phases = await driver.boot(vm_id)
    try:
        assert "guest_ready" in phases
        body = next(r["body"] for r in requests_seen(fc_paths) if r["path"] == "/boot-source")
        assert body["boot_args"] == "console=ttyS0 quiet loglevel=0"
    finally:
        await driver.stop(vm_id)


async def test_started_mode_returns_as_soon_as_instancestart_is_accepted(fc_paths, monkeypatch):
    monkeypatch.setenv("FAKE_FC_BOOT_MS", "1000")
    driver = make_driver(fc_paths, wait_for="started")
    vm_id = new_id()
    t0 = time.perf_counter()
    phases = await driver.boot(vm_id)
    try:
        assert time.perf_counter() - t0 < 0.5 and "guest_ready" not in phases
    finally:
        await driver.stop(vm_id)


@pytest.mark.skipif(sys.platform != "linux", reason="GNU cp is needed for --sparse")
async def test_the_cp_disk_strategy_makes_a_correct_copy(fc_paths):
    driver = make_driver(fc_paths, disk_strategy="cp")
    vm_id = new_id()
    await driver.boot(vm_id)
    try:
        disk = next(r["body"]["path_on_host"] for r in requests_seen(fc_paths) if r["path"] == "/drives/rootfs")
        assert Path(disk).read_bytes() == b"R" * 4096
    finally:
        await driver.stop(vm_id)


# ---- stopping -------------------------------------------------------------------------

async def test_stop_kills_the_process_and_removes_every_file(driver, fc_paths):
    vm_id = new_id()
    await driver.boot(vm_id)
    proc = driver._handles[vm_id].proc
    assert leftovers(fc_paths)                      # socket, disk and pid file exist while it runs
    await driver.stop(vm_id)
    assert await died(proc)
    assert leftovers(fc_paths) == []


async def test_stop_is_idempotent_and_safe_for_a_vm_that_never_existed(driver, fc_paths):
    vm_id = new_id()
    await driver.boot(vm_id)
    await driver.stop(vm_id)
    await driver.stop(vm_id)                        # second time: nothing to do, no error
    await driver.stop(new_id())                     # never booted: no error
    assert leftovers(fc_paths) == []


async def test_vm_ids_cannot_escape_the_work_directory(driver):
    with pytest.raises(DriverError):
        await driver.boot("../../etc/passwd")
    with pytest.raises(DriverError):
        await driver.stop("../x")


# ---- failures at every step leave nothing behind ----------------------------------------

@pytest.mark.parametrize("step", ["/machine-config", "/boot-source", "/drives/rootfs", "/actions"])
async def test_a_rejected_request_raises_with_firecrackers_message_and_cleans_up(fc_paths, monkeypatch, step):
    monkeypatch.setenv("FAKE_FC_MODE", f"fail:{step}")
    driver = make_driver(fc_paths)
    vm_id = new_id()
    with pytest.raises(DriverError, match="injected failure"):
        await driver.boot(vm_id)
    proc = driver._handles[vm_id].proc
    await driver.stop(vm_id)                        # what the service does after any failed boot
    assert await died(proc) and leftovers(fc_paths) == []


async def test_a_missing_kernel_is_reported_as_firecracker_reports_it(fc_paths):
    driver = make_driver(fc_paths, kernel="/nope/vmlinux")
    vm_id = new_id()
    with pytest.raises(DriverError, match="kernel file cannot be opened"):
        await driver.boot(vm_id)
    await driver.stop(vm_id)
    assert leftovers(fc_paths) == []


async def test_a_process_that_exits_at_once_fails_fast_with_its_output(fc_paths, monkeypatch):
    monkeypatch.setenv("FAKE_FC_MODE", "exit_early")
    driver = make_driver(fc_paths)
    vm_id = new_id()
    t0 = time.perf_counter()
    with pytest.raises(DriverError, match="exited with code 1") as err:
        await driver.boot(vm_id)
    assert time.perf_counter() - t0 < 1.5           # did not wait out the socket timeout
    assert "Failed to bind" in str(err.value)       # the console tail explains why
    await driver.stop(vm_id)
    assert leftovers(fc_paths) == []


async def test_a_socket_that_never_appears_is_an_error_not_a_hang(fc_paths, monkeypatch):
    monkeypatch.setenv("FAKE_FC_MODE", "no_socket")
    driver = make_driver(fc_paths, socket_wait=0.3)
    vm_id = new_id()
    with pytest.raises(DriverError, match="never appeared"):
        await driver.boot(vm_id)
    proc = driver._handles[vm_id].proc
    await driver.stop(vm_id)
    assert await died(proc) and leftovers(fc_paths) == []


async def test_a_guest_that_never_gets_ready_is_an_error_with_its_console(fc_paths, monkeypatch):
    monkeypatch.setenv("FAKE_FC_MODE", "no_ready")
    driver = make_driver(fc_paths, ready_timeout=0.5)
    vm_id = new_id()
    with pytest.raises(DriverError, match="login:") as err:
        await driver.boot(vm_id)
    assert "Booting Linux" in str(err.value)
    await driver.stop(vm_id)
    assert leftovers(fc_paths) == []


async def test_a_binary_that_does_not_exist_is_a_clear_error(fc_paths):
    driver = make_driver(fc_paths, binary="/nope/firecracker")
    vm_id = new_id()
    with pytest.raises(DriverError, match="cannot start"):
        await driver.boot(vm_id)
    await driver.stop(vm_id)
    assert leftovers(fc_paths) == []


async def test_cancelling_a_boot_midway_and_then_stopping_leaves_nothing(fc_paths, monkeypatch):
    monkeypatch.setenv("FAKE_FC_MODE", "slow_api:400")
    driver = make_driver(fc_paths)
    vm_id = new_id()
    task = asyncio.create_task(driver.boot(vm_id))
    await asyncio.sleep(0.3)                        # process is up, API calls are in flight
    proc = driver._handles[vm_id].proc
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await driver.stop(vm_id)
    assert await died(proc) and leftovers(fc_paths) == []


# ---- orphans: a crash of the service must not leave VMs behind ---------------------------

async def test_a_new_driver_can_stop_a_vm_started_by_a_dead_one(fc_paths):
    old = make_driver(fc_paths)
    vm_id = new_id()
    await old.boot(vm_id)
    proc = old._handles[vm_id].proc

    fresh = make_driver(fc_paths)                   # a restarted service: it remembers nothing
    assert vm_id not in fresh._handles
    await fresh.stop(vm_id)                         # finds the process through its pid file
    assert await died(proc)
    assert leftovers(fc_paths) == []


async def test_an_orphan_is_found_even_if_its_pid_file_is_missing(fc_paths):
    if sys.platform != "linux":
        pytest.skip("searching /proc is Linux only")
    old = make_driver(fc_paths)
    vm_id = new_id()
    await old.boot(vm_id)
    proc = old._handles[vm_id].proc
    old._pidfile(vm_id).unlink()                    # the service died before it wrote the file

    await make_driver(fc_paths).stop(vm_id)
    assert await died(proc)


async def test_a_recycled_pid_is_never_killed(fc_paths):
    driver = make_driver(fc_paths)
    vm_id = new_id()
    bystander = subprocess.Popen(["sleep", "30"])   # some unrelated program
    try:
        driver._pidfile(vm_id).parent.mkdir(parents=True, exist_ok=True)
        driver._pidfile(vm_id).write_text(str(bystander.pid))   # a stale pid file that now points at it
        await driver.stop(vm_id)
        assert bystander.poll() is None             # still alive: we checked it was ours first
    finally:
        bystander.kill()
        bystander.wait()
    assert leftovers(fc_paths) == []


# ---- through the whole service ------------------------------------------------------------

@pytest.fixture
def served(env, fc_paths, monkeypatch):
    drv = make_driver(fc_paths)
    monkeypatch.setattr(main, "driver", drv)
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 5.0)
    return env, drv


async def test_post_get_delete_with_a_real_process_behind_it(served, fc_paths):
    env, drv = served
    r = await env.client.post("/vms", {"vcpus": 2, "mem_mib": 192}, key=new_key())
    vm = r.json()
    assert r.status_code == 201 and vm["state"] == "running"
    assert "guest_ready" in str(vm["history"][-1])           # the phase timings are in the history
    pid = int(drv._pidfile(vm["id"]).read_text())
    assert (await env.client.get(f"/vms/{vm['id']}")).json()["state"] == "running"
    machine = next(x for x in requests_seen(fc_paths) if x["path"] == "/machine-config")["body"]
    assert machine == {"vcpu_count": 2, "mem_size_mib": 192}          # the request's size reached firecracker

    proc = drv._handles[vm["id"]].proc
    assert proc.pid == pid and proc.returncode is None
    out = await env.client.delete(f"/vms/{vm['id']}")
    assert out.json()["state"] == "stopped" and await died(proc)
    assert leftovers(fc_paths) == []


async def test_a_failed_boot_is_a_502_that_carries_firecrackers_reason(served, fc_paths, monkeypatch):
    env, drv = served
    monkeypatch.setenv("FAKE_FC_MODE", "fail:/drives/rootfs")
    r = await env.client.post("/vms", {}, key=new_key())
    vm = r.json()
    assert r.status_code == 502 and vm["state"] == "failed"
    assert "injected failure on /drives/rootfs" in vm["error"]
    assert leftovers(fc_paths) == []                                  # the service cleaned up


async def test_a_boot_that_exceeds_the_timeout_leaves_no_process_behind(served, fc_paths, monkeypatch):
    env, drv = served
    monkeypatch.setenv("FAKE_FC_MODE", "no_ready")
    monkeypatch.setattr(drv, "_ready_timeout", 30.0)                  # the SERVICE timeout is what fires
    monkeypatch.setattr(main, "BOOT_TIMEOUT", 0.6)
    r = await env.client.post("/vms", {}, key=new_key())
    assert r.status_code == 502 and "timed out" in r.json()["error"]
    assert leftovers(fc_paths) == []


async def test_delete_in_the_middle_of_a_real_boot_leaves_no_process(served, fc_paths, monkeypatch):
    env, drv = served
    monkeypatch.setenv("FAKE_FC_BOOT_MS", "800")
    key = new_key()
    create = asyncio.create_task(env.client.post("/vms", {}, key=key))
    await asyncio.sleep(0.4)
    vm_id = env.store.get_by_key(key)["id"]
    proc = drv._handles[vm_id].proc
    assert (await env.client.delete(f"/vms/{vm_id}")).json()["state"] == "stopped"
    assert (await create).json()["state"] == "stopped"
    assert await died(proc) and leftovers(fc_paths) == []


async def test_graceful_shutdown_stops_every_real_process(served, fc_paths):
    env, drv = served
    rs = await asyncio.gather(*(env.client.post("/vms", {}, key=new_key()) for _ in range(5)))
    procs = [drv._handles[r.json()["id"]].proc for r in rs]
    await main.shutdown_all()
    assert all([await died(p) for p in procs]) and leftovers(fc_paths) == []


async def test_recovery_after_a_crash_kills_the_processes_the_old_service_left(served, fc_paths, monkeypatch):
    env, drv = served
    r = await env.client.post("/vms", {}, key=new_key())              # "the old service" boots a VM
    vm_id = r.json()["id"]
    proc = drv._handles[vm_id].proc
    monkeypatch.setattr(main, "driver", make_driver(fc_paths))        # ...then dies; a new one starts
    assert await main.recover() == 1
    assert env.store.get(vm_id)["state"] == "failed"
    assert await died(proc) and leftovers(fc_paths) == []


async def test_put_waits_until_the_socket_listens(driver, tmp_path):
    # The socket file exists after bind(). The server calls listen() 150 ms later.
    # The first request must wait and then succeed.
    import socket
    path = tmp_path / "late.sock"
    raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    raw.bind(str(path))

    async def answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 204 No Content\r\n\r\n")
        await writer.drain()
        writer.close()

    async def listen_later():
        await asyncio.sleep(0.15)
        return await asyncio.start_unix_server(answer, sock=raw)

    later = asyncio.create_task(listen_later())
    await driver._put(path, "/machine-config", {}, None)
    (await later).close()


async def vsock_guest(tmp_path, vm_id, accept_after=0.0, reply=True):
    # A stand-in for the agent behind <id>.vsock. It accepts a connection after `accept_after` seconds.
    # With reply=False it never sends the result.
    async def serve(reader, writer):
        await reader.readline()
        await asyncio.sleep(accept_after)
        writer.write(b"OK 1073741824\n")
        await writer.drain()
        await reader.readline()
        if reply:
            writer.write(json.dumps({"exit_code": 0, "stdout": "hi\n", "stderr": "", "timed_out": False}).encode() + b"\n")
            await writer.drain()
        else:
            await asyncio.sleep(30)
        writer.close()
    return await asyncio.start_unix_server(serve, path=str(tmp_path / f"{vm_id}.vsock"))


def exec_driver(tmp_path) -> FirecrackerDriver:
    return FirecrackerDriver(binary="unused", kernel="unused", rootfs="unused", workdir=str(tmp_path), vsock=True)


async def test_exec_waits_for_a_slow_guest_as_long_as_the_caller_allows(tmp_path, monkeypatch):
    # The guest accepts after 0.4 s. The least wait is 0.1 s, but the caller allows 2 s. The command runs.
    monkeypatch.setattr("firecracker_driver.EXEC_CONNECT_TIMEOUT", 0.1)
    server = await vsock_guest(tmp_path, "slow", accept_after=0.4)
    try:
        assert (await exec_driver(tmp_path).exec("slow", "echo hi", timeout=2.0))["stdout"] == "hi\n"
    finally:
        server.close()


async def test_exec_names_the_wait_that_ran_out(tmp_path, monkeypatch):
    # The error says which wait failed: the accept, or the answer.
    monkeypatch.setattr("firecracker_driver.EXEC_CONNECT_TIMEOUT", 0.1)
    monkeypatch.setattr("firecracker_driver.EXEC_REPLY_GRACE", 0.1)
    server = await vsock_guest(tmp_path, "late", accept_after=5.0)
    try:
        with pytest.raises(DriverError, match="did not accept the connection within 0.1s"):
            await exec_driver(tmp_path).exec("late", "true", timeout=0.1)
    finally:
        server.close()
    server = await vsock_guest(tmp_path, "mute", reply=False)
    try:
        with pytest.raises(DriverError, match="gave no answer within 0.2s"):
            await exec_driver(tmp_path).exec("mute", "true", timeout=0.1)
    finally:
        server.close()