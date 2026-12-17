"""16 MB image without the ext4 journal: does it also mount faster?  Run: uv run python benchmarks/image_16mb_no_journal.py"""
from common import IMAGES, Experiment, build_image, run

if __name__ == "__main__":
    raise SystemExit(run(Experiment(
        name="image_16mb_no_journal",
        label="16 MB image, no journal",
        hypothesis="Same copy gain as image_16mb_journal, plus a faster mount, because there is no journal to initialise.",
        prepare=lambda: build_image(IMAGES / "min16-nojournal.ext4", 16, journal=False),
    )))