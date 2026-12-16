"""Production kits for the agent studio.

The automated lane cuts short clips on its own. Bigger pieces (trailers, launch films, update
announcements, style research) are made by Claude Code with these skills:

* browser-use/video-use        transcript-driven editing of real footage into a finished cut
* OpenMontageInc/OpenMontage   full agentic productions (Cinematic, Hybrid, Clip Factory, Animation...)
* Vincentwei1021/video-shotcraft  Remotion promo films from captured pages and screenshots
* heygen-com/hyperframes       HTML + GSAP motion graphics rendered to video
* kunchenguid/reav             measured teardowns of what makes a video work, and recipes

A kit is a folder holding everything the agent needs (footage, transcripts, key art, page
captures, brand and game copy, a draft edit) plus BRIEF.md and PROMPT.txt: open the folder in
Claude Code and paste the prompt. Each prompt ends by dropping the finished film into
``data/inbox/<game>/hero/``, where the engine picks it up, reframes it per platform, writes the
copy and queues it for approval like any other post.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml

from hce.config import Game, Settings, StyleProfile
from hce.db import Ledger
from hce.highlights import detect
from hce.media import probe
from hce.transcribe import load_or_transcribe, to_scribe_json

log = logging.getLogger(__name__)

KINDS = ("video-use", "openmontage", "shotcraft", "hyperframes", "reav")

INSTALL = {
    "video-use": "git clone https://github.com/browser-use/video-use && follow its install.md "
                 "(symlinks the skill into ~/.claude/skills/video-use)",
    "openmontage": "git clone https://github.com/OpenMontageInc/OpenMontage && cd OpenMontage && make setup",
    "shotcraft": "npx skills add Vincentwei1021/video-shotcraft",
    "hyperframes": "npx skills add heygen-com/hyperframes   (or: npx hyperframes skills update)",
    "reav": "npx skills add kunchenguid/reav -g   (needs Node 22+, uv and ffmpeg)",
}

PROFILE = {"vertical": "TikTok / Instagram Reels / YouTube Shorts, 1080x1920 9:16",
           "square": "Instagram Feed, 1080x1080 1:1",
           "landscape": "YouTube Landscape, 1920x1080 16:9"}


class Kit:
    def __init__(self, settings: Settings, kind: str, game: Game, goal: str, preset: str):
        if kind not in KINDS:
            raise ValueError(f"unknown kit '{kind}'. Kits: {', '.join(KINDS)}")
        self.settings, self.kind, self.game, self.goal, self.preset = settings, kind, game, goal, preset
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        base = (settings.data_dir / "kits" / f"{kind}-{game.id}-{stamp}").resolve()
        self.dir, n = base, 1
        while self.dir.exists():
            n += 1
            self.dir = base.with_name(f"{base.name}-{n}")
        self.assets = self.dir / "assets"
        self.assets.mkdir(parents=True, exist_ok=True)
        self.hero_inbox = (settings.inbox_dir / game.id / "hero").resolve()
        self.hero_inbox.mkdir(parents=True, exist_ok=True)
        self.notes: list[str] = []

    @property
    def size(self) -> str:
        p = self.settings.presets[self.preset]
        return f"{p.width}x{p.height}"

    def brand_block(self) -> str:
        s, g = self.settings, self.game
        b = s.brand
        lines = [
            f"- Studio: **{b.studio_name}** ({b.handle}), colours primary `{b.primary_color}`, accent `{b.accent_color}`, "
            f"font {b.font}",
            f"- Voice: {b.voice}",
            f"- Game: **{g.name}**: {g.tagline or ''} ({g.genre or 'game'}, {g.status})",
            f"- Play link: {g.world_url or '(add world_url in config/games.yaml)'}",
            f"- Call to action: \"{g.cta or b.default_cta}\"",
        ]
        if g.hooks:
            lines.append("- Hooks that fit this game: " + "; ".join(f'"{h}"' for h in g.hooks))
        if g.keywords:
            lines.append("- Moments worth showing: " + ", ".join(g.keywords))
        tags = (g.hashtags or []) + (b.studio_hashtags or [])
        if tags:
            lines.append("- Hashtags: " + " ".join(tags))
        return "\n".join(lines)

    def copy_brand_assets(self, key_art: Optional[Path]) -> list[str]:
        out = []
        if key_art and key_art.is_file():
            dest = self.assets / f"key-art{key_art.suffix.lower()}"
            shutil.copy(key_art, dest)
            out.append(f"assets/{dest.name}")
        if self.settings.brand.logo and Path(self.settings.brand.logo).is_file():
            logo = Path(self.settings.brand.logo)
            shutil.copy(logo, self.assets / f"logo{logo.suffix.lower()}")
            out.append(f"assets/logo{logo.suffix.lower()}")
        (self.dir / "brand.json").write_text(json.dumps({
            "brand": self.settings.brand.model_dump(mode="json"),
            "game": self.game.model_dump(mode="json"),
            "style": self.settings.style.model_dump(mode="json"),
            "deliver": {"size": self.size, "profile": PROFILE.get(self.preset, self.preset),
                        "drop_finished_film_in": str(self.hero_inbox)},
        }, indent=2), encoding="utf-8")
        return out

    def finish(self, prompt: str, sections: list[tuple[str, str]]) -> dict:
        prompt = " ".join(prompt.split())
        (self.dir / "PROMPT.txt").write_text(prompt + "\n", encoding="utf-8")
        body = [f"# {self.kind} kit: {self.game.name}", "",
                f"**Goal:** {self.goal}", f"**Deliver:** {self.size} ({PROFILE.get(self.preset, self.preset)})",
                f"**When finished:** copy the final MP4 into `{self.hero_inbox}`. The engine reframes it for "
                "every platform, writes captions and queues the posts for approval.", "",
                "## Brand and game", self.brand_block(), ""]
        for title, text in sections:
            body += [f"## {title}", text.strip(), ""]
        body += ["## Setup (once)", f"`{INSTALL[self.kind]}`", "",
                 "## Prompt to paste into Claude Code", "```", prompt, "```", ""]
        if self.notes:
            body += ["## Notes from the engine", *[f"- {n}" for n in self.notes], ""]
        (self.dir / "BRIEF.md").write_text("\n".join(body), encoding="utf-8")
        return {"kind": self.kind, "game_id": self.game.id, "dir": str(self.dir), "prompt": prompt,
                "brief": str(self.dir / "BRIEF.md"), "hero_inbox": str(self.hero_inbox), "notes": self.notes}


def _link_or_copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return
    try:
        os.symlink(src.resolve(), dest)
    except OSError:
        shutil.copy2(src, dest)


def _key_art(settings: Settings, game: Game) -> Optional[Path]:
    if game.key_art and Path(game.key_art).is_file():
        return Path(game.key_art)
    found = sorted((settings.data_dir / "captures" / game.id).glob("key-art.*"))
    return found[-1] if found else None


# ---------------------------------------------------------------------------- video-use
def video_use_kit(settings: Settings, game: Game, sources: list[Path], goal: str, preset: str = "vertical",
                  target_seconds: float = 30) -> dict:
    """Footage folder laid out the way video-use expects, with transcripts and a draft EDL already made.

    faster-whisper transcripts are written as Scribe JSON into edit/transcripts/, so video-use reads
    them instead of calling ElevenLabs. The engine's highlight detector writes a draft edl.json that
    the agent can keep, re-cut or throw away.
    """
    if not sources:
        raise ValueError("video-use needs footage: pass one or more source videos")
    kit = Kit(settings, "video-use", game, goal, preset)
    footage = kit.dir / "footage"
    edit = footage / "edit"
    (edit / "transcripts").mkdir(parents=True, exist_ok=True)
    edl_sources, ranges = {}, []
    transcribed = 0
    for src in sources:
        src = Path(src).resolve()
        name = src.stem
        _link_or_copy(src, footage / src.name)
        edl_sources[name] = str(footage / src.name)
        info = probe(src)
        cache = settings.data_dir / "transcripts" / f"kit-{name}-{int(src.stat().st_size)}.json"
        transcript = load_or_transcribe(src, cache, settings)
        if transcript:
            (edit / "transcripts" / f"{name}.json").write_text(
                json.dumps(to_scribe_json(transcript), ensure_ascii=False, indent=1), encoding="utf-8")
            transcribed += 1
        for h in detect(src, info.duration, transcript, game.keywords, 3, (4, 12), None):
            ranges.append({"source": name, "start": round(h.start, 2), "end": round(h.end, 2), "beat": "",
                           "quote": h.text[:120], "reason": ", ".join(h.reasons), "_score": h.score})
    # strongest moments that fit the target length
    ranges.sort(key=lambda r: r["_score"], reverse=True)
    picked, total = [], 0.0
    for r in ranges:
        length = r["end"] - r["start"]
        if picked and total + length > target_seconds * 1.15:
            continue
        picked.append(r)
        total += length
    # open on the best moment, end on the second best, everything else in story order between
    hook = picked[:1]
    payoff = picked[1:2] if len(picked) >= 3 else []
    middle = sorted(picked[1:] if not payoff else picked[2:], key=lambda r: (r["source"], r["start"]))
    picked = hook + middle + payoff
    for i, r in enumerate(picked):
        r.pop("_score")
        r["beat"] = "HOOK" if i == 0 else ("PAYOFF" if r in payoff else "ACTION")
    edl = {"version": 1, "sources": edl_sources, "ranges": picked, "grade": "neutral_punch", "overlays": [],
           "total_duration_s": round(total, 2)}
    (edit / "edl.json").write_text(json.dumps(edl, indent=2), encoding="utf-8")
    today = datetime.now(timezone.utc).date().isoformat()
    (edit / "project.md").write_text(
        f"## Session 0 - {today}\n\n"
        f"**Strategy:** Horizon Content Engine prepared this folder. Goal: {goal}. Deliver {kit.size}.\n"
        f"**Decisions:** draft edl.json holds the engine's {len(picked)} strongest moments by audio energy, "
        "scene cuts, speech and markers; HOOK first, PAYOFF last. Keep, re-order or replace.\n"
        f"**Reasoning log:** transcripts in edit/transcripts are faster-whisper output in Scribe format "
        f"({transcribed} of {len(sources)} sources).\n"
        "**Outstanding:** the cut, grade, end card with the call to action, final render.\n", encoding="utf-8")
    art = kit.copy_brand_assets(_key_art(settings, game))
    if transcribed < len(sources):
        kit.notes.append("Some sources have no transcript (faster-whisper off or no speech): video-use will "
                         "transcribe them with ElevenLabs Scribe, which needs ELEVENLABS_API_KEY.")
    prompt = (
        f"Use the video-use skill on the folder {footage}. Read ../BRIEF.md and ../brand.json first. "
        f"Goal: {goal}. "
        + ("Transcripts are already cached in edit/transcripts, so do not re-transcribe. " if transcribed else "")
        + f"A draft edit from our highlight detector is in edit/edl.json: treat it as a starting point and "
        f"improve the order, the hook in the first 2 seconds and the payoff. Deliver {kit.size} at 30 fps, "
        f"about {target_seconds:.0f} seconds, captions in the bold-overlay style, and end on the call to "
        f"action \"{game.cta or settings.brand.default_cta}\""
        + (f" over the key art in {', '.join(art)}" if art else "")
        + f". Run the critic pass before the final render, then copy the final MP4 into {kit.hero_inbox}."
    )
    return kit.finish(prompt, [
        ("What is in this kit", f"- `footage/`: {len(sources)} source(s), linked\n"
                                f"- `footage/edit/transcripts/`: {transcribed} Scribe-format transcript(s)\n"
                                f"- `footage/edit/edl.json`: draft cut, {len(picked)} ranges, {total:.1f}s\n"
                                "- `footage/edit/project.md`: video-use session memory\n"
                                + "".join(f"- `{a}`\n" for a in art)),
    ])


# ---------------------------------------------------------------------------- OpenMontage
OPENMONTAGE_PIPELINES = {
    "trailer": ("Cinematic", "a cinematic trailer or teaser"),
    "hybrid": ("Hybrid", "real gameplay footage with generated support visuals and motion graphics"),
    "clips": ("Clip Factory", "a ranked batch of short clips from one long recording"),
    "animation": ("Animation", "motion graphics and kinetic typography"),
    "demo": ("Screen Demo", "a polished walkthrough of how to play"),
}


def openmontage_kit(settings: Settings, game: Game, sources: list[Path], goal: str, preset: str = "vertical",
                    pipeline: Optional[str] = None, reference: Optional[str] = None, seconds: float = 30,
                    budget_usd: float = 3.0) -> dict:
    pipeline = pipeline or ("hybrid" if sources else "trailer")
    if pipeline not in OPENMONTAGE_PIPELINES:
        raise ValueError(f"unknown OpenMontage pipeline '{pipeline}'. Use one of {', '.join(OPENMONTAGE_PIPELINES)}")
    name, what = OPENMONTAGE_PIPELINES[pipeline]
    kit = Kit(settings, "openmontage", game, goal, preset)
    for src in sources:
        _link_or_copy(Path(src), kit.dir / "footage" / Path(src).name)
    art = kit.copy_brand_assets(_key_art(settings, game))
    captures = sorted((settings.data_dir / "captures" / game.id).glob("page-*.png"))[-2:]
    for c in captures:
        shutil.copy(c, kit.assets / c.name)
    ref = f" Start from this reference video and keep its pacing and hook style, not its content: {reference}." \
        if reference else ""
    prompt = (
        f"In OpenMontage, run the {name} pipeline to make {what} for the Meta Horizon Worlds game "
        f"{game.name}. Brief, brand and copy are in {kit.dir}/BRIEF.md and brand.json; use the footage and "
        f"assets in {kit.dir} as the primary visuals and keep the game's real look.{ref} Goal: {goal}. "
        f"Length about {seconds:.0f} seconds, platform profile {PROFILE.get(preset, preset)}. Use the brand "
        f"colours, end on the call to action \"{game.cta or settings.brand.default_cta}\". Show me the cost "
        f"estimate before any paid generation and stay under ${budget_usd:.2f}. Stop at every approval gate. "
        f"When the final render is approved, copy the MP4 into {kit.hero_inbox}."
    )
    return kit.finish(prompt, [
        ("Pipeline", f"**{name}**: {what}. Other choices: "
                     + ", ".join(f"`{k}` ({v[0]})" for k, v in OPENMONTAGE_PIPELINES.items() if k != pipeline)),
        ("What is in this kit", f"- `footage/`: {len(sources)} source(s)\n"
                                + "".join(f"- `{a}`\n" for a in art)
                                + "".join(f"- `assets/{c.name}`: world page capture\n" for c in captures)),
        ("Rules for game marketing", "- Show real gameplay; generated visuals support it, never replace it.\n"
                                     "- No invented features, prices, dates or player counts.\n"
                                     "- First 2 seconds must show the game in motion."),
    ])


# ---------------------------------------------------------------------------- video-shotcraft
def shotcraft_kit(settings: Settings, game: Game, goal: str, urls: Optional[list[str]] = None,
                  capture: bool = True) -> dict:
    """Page captures + copy for a Remotion promo film. Shotcraft renders 1920x1080."""
    kit = Kit(settings, "shotcraft", game, goal, "landscape")
    urls = [u for u in ([game.world_url] if game.world_url else []) + list(urls or []) if u]
    shots: list[Path] = []
    if capture and urls:
        from hce.capture import capture_pages

        try:
            shots = capture_pages(settings, urls, kit.assets / "pages")
        except Exception as exc:
            kit.notes.append(f"Page capture failed ({exc}); add screenshots to assets/pages by hand.")
    elif not urls:
        kit.notes.append("No world_url or --url given: add screenshots of the game to assets/pages by hand.")
    for c in sorted((settings.data_dir / "captures" / game.id).glob("page-*.png"))[-1:]:
        shutil.copy(c, kit.assets / c.name)
    art = kit.copy_brand_assets(_key_art(settings, game))
    copy = {"product": game.name, "tagline": game.tagline, "hooks": game.hooks, "cta": game.cta or
            settings.brand.default_cta, "link": game.world_url, "studio": settings.brand.studio_name}
    (kit.dir / "copy.json").write_text(json.dumps(copy, indent=2), encoding="utf-8")
    chromium = settings.chromium_path or "/opt/pw-browsers/chromium"
    prompt = (
        f"Use video-shotcraft to make a launch film for {game.name}, a Meta Horizon Worlds game by "
        f"{settings.brand.studio_name}. Goal: {goal}. Use only the real screenshots in {kit.assets} (pages/ and "
        f"key art) and the copy in {kit.dir}/copy.json; replace every template demo screenshot. Brand colours "
        f"and voice are in brand.json. End on \"{copy['cta']}\". On this headless Linux machine render with "
        f"--concurrency=1 and --browser-executable={chromium}. Check the frames, then copy the final 1920x1080 "
        f"MP4 into {kit.hero_inbox} (the engine makes the vertical cut-downs)."
    )
    return kit.finish(prompt, [
        ("What is in this kit", f"- `assets/pages/`: {len(shots)} capture(s) of {', '.join(urls) or 'nothing yet'}\n"
                                + "".join(f"- `{a}`\n" for a in art) + "- `copy.json`: names, hooks, CTA, link"),
    ])


# ---------------------------------------------------------------------------- HyperFrames
def hyperframes_kit(settings: Settings, game: Game, goal: str, preset: str = "vertical", seconds: float = 8) -> dict:
    """Motion-graphics brief plus the engine's own end-card composition as a working example."""
    from hce import motion

    kit = Kit(settings, "hyperframes", game, goal, preset)
    key_art = _key_art(settings, game)
    art = kit.copy_brand_assets(key_art)
    example = kit.dir / "example-end-card"
    motion.build_end_card(example, settings.brand, game, settings.presets[preset],
                          game.cta or settings.brand.default_cta, settings.style.end_card_seconds, key_art)
    p = settings.presets[preset]
    prompt = (
        f"Use the HyperFrames skill to build a {seconds:.0f}-second {p.width}x{p.height} composition for "
        f"{game.name}: {goal}. Brand colours, font, copy and the call to action are in {kit.dir}/brand.json; "
        f"assets are in {kit.assets}. {example}/index.html is our current end card: match its brand treatment "
        f"(data-composition-id, clip timing, a paused GSAP timeline registered on window.__timelines). Vendor "
        f"GSAP locally instead of loading it from a CDN. Lint and validate, render with `npx hyperframes render "
        f". -o out.mp4 --fps {p.fps}`, check frames at the start, middle and end, then copy out.mp4 into "
        f"{kit.hero_inbox}."
    )
    return kit.finish(prompt, [
        ("Ideas that work for game channels", "- Update announcement: what is new, one clip-sized line each\n"
                                              "- Countdown to an event or a season start\n"
                                              "- Leaderboard or record callout from world stats\n"
                                              "- 'How to play' in three beats"),
        ("What is in this kit", "".join(f"- `{a}`\n" for a in art)
         + "- `example-end-card/`: the composition the engine renders as its end card"),
    ])


