"""Find the moments in raw gameplay worth posting.

Every half second of footage is scored on five signals:

* loudness relative to the rest of the recording (fights, cheers, explosions)
* sudden jumps in loudness (the moment something happens)
* scene-cut density from FFmpeg's scene detector (fast action, camera whips, teleports)
* excitement words and game keywords in the faster-whisper transcript ("no way", "legendary")
* creator markers: a sidecar ``<video>.markers.txt`` with lines like ``1:23 boss kill``

The best peaks become clips sized to the content pillar's length range, with the peak about 40%
of the way in so the payoff lands early.
"""

from __future__ import annotations

import math
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

from hce.media import FFMPEG
from hce.transcribe import Transcript

HOP = 0.5

EXCITEMENT = [
    "let's go", "lets go", "no way", "oh my god", "oh my gosh", "omg", "wow", "yes", "insane", "clutch",
    "gg", "noo", "oh no", "holy", "what", "run", "help", "watch this", "look at this", "bro", "crazy",
    "did you see", "unbelievable", "legendary", "we did it", "first try",
]

WEIGHTS = {"energy": 1.0, "jump": 0.8, "scenes": 1.0, "speech": 1.2, "markers": 3.0}


@dataclass
class Highlight:
    start: float
    end: float
    peak: float
    score: float
    reasons: list[str] = field(default_factory=list)
    text: str = ""

    @property
    def duration(self) -> float:
        return self.end - self.start


