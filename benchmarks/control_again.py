"""Control again at the end of the session, to show whether the machine drifted.  Run: uv run python benchmarks/control_again.py"""
from common import Experiment, run

if __name__ == "__main__":
    raise SystemExit(run(Experiment(
        name="control_again",
        label="control again: 64 MB image, base args",
        hypothesis="none. Repeats the control at the end of the session, to show whether the machine drifted.",
    )))
