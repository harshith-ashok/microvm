"""Load test: many real microVMs at once, with faults. Slow. Run it on its own:

    source env.sh
    RUN_CHAOS=1 MICROVM_ROOTFS=~/agent.ext4 uv run pytest -m slow tests/test_load.py -s --basetemp=$HOME/pt

LOAD_VMS sets the number of VMs (default 100). Use 20 for a rehearsal.
The test starts the real service with snapshots and runs these phases:

  ramp        N clients create N VMs at once. The queue and the 503 answers are part of the test.
  liveness    every VM answers a command, and a file that each one writes stays in that VM
  probe       one VM at a time answers a command, then all VMs answer a second time at once.
              This only measures. It tells apart "slow because many VMs work at once" from "slow".
  flush       every VM flushes its disk at once. This only measures. It does not fail the test.
  duplicates  the same keys again, four at a time: no new VM. A key with another body is refused.
  kills       10% of the Firecracker processes are killed with kill -9
  churn       20% of the VMs are deleted, three callers each, while the same number are created
  crash       the service is killed with kill -9 in the middle of a wave of creates, then restarted
  again       N VMs again after the restart, then a normal shutdown with SIGTERM
  audit       the database file is read again with its own rules. The service is not involved.
"""
import json
import os
import random
import resource
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from load_helpers import FAILURE_KINDS, Fleet, audit, percentile
from test_chaos import ROOT, Service, _chaos_possible, _image_is_small, firecracker_processes, host_problems, in_thread, wait_until

N = int(os.environ.get("LOAD_VMS", "100"))

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not _chaos_possible(), reason="set RUN_CHAOS=1 and use a shell with /dev/kvm and env.sh"),
    pytest.mark.skipif(_chaos_possible() and not _image_is_small(),
                       reason="MICROVM_ROOTFS must be the agent image (about 128 MB), for example ~/agent.ext4"),
]

MIB = 1 << 20
ESTIMATE_MIB_PER_VM = 64        # a guess for memory and for disk. Set LOAD_FORCE=1 to run with less.


def available_memory_mib() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    return 0


