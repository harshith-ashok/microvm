"""Measures the host CPU that idle VMs use: restored, restored after one command, and cold booted.  Run: uv run python benchmarks/idle_cpu.py"""
import argparse
import asyncio
import os
import shutil
import statistics
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from common import BASE_ARGS, LOGS, READY_MARKER, ROOT, require_env

sys.path.insert(0, str(ROOT))
from firecracker_driver import FirecrackerDriver  # noqa: E402

HYPOTHESIS = ("An idle VM halts its vCPU and uses almost no host CPU. If a restored VM uses a full core while it does nothing, "
              "then 20 VMs on 6 cores slow each other down, and the load test numbers follow from that.")

TICKS = os.sysconf("SC_CLK_TCK")


def process_ticks(pid: int) -> tuple[int, int]:
    """(user + system ticks, guest ticks) of one process, all threads. The vCPU threads are in there."""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return int(fields[11]) + int(fields[12]), int(fields[40])        # utime + stime, guest_time (fields 14, 15, 43)


def host_idle_ticks() -> tuple[int, int]:
    """(idle ticks, all ticks) of the whole host."""
    values = [int(v) for v in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    return values[3] + values[4], sum(values)


async def sample(pids: dict[str, int], seconds: float) -> dict:
    before = {vm: process_ticks(pid) for vm, pid in pids.items()}
    idle0, all0 = host_idle_ticks()
    await asyncio.sleep(seconds)
    idle1, all1 = host_idle_ticks()
    percent = [100 * (process_ticks(pid)[0] - before[vm][0]) / (seconds * TICKS) for vm, pid in pids.items()]
    guest = [100 * (process_ticks(pid)[1] - before[vm][1]) / (seconds * TICKS) for vm, pid in pids.items()]
    return {"cpu_percent_each": [round(p) for p in percent], "median": round(statistics.median(percent)),
            "guest_percent_median": round(statistics.median(guest)), "host_idle_percent": round(100 * (idle1 - idle0) / max(1, all1 - all0))}


def make_driver(work: Path, snapshots: bool, mem: int) -> FirecrackerDriver:
    env = require_env()
    rootfs = os.environ.get("MICROVM_ROOTFS")
    if not rootfs or not Path(rootfs).exists():
        sys.exit("set MICROVM_ROOTFS to the agent image, for example ~/agent.ext4")
    return FirecrackerDriver(binary=env["FIRECRACKER_BIN"], kernel=env["MICROVM_KERNEL"], rootfs=rootfs, workdir=str(work),
                             boot_args=BASE_ARGS, ready_marker=READY_MARKER, ready_timeout=30.0, vsock=True, disk_strategy="cp",
                             snapshot_sizes=((1, mem),) if snapshots else ())


async def run_case(name: str, driver: FirecrackerDriver, count: int, mem: int, seconds: float, settle: float, command: bool) -> dict:
    ids = [f"{name}{i}" for i in range(count)]
    for vm in ids:
        await driver.boot(vm, 1, mem)
    try:
        if command:
            await asyncio.gather(*[driver.exec(vm, "true", 10.0) for vm in ids])
        await asyncio.sleep(settle)                                   # let the start-up work end first
        pids = {vm: driver._handles[vm].proc.pid for vm in ids}
        return await sample(pids, seconds)
    finally:
        for vm in ids:
            await driver.stop(vm)


async def main() -> int:
    ap = argparse.ArgumentParser(description=HYPOTHESIS)
    ap.add_argument("--vms", type=int, default=3, help="VMs per case. Keep it below the number of host CPUs, so none waits for a CPU.")
    ap.add_argument("--seconds", type=float, default=10.0, help="length of each measurement")
    ap.add_argument("--settle", type=float, default=3.0, help="wait before each measurement")
    ap.add_argument("--mem", type=int, default=128, help="guest memory in MiB")
    args = ap.parse_args()
    if args.vms >= (os.cpu_count() or 1):
        print(f"warning: {args.vms} VMs on {os.cpu_count()} CPUs. They will wait for each other and every number is lower than it should be.")

    work = Path(tempfile.mkdtemp(prefix="idle-", dir=Path.home()))      # short path, on the real disk
    results = {}
    try:
        restored = make_driver(work / "a", True, args.mem)
        await restored.prepare()
        if not restored.stats()["snapshot_sizes_ready"]:
            sys.exit("the snapshot was not built. Is MICROVM_ROOTFS the agent image?")
        cases = [("restored, idle", restored, False), ("restored, after one command", restored, True),
                 ("cold booted, idle (control)", make_driver(work / "b", False, args.mem), False)]
        for index, (label, driver, command) in enumerate(cases):
            print(f"measuring: {label} ...", flush=True)
            results[label] = await run_case(f"c{index}v", driver, args.vms, args.mem, args.seconds, args.settle, command)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    lines = [f"idle CPU of {args.vms} VMs, {args.mem} MiB, {args.seconds:.0f} s each, {os.cpu_count()} host CPUs ({datetime.now():%Y-%m-%d %H:%M})",
             "100% means one full core. The numbers are per VM.", ""]
    for label, r in results.items():
        lines.append(f"{label:32s} each {r['cpu_percent_each']}%  median {r['median']}%  (guest {r['guest_percent_median']}%)  host idle {r['host_idle_percent']}%")
    text = "\n".join(lines)
    print("\n" + text)
    LOGS.mkdir(parents=True, exist_ok=True)
    (LOGS / f"idle_cpu_{datetime.now():%Y%m%d_%H%M%S}.log").write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))