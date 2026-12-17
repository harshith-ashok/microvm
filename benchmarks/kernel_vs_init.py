"""Splits guest_ready into kernel, init and the rest, using uptime stamps printed by /init.  Run: uv run python benchmarks/kernel_vs_init.py"""
import argparse
import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

from common import BASE_ARGS, IMAGES, LOGS, MIN_ROOTFS_DIR, READY_MARKER, ROOT, med, require_env

sys.path.insert(0, str(ROOT))
from firecracker_driver import FirecrackerDriver  # noqa: E402

LABEL = "kernel vs init: uptime stamps from /init"
HYPOTHESIS = ("guest_ready is kernel boot + /init + time outside the guest clock. The stamps show which of the "
              "three is large, which decides whether an initramfs or a smaller kernel is worth trying.")

# Same as the normal /init, plus three reads of /proc/uptime. `read` is a shell builtin, so no
# extra programs are needed. The stamps are printed BEFORE the ready marker.
INIT = """#!/bin/sh
mount -t proc proc /proc
read t_start _ < /proc/uptime
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev 2>/dev/null
read t_mounts _ < /proc/uptime
exec </dev/console >/dev/console 2>&1
read t_ready _ < /proc/uptime
echo "init-times start=$t_start mounts=$t_mounts ready=$t_ready"
echo "microvm-ready"
while true; do sleep 1000; done
"""

STAMPS = re.compile(r"init-times start=([\d.]+) mounts=([\d.]+) ready=([\d.]+)")


def parse_stamps(console: str) -> tuple[float, float, float] | None:
    """Uptime stamps in milliseconds: (at init start, after mounts, just before ready)."""
    m = STAMPS.search(console.replace("\r", ""))
    return tuple(float(x) * 1000 for x in m.groups()) if m else None


