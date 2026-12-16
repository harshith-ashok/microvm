"""Control: 64 MB image, base boot args. Run it first and last to see the noise.  Run: uv run python benchmarks/control.py"""
from common import Experiment, run

if __name__ == "__main__":
    raise SystemExit(run(Experiment(
        name="control",
        label="control: 64 MB image, base args",
        hypothesis="none. Measures the noise: two identical runs should agree within about 100 ms.",
    )))
