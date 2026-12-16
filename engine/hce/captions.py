"""ASS subtitle overlays burned in by FFmpeg/libass: word captions, hook title, watermark, end-card text."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from hce.config import Brand, StyleProfile
from hce.transcribe import Word


@dataclass
class Placed:
    """A piece of source footage placed on the output timeline."""

    src_start: float
    duration: float
    out_start: float


def ass_color(hex_color: str, alpha: int = 0) -> str:
    h = hex_color.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_time(t: float) -> str:
    t = max(t, 0.0)
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02}:{s:02}.{cs:02}"


_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F900-\U0001F9FF\uFE0F\u200D\U0001F1E6-\U0001F1FF]"
)


def strip_emoji(text: str) -> str:
    """libass has no colour-emoji support; emoji stay in post captions but not in burned-in text."""
    return re.sub(r"\s{2,}", " ", _EMOJI.sub("", text)).strip()


def ass_escape(text: str) -> str:
    text = strip_emoji(text).replace("\\", "/").replace("{", "(").replace("}", ")")
    return re.sub(r"\s*\n\s*", r"\\N", text.strip())


def chunk_words(words: list[Word], max_words: int = 3, gap: float = 0.3, min_dur: float = 0.35) -> list[tuple[float, float, str]]:
    """Group words into short caption chunks; break on pauses and punctuation."""
    chunks: list[tuple[float, float, str]] = []
    cur: list[Word] = []

    def flush():
        if cur:
            chunks.append((cur[0].start, max(cur[-1].end, cur[0].start + min_dur),
                           " ".join(w.text.strip() for w in cur)))
            cur.clear()

    for w in words:
        if not w.text.strip():
            continue
        if cur and (w.start - cur[-1].end >= gap or len(cur) >= max_words):
            flush()
        cur.append(w)
        if re.search(r"[.!?,;:]$", w.text.strip()):
            flush()
    flush()
    # never let a chunk run into the next one
    fixed = []
    for i, (a, b, text) in enumerate(chunks):
        if i + 1 < len(chunks):
            b = min(b, chunks[i + 1][0])
        if b - a >= 0.12:
            fixed.append((a, b, text))
    return fixed


def place_words(words: list[Word], placed: list[Placed]) -> list[Word]:
    """Map source-time words onto the output timeline (a word can appear twice with a cold open)."""
    out = []
    for p in placed:
        for w in words:
            if w.start >= p.src_start and w.end <= p.src_start + p.duration:
                shift = p.out_start - p.src_start
                out.append(Word(w.start + shift, w.end + shift, w.text, w.prob))
    return sorted(out, key=lambda w: w.start)


def build_overlay(width: int, height: int, brand: Brand, style: StyleProfile, placed: list[Placed],
                  words: Optional[list[Word]], hook_text: str, cta_text: str, game_name: str,
                  end_start: float, end_duration: float, endcard_text: bool = True,
                  watermark: bool = True) -> str:
    unit = min(width, height) / 1080
    caption_size = round(74 * unit)
    hook_size = round(70 * unit)
    title_size = round(96 * unit)
    cta_size = round(62 * unit)
    mark_size = round(32 * unit)
    font = brand.font
    white = ass_color(brand.text_color)
    black = ass_color("#000000")
    primary = ass_color(brand.primary_color)
    accent = ass_color(brand.accent_color)
    margin_lr = round(70 * unit)
    caption_margin = round(height * (1 - style.caption_position))

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
        "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding",
        f"Style: Caption,{font},{caption_size},{white},{accent},{black},&H80000000,-1,0,0,0,100,100,0,0,1,"
        f"{round(6 * unit)},{round(2 * unit)},2,{margin_lr},{margin_lr},{caption_margin},1",
        f"Style: Hook,{font},{hook_size},{white},{white},{primary},{primary},-1,0,0,0,100,100,0,0,3,"
        f"{round(18 * unit)},0,8,{margin_lr},{margin_lr},{round(height * 0.11)},1",
        f"Style: Title,{font},{title_size},{white},{white},{black},&H80000000,-1,0,0,0,100,100,0,0,1,"
        f"{round(5 * unit)},{round(3 * unit)},5,{margin_lr},{margin_lr},0,1",
        f"Style: CTA,{font},{cta_size},{black},{black},{accent},{accent},-1,0,0,0,100,100,0,0,3,"
        f"{round(16 * unit)},0,5,{margin_lr},{margin_lr},0,1",
        f"Style: Mark,{font},{mark_size},{ass_color('#FFFFFF', 0x60)},{white},{ass_color('#000000', 0x90)},"
        f"&H00000000,-1,0,0,0,100,100,0,0,1,{round(2 * unit)},0,3,{round(40 * unit)},{round(40 * unit)},"
        f"{round(40 * unit)},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    def event(layer: int, a: float, b: float, style_name: str, text: str) -> None:
        if b - a > 0.05 and text:
            lines.append(f"Dialogue: {layer},{ass_time(a)},{ass_time(b)},{style_name},,0,0,0,,{text}")

    if words:
        for a, b, text in chunk_words(place_words(words, placed), style.caption_words_per_chunk):
            if a >= end_start:
                continue
            b = min(b, end_start)
            shown = text.upper() if style.caption_uppercase else text
            pop = r"{\fscx85\fscy85\t(0,90,\fscx100\fscy100)}"
            event(1, a, b, "Caption", pop + ass_escape(shown))

    if hook_text:
        pop = r"{\fad(120,250)\fscx70\fscy70\t(0,160,\fscx100\fscy100)}"
        event(2, 0.0, min(style.hook_seconds, end_start), "Hook", pop + ass_escape(hook_text))

    if endcard_text and end_duration > 0:
        cx = width // 2
        b = end_start + end_duration
        event(3, end_start, b, "Title",
              rf"{{\an5\pos({cx},{round(height * 0.40)})\fad(150,0)}}" + ass_escape(game_name.upper()))
        event(3, end_start + 0.15, b, "CTA",
              rf"{{\an5\pos({cx},{round(height * 0.53)})\fad(150,0)}}" + ass_escape(cta_text))
        event(3, end_start + 0.3, b, "Title",
              rf"{{\an5\pos({cx},{round(height * 0.62)})\fs{round(44 * unit)}\fad(150,0)}}" + ass_escape(brand.handle))

    if watermark and brand.handle:
        event(0, 0.0, end_start, "Mark", ass_escape(brand.handle))
    return "\n".join(lines) + "\n"


def build_thumbnail_overlay(width: int, height: int, brand: Brand, text: str) -> str:
    """Big two-tone text for a thumbnail still (shown at t=0)."""
    unit = min(width, height) / 1080
    size = round(118 * unit)
    accent = ass_color(brand.accent_color)
    return "\n".join([
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}", "WrapStyle: 0",
        "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
        "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding",
        f"Style: Thumb,{brand.font},{size},{accent},{accent},&H00000000,&H80000000,-1,0,0,0,100,100,0,-3,1,"
        f"{round(10 * unit)},{round(6 * unit)},5,{round(60 * unit)},{round(60 * unit)},0,1",
        "", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        f"Dialogue: 0,0:00:00.00,0:00:10.00,Thumb,,0,0,0,,{{\\an5\\pos({width // 2},{round(height * 0.30)})}}"
        + ass_escape(text.upper()),
        "",
    ])