# ---------------------------------------------------------------------------- reav
STYLE_RULES = """\
Write the result as YAML with exactly these keys (the renderer rejects values outside the ranges):

| key | type | range | what it controls |
|---|---|---|---|
| hook_seconds | float | 0-8 | how long the opening hook text stays on screen |
| cold_open_seconds | float | 0-4 | length of the flash-forward before the clip (0 = none) |
| end_card_seconds | float | 0-8 | length of the call-to-action end card |
| caption_words_per_chunk | int | 1-8 | words per burned-in caption chunk |
| caption_uppercase | bool | | upper-case captions |
| caption_position | float | 0.2-0.92 | caption baseline as a fraction of frame height |
| target_clip_seconds | float or null | 5-90 | preferred clip length (null = per-pillar range) |
| loudness_lufs | float | -30 to -6 | integrated loudness target |
| source | string | | which references this came from |
| notes | string | | the measured evidence for each value, one line per key |

Only set a value you measured; keep the current value otherwise."""


def download_reference_posts(settings: Settings, refs: list[str], out_dir: Path) -> list[Path]:
    """Best effort: fetch the video files of Instagram posts with instaloader."""
    import instaloader

    out_dir.mkdir(parents=True, exist_ok=True)
    loader = instaloader.Instaloader(download_pictures=False, download_video_thumbnails=False,
                                     download_geotags=False, download_comments=False, save_metadata=False,
                                     compress_json=False, quiet=True, dirname_pattern=str(out_dir),
                                     filename_pattern="{shortcode}", max_connection_attempts=2)
    cfg = settings.instagram
    if cfg.username:
        try:
            loader.load_session_from_file(cfg.username, cfg.session_file or None)
        except Exception:
            pass
    got = []
    for ref in refs:
        try:
            post = instaloader.Post.from_shortcode(loader.context, ref)
            if post.is_video:
                loader.download_post(post, target=out_dir.name)
                got += sorted(out_dir.glob(f"{ref}*.mp4"))
        except Exception as exc:
            log.warning("could not download %s: %s", ref, exc)
    return got