def build_stamped_image(path: Path) -> Path:
    """The usual minimal image, with the stamped /init in place of the plain one."""
    if not MIN_ROOTFS_DIR.is_dir():
        sys.exit(f"{MIN_ROOTFS_DIR} not found: it is the folder holding busybox and /init")
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="kvi-root-", dir=path.parent))
    try:
        tree = staging / "root"
        shutil.copytree(MIN_ROOTFS_DIR, tree, symlinks=True)
        (tree / "init").write_text(INIT)
        (tree / "init").chmod(0o755)
        path.unlink(missing_ok=True)
        with open(path, "wb") as f:
            f.truncate(64 * 1024 * 1024)
        res = subprocess.run(["mkfs.ext4", "-F", "-q", "-E", "root_owner=0:0", "-d", str(tree), str(path)],
                             capture_output=True, text=True)
        if res.returncode != 0:
            sys.exit(f"mkfs.ext4 failed: {res.stderr.strip()}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return path


async def boot_once(driver: FirecrackerDriver, work: Path, mem_mib: int) -> tuple[dict, str]:
    vm_id = uuid.uuid4().hex[:12]
    try:
        phases = await driver.boot(vm_id, 1, mem_mib)
        await asyncio.sleep(0.05)                      # let the reader write the last chunk to the log
        log = work / f"{vm_id}.log"
        console = log.read_text(errors="replace") if log.exists() else ""
        return phases, console
    finally:
        await driver.stop(vm_id)
        (work / f"{vm_id}.log").unlink(missing_ok=True)   # keep_logs leaves it behind


async def main() -> int:
    ap = argparse.ArgumentParser(description=HYPOTHESIS)
    ap.add_argument("--n", type=int, default=10, help="measured boots (default 10)")
    ap.add_argument("--warmup", type=int, default=2, help="boots thrown away first (default 2)")
    ap.add_argument("--mem", type=int, default=256, help="guest memory in MiB (default 256)")
    ap.add_argument("--note", default="", help="free text added to the log and the table")
    args = ap.parse_args()

    shell = require_env()
    LOGS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = LOGS / f"kernel_vs_init-{stamp}.log"
    out = open(log_path, "w")

    def say(text: str = "") -> None:
        print(text)
        out.write(text + "\n")
        out.flush()

    image = build_stamped_image(IMAGES / "min-stamped.ext4")
    work = Path(os.environ.get("MICROVM_WORKDIR", "/tmp/microvm")) / f"kvi-{stamp}"
    work.mkdir(parents=True, exist_ok=True)
    driver = FirecrackerDriver(binary=shell["FIRECRACKER_BIN"], kernel=shell["MICROVM_KERNEL"],
                               rootfs=str(image), workdir=str(work), boot_args=BASE_ARGS,
                               ready_timeout=30.0, keep_logs=True, ready_marker=READY_MARKER)

    say("experiment : kernel_vs_init")
    say(f"label      : {LABEL}")
    say(f"hypothesis : {HYPOTHESIS}")
    say(f"started    : {datetime.now().isoformat(timespec='seconds')}")
    say(f"boot args  : {BASE_ARGS}")
    say(f"rootfs     : {image} (64 MB, /init prints /proc/uptime stamps)")
    say(f"vcpus/mem  : 1 / {args.mem} MiB")
    say(f"boots      : {args.warmup} warm-up + {args.n} measured")
    if args.note:
        say(f"note       : {args.note}")
    say("columns    : guest_ready | kernel -> init start | init start -> ready | outside the guest clock")
    say()

    rows = []
    failures = []
    try:
        for i in range(args.warmup + args.n):
            measured = i >= args.warmup
            kind = "measured" if measured else "warm-up"
            try:
                phases, console = await boot_once(driver, work, args.mem)
            except Exception as exc:
                say(f"boot {i + 1:>2} [{kind}] FAILED: {type(exc).__name__}: {exc}")
                if measured:
                    failures.append(str(exc))
                continue
            stamps = parse_stamps(console)
            if stamps is None:
                say(f"boot {i + 1:>2} [{kind}] no uptime stamps in the console, last output: {console[-200:]!r}")
                if measured:
                    failures.append("no stamps")
                continue
            t_start, t_mounts, t_ready = stamps
            guest = phases["guest_ready"]
            row = {"guest": guest, "kernel": t_start, "init": t_ready - t_start,
                   "mounts": t_mounts - t_start, "outside": guest - t_ready, "total": sum(phases.values())}
            say(f"boot {i + 1:>2} [{kind}] guest_ready {guest:7.1f} | kernel {row['kernel']:6.0f} | "
                f"init {row['init']:5.0f} (mounts {row['mounts']:4.0f}) | outside {row['outside']:6.1f}")
            if measured:
                rows.append(row)
            await asyncio.sleep(0.2)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    say()
    if not rows:
        say("no successful boots, nothing to summarise")
        out.close()
        return 1

    def column(key):
        return [r[key] for r in rows]

    guest_med = med(column("guest"))
    say(f"boots ok        : {len(rows)}/{args.n}")
    for key, text in (("guest", "guest_ready"), ("kernel", "kernel to init"), ("init", "init itself"),
                      ("mounts", "  of which mounts"), ("outside", "outside guest")):
        values = column(key)
        share = f"  ({med(values) / guest_med * 100:.0f}% of guest_ready)" if key != "guest" else ""
        say(f"{text:<16} med : {med(values)} ms   (min {min(values):.0f}, max {max(values):.0f}){share}")
    say("outside guest = guest_ready minus the guest's own clock at the end of init: time before the guest")
    say("clock starts, plus the serial console delivery to the service. The stamps have 10 ms resolution.")
    for f in failures:
        say(f"failure         : {f}")

    notes = [n for n in (args.note,
                         f"kernel {med(column('kernel'))}, init {med(column('init'))}, outside {med(column('outside'))}",
                         f"{len(failures)} failed" if failures else "") if n]
    summary = LOGS / "summary.md"
    if not summary.exists():
        summary.write_text("| experiment | boots ok | copy_disk | launch | guest_ready | guest min-max | total | notes | log |\n"
                           "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
    guest_all = column("guest")
    with summary.open("a") as f:
        f.write(f"| {LABEL} | {len(rows)}/{args.n} | - | - | {guest_med} | {min(guest_all):.0f}-{max(guest_all):.0f} | "
                f"{med(column('total'))} | {'; '.join(notes)} | {log_path.name} |\n")
    say(f"\nlog     : {log_path}")
    say(f"summary : {summary}")
    out.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))