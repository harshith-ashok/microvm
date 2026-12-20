"""Runs the same command in N VMs at once, several rounds, for restored and cold booted VMs.  Run: uv run python benchmarks/exec_scaling.py"""
import argparse
import asyncio
import os
import shutil
import statistics
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from common import LOGS
from idle_cpu import make_driver

HYPOTHESIS = ("If a restored VM is slow only on its first command, round 1 is slow and the later rounds are fast, and cold booted VMs are fast. "
              "If many VMs working at once slow each other down, every round gets slower as N grows, for both kinds.")


async def boot_all(driver, ids: list[str], mem: int, limit: int) -> None:
    gate = asyncio.Semaphore(limit)                        # restores are limited by the driver. Cold boots are limited here.

    async def one(vm: str) -> None:
        async with gate:
            await driver.boot(vm, 1, mem)
    await asyncio.gather(*[one(vm) for vm in ids])


async def measure(driver, kind: str, count: int, mem: int, rounds: int, command: str) -> list[dict]:
    ids = [f"{kind[0]}{count}v{i}" for i in range(count)]
    try:
        await boot_all(driver, ids, mem, 3)
        await asyncio.sleep(2.0)                           # let the start-up work end first
        table = []
        for number in range(1, rounds + 1):
            results = await asyncio.gather(*[driver.exec(vm, command, 60.0) for vm in ids])
            times = [r["duration_ms"] for r in results]
            table.append({"round": number, "median": round(statistics.median(times)), "max": round(max(times)),
                          "ok": sum(1 for r in results if r["exit_code"] == 0)})
            await asyncio.sleep(1.0)
        return table
    finally:
        for vm in ids:
            await driver.stop(vm)


async def main() -> int:
    ap = argparse.ArgumentParser(description=HYPOTHESIS)
    ap.add_argument("--counts", default="1,3,6,12,20", help="how many VMs run the command at once, one series per number")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--mem", type=int, default=128)
    ap.add_argument("--command", default="echo hi > /root/x && cat /root/x")
    args = ap.parse_args()
    counts = [int(c) for c in args.counts.split(",")]

    work = Path(tempfile.mkdtemp(prefix="scale-", dir=Path.home()))       # short path, on the real disk
    series: dict[tuple[str, int], list[dict]] = {}
    try:
        restored = make_driver(work / "a", True, args.mem)
        await restored.prepare()
        if not restored.stats()["snapshot_sizes_ready"]:
            sys.exit("the snapshot was not built. Is MICROVM_ROOTFS the agent image?")
        cold = make_driver(work / "b", False, args.mem)
        for count in counts:
            for kind, driver in (("restored", restored), ("cold", cold)):
                print(f"measuring: {kind}, {count} VMs ...", flush=True)
                series[(kind, count)] = await measure(driver, kind, count, args.mem, args.rounds, args.command)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    lines = [f"the same command in N VMs at once ({args.command!r}), {args.mem} MiB, {os.cpu_count()} host CPUs ({datetime.now():%Y-%m-%d %H:%M})",
             "each cell: median / max time of one command in milliseconds", "",
             f"{'kind':9s} {'N':>3s}  " + "  ".join(f"{'round ' + str(n):>13s}" for n in range(1, args.rounds + 1))]
    for (kind, count), table in series.items():
        failed = sum(r["round"] for r in table if r["ok"] != count)
        lines.append(f"{kind:9s} {count:>3d}  " + "  ".join(f"{r['median']:>6d} /{r['max']:>5d}" for r in table) + ("  (some commands failed)" if failed else ""))
    text = "\n".join(lines)
    print("\n" + text)
    LOGS.mkdir(parents=True, exist_ok=True)
    (LOGS / f"exec_scaling_{datetime.now():%Y%m%d_%H%M%S}.log").write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))