def audio_rms_db(path: Path, hop: float = HOP, sample_rate: int = 8000) -> np.ndarray:
    proc = subprocess.run(
        [FFMPEG, "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "-"],
        capture_output=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return np.zeros(0, dtype=np.float32)
    x = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    n = int(sample_rate * hop)
    frames = len(x) // n
    if frames == 0:
        return np.zeros(0, dtype=np.float32)
    x = x[: frames * n].reshape(frames, n)
    return 20 * np.log10(np.sqrt((x ** 2).mean(axis=1)) + 1e-6)


def scene_cuts(path: Path, threshold: float = 0.3) -> list[float]:
    proc = subprocess.run(
        [FFMPEG, "-hide_banner", "-nostats", "-i", str(path), "-an", "-vf",
         f"fps=10,scale=320:-2,select='gt(scene,{threshold})',showinfo", "-f", "null", "-"],
        capture_output=True, text=True, errors="replace",
    )
    return [float(m) for m in re.findall(r"pts_time:([0-9.]+)", proc.stderr)]


def speech_hits(transcript: Optional[Transcript], game_keywords: list[str]) -> list[tuple[float, str, float]]:
    """(time, phrase, weight) for excitement phrases and game keywords said in commentary."""
    if not transcript:
        return []
    words = transcript.words
    tokens = [re.sub(r"[^a-z0-9']", "", w.text.lower()) for w in words]
    phrases = [(p, 1.0) for p in EXCITEMENT] + [(k.lower(), 1.5) for k in game_keywords]
    hits = []
    for phrase, weight in phrases:
        parts = phrase.split()
        for i in range(len(tokens) - len(parts) + 1):
            if tokens[i : i + len(parts)] == parts:
                hits.append((words[i].start, phrase, weight))
    return hits


def load_markers(video: Path) -> list[tuple[float, str]]:
    """Creator markers from ``<stem>.markers.txt``: ``1:23 boss kill``, ``83.5``, ``0:01:02 clutch``."""
    sidecar = video.with_name(video.stem + ".markers.txt")
    if not sidecar.exists():
        return []
    out = []
    for line in sidecar.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        stamp, _, label = line.partition(" ")
        try:
            seconds = 0.0
            for part in stamp.split(":"):
                seconds = seconds * 60 + float(part)
        except ValueError:
            continue
        out.append((seconds, label.strip() or "marker"))
    return out


def _smooth(x: np.ndarray, width: int) -> np.ndarray:
    if width <= 1 or len(x) == 0:
        return x
    kernel = np.ones(width) / width
    return np.convolve(x, kernel, mode="same")


def _bump(n: int, hop: float, t: float, sigma: float, weight: float) -> np.ndarray:
    times = np.arange(n) * hop + hop / 2
    return weight * np.exp(-0.5 * ((times - t) / sigma) ** 2)


def score_timeline(duration: float, rms_db: np.ndarray, cuts: list[float],
                   hits: list[tuple[float, str, float]], markers: list[tuple[float, str]],
                   hop: float = HOP) -> dict[str, np.ndarray]:
    n = max(1, math.ceil(duration / hop))
    comps: dict[str, np.ndarray] = {}

    e = np.full(n, -90.0, dtype=np.float32)
    e[: min(n, len(rms_db))] = rms_db[:n]
    audible = e > -70
    if audible.sum() >= 4:
        med, std = np.median(e[audible]), np.std(e[audible]) + 1e-6
        z = (e - med) / std
        comps["energy"] = np.clip(_smooth(z, 3), 0, 3) / 3
        jump = np.diff(_smooth(e, 2), prepend=e[0])
        comps["jump"] = np.clip(jump / (np.std(jump) + 1e-6), 0, 3) / 3
    else:
        comps["energy"] = np.zeros(n)
        comps["jump"] = np.zeros(n)

    counts = np.zeros(n)
    for t in cuts:
        idx = int(t / hop)
        if 0 <= idx < n:
            counts[idx] += 1
    density = np.convolve(counts, np.ones(int(4 / hop)), mode="same")
    comps["scenes"] = density / density.max() if density.max() > 0 else density

    speech = np.zeros(n)
    for t, _, weight in hits:
        speech += _bump(n, hop, t, 1.0, weight)
    comps["speech"] = np.clip(speech, 0, 2)

    mark = np.zeros(n)
    for t, _ in markers:
        mark += _bump(n, hop, t, 1.5, 1.0)
    comps["markers"] = mark

    total = sum(WEIGHTS[k] * v for k, v in comps.items())
    comps["total"] = _smooth(total, 2)
    return comps


def _reasons(comps: dict[str, np.ndarray], idx: int, hits, markers, start: float, end: float) -> list[str]:
    reasons = []
    if comps["markers"][idx] > 0.3:
        labels = [label for t, label in markers if start <= t <= end]
        reasons.append("creator marker: " + ", ".join(labels[:3]))
    said = sorted({p for t, p, _ in hits if start <= t <= end})
    if said:
        reasons.append("commentary: " + ", ".join(f"'{p}'" for p in said[:4]))
    if comps["scenes"][idx] > 0.5:
        reasons.append("fast action (dense scene changes)")
    if comps["jump"][idx] > 0.4:
        reasons.append("sudden audio spike")
    if comps["energy"][idx] > 0.4:
        reasons.append("loudest stretch of the recording")
    return reasons or ["steady action"]


def select(comps: dict[str, np.ndarray], duration: float, count: int, min_len: float, max_len: float,
           target: Optional[float] = None, cuts: Optional[list[float]] = None, hits=(), markers=(),
           hop: float = HOP) -> list[Highlight]:
    if duration <= min_len + 0.5:
        return [Highlight(0.0, duration, duration / 2, 1.0, ["whole recording"])]
    total = comps["total"]
    chosen: list[Highlight] = []
    for idx in np.argsort(total)[::-1]:
        if len(chosen) >= count or total[idx] <= 0.05:
            break
        peak = float(idx * hop + hop / 2)
        if any(h.start - 1 <= peak <= h.end + 1 for h in chosen):
            continue
        thr = 0.35 * total[idx]
        lo = hi = int(idx)
        while lo > 0 and total[lo - 1] > thr:
            lo -= 1
        while hi < len(total) - 1 and total[hi + 1] > thr:
            hi += 1
        active = (hi - lo + 1) * hop
        length = target or min(max(active + 6.0, min_len), max_len)
        length = min(length, duration)
        start = min(max(peak - 0.4 * length, 0.0), duration - length)
        if cuts:  # enter on a clean cut when one is close
            near = [c for c in cuts if start - 1.0 <= c <= start + 1.0 and c < peak - 1.0]
            if near:
                start = min(near, key=lambda c: abs(c - start))
        end = min(start + length, duration)
        # never post the same seconds twice: trim against clips already chosen
        for h in chosen:
            if start < h.end and end > h.start:
                if peak >= h.end:
                    start = h.end
                elif peak <= h.start:
                    end = h.start
                else:
                    start = end  # the peak is inside another clip
        if end - start < 0.75 * min_len or not (start + 0.5 <= peak <= end - 0.5):
            continue
        chosen.append(Highlight(round(start, 2), round(end, 2), round(peak, 2), round(float(total[idx]), 3),
                                _reasons(comps, int(idx), hits, markers, start, end)))
    return chosen


def detect(path: Path, duration: float, transcript: Optional[Transcript], game_keywords: list[str],
           count: int, clip_seconds: tuple[float, float], target: Optional[float] = None) -> list[Highlight]:
    rms = audio_rms_db(path)
    cuts = scene_cuts(path)
    hits = speech_hits(transcript, game_keywords)
    markers = load_markers(path)
    comps = score_timeline(duration, rms, cuts, hits, markers)
    found = select(comps, duration, count, clip_seconds[0], clip_seconds[1], target, cuts, hits, markers)
    for h in found:
        if transcript:
            h.text = transcript.text_between(h.start, h.end)
    return found