def reav_kit(settings: Settings, ledger: Ledger, game: Game, goal: str, references: Optional[list[str]] = None,
             top: int = 3, download: bool = True) -> dict:
    """Ask reav to measure what the best posts do, write it as config/style.yaml, and check our renders."""
    from hce.analytics.insights import top_posts

    kit = Kit(settings, "reav", game, goal, "vertical")
    (kit.dir / "references").mkdir(exist_ok=True)
    refs: list[str] = list(references or [])
    lines = []
    accounts = [a for a in [settings.instagram.username, *settings.instagram.peers] if a]
    best = []
    for acct in accounts:
        best += top_posts(ledger, acct, limit=top)
    best = sorted(best, key=lambda r: r["rate"], reverse=True)[:top]
    for b in best:
        lines.append(f"- {b['url']} ({b['account']}, engagement {b['rate']:.1%}, {b.get('views') or 0} views)")
    files: list[Path] = []
    if best and download:
        try:
            files = download_reference_posts(settings, [b["ref"] for b in best], kit.dir / "references")
        except Exception as exc:
            kit.notes.append(f"instaloader download failed ({exc}); reav can read the links directly or you "
                             "can save the videos into references/.")
    for f in files:
        refs.append(str(f))
    refs += [b["url"] for b in best if not any(b["ref"] in str(f) for f in files)]
    if not refs:
        kit.notes.append("No references yet: run `hce ig-sync` first or pass --reference with a video you own "
                         "or are allowed to study.")
    ours = [Path(r["path"]) for r in ledger.query(
        "SELECT r.path FROM renders r JOIN clips c ON c.id = r.clip_id JOIN assets a ON a.id = c.asset_id "
        "WHERE a.game_id = ? AND r.preset = 'vertical' ORDER BY r.id DESC LIMIT 2", (game.id,))
        if Path(r["path"]).is_file()]
    for i, r in enumerate(ours, 1):
        _link_or_copy(r, kit.dir / "ours" / f"ours-{i}{r.suffix}")
    (kit.dir / "STYLE_SCHEMA.md").write_text(STYLE_RULES + "\n\nCurrent values:\n```yaml\n"
                                             + yaml.safe_dump(settings.style.model_dump(), sort_keys=False)
                                             + "```\n", encoding="utf-8")
    proposal = kit.dir / "style.proposed.yaml"
    ref_text = "; ".join(refs) if refs else "(add references to references/)"
    prompt = (
        f"Use reav on these reference videos: {ref_text}. They are the best-performing short videos for "
        f"{settings.brand.studio_name}'s games and their peers. Goal: {goal}. Produce the teardown, then a recipe for a "
        f"20-30 second vertical gameplay clip for {game.name} with the same measured choices (hook timing, cut "
        f"rhythm, caption chunking and placement, loudness, end card length). Translate the recipe into "
        f"{proposal} following {kit.dir}/STYLE_SCHEMA.md exactly, with the evidence for each value in notes"
        + (f". Then run compare.py between the strongest reference and our latest render in {kit.dir}/ours and "
           f"list the five fixes that matter most" if ours else "")
        + f". Do not edit config/style.yaml yourself: I will apply it with `hce style import {proposal}`."
    )
    return kit.finish(prompt, [
        ("References", "\n".join(lines) or "(none from analytics)"),
        ("Our latest renders", "\n".join(f"- `ours/ours-{i}{p.suffix}`" for i, p in enumerate(ours, 1))
         or "(none yet)"),
        ("Afterwards", f"`hce style import {proposal}` validates the proposal, backs up the current "
                       "config/style.yaml and applies it to every render from then on."),
    ])


