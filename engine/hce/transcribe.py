"""Speech-to-text with faster-whisper (SYSTRAN/faster-whisper), cached per asset.

Gameplay footage often has no speech, only music and effects; Whisper tends to invent text for
those ("Thanks for watching!"). Segments that look like that are dropped.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

HALLUCINATIONS = {
    "thanks for watching", "thank you for watching", "thank you.", "thank you", "subscribe",
    "please subscribe", "like and subscribe", "you", "bye.", "bye", "music", "[music]", "(music)",
}


@dataclass
class Word:
    start: float
    end: float
    text: str
    prob: float = 1.0


@dataclass
class Segment:
    start: float
    end: float
    text: str
    words: list[Word] = field(default_factory=list)


@dataclass
class Transcript:
    language: str
    duration: float
    segments: list[Segment] = field(default_factory=list)

    @property
    def words(self) -> list[Word]:
        return [w for s in self.segments for w in s.words]

    def text_between(self, start: float, end: float) -> str:
        return " ".join(w.text.strip() for w in self.words if w.start >= start and w.end <= end).strip()

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Transcript":
        segs = [
            Segment(s["start"], s["end"], s["text"], [Word(**w) for w in s.get("words", [])])
            for s in data.get("segments", [])
        ]
        return cls(language=data.get("language", ""), duration=data.get("duration", 0.0), segments=segs)

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Transcript":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))


_MODEL_LOCK = threading.Lock()
_MODELS: dict[tuple, object] = {}


def _model(size: str, device: str, compute_type: str):
    from faster_whisper import WhisperModel  # optional dependency

    key = (size, device, compute_type)
    with _MODEL_LOCK:
        if key not in _MODELS:
            log.info("loading faster-whisper model %s (%s/%s)", size, device, compute_type)
            _MODELS[key] = WhisperModel(size, device=device, compute_type=compute_type)
        return _MODELS[key]


def _looks_hallucinated(seg) -> bool:
    text = seg.text.strip().lower()
    if text in HALLUCINATIONS:
        return True
    no_speech = getattr(seg, "no_speech_prob", 0.0) or 0.0
    logprob = getattr(seg, "avg_logprob", 0.0) or 0.0
    return no_speech > 0.6 and logprob < -0.8


def transcribe(path: Path, model_size: str = "small", device: str = "auto",
               compute_type: str = "default", language: Optional[str] = None) -> Transcript:
    model = _model(model_size, device, compute_type)
    segments, info = model.transcribe(
        str(path), word_timestamps=True, vad_filter=True, beam_size=5, language=language,
        condition_on_previous_text=False,
    )
    out = Transcript(language=info.language, duration=float(info.duration))
    for seg in segments:
        if _looks_hallucinated(seg):
            continue
        words = [Word(float(w.start), float(w.end), w.word, float(w.probability)) for w in (seg.words or [])]
        out.segments.append(Segment(float(seg.start), float(seg.end), seg.text.strip(), words))
    return out


def load_or_transcribe(path: Path, cache: Path, settings) -> Optional[Transcript]:
    """Return the cached transcript, or transcribe now. None when transcription is off or unavailable."""
    if cache.exists():
        return Transcript.load(cache)
    if not settings.transcribe:
        return None
    try:
        t = transcribe(path, settings.whisper_model, settings.whisper_device,
                       settings.whisper_compute_type, settings.language)
    except ImportError:
        log.warning("faster-whisper is not installed; continuing without captions (pip install faster-whisper)")
        return None
    cache.parent.mkdir(parents=True, exist_ok=True)
    t.save(cache)
    return t


def to_scribe_json(t: Transcript) -> dict:
    """ElevenLabs Scribe-shaped JSON, the format browser-use/video-use reads from edit/transcripts/.

    Writing this file lets video-use cut from a local faster-whisper transcript instead of a paid
    Scribe call (video-use skips any source whose transcript already exists).
    """
    words: list[dict] = []
    prev_end: Optional[float] = None
    for w in t.words:
        if prev_end is not None and w.start > prev_end:
            words.append({"text": " ", "start": round(prev_end, 3), "end": round(w.start, 3),
                          "type": "spacing", "speaker_id": "speaker_0"})
        words.append({"text": w.text.strip(), "start": round(w.start, 3), "end": round(w.end, 3),
                      "type": "word", "speaker_id": "speaker_0", "logprob": 0.0})
        prev_end = w.end
    return {
        "language_code": t.language,
        "language_probability": 1.0,
        "text": " ".join(s.text for s in t.segments),
        "words": words,
    }


def _srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def to_srt(t: Transcript, start: float = 0.0, end: Optional[float] = None) -> str:
    """Plain SRT for a time window (offset so the window starts at 0). Uploaded as a caption track."""
    end = t.duration if end is None else end
    lines, n = [], 0
    for seg in t.segments:
        if seg.end <= start or seg.start >= end:
            continue
        n += 1
        a, b = max(seg.start, start) - start, min(seg.end, end) - start
        lines += [str(n), f"{_srt_time(a)} --> {_srt_time(b)}", seg.text, ""]
    return "\n".join(lines)
