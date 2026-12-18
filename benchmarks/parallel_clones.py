"""Restores many VMs from one snapshot, each with its own disk and vsock socket.  Run: uv run python benchmarks/parallel_clones.py"""
import argparse
import asyncio
import hashlib
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from common import BASE_ARGS, LOGS, READY_MARKER, ROOT, med, require_env
from snapshot_restore import api, make_snapshot

sys.path.insert(0, str(ROOT))
from firecracker_driver import DriverError, FirecrackerDriver  # noqa: E402

LABEL = "parallel clones"
HYPOTHESIS = ("One snapshot can start many VMs at once if each gets its own disk file and vsock path. "
              "The test finds out how to give them those paths, whether the VMs stay isolated, and what a burst costs.")

# Two ways to give a clone its own disk. The first is in the Firecracker guide. The API definition does not list it.
STRATEGIES = ("drive_overrides_on_load", "patch_drive_after_load")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def remove_files(work: Path, name: str) -> None:
    for path in work.glob(f"{name}.*"):
        path.unlink(missing_ok=True)


async def kill(proc: asyncio.subprocess.Process | None) -> None:
    if proc is not None and proc.returncode is None:
        proc.kill()
        await proc.wait()


async def restore_clone(binary: str, work: Path, snap: Path, driver: FirecrackerDriver, name: str,
                        strategy: str, private_memory: bool = False) -> tuple[dict, asyncio.subprocess.Process]:
    """Start one clone with its own disk and vsock path. Returns its timings and its process.
    With private_memory, the clone also gets its own copy of the memory file (the time goes into copy_disk)."""
    sock, disk, vsock = work / f"{name}.sock", work / f"{name}.ext4", work / f"{name}.vsock"
    log = open(work / "restore.log", "ab")
    proc = None
    try:
        t0 = time.perf_counter()
        await asyncio.to_thread(shutil.copyfile, snap / "disk.ext4", disk)
        memory = snap / "mem"
        if private_memory:
            memory = work / f"{name}.mem"
            await asyncio.to_thread(shutil.copyfile, snap / "mem", memory)
        t1 = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(binary, "--api-sock", str(sock),
                                                    stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log)
        while not sock.exists():
            if proc.returncode is not None:
                raise RuntimeError(f"firecracker exited with code {proc.returncode}, see {log.name}")
            await asyncio.sleep(0.001)
        t2 = time.perf_counter()
        body = {"snapshot_path": str(snap / "state"),
                "mem_backend": {"backend_path": str(memory), "backend_type": "File"},
                "vsock_override": {"uds_path": str(vsock)}, "resume_vm": True}
        if strategy == "drive_overrides_on_load":
            body["drive_overrides"] = [{"drive_id": "rootfs", "path_on_host": str(disk)}]
            await api(sock, "PUT", "/snapshot/load", body)
        else:
            body["resume_vm"] = False        # the VM stays paused until the disk is swapped
            await api(sock, "PUT", "/snapshot/load", body)
            await api(sock, "PATCH", "/drives/rootfs", {"drive_id": "rootfs", "path_on_host": str(disk)})
            await api(sock, "PATCH", "/vm", {"state": "Resumed"})
        t3 = time.perf_counter()
        deadline = time.monotonic() + 15
        while True:
            try:
                result = await driver.exec(name, "echo ok", 5.0)
                break
            except DriverError:
                if time.monotonic() > deadline:
                    raise
                await asyncio.sleep(0.002)
        t4 = time.perf_counter()
        if result["stdout"] != "ok\n":
            raise RuntimeError(f"clone {name} answered {result!r}")
        return {"copy_disk": (t1 - t0) * 1000, "launch": (t2 - t1) * 1000, "load": (t3 - t2) * 1000,
                "first_exec": (t4 - t3) * 1000, "total": (t4 - t0) * 1000}, proc
    except BaseException:
        await kill(proc)
        remove_files(work, name)
        raise
    finally:
        log.close()


async def drop_clones(work: Path, clones: dict[str, asyncio.subprocess.Process]) -> None:
    for name, proc in clones.items():
        await kill(proc)
        remove_files(work, name)
    clones.clear()


async def find_strategy(binary, work, snap, driver, say) -> str | None:
    """Try each way to give a clone its own disk. Return the first that works."""
    # The path that the snapshot remembers. The second way needs a file there every time a clone loads.
    # It is a link to the shared base disk. main() removes it at the end.
    (work / "base.ext4").unlink(missing_ok=True)
    os.link(snap / "disk.ext4", work / "base.ext4")
    for strategy in STRATEGIES:
        clones: dict = {}
        try:
            row, proc = await restore_clone(binary, work, snap, driver, "probe", strategy)
            clones["probe"] = proc
            say(f"strategy {strategy}: works ({row['total']:.0f} ms)")
            return strategy
        except Exception as exc:
            say(f"strategy {strategy}: failed: {type(exc).__name__}: {exc}")
        finally:
            await drop_clones(work, clones)
    return None


async def check_isolation(binary, work, snap, driver, strategy, say) -> bool:
    """Two clones from one snapshot. A file written in one must not appear in the other, nor in the base disk."""
    before = await asyncio.to_thread(sha256, snap / "disk.ext4")
    clones: dict = {}
    try:
        for name in ("a", "b"):
            _, clones[name] = await restore_clone(binary, work, snap, driver, name, strategy)
        written = await driver.exec("a", "echo from-a > marker && sync && cat marker", 5.0)
        in_b = await driver.exec("b", "cat marker 2>&1; echo rc=$?", 5.0)
        still_in_a = await driver.exec("a", "cat marker", 5.0)
        after = await asyncio.to_thread(sha256, snap / "disk.ext4")
    finally:
        await drop_clones(work, clones)
    checks = {"clone a can write and read its file": written["stdout"] == "from-a\n" and still_in_a["stdout"] == "from-a\n",
              "clone b does not see the file": "from-a" not in in_b["stdout"] and "rc=0" not in in_b["stdout"],
              "the shared base disk did not change": before == after}
    for text, ok in checks.items():
        say(f"isolation: {'PASS' if ok else 'FAIL'}  {text}")
    return all(checks.values())


