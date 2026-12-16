"""Boot argument random.trust_cpu=on.  Run: uv run python benchmarks/trust_cpu.py"""
from common import Experiment, run

if __name__ == "__main__":
    raise SystemExit(run(Experiment(
        name="trust_cpu",
        label="random.trust_cpu=on",
        hypothesis="The kernel may wait to collect randomness at boot. Trusting the CPU random source can avoid that wait. Unknown gain.",
        extra_boot_args="random.trust_cpu=on",
    )))
