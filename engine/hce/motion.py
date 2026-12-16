"""Animated end cards rendered with HyperFrames (heygen-com/hyperframes): HTML + GSAP -> MP4.

The engine writes a HyperFrames composition (index.html with a paused GSAP timeline registered on
``window.__timelines``) and runs ``hyperframes render``. End cards depend only on game, brand, size
and CTA, so each one is rendered once and cached under ``data/motion/``.

If HyperFrames or Node is missing, or a render fails, callers fall back to the FFmpeg end card.
"""

from __future__ import annotations

import hashlib
import html
import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from hce.config import Brand, Game, RenderPreset, Settings
from hce.media import FFmpegError, probe

log = logging.getLogger(__name__)

GSAP_CDN = "https://cdn.jsdelivr.net/npm/gsap@3.15.0/dist/gsap.min.js"

TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width={W}, height={H}" />
<script src="{gsap}"></script>
<style>
{font_face}
* {{ margin: 0; padding: 0; box-sizing: border-box; }}
html, body {{ width: {W}px; height: {H}px; overflow: hidden; background: {primary}; }}
#root {{ position: relative; width: {W}px; height: {H}px; font-family: {font_stack}; color: {text}; }}
#art {{ position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; transform-origin: 50% 45%; }}
#bg {{ position: absolute; inset: 0; background: radial-gradient(circle at 50% 35%, {accent}33 0%, {primary} 55%, #000 100%); }}
#shade {{ position: absolute; inset: 0;
  background: linear-gradient(180deg, {primary}22 0%, {primary}99 45%, #000000dd 100%); }}
#stack {{ position: absolute; left: 0; right: 0; top: {stack_top}px; display: flex; flex-direction: column;
  align-items: center; gap: {gap}px; padding: 0 {pad}px; text-align: center; }}
#title {{ font-weight: 900; font-size: {title_size}px; line-height: 1.02; letter-spacing: -0.02em;
  text-shadow: 0 {u6}px {u24}px #000a; max-width: 100%; }}
#title .ch {{ display: inline-block; will-change: transform; }}
#tagline {{ font-size: {tag_size}px; font-weight: 600; opacity: 0.92; max-width: 92%; line-height: 1.25; }}
#cta {{ background: {accent}; color: #0b0b0b; font-weight: 900; font-size: {cta_size}px; line-height: 1.15;
  padding: {u22}px {u48}px; border-radius: {u48}px; max-width: 92%; box-shadow: 0 {u10}px {u40}px {accent}66; }}
#handle {{ font-size: {handle_size}px; font-weight: 700; opacity: 0.9; }}
#logo {{ position: absolute; right: {pad}px; top: {pad}px; width: {logo_w}px; }}
</style>
</head>
<body>
<div id="root" data-composition-id="main" data-start="0" data-duration="{dur}" data-width="{W}" data-height="{H}">
  {art_el}
  <div id="shade" class="clip" data-start="0" data-duration="{dur}" data-track-index="1"></div>
  <div id="stack">
    <h1 id="title" class="clip" data-start="0" data-duration="{dur}" data-track-index="2">{title_chars}</h1>
    <div id="tagline" class="clip" data-start="0" data-duration="{dur}" data-track-index="3">{tagline}</div>
    <div id="cta" class="clip" data-start="0" data-duration="{dur}" data-track-index="4">{cta}</div>
    <div id="handle" class="clip" data-start="0" data-duration="{dur}" data-track-index="5">{handle}</div>
  </div>
  {logo_el}
