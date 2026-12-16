"""Post copy: on-screen hook, thumbnail text, CTA and per-platform captions.

Uses Claude through the Anthropic SDK with structured output (a validated Pydantic object), and falls
back to deterministic templates when no credentials are configured or the call fails, so the
pipeline never stalls on copy.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Optional

from pydantic import BaseModel, Field

from hce.config import Game, Settings

log = logging.getLogger(__name__)


class PlatformCopy(BaseModel):
    platform: str = Field(description="Platform name exactly as given in the request")
    caption: str = Field(description="Post caption without hashtags")
    hashtags: list[str] = Field(description="Hashtags including the leading #")
    title: str = Field(default="", description="Title for platforms that have one (YouTube, TikTok); else empty")
    first_comment: str = Field(default="", description="Optional first comment, e.g. where to play; else empty")


class CopyPack(BaseModel):
    hook_text: str = Field(description="On-screen hook for the first seconds, max 38 characters, no emoji")
    thumbnail_text: str = Field(description="Thumbnail text, max 22 characters, no emoji")
    cta_text: str = Field(description="End-card call to action, max 40 characters")
    posts: list[PlatformCopy]


SYSTEM_PROMPT = """You write short-form social copy for {studio}, an indie studio that builds games in \
Meta Horizon Worlds (playable free on Meta Quest headsets, web and mobile).

Brand voice: {voice}

