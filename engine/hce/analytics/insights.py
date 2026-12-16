"""What is working: best hours, best hashtags, best pillars, and whether worlds are growing."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import mean, median
from zoneinfo import ZoneInfo

from hce.config import Settings
from hce.db import Ledger
from hce.planner import _parse

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def engagement_rate(row: dict) -> float:
    """Interactions per 100 followers; comments weigh more than likes, views a little."""
    followers = max(int(row.get("followers") or 0), 1)
    score = (row.get("likes") or 0) + 3 * (row.get("comments") or 0) + 0.02 * (row.get("views") or 0)
    return 100.0 * score / followers


def best_hours(settings: Settings, ledger: Ledger, account: str | None = None, top: int = 4,
               min_samples: int = 3) -> list[dict]:
    account = account or settings.instagram.username
    rows = ledger.query("SELECT * FROM metrics WHERE platform='instagram' AND account=?", (account,))
    tz = ZoneInfo(settings.calendar.timezone)
    buckets: dict[tuple[int, int], list[float]] = defaultdict(list)
    for r in rows:
        local = _parse(r["posted_at"]).astimezone(tz)
        buckets[(local.weekday(), local.hour)].append(engagement_rate(r))
    if not rows:
        return []
    overall = median(engagement_rate(r) for r in rows)
    ranked = [
        {"weekday": d, "hour": h, "day": DAY_NAMES[d], "rate": round(mean(v), 3), "posts": len(v),
         "lift": round(mean(v) / overall, 2) if overall else None}
        for (d, h), v in buckets.items() if len(v) >= min_samples
    ]
    return sorted(ranked, key=lambda x: x["rate"], reverse=True)[:top]


def learned_slots(settings: Settings, ledger: Ledger) -> list[tuple[int, int]]:
    if not settings.calendar.learn_from_analytics:
        return []
    return [(b["weekday"], b["hour"]) for b in best_hours(settings, ledger) if (b["lift"] or 0) >= 1.15]


def top_hashtags(ledger: Ledger, accounts: list[str] | None = None, top: int = 12, min_uses: int = 2) -> list[dict]:
    sql = "SELECT * FROM metrics WHERE platform='instagram'"
    rows = ledger.query(sql)
    if accounts:
        rows = [r for r in rows if r["account"] in accounts]
    if not rows:
        return []
    baseline = median(engagement_rate(r) for r in rows) or 1.0
    uses: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        for tag in r.get("hashtags") or []:
            uses[tag.lower()].append(engagement_rate(r))
    ranked = [{"hashtag": t, "uses": len(v), "lift": round(mean(v) / baseline, 2)} for t, v in uses.items()
              if len(v) >= min_uses]
    return sorted(ranked, key=lambda x: x["lift"], reverse=True)[:top]


def pillar_performance(ledger: Ledger) -> list[dict]:
    rows = ledger.query(
        """SELECT p.pillar, p.game_id, m.likes, m.comments, m.views, m.followers
           FROM metrics m JOIN posts p ON p.id = m.post_id"""
    )
    groups: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        groups[r["pillar"] or "?"].append(engagement_rate(r))
    return sorted(({"pillar": k, "posts": len(v), "rate": round(mean(v), 3)} for k, v in groups.items()),
                  key=lambda x: x["rate"], reverse=True)


def top_posts(ledger: Ledger, account: str, limit: int = 5, video_only: bool = True) -> list[dict]:
    rows = ledger.query("SELECT * FROM metrics WHERE platform='instagram' AND account=?", (account,))
    if video_only:
        rows = [r for r in rows if r.get("is_video")]
    for r in rows:
        r["rate"] = round(engagement_rate(r), 3)
        r["url"] = f"https://www.instagram.com/p/{r['ref']}/"
    return sorted(rows, key=lambda r: r["rate"], reverse=True)[:limit]


def world_trend(ledger: Ledger, game_id: str, days: int = 7) -> dict:
    rows = ledger.query("SELECT * FROM world_stats WHERE game_id=? ORDER BY captured_at", (game_id,))
    if not rows:
        return {}
    latest = rows[-1]
    cutoff = _parse(latest["captured_at"]) - timedelta(days=days)
    before = next((r for r in reversed(rows) if _parse(r["captured_at"]) <= cutoff), rows[0])
    trend = {}
    for key, value in (latest.get("stats") or {}).items():
        prev = (before.get("stats") or {}).get(key)
        trend[key] = {"now": value, "change": (value - prev) if prev is not None else None}
    return trend


def weekly_report(settings: Settings, ledger: Ledger) -> dict:
    now = datetime.now(timezone.utc)
    week_ago = (now - timedelta(days=7)).isoformat(timespec="seconds")
    posts = ledger.query("SELECT platform, status, COUNT(*) AS n FROM posts WHERE created_at >= ? GROUP BY platform, status",
                         (week_ago,))
    pending = ledger.query("SELECT COUNT(*) AS n FROM posts WHERE status='pending_approval'")[0]["n"]
    own = settings.instagram.username
    data = {
        "generated_at": now.isoformat(timespec="seconds"),
        "posts_last_7_days": posts,
        "pending_approval": pending,
        "best_hours": best_hours(settings, ledger) if own else [],
        "top_hashtags": top_hashtags(ledger, [own] if own else None),
        "pillars": pillar_performance(ledger),
        "top_posts": [{k: p[k] for k in ("url", "rate", "likes", "comments", "views")} for p in top_posts(ledger, own)]
        if own else [],
        "worlds": {gid: world_trend(ledger, gid) for gid in settings.games},
    }
    lines = [f"**{settings.brand.studio_name} weekly content report**", ""]
    made = sum(p["n"] for p in posts)
    lines.append(f"Posts created this week: {made} ({pending} waiting for approval)")
    for gid, trend in data["worlds"].items():
        if trend:
            parts = [f"{k} {v['now']:,.0f}" + (f" ({v['change']:+,.0f})" if v["change"] is not None else "")
                     for k, v in trend.items()]
            lines.append(f"{settings.games[gid].name}: " + ", ".join(parts))
    if data["best_hours"]:
        lines.append("Best times: " + ", ".join(f"{b['day']} {b['hour']:02d}:00 (x{b['lift']})" for b in data["best_hours"]))
    if data["top_hashtags"]:
        lines.append("Hashtags beating average: " + " ".join(h["hashtag"] for h in data["top_hashtags"][:6] if h["lift"] > 1))
    if data["pillars"]:
        lines.append("Pillars by engagement: " + ", ".join(f"{p['pillar']} {p['rate']}" for p in data["pillars"]))
    if data["top_posts"]:
        lines.append("Top post: " + data["top_posts"][0]["url"])
    data["markdown"] = "\n".join(lines)
    return data
