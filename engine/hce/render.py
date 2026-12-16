"""Render platform-ready videos with FFmpeg.

One FFmpeg call per output: every source segment (cold open, main clip) is reframed to the target
size, segments are concatenated with an end card, the ASS overlay (captions, hook, watermark,
end-card text) and logo are burned in, and audio is normalized to the style's loudness target.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from hce.captions import Placed, build_overlay, build_thumbnail_overlay
from hce.config import Brand, RenderPreset, StyleProfile
from hce.media import FFMPEG, probe, run
from hce.transcribe import Word


@dataclass
class SourceSegment:
    src: Path
    start: float
    duration: float


@dataclass
class RenderJob:
    segments: list[SourceSegment]
    preset: RenderPreset
    out_path: Path
    brand: Brand
    style: StyleProfile
    game_name: str = ""
    hook_text: str = ""
    cta_text: str = ""
    words: Optional[list[Word]] = None
    end_card_seconds: float = 0.0
    end_card_video: Optional[Path] = None
    key_art: Optional[Path] = None
    x264_preset: str = "medium"
    watermark: bool = True
    thumb_at: Optional[float] = None
    thumb_text: str = ""


@dataclass
class RenderResult:
    path: Path
    duration: float
    thumb_path: Optional[Path] = None
    placed: list[Placed] = field(default_factory=list)


def _even(n: float) -> int:
    n = int(round(n))
    return n if n % 2 == 0 else n + 1


def reframe_chain(src: str, dst: str, mode: str, W: int, H: int, tag: str) -> str:
    if mode == "crop":
        return f"[{src}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,format=yuv420p[{dst}]"
    if mode == "fit":
        return (f"[{src}]scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p[{dst}]")
    bw, bh = _even(W / 4), _even(H / 4)
    return (
        f"[{src}]split=2[{tag}b][{tag}f];"
        f"[{tag}b]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},boxblur=8:2,"
        f"eq=brightness=-0.08:saturation=1.15,scale={W}:{H}[{tag}bg];"
        f"[{tag}f]scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2[{tag}fg];"
        f"[{tag}bg][{tag}fg]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[{dst}]"
    )


def _fonts_dir(brand: Brand, workdir: Path) -> Optional[str]:
    if brand.fonts_dir and Path(brand.fonts_dir).is_dir():
        target = workdir / "fonts"
        if not target.exists():
            shutil.copytree(brand.fonts_dir, target)
        return "fonts"
    return None


def render(job: RenderJob) -> RenderResult:
    W, H, fps = job.preset.width, job.preset.height, job.preset.fps
    out = job.out_path
    out.parent.mkdir(parents=True, exist_ok=True)
    workdir = out.parent / f".{out.stem}"
    workdir.mkdir(parents=True, exist_ok=True)

    infos = [probe(s.src) for s in job.segments]
    inputs: list[str] = []
    graph: list[str] = []
    concat: list[str] = []
    placed: list[Placed] = []
    cursor = 0.0

    def add_input(*args: str) -> int:
        inputs.extend(args)
        return sum(1 for a in inputs if a == "-i") - 1

    for i, (seg, info) in enumerate(zip(job.segments, infos)):
        dur = seg.duration
        vi = add_input("-ss", f"{seg.start:.3f}", "-t", f"{dur:.3f}", "-i", str(seg.src))
        graph.append(f"[{vi}:v]fps={fps},tpad=stop_mode=clone:stop_duration={dur:.3f},trim=duration={dur:.3f},"
                     f"setpts=PTS-STARTPTS[s{i}raw]")
        graph.append(reframe_chain(f"s{i}raw", f"v{i}", job.preset.reframe, W, H, f"r{i}"))
        if info.has_audio:
            a_src = f"{vi}:a"
        else:
            silence = add_input("-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo")
            a_src = f"{silence}:a"
        fade_out = max(dur - 0.03, 0)
        graph.append(f"[{a_src}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,"
                     f"atrim=duration={dur:.3f},afade=t=in:d=0.03,afade=t=out:st={fade_out:.3f}:d=0.03,"
                     f"asetpts=N/SR/TB[a{i}]")
        concat += [f"[v{i}]", f"[a{i}]"]
        placed.append(Placed(seg.start, dur, cursor))
        cursor += dur

    end_start = cursor
    end_dur = job.end_card_seconds
    endcard_text_in_ass = True
    if end_dur > 0:
        if job.end_card_video and job.end_card_video.exists():
            ei = add_input("-i", str(job.end_card_video))
            graph.append(f"[{ei}:v]fps={fps},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                         f"tpad=stop_mode=clone:stop_duration={end_dur:.3f},trim=duration={end_dur:.3f},"
                         f"setpts=PTS-STARTPTS,setsar=1,format=yuv420p[vend]")
            endcard_text_in_ass = False
        elif job.key_art and job.key_art.exists():
            frames = max(int(round(end_dur * fps)), 1)
            ei = add_input("-i", str(job.key_art))
            graph.append(f"[{ei}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                         f"zoompan=z='min(zoom+0.0010,1.10)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                         f"d={frames}:s={W}x{H}:fps={fps},eq=brightness=-0.22:saturation=1.1,"
                         f"trim=duration={end_dur:.3f},setpts=PTS-STARTPTS,setsar=1,format=yuv420p[vend]")
        else:
            color = job.brand.primary_color.lstrip("#")
            ei = add_input("-f", "lavfi", "-i", f"color=c=0x{color}:s={W}x{H}:r={fps}:d={end_dur:.3f}")
            graph.append(f"[{ei}:v]vignette=PI/4,setsar=1,format=yuv420p[vend]")
        si = add_input("-f", "lavfi", "-t", f"{end_dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo")
        graph.append(f"[{si}:a]aformat=sample_fmts=fltp:channel_layouts=stereo,atrim=duration={end_dur:.3f}[aend]")
        concat += ["[vend]", "[aend]"]

    n = len(concat) // 2
    graph.append("".join(concat) + f"concat=n={n}:v=1:a=1[cv][ca]")

    ass = build_overlay(W, H, job.brand, job.style, placed, job.words, job.hook_text, job.cta_text,
                        job.game_name, end_start, end_dur, endcard_text=endcard_text_in_ass,
                        watermark=job.watermark)
    (workdir / "overlay.ass").write_text(ass, encoding="utf-8")
    fonts = _fonts_dir(job.brand, workdir)
    sub = "subtitles=filename=overlay.ass" + (f":fontsdir={fonts}" if fonts else "")
    graph.append(f"[cv]{sub}[sv]")
    last = "sv"
    if job.brand.logo and Path(job.brand.logo).is_file():
        li = add_input("-i", str(Path(job.brand.logo).resolve()))
        margin = round(min(W, H) * 0.04)
        graph.append(f"[{li}:v]scale={round(min(W, H) * 0.16)}:-1,format=rgba[logo]")
        graph.append(f"[sv][logo]overlay=W-w-{margin}:{margin},format=yuv420p[lv]")
        last = "lv"
    graph.append(f"[ca]loudnorm=I={job.style.loudness_lufs}:TP=-1.5:LRA=11,aresample=48000[outa]")

    cmd = [FFMPEG, "-y", "-v", "error", "-nostdin", *_abs_inputs(inputs), "-filter_complex", ";".join(graph),
           "-map", f"[{last}]", "-map", "[outa]", "-c:v", "libx264", "-preset", job.x264_preset, "-crf", "20",
           "-profile:v", "high", "-pix_fmt", "yuv420p", "-r", str(fps), "-c:a", "aac", "-b:a", "160k",
           "-ar", "48000", "-movflags", "+faststart", str(out.resolve())]
    run(cmd, cwd=workdir)

    thumb = None
    if job.thumb_at is not None:
        thumb = render_thumbnail(job.segments[-1].src, job.thumb_at, out.with_suffix(".jpg"), job.preset,
                                 job.brand, job.thumb_text, workdir)
    return RenderResult(out, probe(out).duration, thumb, placed)


def _abs_inputs(inputs: list[str]) -> list[str]:
    """FFmpeg runs inside the work dir, so make file inputs absolute."""
    out = []
    for i, arg in enumerate(inputs):
        if i > 0 and inputs[i - 1] == "-i" and not arg.startswith(("color=", "anullsrc")) and Path(arg).exists():
            arg = str(Path(arg).resolve())
        out.append(arg)
    return out


def render_thumbnail(src: Path, at: float, out: Path, preset: RenderPreset, brand: Brand, text: str,
                     workdir: Path) -> Path:
    W, H = preset.width, preset.height
    graph = reframe_chain("0:v", "r", preset.reframe, W, H, "t")
    if text:
        (workdir / "thumb.ass").write_text(build_thumbnail_overlay(W, H, brand, text), encoding="utf-8")
        fonts = _fonts_dir(brand, workdir)
        graph += ";[r]subtitles=filename=thumb.ass" + (f":fontsdir={fonts}" if fonts else "") + "[out]"
        label = "out"
    else:
        label = "r"
    run([FFMPEG, "-y", "-v", "error", "-nostdin", "-ss", f"{max(at, 0):.3f}", "-i", str(src.resolve()),
         "-filter_complex", graph, "-map", f"[{label}]", "-frames:v", "1", "-q:v", "2", str(out.resolve())],
        cwd=workdir)
    return out
