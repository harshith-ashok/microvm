"""Shared code for the experiment files: starts the service, boots VMs, writes logs/benchmarks/."""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs" / "benchmarks"
IMAGES = ROOT / "benchmarks" / "images"          # *.ext4 is already in .gitignore

# The baseline every experiment is compared against.
BASE_ARGS = "console=ttyS0 reboot=k panic=1 quiet loglevel=0 init=/init"
BASE_ROOTFS = Path(os.environ.get("BENCH_ROOTFS", Path.home() / "minimal.ext4"))
MIN_ROOTFS_DIR = Path(os.environ.get("MIN_ROOTFS_DIR", Path.home() / "rootfs-min"))
READY_MARKER = "microvm-ready"
PORT = int(os.environ.get("BENCH_PORT", "8100"))


@dataclass
class Experiment:
    name: str                                   # file-safe id, e.g. "02_mitigations_off"
    label: str                                  # short text for the summary table
    hypothesis: str                             # what you expect and why (written BEFORE running)
    extra_boot_args: str = ""                   # appended to BASE_ARGS
    mem_mib: int = 256
    vcpus: int = 1
    rootfs: Path | None = None                  # None = the baseline 64 MB image
    prepare: Callable[[], Path] | None = None   # builds an image and returns its path
    env: dict[str, str] = field(default_factory=dict)


# ---- helpers ---------------------------------------------------------------------------

