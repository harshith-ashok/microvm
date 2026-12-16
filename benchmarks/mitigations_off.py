"""Boot argument mitigations=off.  Run: uv run python benchmarks/mitigations_off.py"""
from common import Experiment, run

if __name__ == "__main__":
    raise SystemExit(run(Experiment(
        name="mitigations_off",
        label="mitigations=off",
        hypothesis="CPU vulnerability mitigations add work at every kernel entry, so switching them off may shorten the kernel boot a little. Unknown gain.",
        extra_boot_args="mitigations=off",
    )))