</div>
<script>
  const tl = gsap.timeline({{ paused: true }});
  tl.fromTo("#art, #bg", {{ scale: 1.14 }}, {{ scale: 1.0, duration: {dur}, ease: "none" }}, 0);
  tl.fromTo("#title .ch", {{ y: {u90}, opacity: 0, rotation: -8 }},
            {{ y: 0, opacity: 1, rotation: 0, duration: 0.42, stagger: 0.03, ease: "back.out(2.2)" }}, 0.05);
  tl.fromTo("#tagline", {{ opacity: 0, y: {u24} }}, {{ opacity: 0.92, y: 0, duration: 0.35, ease: "power2.out" }}, 0.35);
  tl.fromTo("#cta", {{ opacity: 0, scale: 0.55 }}, {{ opacity: 1, scale: 1, duration: 0.38, ease: "back.out(2.6)" }}, 0.5);
  tl.to("#cta", {{ scale: 1.07, duration: 0.3, yoyo: true, repeat: {pulses}, ease: "sine.inOut" }}, 0.95);
  tl.fromTo("#handle", {{ opacity: 0 }}, {{ opacity: 0.9, duration: 0.3 }}, 0.75);
  window.__timelines = window.__timelines || {{}};
  window.__timelines["main"] = tl;
  tl.seek(0);