def build_image(path: Path, size_mb: int, journal: bool) -> Path:
    """Build an ext4 image from MIN_ROOTFS_DIR without root (mkfs.ext4 -d)."""
    if not MIN_ROOTFS_DIR.is_dir():
        sys.exit(f"{MIN_ROOTFS_DIR} not found: it is the folder holding busybox and /init (see the README, section 15)")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with open(path, "wb") as f:
        f.truncate(size_mb * 1024 * 1024)
    cmd = ["mkfs.ext4", "-F", "-q"] + ([] if journal else ["-O", "^has_journal"]) + \
          ["-E", "root_owner=0:0", "-d", str(MIN_ROOTFS_DIR), str(path)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        sys.exit(f"mkfs.ext4 failed: {res.stderr.strip()}")
    return path


def call(method: str, url: str, body: dict | None = None, key: str | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("content-type", "application/json")
    if key:
        req.add_header("Idempotency-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def phases_of(vm: dict) -> dict | None:
    for entry in reversed(vm.get("history") or []):
        m = re.search(r"boot phases \(ms\): (\{.*\})", entry.get("note") or "")
        if m:
            return ast.literal_eval(m.group(1))
    return None


def med(values: list[float]) -> float:
    return round(statistics.median(values), 1)


def require_env() -> dict[str, str]:
    missing = [k for k in ("FIRECRACKER_BIN", "MICROVM_KERNEL") if not os.environ.get(k)]
    if missing:
        sys.exit(f"not set in this shell: {', '.join(missing)}. Run `source env.sh` first.")
    for k in ("FIRECRACKER_BIN", "MICROVM_KERNEL"):
        if not Path(os.environ[k]).exists():
            sys.exit(f"{k}={os.environ[k]} does not exist")
    return {k: os.environ[k] for k in ("FIRECRACKER_BIN", "MICROVM_KERNEL")}


def service_command() -> list[str]:
    override = os.environ.get("BENCH_SERVICE_CMD")          # only used to test this harness itself
    if override:
        return json.loads(override)
    return [sys.executable, "-m", "uvicorn", "main:app", "--port", str(PORT), "--log-level", "warning"]


class Service:
    """The service under test, started and stopped by the experiment."""

    def __init__(self, env: dict[str, str], log_path: Path) -> None:
        self.log = open(log_path, "w")
        self.proc = subprocess.Popen(service_command(), cwd=ROOT, env=env, stdout=self.log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        self.url = f"http://127.0.0.1:{PORT}"

    def wait_ready(self, seconds: float = 30) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                sys.exit(f"the service exited early (code {self.proc.returncode}); see {self.log.name}")
            try:
                if call("GET", f"{self.url}/stats")[0] == 200:
                    return
            except (urllib.error.URLError, ConnectionError, OSError):
                pass
            time.sleep(0.2)
        self.stop()
        sys.exit(f"the service did not answer within {seconds}s; see {self.log.name}")

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)          # graceful: the service stops its VMs
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.log.close()


# ---- the run ---------------------------------------------------------------------------

def run(exp: Experiment) -> int:
    ap = argparse.ArgumentParser(description=f"{exp.label}: {exp.hypothesis}")
    ap.add_argument("--n", type=int, default=10, help="measured boots (default 10)")
    ap.add_argument("--warmup", type=int, default=2, help="boots thrown away first (default 2)")
    ap.add_argument("--note", default="", help="free text added to the log and the table")
    args = ap.parse_args()

    shell = require_env()
    LOGS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = LOGS / f"{exp.name}-{stamp}.log"

    rootfs = exp.prepare() if exp.prepare else (exp.rootfs or BASE_ROOTFS)
    if not Path(rootfs).exists():
        sys.exit(f"rootfs {rootfs} does not exist (set BENCH_ROOTFS or build it first)")

    boot_args = (BASE_ARGS + " " + exp.extra_boot_args).strip()
    workdir = os.environ.get("MICROVM_WORKDIR", "/tmp/microvm")
    tmp = Path(tempfile.mkdtemp(prefix="bench-", dir=LOGS))
    env = dict(os.environ)
    env.update({
        **shell,
        "MICROVM_DRIVER": "firecracker",
        "MICROVM_ROOTFS": str(rootfs),
        "MICROVM_BOOT_ARGS": boot_args,
        "MICROVM_READY_MARKER": READY_MARKER,
        "MICROVM_READY_TIMEOUT": "30",
        "BOOT_TIMEOUT": "40",
        "MICROVM_WORKDIR": workdir,
        "MICROVM_KEEP_LOGS": "0",
        "MICROVM_DB": str(tmp / "bench.db"),       # a fresh database, so nothing old is counted
        "MAX_LIVE": "100",
        **exp.env,
    })

    out = open(log_path, "w")

    def say(text: str = "") -> None:
        print(text)
        out.write(text + "\n")
        out.flush()

    say(f"experiment : {exp.name}")
    say(f"label      : {exp.label}")
    say(f"hypothesis : {exp.hypothesis}")
    say(f"started    : {datetime.now().isoformat(timespec='seconds')}")
    say(f"boot args  : {boot_args}")
    say(f"rootfs     : {rootfs} ({Path(rootfs).stat().st_size // (1024 * 1024)} MB)")
    say(f"vcpus/mem  : {exp.vcpus} / {exp.mem_mib} MiB")
    say(f"boots      : {args.warmup} warm-up + {args.n} measured")
    if exp.env:
        say(f"extra env  : {exp.env}")
    if args.note:
        say(f"note       : {args.note}")
    say()

    before = set(p.name for p in Path(workdir).iterdir()) if Path(workdir).is_dir() else set()
    service = Service(env, LOGS / f"{exp.name}-{stamp}.service.log")
    rows: list[dict] = []
    failures: list[str] = []
    try:
        service.wait_ready()
        for i in range(args.warmup + args.n):
            measured = i >= args.warmup
            status, vm = call("POST", f"{service.url}/vms", {"vcpus": exp.vcpus, "mem_mib": exp.mem_mib},
                              key=uuid.uuid4().hex)
            vm_id = vm.get("id")
            phases = phases_of(vm) if status in (200, 201) else None
            kind = "measured" if measured else "warm-up"
            if phases is None:
                err = vm.get("error") or f"HTTP {status}"
                say(f"boot {i + 1:>2} [{kind}] FAILED: {err}")
                if measured:
                    failures.append(f"{vm_id}: {err}")
            else:
                say(f"boot {i + 1:>2} [{kind}] total {sum(phases.values()):7.1f} ms   {phases}")
                if measured:
                    rows.append(phases)
            if vm_id:
                call("DELETE", f"{service.url}/vms/{vm_id}")
            time.sleep(0.2)
    finally:
        service.stop()

    leaked = sorted(set(p.name for p in Path(workdir).iterdir()) - before) if Path(workdir).is_dir() else []
    shutil.rmtree(tmp, ignore_errors=True)

    say()
    if not rows:
        say("no successful boots, nothing to summarise")
        out.close()
        return 1

    copy = [r.get("copy_disk", 0) for r in rows]
    launch = [sum(r.get(k, 0) for k in ("spawn", "socket", "configure", "instance_start")) for r in rows]
    guest = [r["guest_ready"] for r in rows]
    total = [sum(r.values()) for r in rows]
    say(f"boots ok        : {len(rows)}/{args.n}")
    say(f"copy_disk   med : {med(copy)} ms   (min {min(copy):.0f}, max {max(copy):.0f})")
    say(f"launch      med : {med(launch)} ms   (min {min(launch):.0f}, max {max(launch):.0f})")
    say(f"guest_ready med : {med(guest)} ms   (min {min(guest):.0f}, max {max(guest):.0f})")
    say(f"total       med : {med(total)} ms   (min {min(total):.0f}, max {max(total):.0f})")
    say(f"left behind     : {leaked if leaked else 'nothing'}")
    for f in failures:
        say(f"failure         : {f}")

    notes = [n for n in (args.note, f"{len(failures)} failed" if failures else "",
                         f"LEAKED {leaked}" if leaked else "") if n]
    summary = LOGS / "summary.md"
    if not summary.exists():
        summary.write_text("| experiment | boots ok | copy_disk | launch | guest_ready | guest min-max | total | notes | log |\n"
                           "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
    with summary.open("a") as f:
        f.write(f"| {exp.label} | {len(rows)}/{args.n} | {med(copy)} | {med(launch)} | {med(guest)} | "
                f"{min(guest):.0f}-{max(guest):.0f} | {med(total)} | {'; '.join(notes)} | {log_path.name} |\n")
    say(f"\nlog     : {log_path}")
    say(f"summary : {summary}")
    out.close()
    return 0