async def burst(binary, work, snap, driver, strategy, count: int, private_memory: bool = False) -> dict:
    """Restore `count` clones at the same moment. Returns the wall time and the time of each clone."""
    clones: dict = {}
    names = [f"c{i}" for i in range(count)]
    t0 = time.perf_counter()
    results = await asyncio.gather(*(restore_clone(binary, work, snap, driver, n, strategy, private_memory) for n in names),
                                   return_exceptions=True)
    wall = (time.perf_counter() - t0) * 1000
    rows, errors = [], []
    for name, result in zip(names, results):
        if isinstance(result, BaseException):
            errors.append(f"{name}: {type(result).__name__}: {result}")
        else:
            rows.append(result[0])
            clones[name] = result[1]
    await drop_clones(work, clones)
    return {"wall": wall, "rows": rows, "errors": errors}


async def main() -> int:
    ap = argparse.ArgumentParser(description=HYPOTHESIS)
    ap.add_argument("--sizes", default="1,4,8,16", help="how many clones start at once, one burst per number")
    ap.add_argument("--mem", type=int, default=128, help="guest memory in MiB (default 128)")
    ap.add_argument("--private-memory", action="store_true",
                    help="give each clone its own copy of the memory file, to test if the shared file slows parallel restores")
    ap.add_argument("--note", default="", help="free text added to the log and the table")
    args = ap.parse_args()
    sizes = [int(x) for x in args.sizes.split(",")]

    shell = require_env()
    rootfs = os.environ.get("MICROVM_ROOTFS")
    if not rootfs or not Path(rootfs).exists():
        sys.exit("MICROVM_ROOTFS must be the agent image (for example ~/agent.ext4)")
    LOGS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = LOGS / f"parallel_clones-{stamp}.log"
    out = open(log_path, "w")

    def say(text: str = "") -> None:
        print(text)
        out.write(text + "\n")
        out.flush()

    work = Path(os.environ.get("MICROVM_WORKDIR", "/tmp/microvm")) / f"clones-{stamp}"
    snap = work / "snapshot"
    snap.mkdir(parents=True, exist_ok=True)
    driver = FirecrackerDriver(binary=shell["FIRECRACKER_BIN"], kernel=shell["MICROVM_KERNEL"], rootfs=rootfs,
                               workdir=str(work), boot_args=BASE_ARGS, ready_timeout=30.0,
                               ready_marker=READY_MARKER, vsock=True)
    binary = shell["FIRECRACKER_BIN"]

    say("experiment : parallel_clones")
    say(f"label      : {LABEL}")
    say(f"hypothesis : {HYPOTHESIS}")
    say(f"started    : {datetime.now().isoformat(timespec='seconds')}")
    say(f"firecracker: {binary}")
    say(f"rootfs     : {rootfs} ({Path(rootfs).stat().st_size // (1024 * 1024)} MB)")
    say(f"vcpus/mem  : 1 / {args.mem} MiB, burst sizes {sizes}, cpus on this machine: {os.cpu_count()}")
    say(f"memory file: {'a private copy for each clone' if args.private_memory else 'one file shared by all clones'}")
    if args.note:
        say(f"note       : {args.note}")
    say()

    status = 1
    summary_rows = []
    try:
        await make_snapshot(driver, work, snap, args.mem)
        strategy = await find_strategy(binary, work, snap, driver, say)
        if strategy is None:
            say("no way to give a clone its own disk worked. See the failures above and /restore.log in the work folder.")
            return 1
        say(f"using      : {strategy}")
        say()
        if not await check_isolation(binary, work, snap, driver, strategy, say):
            say("isolation failed, so the burst numbers would mean nothing. Stopping.")
            return 1
        say()
        for count in sizes:
            result = await burst(binary, work, snap, driver, strategy, count, args.private_memory)
            rows = result["rows"]
            say(f"burst of {count:>3}: ok {len(rows)}/{count} | wall {result['wall']:7.0f} ms"
                + (f" | per clone median {med([r['total'] for r in rows])} max {max(r['total'] for r in rows):.0f} ms" if rows else ""))
            for error in result["errors"]:
                say(f"    failure: {error}")
            if rows:
                summary_rows.append((count, result["wall"], rows, len(result["errors"])))
            await asyncio.sleep(0.5)
        status = 0
    finally:
        await drop_clones(work, {})
        await driver.stop("base")
        shutil.rmtree(work, ignore_errors=True)

    summary = LOGS / "summary.md"
    if not summary.exists():
        summary.write_text("| experiment | boots ok | copy_disk | launch | guest_ready | guest min-max | total | notes | log |\n"
                           "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
    with summary.open("a") as f:
        for count, wall, rows, failed in summary_rows:
            ready = [r["load"] + r["first_exec"] for r in rows]
            f.write(f"| {LABEL}: burst of {count} | {len(rows)}/{count} | {med([r['copy_disk'] for r in rows])} | "
                    f"{med([r['launch'] for r in rows])} | {med(ready)} | {min(ready):.0f}-{max(ready):.0f} | "
                    f"{med([r['total'] for r in rows])} | wall {wall:.0f} ms; {strategy}; {'private memory file' if args.private_memory else 'shared memory file'}{'; ' + args.note if args.note else ''} | {log_path.name} |\n")
    say(f"\nlog     : {log_path}")
    say(f"summary : {summary}")
    out.close()
    return status


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))