def preflight(tmp_path: Path) -> None:
    # The test must not push the host into the out-of-memory killer or a full disk.
    # Both checks use a guess. LOAD_FORCE=1 skips them.
    assert 1 <= N <= 300, "LOAD_VMS must be between 1 and 300: the test reads the VM list in one page"
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 8192), hard))      # the service inherits it
    if os.environ.get("LOAD_FORCE") == "1":
        return
    need = (N + N // 5) * ESTIMATE_MIB_PER_VM + 512
    memory = available_memory_mib()
    if memory < need:
        pytest.skip(f"memory: {memory} MiB free, the test guesses {need} MiB. Use LOAD_VMS=20 or LOAD_FORCE=1")
    stat = os.statvfs(tmp_path)
    disk = stat.f_bavail * stat.f_frsize // MIB
    if disk < need:
        pytest.skip(f"disk: {disk} MiB free in {tmp_path}, the test guesses {need} MiB. "
                    "Use --basetemp=$HOME/pt, or LOAD_VMS=20, or LOAD_FORCE=1")


@pytest.fixture
def svc(tmp_path):
    preflight(tmp_path)
    extra = {"MICROVM_SNAPSHOT_SIZES": "1x128", "MICROVM_DISK": "cp"}
    for name in ("MICROVM_RESTORE_CONCURRENCY", "MICROVM_RESTORE_QUEUE"):
        if os.environ.get(name):
            extra[name] = os.environ[name]
    service = Service(tmp_path, max_live=N + 10, extra_env=extra)       # a little room: the capacity answer is part of the test
    yield service
    service.stop()
    for pid in firecracker_processes(service.work).values():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def all_vms(service: Service) -> list[dict]:
    status, data = service.call("GET", "/vms?limit=1000")
    assert status == 200 and data["next"] is None
    return data["vms"]


def ids_in_state(service: Service, state: str) -> list[str]:
    return sorted(vm["id"] for vm in all_vms(service) if vm["state"] == state)


def what_broke(service: Service) -> str:
    # The text for a failed assertion: the dashboard's own answer to "what broke".
    status, data = service.call("GET", "/events?to_state=failed&limit=10")
    lines = [f"{e['vm_id']} {e['kind']}: {(e['note'] or '')[:150]}" for e in data.get("events", [])]
    return "\n  ".join(["the first failures:"] + lines) if lines else "no failure events"


def dashboard(service: Service) -> dict:
    status, data = service.call("GET", "/dashboard/data")
    assert status == 200
    return data


def exec_everywhere(service: Service, ids: list[str], command) -> list[tuple[str, int, dict]]:
    def run(vm_id: str):
        status, out = service.call("POST", f"/vms/{vm_id}/exec", {"cmd": command(vm_id), "timeout": 30})
        return vm_id, status, out
    with ThreadPoolExecutor(max_workers=len(ids)) as pool:
        return list(pool.map(run, ids))


def test_load(svc):
    report: dict = {"vms": N, "phases": {}}
    phase = "start"
    started = time.monotonic()
    kills, churn, wave = max(1, N // 10), max(1, N // 5), max(2, N * 3 // 10)
    try:
        phase = "start"
        report["host"] = {"cpus": os.cpu_count(), "mem_available_mib": available_memory_mib(),
                          "load_average": [round(x, 2) for x in os.getloadavg()]}
        t = time.monotonic()
        svc.start()                                    # the first start builds the snapshot
        report["phases"]["start"] = round(time.monotonic() - t, 1)
        fleet = Fleet(svc.call)

        phase = "ramp"
        t = time.monotonic()
        fleet.create_many(N)
        ramp = time.monotonic() - t
        running = ids_in_state(svc, "running")
        assert len(running) == N, f"{len(running)} of {N} VMs are running. {what_broke(svc)}"
        assert host_problems(svc.work, svc.db) == []
        boot = dashboard(svc)["boot"]
        report["phases"]["ramp"] = {
            "seconds": round(ramp, 1), "vms_per_second": round(N / ramp, 2),
            "client_latency_p50": round(percentile(fleet.latency, 50), 2), "client_latency_p99": round(percentile(fleet.latency, 99), 2),
            "refused": dict(fleet.refused), "boot_ms_p50": boot["p50"], "boot_ms_p99": boot["p99"],
            "phase_p50_ms": {name: v["p50"] for name, v in boot["phases"].items()}}

        phase = "liveness"
        # No sync here. The file is written and read in the same VM. That is enough to show that disks are separate.
        results = exec_everywhere(svc, running, lambda i: f"echo {i} > /root/who && cat /root/who")
        wrong = [(i, s, o) for i, s, o in results if s != 200 or o.get("stdout") != i + "\n"]
        if wrong:
            # Ask the same VMs a trivial question. If they answer, the VM is alive and the command was slow.
            probe = {i: (s, o.get("exit_code"), o.get("timed_out")) for i, s, o in
                     exec_everywhere(svc, [i for i, _, _ in wrong], lambda i: "true")}
            pytest.fail(f"{len(wrong)} VMs gave a wrong answer or shared a disk: {wrong[:3]}\n"
                        f"the same VMs, asked to run `true`: {probe}")

        durations = [o["duration_ms"] for _, s, o in results if s == 200 and "duration_ms" in o]
        report["phases"]["liveness"] = {"p50_ms": round(percentile(durations, 50)), "p99_ms": round(percentile(durations, 99)),
                                        "max_ms": round(max(durations))}

        phase = "probe"
        # One VM at a time. If these are fast, the slowness above comes from many VMs working together.
        alone = [exec_everywhere(svc, [i], lambda _: "true")[0][2]["duration_ms"] for i in random.sample(running, min(5, N))]
        # All VMs again. If this round is fast, the first command in a restored VM is the slow one.
        second = [o["duration_ms"] for _, s, o in exec_everywhere(svc, running, lambda i: "true") if s == 200]
        report["phases"]["probe"] = {"one_at_a_time_ms": [round(d) for d in alone],
                                     "all_at_once_again": {"p50_ms": round(percentile(second, 50)), "max_ms": round(max(second))}}

        phase = "flush"
        # All VMs flush their disk at the same time. On a nested-virtualization host this can be slow.
        flushed = exec_everywhere(svc, running, lambda i: "sync")
        durations = [o["duration_ms"] for _, s, o in flushed if s == 200 and "duration_ms" in o]
        report["phases"]["flush"] = {
            "p50_ms": round(percentile(durations, 50)), "p99_ms": round(percentile(durations, 99)), "max_ms": round(max(durations)),
            "timed_out": sum(1 for _, _, o in flushed if o.get("timed_out")), "failed": sum(1 for _, s, o in flushed if s != 200 or o.get("exit_code") != 0)}

        phase = "duplicates"
        sample = random.sample(sorted(fleet.keys), min(30, N))
        def again(key):
            status, vm = svc.call("POST", "/vms", fleet.body, key)
            return key, status, vm
        with ThreadPoolExecutor(max_workers=40) as pool:
            replays = list(pool.map(again, sample * 4))
        bad = [(k, s, v.get("id")) for k, s, v in replays if s != 200 or v["id"] != fleet.keys[k]]
        assert not bad, f"a replay did not return the first VM: {bad[:3]}"
        assert len(all_vms(svc)) == N, "a replay created a VM"
        assert svc.call("POST", "/vms", {"vcpus": 1, "mem_mib": 256}, key=sample[0])[0] == 409

        phase = "kills"
        victims = random.sample(running, kills)
        processes = firecracker_processes(svc.work)
        for vm_id in victims:
            os.kill(processes[vm_id], signal.SIGKILL)
        wait_until(lambda: len(ids_in_state(svc, "failed")) == kills, 30, f"the reconciler fails the {kills} dead VMs")
        assert dashboard(svc)["failures"]["all_time"].get("process_died") == kills
        fleet.create_many(kills)                       # replacements
        assert len(ids_in_state(svc, "running")) == N, what_broke(svc)
        wait_until(lambda: host_problems(svc.work, svc.db) == [], 30, "the host matches the database")

        phase = "churn"
        doomed = random.sample(ids_in_state(svc, "running"), churn)
        def delete(vm_id):
            return svc.call("DELETE", f"/vms/{vm_id}")
        with ThreadPoolExecutor(max_workers=churn * 3 + 2) as pool:
            deletes = [pool.submit(delete, v) for v in doomed * 3]
            creates = pool.submit(fleet.create_many, churn)
            answers = [d.result() for d in deletes]
            creates.result()
        assert all(s == 200 and vm["state"] == "stopped" for s, vm in answers), answers[:3]
        assert len(ids_in_state(svc, "running")) == N, what_broke(svc)
        report["phases"]["churn"] = {"refused": dict(fleet.refused)}

        phase = "crash"
        before = ids_in_state(svc, "running")
        box = in_thread(lambda: fleet.create_many(wave))
        time.sleep(1.5)
        svc.kill()                                     # the service dies. Its microVMs keep running.
        box["thread"].join(180)
        assert "error" not in box, box.get("error")
        assert firecracker_processes(svc.work), "the microVMs should outlive the service"
        t = time.monotonic()
        svc.start()                                    # recovery kills what the dead service left
        report["phases"]["restart_seconds"] = round(time.monotonic() - t, 1)
        wait_until(lambda: not firecracker_processes(svc.work), 30, "the restart removed every microVM")
        wait_until(lambda: host_problems(svc.work, svc.db) == [], 30, "the host matches the database")
        assert ids_in_state(svc, "running") == []
        kinds = dashboard(svc)["failures"]["all_time"]
        assert set(kinds) <= FAILURE_KINDS, kinds
        assert kinds.get("process_died") == kills, kinds
        assert kinds.get("orphaned_by_restart", 0) >= len(before), kinds
        report["failures_by_kind"] = kinds
        report["unknown_outcomes_at_crash"] = len(fleet.unknown)

        phase = "again"
        fleet.create_many(N)
        running = ids_in_state(svc, "running")
        assert len(running) == N, f"{len(running)} of {N} after the restart. {what_broke(svc)}"
        results = exec_everywhere(svc, running, lambda i: "echo ok")
        assert all(s == 200 and o.get("stdout") == "ok\n" for _, s, o in results)
        report["charges"] = svc.call("GET", "/charges/summary")[1]
        metrics_status = svc.call("GET", "/dashboard/data")[0]
        assert metrics_status == 200

        phase = "shutdown"
        t = time.monotonic()
        svc.stop()                                     # SIGTERM: the service stops every VM
        report["phases"]["shutdown_seconds"] = round(time.monotonic() - t, 1)
        assert svc.proc.poll() is not None, "the service did not stop"
        assert firecracker_processes(svc.work) == {}, "microVMs remain after the shutdown"

        phase = "audit"
        problems = audit(svc.db, fleet.seen_running, svc.work)
        assert problems == [], "\n".join(problems[:20])
        report["audit"] = "clean"
    finally:
        report["failed_in_phase"] = None if report.get("audit") == "clean" else phase
        report["total_seconds"] = round(time.monotonic() - started, 1)
        folder = ROOT / "logs" / "load"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"load_{N}_{time.strftime('%Y%m%d_%H%M%S')}.json"
        path.write_text(json.dumps(report, indent=2))
        print(f"\nload test report ({path}):\n{json.dumps(report, indent=2)}")