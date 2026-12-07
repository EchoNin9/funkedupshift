"""Check a downloaded file is a real, non-empty MP4 (ffprobe if available, else magic bytes)."""
import shutil
import subprocess
from pathlib import Path

from .errors import JobError

MIN_BYTES = 1024


def has_mp4_magic(head):
    # ISO BMFF: 4-byte box size, then the 'ftyp' box type
    return len(head) >= 12 and head[4:8] == b"ftyp"


def validate_mp4(path, use_ffprobe=True):
    path = Path(path)
    if not path.exists():
        raise JobError(f"download missing: {path}")
    size = path.stat().st_size
    if size < MIN_BYTES:
        raise JobError(f"download is empty or truncated ({size} bytes): {path}")
    with open(path, "rb") as f:
        head = f.read(64)
    if not has_mp4_magic(head):
        raise JobError(f"download is not an MP4 (no ftyp box): {path}")
    ffprobe = shutil.which("ffprobe") if use_ffprobe else None
    if ffprobe:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60)
        if proc.returncode != 0 or "video" not in proc.stdout:
            raise JobError(f"ffprobe found no video stream in {path}")
    return size