# ---------------------------------------------------------------------------- style import
def import_style(settings: Settings, path: Path | str) -> tuple[StyleProfile, Path]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("style file must be a YAML mapping")
    merged = {**settings.style.model_dump(), **data}
    style = StyleProfile.model_validate(merged)  # raises with the field and range on bad values
    target = settings.config_dir / "style.yaml"
    if target.exists():
        backup = target.with_name(f"style.yaml.bak-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}")
        shutil.copy(target, backup)
    header = ("# Editing rules applied to every automated render.\n"
              f"# Imported {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC from {Path(path).name}.\n")
    target.write_text(header + yaml.safe_dump(style.model_dump(), sort_keys=False, allow_unicode=True),
                      encoding="utf-8")
    return style, target


def make_kit(settings: Settings, ledger: Ledger, kind: str, game_id: str, goal: Optional[str] = None,
             sources: Optional[list[Path]] = None, preset: str = "vertical", **options) -> dict:
    game = settings.game(game_id)
    sources = [Path(s) for s in (sources or [])]
    for s in sources:
        if not s.is_file():
            raise FileNotFoundError(s)
    default_goal = {
        "video-use": f"a gameplay highlight film that makes people want to play {game.name}",
        "openmontage": f"a game ad for {game.name} that drives players to the world",
        "shotcraft": f"a launch film for {game.name}",
        "hyperframes": f"an animated announcement for {game.name}",
        "reav": "find out what our best-performing posts do differently and turn it into rules",
    }[kind]
    goal = goal or default_goal
    if kind == "video-use":
        return video_use_kit(settings, game, sources, goal, preset, **options)
    if kind == "openmontage":
        return openmontage_kit(settings, game, sources, goal, preset, **options)
    if kind == "shotcraft":
        return shotcraft_kit(settings, game, goal, **options)
    if kind == "hyperframes":
        return hyperframes_kit(settings, game, goal, preset, **options)
    if kind == "reav":
        return reav_kit(settings, ledger, game, goal, **options)
    raise ValueError(kind)
