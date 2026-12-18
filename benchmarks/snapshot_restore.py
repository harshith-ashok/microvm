"""Measures snapshot restore: from "start the restore" to "the agent answers over vsock".  Run: uv run python benchmarks/snapshot_restore.py"""
import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from common import BASE_ARGS, LOGS, READY_MARKER, ROOT, med, require_env

sys.path.insert(0, str(ROOT))
from firecracker_driver import DriverError, FirecrackerDriver  # noqa: E402

LABEL = "snapshot restore: agent image"
HYPOTHESIS = ("Restoring a snapshot of a booted VM skips the kernel boot (about 600 ms) and init. "
              "If restore takes under 500 ms until the agent answers, the Build goal is possible.")

PHASES = ("copy_disk", "launch", "load", "first_exec", "total")
EXTRAS = ("attempts", "first_call", "next_exec", "faults_first", "faults_next")      # where the first_exec time goes


async def api(sock: Path, method: str, path: str, body: dict, wait: float = 5.0) -> None:
    """One request to the Firecracker API. Retries while the socket is missing or not listening yet."""
    raw = json.dumps(body).encode()
    request = (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nAccept: application/json\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n").encode() + raw
    deadline = time.monotonic() + wait
    while True:
        try:
            reader, writer = await asyncio.open_unix_connection(str(sock))
            break
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.001)
    try:
        writer.write(request)
        await writer.drain()
        head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        status = int(head[0].split(" ", 2)[1])
        length = next((int(h.split(":", 1)[1]) for h in head[1:] if h.lower().startswith("content-length:")), 0)
        payload = await reader.readexactly(length) if length else b""
    finally:
        writer.close()
    if not 200 <= status < 300:
        raise RuntimeError(f"{method} {path} returned {status}: {payload.decode(errors='replace')}")


def page_faults(pid: int) -> int:
    """How many page faults the process has had so far (minor and major). Read from /proc."""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return int(fields[7]) + int(fields[9])          # minflt and majflt


def drop_caches() -> None:
    """Forget the page cache, so that the restore reads the memory and disk files from storage."""
    result = subprocess.run(["sudo", "-n", "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"], capture_output=True)
    if result.returncode != 0:
        sys.exit("--cold needs sudo without a password prompt. Run `sudo -v` first, then start the benchmark again.")


def clean(work: Path) -> None:
    """Remove what one microVM process leaves in the work folder."""
    for path in list(work.glob("base.sock")) + list(work.glob("base.ext4")) + list(work.glob("base.vsock*")):
        path.unlink(missing_ok=True)


async def make_snapshot(driver: FirecrackerDriver, work: Path, snap: Path, mem: int) -> dict:
    """Boot a VM the normal way, pause it and save its state, its memory and a copy of its disk."""
    t = time.perf_counter()
    phases = await driver.boot("base", 1, mem)
    result = await driver.exec("base", "echo ready", 5.0)
    if result["stdout"] != "ready\n":
        raise RuntimeError(f"the agent answered {result!r}")
    # The baseline: how long a command takes in a VM that booted normally.
    base_exec = [(await driver.exec("base", "true", 5.0))["duration_ms"] for _ in range(5)]
    await api(work / "base.sock", "PATCH", "/vm", {"state": "Paused"})
    t_pause = time.perf_counter()
    await api(work / "base.sock", "PUT", "/snapshot/create",
              {"snapshot_type": "Full", "snapshot_path": str(snap / "state"), "mem_file_path": str(snap / "mem")})
    create_ms = (time.perf_counter() - t_pause) * 1000
    shutil.copyfile(work / "base.ext4", snap / "disk.ext4")       # the disk is idle: the VM is paused
    await driver.stop("base")
    return {"cold_boot": phases, "cold_boot_total": sum(phases.values()), "create_ms": create_ms,
            "base_exec": base_exec,
            "setup_s": time.perf_counter() - t}