What works for short gameplay clips:
- The hook names the payoff or the tension in the clip, in the viewer's words. It is burned into the \
video for the first seconds, so it must be short, specific to this clip, and readable at a glance. If it \
names the game, use the game's short_name.
- Captions open with a line that makes people stay or comment (a question, a dare, a reaction), then \
say what the game is and how to play it. Write for gamers on phones.
- Every post must be true to the clip. Never promise content, rewards or features the clip and game \
facts below do not show.
- Platform rules: TikTok and Reels favour a punchy first line plus a question that invites comments; \
YouTube Shorts needs a searchable title; X needs one or two sentences that work without the video.
- Hashtags: mix the game's own tags with 1-3 broad discovery tags; never exceed the per-platform limit.
- Do not repeat any of the recent hooks listed in the request."""


def _client():
    import anthropic

    return anthropic.Anthropic()


def _request_payload(settings: Settings, game: Game, pillar: str, platforms: list[str], clip: dict,
                     recent_hooks: list[str], top_hashtags: list[str]) -> str:
    limits = {}
    for p in platforms:
        cfg = settings.platform(p)
        limits[p] = {"caption_max_chars": cfg.caption_max_chars, "max_hashtags": cfg.max_hashtags,
                     "title_max_chars": cfg.title_max_chars}
    pillar_cfg = settings.calendar.pillars.get(pillar)
    return json.dumps({
        "game": {"name": game.name, "short_name": game.short_name or game.name, "genre": game.genre, "tagline": game.tagline, "status": game.status,
                 "where_to_play": game.world_url, "example_hooks": game.hooks, "own_hashtags": game.hashtags},
        "studio_hashtags": settings.brand.studio_hashtags,
        "pillar": {"name": pillar, "description": pillar_cfg.description if pillar_cfg else ""},
        "clip": clip,
        "platforms": limits,
        "recent_hooks_to_avoid": recent_hooks,
        "hashtags_that_performed_well": top_hashtags,
        "default_cta": game.cta or settings.brand.default_cta,
    }, ensure_ascii=False, indent=1)


def write_copy(settings: Settings, game: Game, pillar: str, platforms: list[str], clip: dict,
               recent_hooks: Optional[list[str]] = None, top_hashtags: Optional[list[str]] = None,
               client=None) -> CopyPack:
    recent_hooks = recent_hooks or []
    top_hashtags = top_hashtags or []
    pack: Optional[CopyPack] = None
    if settings.use_claude:
        try:
            pack = _claude_copy(settings, game, pillar, platforms, clip, recent_hooks, top_hashtags, client)
        except Exception as exc:  # credentials missing, network, refusal: fall back, never stall
            log.warning("Claude copywriting unavailable, using templates: %s", exc)
    if pack is None:
        pack = template_copy(settings, game, pillar, platforms, clip, recent_hooks)
    return finalize(pack, settings, game, platforms)


def _claude_copy(settings, game, pillar, platforms, clip, recent_hooks, top_hashtags, client) -> Optional[CopyPack]:
    import anthropic

    client = client or _client()
    payload = _request_payload(settings, game, pillar, platforms, clip, recent_hooks, top_hashtags)
    try:
        response = client.beta.messages.parse(
            model=settings.claude_model,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": settings.claude_effort},
            system=SYSTEM_PROMPT.format(studio=settings.brand.studio_name, voice=settings.brand.voice),
            messages=[{
                "role": "user",
                "content": "Write the copy pack for this clip. Return one entry in posts for each platform "
                           "listed under platforms.\n\n" + payload,
            }],
            output_format=CopyPack,
        )
    except anthropic.AuthenticationError as exc:
        raise RuntimeError("Anthropic credentials rejected; run `ant auth login` or set ANTHROPIC_API_KEY") from exc
    if response.stop_reason == "refusal":
        log.warning("copy request declined (%s); using templates", getattr(response.stop_details, "category", None))
        return None
    if response.stop_reason == "max_tokens":
        log.warning("copy response hit max_tokens; using templates")
        return None
    return response.parsed_output


GENERIC_HOOKS = {
    "highlight": ["WAIT FOR IT...", "Nobody expected this", "This is why we play {name}", "POV: {name} at 2am"],
    "challenge": ["Bet you can't do this", "Beat this in {name}", "Only 1% find this"],
    "devlog": ["How we built {name}", "Building {name} in Horizon", "Dev diary: {name}"],
    "update": ["NEW in {name}", "{name} just changed", "Update drop: {name}"],
    "community": ["Our players did WHAT", "Community clip of the week", "You made this happen"],
    "hero": ["{name}", "Meet {name}", "{name} is live"],
}

CAPTION_OPENERS = {
    "highlight": ["Would you have made it? 👀", "Rate this play 1-10 👇", "Tag the friend who'd mess this up 😂"],
    "challenge": ["Think you can beat it? Prove it 👇", "Drop your time in the comments ⏱️"],
    "devlog": ["Building games in Horizon is wild.", "A peek behind the scenes."],
    "update": ["It's here.", "You asked, we built it."],
    "community": ["Shout-out to our players 💜", "This community is unreal."],
    "hero": ["It's finally here.", "Ready?"],
}


HOOK_MAX = 38


def _pick(options: list[str], seed: str, avoid: list[str]) -> str:
    h = int(hashlib.sha1(seed.encode()).hexdigest(), 16)
    ordered = options[h % len(options):] + options[: h % len(options)]
    # stored hooks are already cut to the on-screen limit, so compare the cut forms
    norm = lambda t: _truncate(t.strip(), HOOK_MAX).lower()  # noqa: E731
    avoid_l = {norm(a) for a in avoid}
    return next((o for o in ordered if norm(o) not in avoid_l), ordered[0])


def template_copy(settings: Settings, game: Game, pillar: str, platforms: list[str], clip: dict,
                  recent_hooks: list[str]) -> CopyPack:
    seed = f"{game.id}:{clip.get('source', '')}:{clip.get('start', 0)}"
    generic = [h.format(name=game.short_name or game.name) for h in GENERIC_HOOKS.get(pillar, GENERIC_HOOKS["highlight"])]
    # a long game name would get its hook cut off on screen: keep the generic hooks that fit
    hooks = list(game.hooks) + ([h for h in generic if len(h) <= HOOK_MAX] or generic)
    hook = _pick(hooks, seed, recent_hooks)
    opener = _pick(CAPTION_OPENERS.get(pillar, CAPTION_OPENERS["highlight"]), seed, [])
    cta = game.cta or settings.brand.default_cta
    body = f"{opener}\n\n{game.name}: {game.tagline}".strip() if game.tagline else opener
    posts = []
    for p in platforms:
        caption = f"{body}\n\n▶ {cta}" + (" (link in bio)" if p in ("tiktok", "instagram") else "")
        if p == "x":
            caption = f"{opener}\n\n▶ {cta}" + (f" {game.world_url}" if game.world_url else "")
        title = _title(hook, game) if p in ("youtube", "tiktok") else ""
        first = f"Play here: {game.world_url}" if game.world_url and p in ("youtube", "facebook") else ""
        posts.append(PlatformCopy(platform=p, caption=caption, hashtags=list(game.hashtags), title=title,
                                  first_comment=first))
    return CopyPack(hook_text=hook, thumbnail_text=hook, cta_text=cta, posts=posts)


def _title(hook: str, game: Game) -> str:
    if hook.strip().lower() in {game.name.lower(), (game.short_name or game.name).lower()}:
        return f"{game.name}: {game.tagline}" if game.tagline else game.name
    if game.name.lower() in hook.lower():
        return hook
    return f"{hook} | {game.name}"


def _clean_tag(tag: str) -> Optional[str]:
    tag = re.sub(r"[^\w]", "", tag.strip().lstrip("#"))
    return f"#{tag}" if tag else None


def _truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(",.;:-")
    return cut + "…"


def finalize(pack: CopyPack, settings: Settings, game: Game, platforms: list[str]) -> CopyPack:
    """Enforce limits and brand rules whatever produced the copy."""
    pack.hook_text = _truncate(pack.hook_text.strip(), HOOK_MAX)
    pack.thumbnail_text = _truncate((pack.thumbnail_text or pack.hook_text).strip(), 22)
    pack.cta_text = _truncate((pack.cta_text or game.cta or settings.brand.default_cta).strip(), 40)
    by_platform = {p.platform.lower(): p for p in pack.posts}
    fallback = None
    final = []
    for name in platforms:
        cfg = settings.platform(name)
        post = by_platform.get(name)
        if post is None:
            fallback = fallback or template_copy(settings, game, "highlight", platforms, {}, [])
            post = next(p for p in fallback.posts if p.platform == name)
        must = [t for t in (game.hashtags[:1] + settings.brand.studio_hashtags[:1])]
        tags: list[str] = []
        for t in must + post.hashtags + game.hashtags + settings.brand.studio_hashtags:
            clean = _clean_tag(t)
            if clean and clean.lower() not in {x.lower() for x in tags}:
                tags.append(clean)
        tags = tags[: cfg.max_hashtags]
        room = cfg.caption_max_chars - (len(" ".join(tags)) + 2 if tags else 0)
        post.caption = _truncate(post.caption.strip(), max(room, 40))
        post.hashtags = tags
        post.platform = name
        post.title = _truncate(post.title.strip(), cfg.title_max_chars) if cfg.title_max_chars else ""
        if name in ("youtube", "tiktok") and cfg.title_max_chars and not post.title:
            post.title = _truncate(_title(pack.hook_text, game), cfg.title_max_chars)
        final.append(post)
    pack.posts = final
    return pack


def full_caption(post: PlatformCopy) -> str:
    return (post.caption + ("\n\n" + " ".join(post.hashtags) if post.hashtags else "")).strip()
