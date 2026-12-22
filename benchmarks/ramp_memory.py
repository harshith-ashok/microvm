"""Starts restored VMs in batches and measures the host after each batch: boot time, memory, swap, CPU.  Run: uv run python benchmarks/ramp_memory.py"""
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

from common import LOGS, ROOT
from idle_cpu import TICKS, make_driver, process_ticks

sys.path.insert(0, str(ROOT))

HYPOTHESIS = ("The 100-VM load test started 60 VMs and timed out the other 40. The first run of this script showed that memory is not the "
              "limit (about 4 MiB per VM) and that the host goes from 87% idle at 50 VMs to 37% at 60. "
              "Either a few VMs spin at full CPU, or every VM gets slower, or the kernel or the Mac takes the time. "
              "This script adds VMs in batches and shows the CPU of each VM and the split of the host CPU.")

MIB = 1024


def meminfo() -> dict[str, int]:
    out = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        out[key] = int(value.split()[0]) // MIB            # MiB
    return out


def host_cpu() -> list[int]:
    """The first line of /proc/stat: user, nice, system, idle, iowait, irq, softirq, steal, guest."""
    return [int(v) for v in Path("/proc/stat").read_text().splitlines()[0].split()[1:10]]


def split(before: list[int], after: list[int]) -> dict[str, int]:
    """Percent of the host CPU time by kind. `guest` is inside `user`, so it is not added again."""
    d = [b - a for a, b in zip(before, after)]
    total = max(1, sum(d[:8]))
    def pct(n): return round(100 * n / total)                                     # noqa: E731
    return {"user": pct(d[0] + d[1]), "sys": pct(d[2] + d[5] + d[6]), "idle": pct(d[3]), "iowait": pct(d[4]),
            "steal": pct(d[7]), "guest": pct(d[8])}


def private_mib(pid: int) -> tuple[int, int]:
    """(Pss, private dirty) of one process in MiB. Pss shares a page between the processes that map it."""
    pss = dirty = 0
    for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
        if line.startswith("Pss:"):
            pss = int(line.split()[1])
        elif line.startswith("Private_Dirty:"):
            dirty = int(line.split()[1])
    return pss // MIB, dirty // MIB


async def batch(driver, names: list[str], mem: int, timeout: float) -> list[float]:
    """Boot the VMs at once. Return the seconds each one needed. A failure raises."""
    async def one(name: str) -> float:
        started = time.monotonic()
        await asyncio.wait_for(driver.boot(name, 1, mem), timeout)
        return time.monotonic() - started
    return await asyncio.gather(*(one(n) for n in names))


async def main() -> int:
    ap = argparse.ArgumentParser(description=HYPOTHESIS)
    ap.add_argument("--max", type=int, default=100,
                    help="the most VMs to start")
    ap.add_argument("--step", type=int, default=10, help="VMs per batch")
    ap.add_argument("--mem", type=int, default=128, help="guest memory in MiB")
    ap.add_argument("--floor", type=int, default=500,
                    help="stop when the host has less available memory than this (MiB)")
    ap.add_argument("--window", type=float, default=3.0,
                    help="seconds to measure the CPU after each batch")
    ap.add_argument("--timeout", type=float, default=40.0,
                    help="seconds one boot may take, queue included")
    args = ap.parse_args()

    work = Path(tempfile.mkdtemp(prefix="ramp-", dir=Path.home()))
    names: list[str] = []
    rows = [f"{'VMs':>4} {'batch s':>8} {'boot p50':>9} {'boot max':>9} {'avail MiB':>10} {'swap used':>10} "
            f"{'Pss/VM':>7} | {'user':>4} {'sys':>4} {'idle':>4} {'iow':>4} {'steal':>5} {'guest':>5} | {'VM cpu p50':>10} {'p90':>5} {'max':>5} {'>50%':>5}"]
    print(rows[0], flush=True)
    stopped = "reached --max"
    try:
        driver = make_driver(work, True, args.mem)
        await driver.prepare()
        if not driver.stats()["snapshot_sizes_ready"]:
            sys.exit(
                "the snapshot was not built. Is MICROVM_ROOTFS the agent image?")
        while len(names) < args.max:
            fresh = [
                f"r{len(names) + i}" for i in range(min(args.step, args.max - len(names)))]
            started = time.monotonic()
            failed = None
            try:
                times = await batch(driver, fresh, args.mem, args.timeout)
            # still look at the host: this is the moment that matters
            except Exception as exc:
                failed, times = exc, [args.timeout]
            names += fresh
            seconds = time.monotonic() - started
            # let the start-up work end, then look
            await asyncio.sleep(2.0)
            pids = {
                n: driver._handles[n].proc.pid for n in names if n in driver._handles}
            ticks0 = {n: process_ticks(p)[0] for n, p in pids.items()}
            host0 = host_cpu()
            await asyncio.sleep(args.window)
            host1 = host_cpu()
            vm_cpu = sorted(
                100 * (process_ticks(p)[0] - ticks0[n]) / (args.window * TICKS) for n, p in pids.items())
            mem = meminfo()
            pss = sum(private_mib(p)[0] for p in pids.values())
            h = split(host0, host1)
            row = (f"{len(names):>4} {seconds:>8.1f} {statistics.median(times):>9.1f} {max(times):>9.1f} {mem['MemAvailable']:>10} "
                   f"{mem['SwapTotal'] - mem['SwapFree']:>10} {pss / len(pids):>7.0f} | {h['user']:>3}% {h['sys']:>3}% {h['idle']:>3}% {h['iowait']:>3}% "
                   f"{h['steal']:>4}% {h['guest']:>4}% | {statistics.median(vm_cpu):>9.0f}% {vm_cpu[int(len(vm_cpu) * 0.9)]:>4.0f}% "
                   f"{vm_cpu[-1]:>4.0f}% {sum(c > 50 for c in vm_cpu):>5}")
            rows.append(row)
            print(row, flush=True)
            if failed:
                stopped = f"a boot failed at {len(names)} VMs: {type(failed).__name__}: {failed}. That row shows the host after the failure."
                break
            if mem["MemAvailable"] < args.floor:
                stopped = f"stopped at {len(names)} VMs: only {mem['MemAvailable']} MiB available (--floor {args.floor})"
                break
    finally:
        for name in names:
            try:
                await driver.stop(name)
            except Exception:
                pass
        shutil.rmtree(work, ignore_errors=True)

    text = "\n".join([f"ramp of restored VMs, {args.mem} MiB each, {os.cpu_count()} host CPUs ({datetime.now():%Y-%m-%d %H:%M})",
                      "Memory and swap are in MiB. Pss/VM is the memory share of one Firecracker process. Boot times are in seconds.",
                      "Host columns: percent of all CPU time, by kind. VM cpu: percent of one core used by one Firecracker process. >50% counts the VMs that use over half a core.",
                      stopped, ""] + rows)
    print("\n" + text)
    LOGS.mkdir(parents=True, exist_ok=True)
    (LOGS /
     f"ramp_memory_{datetime.now():%Y%m%d_%H%M%S}.log").write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
