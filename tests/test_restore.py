"""Tests for starting a VM from a snapshot.

The first test checks the rule of the endpoint. It does not start a VM.
The other tests start real microVMs. They need /dev/kvm and the agent image:

    source env.sh
    export MICROVM_ROOTFS=<agent image> MICROVM_VSOCK=1 MICROVM_READY_MARKER=microvm-ready
"""
import asyncio
import statistics
import time
import uuid

import pytest
from test_exec import make_real_driver, real, new_key

from firecracker_driver import FirecrackerDriver

pytestmark = pytest.mark.anyio

SIZE = (1, 128)


async def test_overloaded_driver_returns_503(env, monkeypatch):
    # The driver allows no VM to start at once. The service refuses and stores nothing.
    monkeypatch.setattr(env.driver, "max_boots", lambda vcpus, mem: 0, raising=False)
    r = await env.client.post("/vms", {}, key=new_key())
    assert r.status_code == 503 and r.headers.get("retry-after") == "1"
    assert (await env.client.get("/vms")).json()["vms"] == []


def snapshot_driver(workdir, **options) -> FirecrackerDriver:
    # A real driver that has a snapshot for the size 1 vcpu, 128 MiB.
    # The disk copy is sparse, so many VMs do not fill a small /tmp.
    drv = make_real_driver(workdir)
    return FirecrackerDriver(
        binary=drv._binary, kernel=drv._kernel, rootfs=drv._rootfs, workdir=str(workdir),
        boot_args=drv._boot_args, ready_marker=drv._ready_marker, ready_timeout=30.0, vsock=True,
        disk_strategy="cp", snapshot_sizes=(SIZE,), **options)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    # Build the snapshot once for all tests in this file. The build takes a few seconds.
    # The fixture is not async: a module fixture cannot use the event loop of a test.
    work = tmp_path_factory.mktemp("restore") / "work"
    drv = snapshot_driver(work)
    asyncio.run(drv.prepare())
    assert SIZE in drv._snapshots, "the snapshot was not built. See the log for the reason."
    return work


@pytest.fixture
async def drv(built):
    # A new driver on the same work folder. It must find the snapshot and not build it again.
    d = snapshot_driver(built)
    await d.prepare()
    created: list[str] = []
    d.created = created
    yield d
    for vm_id in created:
        await d.stop(vm_id)


async def start(d, size=SIZE) -> tuple[str, dict]:
    vm_id = uuid.uuid4().hex[:12]
    d.created.append(vm_id)
    return vm_id, await d.boot(vm_id, *size)


@real
async def test_restore_is_fast(drv):
    # Each VM answers in less than one second. The median is under 500 ms.
    # The first restore warms the page cache, so it does not count.
    await start(drv)
    times = []
    for _ in range(7):
        t = time.perf_counter()
        vm_id, _ = await start(drv)
        times.append((time.perf_counter() - t) * 1000)
        await drv.stop(vm_id)                                # free the disk before the next VM
    assert max(times) < 1000, times
    assert statistics.median(times) < 500, times


@real
async def test_restore_reports_phases(drv):
    # A restore reports its phases. A cold boot does not have a phase named restore.
    _, phases = await start(drv)
    assert {"queue", "copy_disk", "spawn", "socket", "restore", "guest_ready"} <= phases.keys()
    _, cold = await start(drv, size=(1, 256))
    assert "restore" not in cold and "instance_start" in cold


@real
async def test_restored_vms_are_isolated(drv):
    # A file written in one VM does not appear in another VM. The base disk does not change.
    (a, _), (b, _) = await start(drv), await start(drv)
    await drv.exec(a, "echo secret > /root/only-in-a && sync")
    assert (await drv.exec(a, "cat /root/only-in-a"))["stdout"] == "secret\n"
    assert (await drv.exec(b, "test -e /root/only-in-a"))["exit_code"] == 1
    fresh, _ = await start(drv)
    assert (await drv.exec(fresh, "test -e /root/only-in-a"))["exit_code"] == 1


@real
async def test_parallel_restores_all_work(drv):
    # Six restores start at the same time. Three run and the others wait. All six answer.
    # Each VM has a full disk copy, so a larger number can fill a small /tmp.
    results = await asyncio.gather(*[start(drv) for _ in range(6)])
    ids = [vm_id for vm_id, _ in results]
    outs = await asyncio.gather(*[drv.exec(i, "echo $$") for i in ids])
    assert all(o["exit_code"] == 0 for o in outs)
    assert len(await drv.alive_ids()) >= 6
    assert max(p["queue"] for _, p in results) > 0          # some restores did wait


@real
async def test_stop_removes_restored_vm(drv, built):
    # After stop, no file of the VM stays. The snapshot folder stays.
    vm_id, _ = await start(drv)
    await drv.stop(vm_id)
    await drv.stop(vm_id)                                    # a second stop is safe
    assert not [p for p in built.iterdir() if p.name.startswith(vm_id)]
    assert vm_id not in await drv.alive_ids()
    assert (next((built / "snapshots").iterdir()) / "ready").exists()


@real
async def test_snapshot_is_built_once(built):
    # A new driver reads the snapshot that exists. It does not build it again.
    folder = next((built / "snapshots").iterdir())
    before = (folder / "state").stat().st_mtime_ns
    d = snapshot_driver(built)
    await d.prepare()
    assert SIZE in d._snapshots
    assert (folder / "state").stat().st_mtime_ns == before


@real
async def test_unfinished_snapshot_is_built_again(tmp_path):
    # A folder without the ready marker is a build that did not finish. The driver builds it again.
    d = snapshot_driver(tmp_path / "work")
    await d.prepare()
    assert SIZE in d._snapshots, "the snapshot was not built. See the log for the reason."
    folder = next((tmp_path / "work" / "snapshots").iterdir())
    (folder / "ready").unlink()
    d2 = snapshot_driver(tmp_path / "work")
    await d2.prepare()
    assert SIZE in d2._snapshots and (folder / "ready").exists()
    vm_id = uuid.uuid4().hex[:12]
    try:
        await d2.boot(vm_id, *SIZE)
        assert (await d2.exec(vm_id, "true"))["exit_code"] == 0
    finally:
        await d2.stop(vm_id)