</script>
</body>
</html>
"""


def _gsap_source(comp_dir: Path) -> str:
    """Vendor GSAP next to the composition when it is installed locally (deterministic, offline)."""
    candidates = [os.environ.get("HCE_GSAP_JS")]
    for root in (Path.cwd(), Path(__file__).resolve().parents[2], Path("/opt/hce-node")):
        candidates.append(str(root / "node_modules" / "gsap" / "dist" / "gsap.min.js"))
    for cand in candidates:
        if cand and Path(cand).is_file():
            shutil.copy(cand, comp_dir / "gsap.min.js")
            return "gsap.min.js"
    return GSAP_CDN


def _font_face(brand: Brand, comp_dir: Path) -> tuple[str, str]:
    stack = f"'{brand.font}', 'Inter', 'DejaVu Sans', sans-serif"
    if brand.fonts_dir and Path(brand.fonts_dir).is_dir():
        fonts = sorted(p for p in Path(brand.fonts_dir).iterdir() if p.suffix.lower() in (".ttf", ".otf", ".woff2"))
        bold = [p for p in fonts if "bold" in p.name.lower() or "black" in p.name.lower()] or fonts
        if bold:
            shutil.copy(bold[0], comp_dir / bold[0].name)
            face = f"@font-face {{ font-family: 'BrandFont'; src: url('{bold[0].name}'); font-weight: 100 900; }}"
            return face, "'BrandFont', " + stack
    return "", stack


def build_end_card(comp_dir: Path, brand: Brand, game: Game, preset: RenderPreset, cta: str,
                   duration: float, key_art: Optional[Path]) -> Path:
    comp_dir.mkdir(parents=True, exist_ok=True)
    W, H = preset.width, preset.height
    u = min(W, H) / 1080
    portrait = H > W
    if key_art and key_art.is_file():
        shutil.copy(key_art, comp_dir / ("art" + key_art.suffix.lower()))
        art_el = (f'<img id="art" class="clip" data-start="0" data-duration="{duration}" data-track-index="0" '
                  f'src="art{key_art.suffix.lower()}" />')
    else:
        art_el = f'<div id="bg" class="clip" data-start="0" data-duration="{duration}" data-track-index="0"></div>'
    logo_el = ""
    if brand.logo and Path(brand.logo).is_file():
        shutil.copy(brand.logo, comp_dir / "logo.png")
        logo_el = (f'<img id="logo" class="clip" data-start="0" data-duration="{duration}" data-track-index="6" '
                   f'src="logo.png" />')
    font_face, font_stack = _font_face(brand, comp_dir)
    name = game.name.upper()
    usable = W - 2 * 64 * u
    longest = max((len(w) for w in name.split()), default=1)
    cap = (150 if portrait else 128) * u
    # heavy display faces run ~0.65 em per capital (0.70 leaves margin)
    if len(name) <= 16:  # short names: one line
        title_size = round(min(cap, usable / (0.70 * max(len(name), 1))))
    else:  # long names: two lines, longest word still on one line
        title_size = round(min(cap, usable / (0.70 * longest), usable * 2 / (0.70 * len(name))))
    cta_size = round((58 if len(cta) <= 22 else 50 if len(cta) <= 34 else 44) * u)
    title_chars = " ".join(
        '<span style="white-space: nowrap">'
        + "".join(f'<span class="ch">{html.escape(c)}</span>' for c in word)
        + "</span>"
        for word in name.split()
    )
    html_doc = TEMPLATE.format(
        W=W, H=H, dur=round(duration, 3), gsap=_gsap_source(comp_dir), font_face=font_face,
        font_stack=font_stack, primary=brand.primary_color, accent=brand.accent_color, text=brand.text_color,
        stack_top=round(H * (0.27 if portrait else 0.18)), gap=round(34 * u), title_size=title_size,
        tag_size=round(42 * u), cta_size=cta_size, handle_size=round(40 * u),
        pad=round(64 * u), logo_w=round(min(W, H) * 0.16),
        u6=round(6 * u), u10=round(10 * u), u22=round(22 * u), u24=round(24 * u), u40=round(40 * u),
        u48=round(48 * u), u90=round(90 * u), pulses=max(1, int((duration - 1.0) / 0.3) - 1),
        art_el=art_el, logo_el=logo_el, title_chars=title_chars, tagline=html.escape(game.tagline),
        cta=html.escape(cta), handle=html.escape(brand.handle),
    )
    (comp_dir / "index.html").write_text(html_doc, encoding="utf-8")
    return comp_dir / "index.html"


def hyperframes_available(settings: Settings) -> bool:
    if settings.motion_graphics == "ffmpeg":
        return False
    first = shlex.split(settings.hyperframes_cmd)[0]
    return shutil.which(first) is not None or Path(first).is_file()


def render_composition(settings: Settings, comp_dir: Path, out: Path, fps: int, timeout: float = 600) -> Path:
    env = dict(os.environ, HYPERFRAMES_NO_TELEMETRY="1", DO_NOT_TRACK="1", HYPERFRAMES_NO_UPDATE_CHECK="1")
    if settings.chromium_path:
        env.setdefault("HYPERFRAMES_BROWSER_PATH", settings.chromium_path)
    cmd = shlex.split(settings.hyperframes_cmd) + ["render", str(comp_dir), "-o", str(out), "--fps", str(fps), "--quiet"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, errors="replace")
    if proc.returncode != 0 or not out.exists():
        tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-12:])
        raise FFmpegError(f"hyperframes render failed ({proc.returncode}):\n{tail}")
    return out


def end_card_video(settings: Settings, game: Game, preset_name: str, cta: str,
                   key_art: Optional[Path]) -> Optional[Path]:
    """Cached HyperFrames end card for this game/preset/CTA, or None to use the FFmpeg end card."""
    if not hyperframes_available(settings):
        return None
    preset = settings.presets[preset_name]
    duration = settings.style.end_card_seconds
    motion_dir = settings.data_dir / "motion"
    staging = motion_dir / f".staging-{game.id}-{preset_name}-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    # the cache key is the composition itself (HTML + every asset), so any change re-renders
    build_end_card(staging, settings.brand, game, preset, cta, duration, key_art)
    digest = hashlib.sha1()
    for f in sorted(staging.iterdir()):
        digest.update(f.name.encode())
        digest.update(f.read_bytes())
    key = digest.hexdigest()[:16]
    out = motion_dir / f"endcard-{game.id}-{preset_name}-{key}.mp4"
    comp_dir = motion_dir / f"endcard-{game.id}-{preset_name}-{key}"
    if out.exists():
        shutil.rmtree(staging, ignore_errors=True)
        return out
    shutil.rmtree(comp_dir, ignore_errors=True)
    staging.rename(comp_dir)
    try:
        render_composition(settings, comp_dir, out, preset.fps)
        info = probe(out)
        if info.width != preset.width or info.height != preset.height:
            raise FFmpegError(f"end card came out {info.width}x{info.height}, expected {preset.width}x{preset.height}")
        return out
    except Exception as exc:  # any failure -> FFmpeg fallback, never a lost post
        log.warning("HyperFrames end card failed, using the FFmpeg end card instead: %s", exc)
        out.unlink(missing_ok=True)
        return None
