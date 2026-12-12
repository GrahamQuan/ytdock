"""Run from a checkout with .venv/bin/python scripts/benchmark.py."""

from pathlib import Path
from shutil import which
from statistics import median
from tempfile import TemporaryDirectory
from timeit import repeat

from ytdock.core import filename
from ytdock.local_subtitles import preflight


def main():
    for length in (100, 10_000, 50_000):
        times = repeat(lambda: filename("界" * length, "id"), number=1, repeat=5)
        print(f"Filename ({length} characters), median {median(times):.6f} s")
    ffmpeg, ffprobe = which("ffmpeg"), which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise SystemExit("Subtitle benchmark requires ffmpeg and ffprobe on PATH")
    with TemporaryDirectory() as directory:
        root = Path(directory)
        # preflight reads the text only and assigns its own timestamps.
        (root / "captions.srt").write_text(
            "\n\n".join(
                f"{i}\n00:00:00,000 --> 00:00:01,000\nExample caption number {i}"
                for i in range(1, 121)
            )
        )
        info = {"choice": {"width": 1920, "height": 1080}}
        times = repeat(lambda: preflight(root, info, ffmpeg, ffprobe), number=1, repeat=3)
        print(f"Preflight (120 distinct cues, 1080p), median {median(times):.3f} s")


if __name__ == "__main__":
    main()
