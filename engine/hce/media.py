"""Thin wrappers around ffprobe/ffmpeg."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

FFMPEG = os.environ.get("HCE_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("HCE_FFPROBE", "ffprobe")

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}


class FFmpegError(RuntimeError):
    pass


@dataclass
class MediaInfo:
    path: Path
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    has_video: bool


def require_ffmpeg() -> None:
    for tool in (FFMPEG, FFPROBE):
        if not shutil.which(tool):
            raise FFmpegError(f"{tool} not found on PATH. Install FFmpeg (https://ffmpeg.org/download.html).")


def run(cmd: Sequence[str], cwd: Optional[Path] = None, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        list(cmd), cwd=cwd, capture_output=True, text=True, timeout=timeout, errors="replace"
    )
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-25:])
        raise FFmpegError(f"command failed ({proc.returncode}): {' '.join(cmd[:6])} ...\n{tail}")
    return proc


def probe(path: Path | str) -> MediaInfo:
    path = Path(path)
    proc = run([FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    data = json.loads(proc.stdout)
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    duration = float(data.get("format", {}).get("duration") or (video or {}).get("duration") or 0)
    fps = 30.0
    if video and video.get("avg_frame_rate") not in (None, "0/0"):
        num, _, den = video["avg_frame_rate"].partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 30.0
    return MediaInfo(
        path=path,
        duration=duration,
        width=int((video or {}).get("width") or 0),
        height=int((video or {}).get("height") or 0),
        fps=fps,
        has_audio=audio is not None,
        has_video=video is not None,
    )


def fingerprint(path: Path | str, chunk: int = 8 * 1024 * 1024) -> str:
    """Cheap content fingerprint: size + first and last 8 MB. Stops a re-uploaded clip being posted twice."""
    path = Path(path)
    h = hashlib.sha1()
    size = path.stat().st_size
    h.update(str(size).encode())
    with path.open("rb") as fh:
        h.update(fh.read(chunk))
        if size > chunk:
            fh.seek(max(size - chunk, chunk))
            h.update(fh.read(chunk))
    return h.hexdigest()


def extract_frame(src: Path, at: float, out: Path, vf: Optional[str] = None) -> Path:
    cmd = [FFMPEG, "-y", "-v", "error", "-ss", f"{max(at, 0):.3f}", "-i", str(src), "-frames:v", "1"]
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-q:v", "2", str(out)]
    run(cmd)
    return out


def transcode_to_mp4(src: Path, out: Path) -> Path:
    run([
        FFMPEG, "-y", "-v", "error", "-i", str(src), "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out),
    ])
    return out
