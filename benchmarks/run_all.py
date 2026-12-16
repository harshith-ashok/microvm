"""Runs every experiment file in order, control first and last.  Run: uv run python benchmarks/run_all.py [--n 10] [--only mem_128 trust_cpu]"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
ORDER = [
    "control",
    "image_16mb_journal",
    "image_16mb_no_journal",
    "mitigations_off",
    "trust_cpu",
    "mitigations_and_trust_cpu",
    "mem_128",
    "control_again",
]

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=10, help="measured boots per experiment")
    ap.add_argument("--warmup", type=int, default=2)
    ap.add_argument("--only", nargs="+", choices=ORDER, help="run just these, in the order given")
    args = ap.parse_args()

    names = args.only or ORDER
    results = []
    for name in names:
        print(f"\n=== {name} ===", flush=True)
        t0 = time.time()
        code = subprocess.run(
            [sys.executable, str(HERE / f"{name}.py"), "--n", str(args.n), "--warmup", str(args.warmup)],
            cwd=HERE.parent,
        ).returncode
        results.append((name, code, time.time() - t0))

    print("\n=== done ===")
    for name, code, secs in results:
        print(f"{'ok  ' if code == 0 else 'FAIL'} {name:<28} {secs:6.1f} s")
    print("table: logs/benchmarks/summary.md")
    sys.exit(1 if any(code for _, code, _ in results) else 0)
