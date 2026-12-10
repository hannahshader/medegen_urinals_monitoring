"""Sample the last N seconds of a video at a given fps using ffmpeg.

No Python image library is required. ffprobe reads the duration; ffmpeg
extracts JPEG frames. The only external requirements are ffmpeg and ffprobe
on PATH.
"""
import subprocess
from pathlib import Path
from typing import NamedTuple


class SampleError(Exception):
    """Raised when ffprobe or ffmpeg exits non-zero, or duration is unavailable."""


class Frame(NamedTuple):
    index: int   # 0-based position within this sampling
    t_ms: int    # source timestamp in milliseconds (derived from start + index/fps)
    path: Path   # absolute path to the extracted JPEG in dest_dir


def _probe_duration(src: str) -> float:
    """Return video duration in seconds; raise SampleError on any failure.

    Tries format-level duration first (reliable for MP4), then stream-level
    as a fallback. Raises SampleError if neither is available or if ffprobe
    exits non-zero.
    """
    # Format-level duration — most reliable for container formats like MP4.
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        src,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise SampleError(f"ffprobe failed for {src!r}: {result.stderr.strip()}")

    text = result.stdout.strip()
    if text and text != "N/A":
        try:
            return float(text)
        except ValueError:
            pass

    # Stream-level fallback (some formats omit format duration).
    cmd2 = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        src,
    ]
    result2 = subprocess.run(cmd2, capture_output=True, text=True)
    if result2.returncode != 0:
        raise SampleError(f"ffprobe failed for {src!r}: {result2.stderr.strip()}")

    text2 = result2.stdout.strip()
    if text2 and text2 != "N/A":
        try:
            return float(text2)
        except ValueError:
            pass

    raise SampleError(f"could not read duration from {src!r}")


def sample_last_window(
    src: str,
    dest_dir,
    seconds: int = 30,
    fps: int = 5,
) -> list[Frame]:
    """Return Frame objects for the last *seconds* of *src* at *fps* fps.

    Fast-seeks to ``max(0, duration - seconds)``, drops any decoded frames
    whose PTS is before that point (handles keyframe-aligned seeks on
    non-all-intra sources), and extracts JPEGs into *dest_dir*.  Returns
    frames in ascending time order with index starting at 0.

    t_ms is derived from the computed start time and sampling rate; for
    uniform-fps sources this matches the source PTS exactly.

    Raises SampleError if ffprobe or ffmpeg exits non-zero, or if the
    duration field is missing.  An ffmpeg success that produces zero frames
    returns an empty list rather than raising — a zero-frame source is not
    itself a probe/extract failure.
    """
    dest_dir = Path(dest_dir)
    src_str = str(src)

    duration = _probe_duration(src_str)
    start = max(0.0, duration - seconds)

    output_pattern = str(dest_dir / "frame_%08d.jpg")

    # After -ss as an input option, ffmpeg resets PTS so that the seek
    # point is t=0 in the filtergraph.  -accurate_seek (the default) also
    # discards frames between the nearest keyframe and `start` before they
    # reach the filtergraph.  No explicit select filter is required: the
    # fps filter alone resamples to the target rate from t=0.
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{start:.6f}",
        "-i", src_str,
        "-vf", f"fps={fps}",
        "-vsync", "0",
        "-q:v", "2",
        output_pattern,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise SampleError(
            f"ffmpeg failed for {src_str!r}: {result.stderr[-2000:]}"
        )

    # Collect output files; they are named frame_00000001.jpg … (1-indexed).
    paths = sorted(dest_dir.glob("frame_????????.jpg"))

    frames = []
    for i, path in enumerate(paths):
        # Compute source timestamp from start and sampling rate.
        # For uniform-fps sources this equals the source PTS exactly.
        t_ms = int(round((start + i / fps) * 1000))
        frames.append(Frame(index=i, t_ms=t_ms, path=path))

    return frames
