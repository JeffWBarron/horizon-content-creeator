import json
import socket
import threading
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml

from hce.analytics.insights import best_hours, learned_slots, top_hashtags, weekly_report
from hce.analytics.instagram import link_own_posts, sync
from hce.capture import capture_pages, parse_stats, snapshot_world
from hce.db import Ledger
from hce.kits import import_style, make_kit
from hce.transcribe import Segment, Transcript, Word

from .conftest import ROOT, needs_browser


# ---------------------------------------------------------------------------- analytics
def seed_metrics(settings, ledger):
    """Six weeks of studio posts: Friday 18:00 posts and #bossfight posts do 3x better."""
    settings.instagram.username = "horizonstudio"
    tz = ZoneInfo(settings.calendar.timezone)
    start = datetime(2026, 1, 5, tzinfo=tz)  # Monday
    n = 0
    for week in range(6):
        for day, hour, tags in ((0, 12, ["#skyraiders"]), (2, 9, ["#skyraiders", "#vr"]),
                                (4, 18, ["#skyraiders", "#bossfight"]), (6, 15, ["#vr"])):
            when = (start + timedelta(weeks=week, days=day, hours=hour)).astimezone(timezone.utc)
            boost = 3 if (day == 4 or "#bossfight" in tags) else 1
            ledger.upsert_metric(platform="instagram", account="horizonstudio", ref=f"P{n:04d}",
                                 posted_at=when.isoformat(), likes=40 * boost, comments=4 * boost,
                                 views=2000 * boost, followers=5000, hashtags=tags, caption="clip",
                                 is_video=True, fetched_at=when.isoformat())
            n += 1


def test_best_hours_and_learned_slots(settings):
    ledger = Ledger(settings.db_path)
    seed_metrics(settings, ledger)
    best = best_hours(settings, ledger)
    assert (best[0]["day"], best[0]["hour"]) == ("Fri", 18) and best[0]["lift"] > 2
    assert (4, 18) in learned_slots(settings, ledger)
    settings.calendar.learn_from_analytics = False
    assert learned_slots(settings, ledger) == []


def test_top_hashtags_and_report(settings):
    ledger = Ledger(settings.db_path)
    seed_metrics(settings, ledger)
    tags = top_hashtags(ledger, ["horizonstudio"])
    assert tags[0]["hashtag"] == "#bossfight"
    ledger.insert("world_stats", game_id="sky-raiders", captured_at="2026-02-01T06:00:00+00:00",
                  title="Sky Raiders", stats={"visits": 10000}, image=None)
    ledger.insert("world_stats", game_id="sky-raiders", captured_at="2026-02-08T06:00:00+00:00",
                  title="Sky Raiders", stats={"visits": 12500}, image=None)
    md = weekly_report(settings, ledger)["markdown"]
    assert "Fri 18:00" in md and "#bossfight" in md and "visits 12,500 (+2,500)" in md


def test_instagram_sync_and_linking(settings):
    ledger = Ledger(settings.db_path)
    settings.instagram.username = "horizonstudio"
    settings.instagram.request_delay_seconds = 0
    when = datetime(2026, 3, 6, 23, 10)
    post_id = ledger.insert("posts", platform="instagram", game_id="sky-raiders", pillar="highlight",
                            scheduled_at="2026-03-06T23:00:00+00:00", status="scheduled")
    fake_post = SimpleNamespace(shortcode="ABC123", date_utc=when, likes=120, comments=14, is_video=True,
                                video_view_count=9000, caption_hashtags=["skyraiders"], caption="wow #skyraiders")
    profile = SimpleNamespace(followers=5000, get_posts=lambda: iter([fake_post]))
    result = sync(settings, ledger, loader=object(), profile_fn=lambda loader, name: profile)
    assert result["posts"] == 1 and result["linked_to_ledger"] == 1
    row = ledger.query("SELECT * FROM metrics")[0]
    assert row["post_id"] == post_id and row["hashtags"] == ["#skyraiders"] and row["views"] == 9000
    assert link_own_posts(settings, ledger) == 0, "already linked"


# ---------------------------------------------------------------------------- kits
def test_video_use_kit_lays_out_footage_transcripts_and_draft_edl(settings, footage, monkeypatch):
    words = [Word(9.2, 9.6, " no"), Word(9.6, 10.0, " way"), Word(21.5, 22.0, " legendary")]
    fake = Transcript("en", 30.0, [Segment(9.2, 10.0, "no way", words[:2]), Segment(21.5, 22.0, "legendary", words[2:])])
    monkeypatch.setattr("hce.kits.load_or_transcribe", lambda *a, **k: fake)
    kit = make_kit(settings, Ledger(settings.db_path), "video-use", "sky-raiders", sources=[footage],
                   target_seconds=20)
    root = Path(kit["dir"])
    edit = root / "footage" / "edit"
    scribe = json.loads((edit / "transcripts" / "raid.json").read_text())
    assert [w["type"] for w in scribe["words"]] == ["word", "word", "spacing", "word"]  # gap only before "legendary"
    edl = json.loads((edit / "edl.json").read_text())
    assert edl["version"] == 1 and edl["sources"]["raid"].endswith("raid.mp4")
    assert edl["ranges"][0]["beat"] == "HOOK" and edl["total_duration_s"] <= 23
    assert (root / "footage" / "raid.mp4").exists()
    assert "Session 0" in (edit / "project.md").read_text()
    assert "do not re-transcribe" in kit["prompt"] and kit["hero_inbox"] in kit["prompt"]
    brief = (root / "BRIEF.md").read_text()
    assert "Sky Raiders" in brief and "Play Sky Raiders free" in brief