async def restore_once(binary: str, work: Path, snap: Path, driver: FirecrackerDriver, cold: bool) -> dict:
    """Restore the snapshot into a new Firecracker process. Returns the time of each phase in milliseconds."""
    sock = work / "base.sock"
    if cold:
        drop_caches()
    log = open(work / "restore.log", "ab")
    proc = None
    try:
        t0 = time.perf_counter()
        await asyncio.to_thread(shutil.copyfile, snap / "disk.ext4", work / "base.ext4")   # the path the snapshot remembers
        t1 = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(binary, "--api-sock", str(sock),
                                                    stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log)
        while not sock.exists():
            if proc.returncode is not None:
                raise RuntimeError(f"firecracker exited with code {proc.returncode}, see {log.name}")
            await asyncio.sleep(0.001)
        t2 = time.perf_counter()
        await api(sock, "PUT", "/snapshot/load",
                  {"snapshot_path": str(snap / "state"),
                   "mem_backend": {"backend_path": str(snap / "mem"), "backend_type": "File"},
                   "resume_vm": True})
        t3 = time.perf_counter()
        faults0 = page_faults(proc.pid)
        deadline = time.monotonic() + 10
        attempts = 0
        while True:                                               # the agent may need a moment after the resume
            attempts += 1
            try:
                result = await driver.exec("base", "echo ok", 5.0)
                break
            except DriverError:
                if time.monotonic() > deadline:
                    raise
                await asyncio.sleep(0.002)
        t4 = time.perf_counter()
        faults1 = page_faults(proc.pid)
        if result["stdout"] != "ok\n":
            raise RuntimeError(f"the restored VM answered {result!r}")
        # Three more commands right after the first. If they are fast, the first answer paid a one-time cost.
        later = [(await driver.exec("base", "true", 5.0))["duration_ms"] for _ in range(3)]
        faults2 = page_faults(proc.pid)
        return {"copy_disk": (t1 - t0) * 1000, "launch": (t2 - t1) * 1000, "load": (t3 - t2) * 1000,
                "first_exec": (t4 - t3) * 1000, "total": (t4 - t0) * 1000,
                "attempts": attempts, "first_call": result["duration_ms"], "next_exec": sum(later) / len(later),
                "faults_first": faults1 - faults0, "faults_next": (faults2 - faults1) / len(later)}
    finally:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        log.close()
        clean(work)


