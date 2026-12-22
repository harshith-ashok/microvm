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
from idle_cpu import host_idle_ticks, make_driver

sys.path.insert(0, str(ROOT))

HYPOTHESIS = ("The 100-VM load test started 60 VMs and timed out the other 40. Either each restored VM keeps about 50 MiB of private memory, "
              "so the host runs out of RAM near 60 VMs and swaps, or restores get slower as more VMs run. "
              "This script adds VMs ten at a time and shows which one it is.")

MIB = 1024


def meminfo() -> dict[str, int]:
    out = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        out[key] = int(value.split()[0]) // MIB            # MiB
    return out


def swapped_pages() -> int:
    """Pages written to swap since the host started."""
    for line in Path("/proc/vmstat").read_text().splitlines():
        if line.startswith("pswpout "):
            return int(line.split()[1])
    return 0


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
    ap.add_argument("--timeout", type=float, default=40.0,
                    help="seconds one boot may take, queue included")
    args = ap.parse_args()

    work = Path(tempfile.mkdtemp(prefix="ramp-", dir=Path.home()))
    names: list[str] = []
    rows = [f"{'VMs':>4} {'batch s':>8} {'boot p50':>9} {'boot max':>9} {'avail MiB':>10} {'swap used':>10} {'swapped out':>12} "
            f"{'sum Pss':>8} {'Pss/VM':>7} {'dirty/VM':>9} {'host idle':>10}"]
    print(rows[0], flush=True)
    stopped = "reached --max"
    try:
        driver = make_driver(work, True, args.mem)
        await driver.prepare()
        if not driver.stats()["snapshot_sizes_ready"]:
            sys.exit(
                "the snapshot was not built. Is MICROVM_ROOTFS the agent image?")
        swapped_before = swapped_pages()
        while len(names) < args.max:
            fresh = [
                f"r{len(names) + i}" for i in range(min(args.step, args.max - len(names)))]
            started = time.monotonic()
            try:
                times = await batch(driver, fresh, args.mem, args.timeout)
            except Exception as exc:
                names += fresh
                stopped = f"a boot failed at {len(names)} VMs: {type(exc).__name__}: {exc}"
                break
            names += fresh
            seconds = time.monotonic() - started
            idle0, all0 = host_idle_ticks()
            # let the start-up work end, then look
            await asyncio.sleep(2.0)
            idle1, all1 = host_idle_ticks()
            mem = meminfo()
            pids = [
                driver._handles[n].proc.pid for n in names if n in driver._handles]
            usage = [private_mib(p) for p in pids]
            pss = sum(u[0] for u in usage)
            dirty = sum(u[1] for u in usage)
            row = (f"{len(names):>4} {seconds:>8.1f} {statistics.median(times):>9.1f} {max(times):>9.1f} {mem['MemAvailable']:>10} "
                   f"{mem['SwapTotal'] - mem['SwapFree']:>10} {(swapped_pages() - swapped_before) * 4 // MIB:>12} "
                   f"{pss:>8} {pss / len(pids):>7.0f} {dirty / len(pids):>9.0f} {100 * (idle1 - idle0) / max(1, all1 - all0):>9.0f}%")
            rows.append(row)
            print(row, flush=True)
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
                      "Memory and swap are in MiB. Pss is the share of memory that the Firecracker processes use. Boot times are in seconds.",
                      stopped, ""] + rows)
    print("\n" + text)
    LOGS.mkdir(parents=True, exist_ok=True)
    (LOGS /
     f"ramp_memory_{datetime.now():%Y%m%d_%H%M%S}.log").write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