@pytest.mark.parametrize("kind,opts,expect", [
    ("openmontage", {"pipeline": "trailer"}, "Cinematic pipeline"),
    ("hyperframes", {}, "window.__timelines"),
    ("shotcraft", {"capture": False}, "--concurrency=1"),
])
def test_other_kits_write_brief_and_prompt(settings, kind, opts, expect):
    kit = make_kit(settings, Ledger(settings.db_path), kind, "neon-drift", **opts)
    assert expect in kit["prompt"]
    assert (Path(kit["dir"]) / "PROMPT.txt").read_text().strip() == kit["prompt"]
    assert "neon-drift/hero" in kit["prompt"]
    if kind == "hyperframes":
        html = (Path(kit["dir"]) / "example-end-card" / "index.html").read_text()
        assert 'data-composition-id="main"' in html


def test_reav_kit_uses_top_posts_and_style_import(settings):
    ledger = Ledger(settings.db_path)
    seed_metrics(settings, ledger)
    kit = make_kit(settings, ledger, "reav", "sky-raiders", download=False)
    brief = (Path(kit["dir"]) / "BRIEF.md").read_text()
    assert "https://www.instagram.com/p/" in brief and "instagram.com/p/" in kit["prompt"]
    schema = (Path(kit["dir"]) / "STYLE_SCHEMA.md").read_text()
    assert "caption_words_per_chunk" in schema

    proposal = Path(kit["dir"]) / "style.proposed.yaml"
    proposal.write_text("hook_seconds: 1.8\ncaption_words_per_chunk: 2\nsource: reav\nnotes: measured\n")
    style, target = import_style(settings, proposal)
    assert style.hook_seconds == 1.8 and style.end_card_seconds == settings.style.end_card_seconds
    assert yaml.safe_load(target.read_text())["caption_words_per_chunk"] == 2
    assert list(target.parent.glob("style.yaml.bak-*"))
    proposal.write_text("loudness_lufs: 3\n")
    with pytest.raises(Exception, match="loudness_lufs"):
        import_style(settings, proposal)


# ---------------------------------------------------------------------------- capture
def test_parse_stats():
    assert parse_stats("12.5K visits · 3,400 Favorites · 87 players online") == \
        {"visits": 12500, "favorites": 3400, "players": 87}


@pytest.fixture
def world_site(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text(
        '<html><head><title>x</title><meta property="og:title" content="Sky Raiders">'
        '<meta property="og:description" content="Loot floating islands">'
        '<meta property="og:image" content="/art.png"></head>'
        '<body><h1>Sky Raiders</h1><p>12.5K visits</p><p>3,400 favorites</p></body></html>')
    (site / "art.png").write_bytes((ROOT / "engine" / "tests" / "data" / "art.png").read_bytes()
                                   if (ROOT / "engine" / "tests" / "data" / "art.png").exists() else _png())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = ThreadingHTTPServer(("127.0.0.1", port), partial(SimpleHTTPRequestHandler, directory=str(site)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}/"
    server.shutdown()


def _png() -> bytes:
    import subprocess

    return subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=purple:s=64x64", "-frames:v", "1",
                           "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True, check=True).stdout


@needs_browser
def test_snapshot_world_reads_stats_and_key_art(settings, world_site, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    game = settings.game("sky-raiders")
    game.world_url = world_site
    snap = snapshot_world(settings, game)
    assert snap["title"] == "Sky Raiders" and snap["stats"] == {"visits": 12500, "favorites": 3400}
    assert Path(snap["screenshot"]).stat().st_size > 1000
    assert snap["key_art"] and snap["key_art"].endswith("key-art.png")

    from hce.pipeline import Engine

    engine = Engine(settings)
    assert engine.key_art(game) == Path(snap["key_art"]), "captured key art feeds the end card"
    shots = capture_pages(settings, [world_site], settings.data_dir / "pages")
    assert len(shots) == 2 and all(p.stat().st_size > 1000 for p in shots)


# ---------------------------------------------------------------------------- n8n
def test_n8n_workflows_are_wired():
    for path in sorted((ROOT / "n8n" / "workflows").glob("*.json")):
        wf = json.loads(path.read_text())
        names = {n["name"] for n in wf["nodes"]}
        assert len(names) == len(wf["nodes"]), f"{path.name}: duplicate node names"
        for source, outputs in wf["connections"].items():
            assert source in names, f"{path.name}: {source}"
            for branch in outputs["main"]:
                for link in branch:
                    assert link["node"] in names, f"{path.name}: {link['node']}"
        triggers = [n for n in wf["nodes"] if n["type"].endswith(("Trigger", "webhook"))]
        assert triggers, f"{path.name} has no trigger"
        text = path.read_text()
        assert "HCE_ENGINE_URL" in text and "X-HCE-Token" in text