async def main() -> int:
    ap = argparse.ArgumentParser(description=HYPOTHESIS)
    ap.add_argument("--n", type=int, default=10, help="measured restores (default 10)")
    ap.add_argument("--warmup", type=int, default=2, help="restores thrown away first (default 2)")
    ap.add_argument("--mem", type=int, default=128, help="guest memory in MiB (default 128)")
    ap.add_argument("--cold", action="store_true", help="drop the page cache before each restore (needs sudo)")
    ap.add_argument("--note", default="", help="free text added to the log and the table")
    args = ap.parse_args()

    shell = require_env()
    rootfs = os.environ.get("MICROVM_ROOTFS")
    if not rootfs or not Path(rootfs).exists():
        sys.exit("MICROVM_ROOTFS must be the agent image (for example ~/agent.ext4)")
    LOGS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = LOGS / f"snapshot_restore-{stamp}.log"
    out = open(log_path, "w")

    def say(text: str = "") -> None:
        print(text)
        out.write(text + "\n")
        out.flush()

    work = Path(os.environ.get("MICROVM_WORKDIR", "/tmp/microvm")) / f"snap-{stamp}"
    snap = work / "snapshot"
    snap.mkdir(parents=True, exist_ok=True)
    driver = FirecrackerDriver(binary=shell["FIRECRACKER_BIN"], kernel=shell["MICROVM_KERNEL"], rootfs=rootfs,
                               workdir=str(work), boot_args=BASE_ARGS, ready_timeout=30.0,
                               ready_marker=READY_MARKER, vsock=True)

    say("experiment : snapshot_restore")
    say(f"label      : {LABEL}")
    say(f"hypothesis : {HYPOTHESIS}")
    say(f"started    : {datetime.now().isoformat(timespec='seconds')}")
    say(f"firecracker: {shell['FIRECRACKER_BIN']}")
    say(f"rootfs     : {rootfs} ({Path(rootfs).stat().st_size // (1024 * 1024)} MB)")
    say(f"vcpus/mem  : 1 / {args.mem} MiB")
    say(f"page cache : {'dropped before each restore (cold)' if args.cold else 'warm: the files were just written'}")
    say(f"restores   : {args.warmup} warm-up + {args.n} measured")
    if args.note:
        say(f"note       : {args.note}")
    say()

    rows, failures = [], []
    try:
        info = await make_snapshot(driver, work, snap, args.mem)
        say(f"cold boot for comparison (one boot): total {info['cold_boot_total']:.0f} ms, phases {info['cold_boot']}")
        say(f"command time in the booted VM, before the snapshot (5 commands): {[round(x, 1) for x in info['base_exec']]} ms")
        say(f"snapshot created in {info['create_ms']:.0f} ms. files: state {(snap / 'state').stat().st_size // 1024} KiB, "
            f"memory {(snap / 'mem').stat().st_size // (1024 * 1024)} MiB")
        say("columns    : copy_disk | launch (process to API socket) | load (snapshot/load) | first_exec | total || exec attempts | first call | next execs")
        say()
        for i in range(args.warmup + args.n):
            measured = i >= args.warmup
            kind = "measured" if measured else "warm-up"
            try:
                row = await restore_once(shell["FIRECRACKER_BIN"], work, snap, driver, args.cold)
            except Exception as exc:
                say(f"restore {i + 1:>2} [{kind}] FAILED: {type(exc).__name__}: {exc}")
                if measured:
                    failures.append(str(exc))
                continue
            say(f"restore {i + 1:>2} [{kind}] " + " | ".join(f"{p} {row[p]:6.1f}" for p in PHASES)
                + f" || attempts {row['attempts']} | first_call {row['first_call']:.1f} | next_exec {row['next_exec']:.1f}"
                + f" | faults first {row['faults_first']} next {row['faults_next']:.0f}")
            if measured:
                rows.append(row)
            await asyncio.sleep(0.2)
    except Exception as exc:
        say(f"setup FAILED: {type(exc).__name__}: {exc}")
        failures.append(str(exc))
    finally:
        await driver.stop("base")
        shutil.rmtree(work, ignore_errors=True)

    say()
    if not rows:
        say("no successful restores, nothing to summarise")
        out.close()
        return 1
    say(f"restores ok     : {len(rows)}/{args.n}")
    for phase in PHASES:
        values = [r[phase] for r in rows]
        say(f"{phase:<11} med : {med(values)} ms   (min {min(values):.0f}, max {max(values):.0f})")
    for name, text in (("attempts", "exec attempts"), ("first_call", "first call"), ("next_exec", "next 3 execs"),
                       ("faults_first", "faults first"), ("faults_next", "faults/next")):
        values = [r[name] for r in rows]
        say(f"{text:<11} med : {med(values)}   (min {min(values):.1f}, max {max(values):.1f})")
    first_faults = med([r["faults_first"] for r in rows])
    if first_faults:
        say(f"cost per page fault in the first call: about {med([r['first_call'] for r in rows]) * 1000 / first_faults:.0f} us")
    say("first_exec = attempts + the first call. A slow first call with few attempts means the guest answered late.")
    say("next execs are the average of three commands run right after. If they are fast, the first answer paid a one-time cost.")
    totals = [r["total"] for r in rows]
    say(f"under 500 ms    : {sum(t < 500 for t in totals)}/{len(totals)} restores")
    for f in failures:
        say(f"failure         : {f}")

    notes = [n for n in (args.note, "cold cache" if args.cold else "warm cache",
                         f"load {med([r['load'] for r in rows])}, first_exec {med([r['first_exec'] for r in rows])}",
                         f"{len(failures)} failed" if failures else "") if n]
    summary = LOGS / "summary.md"
    if not summary.exists():
        summary.write_text("| experiment | boots ok | copy_disk | launch | guest_ready | guest min-max | total | notes | log |\n"
                           "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
    ready = [r["load"] + r["first_exec"] for r in rows]
    with summary.open("a") as f:
        f.write(f"| {LABEL} | {len(rows)}/{args.n} | {med([r['copy_disk'] for r in rows])} | "
                f"{med([r['launch'] for r in rows])} | {med(ready)} | {min(ready):.0f}-{max(ready):.0f} | "
                f"{med(totals)} | {'; '.join(notes)} | {log_path.name} |\n")
    say(f"\nlog     : {log_path}")
    say(f"summary : {summary}")
    out.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))