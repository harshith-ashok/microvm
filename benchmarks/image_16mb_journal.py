"""16 MB image with the ext4 journal: does a smaller disk copy faster?  Run: uv run python benchmarks/image_16mb_journal.py"""
from common import IMAGES, Experiment, build_image, run

if __name__ == "__main__":
    raise SystemExit(run(Experiment(
        name="image_16mb_journal",
        label="16 MB image, journal",
        hypothesis="A 16 MB file copies faster than 64 MB, so copy_disk should drop. guest_ready should not change.",
        prepare=lambda: build_image(
            IMAGES / "min16-journal.ext4", 16, journal=True),
    )))
