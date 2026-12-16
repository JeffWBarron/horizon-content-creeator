"""Instagram engagement with instaloader (instaloader/instaloader).

Reads likes, comments, views and hashtags of recent posts for the studio account and a few public
benchmark accounts, and stores them in the ledger. Use it on your own account and a small number of
public accounts at a gentle pace: instaloader works through Instagram's web endpoints, which rate
limit aggressively. Log in once with ``instaloader -l <username>`` to create a session file.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta, timezone
from pathlib import Path
from typing import Optional

from hce.config import Settings
from hce.db import Ledger, utcnow

log = logging.getLogger(__name__)


def make_loader(settings: Settings):
    import instaloader

    loader = instaloader.Instaloader(
        download_pictures=False, download_videos=False, download_video_thumbnails=False,
        download_geotags=False, download_comments=False, save_metadata=False, compress_json=False,
        quiet=True, max_connection_attempts=2,
    )
    cfg = settings.instagram
    if cfg.username and cfg.session_file and Path(cfg.session_file).exists():
        loader.load_session_from_file(cfg.username, cfg.session_file)
    elif cfg.username:
        try:
            loader.load_session_from_file(cfg.username)
        except FileNotFoundError:
            log.info("no instaloader session for %s; reading public data only", cfg.username)
    return loader


def _profile(loader, username: str):
    import instaloader

    return instaloader.Profile.from_username(loader.context, username)


def sync(settings: Settings, ledger: Ledger, accounts: Optional[list[str]] = None, loader=None,
         profile_fn=None) -> dict:
    cfg = settings.instagram
    accounts = accounts or [a for a in [cfg.username, *cfg.peers] if a]
    if not accounts:
        return {"accounts": [], "posts": 0, "note": "set instagram.username / peers in engine.yaml"}
    loader = loader or make_loader(settings)
    profile_fn = profile_fn or _profile
    total, per_account = 0, {}
    for username in accounts:
        try:
            profile = profile_fn(loader, username)
        except Exception as exc:
            log.warning("instagram profile %s unavailable: %s", username, exc)
            per_account[username] = f"error: {exc}"
            continue
        followers = getattr(profile, "followers", None)
        count = 0
        for post in profile.get_posts():
            if count >= cfg.max_posts:
                break
            ledger.upsert_metric(
                platform="instagram", account=username, ref=post.shortcode,
                posted_at=post.date_utc.replace(tzinfo=timezone.utc).isoformat(timespec="seconds"),
                likes=post.likes, comments=post.comments,
                views=post.video_view_count if post.is_video else None, followers=followers,
                hashtags=[f"#{h}" for h in post.caption_hashtags], caption=(post.caption or "")[:2000],
                is_video=post.is_video, fetched_at=utcnow(),
            )
            count += 1
            time.sleep(cfg.request_delay_seconds)
        per_account[username] = count
        total += count
    linked = link_own_posts(settings, ledger)
    return {"accounts": per_account, "posts": total, "linked_to_ledger": linked}


def link_own_posts(settings: Settings, ledger: Ledger, window_hours: float = 3.0) -> int:
    """Attach the studio's Instagram posts to the ledger posts that produced them (closest scheduled time)."""
    own = settings.instagram.username
    if not own:
        return 0
    from hce.planner import _parse

    posts = ledger.query("SELECT id, scheduled_at FROM posts WHERE platform = 'instagram' AND scheduled_at IS NOT NULL"
                         " AND status IN ('scheduled','published','draft')")
    linked = 0
    for m in ledger.query("SELECT id, posted_at FROM metrics WHERE platform='instagram' AND account=? AND post_id IS NULL",
                          (own,)):
        when = _parse(m["posted_at"])
        best = min(posts, key=lambda p: abs(_parse(p["scheduled_at"]) - when), default=None)
        if best and abs(_parse(best["scheduled_at"]) - when) <= timedelta(hours=window_hours):
            ledger.update("metrics", m["id"], post_id=best["id"])
            linked += 1
    return linked
