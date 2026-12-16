"""128 MiB of guest memory instead of 256.  Run: uv run python benchmarks/mem_128.py"""
from common import Experiment, run

if __name__ == "__main__":
    raise SystemExit(run(Experiment(
        name="mem_128",
        label="mem 128 MiB",
        hypothesis="Less guest memory means less to set up at boot, so a small gain is possible. Unknown on this setup.",
        mem_mib=128,
    )))
