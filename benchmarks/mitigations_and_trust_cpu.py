"""Both boot arguments together: mitigations=off and random.trust_cpu=on.  Run: uv run python benchmarks/mitigations_and_trust_cpu.py"""
from common import Experiment, run

if __name__ == "__main__":
    raise SystemExit(run(Experiment(
        name="mitigations_and_trust_cpu",
        label="mitigations=off + random.trust_cpu=on",
        hypothesis="If each argument helps a little alone, together they should help about the sum of the two.",
        extra_boot_args="mitigations=off random.trust_cpu=on",
    )))
