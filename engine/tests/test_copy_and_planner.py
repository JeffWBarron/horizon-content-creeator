from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hce.copywriter import CopyPack, PlatformCopy, full_caption, write_copy
from hce.planner import next_free_slot, parse_slot

CLIP = {"source": "raid.mp4", "start": 9.0, "end": 21.0, "duration": 12.0,
        "why_it_was_picked": ["sudden audio spike"], "transcript": "no way look at that"}


# ---------------------------------------------------------------------------- copy
def test_template_copy_respects_platform_limits(settings):
    game = settings.game("sky-raiders")
    pack = write_copy(settings, game, "highlight", ["tiktok", "instagram", "youtube", "x"], CLIP)
    assert len(pack.hook_text) <= 38 and len(pack.thumbnail_text) <= 22
    posts = {p.platform: p for p in pack.posts}
    assert set(posts) == {"tiktok", "instagram", "youtube", "x"}
    for name, post in posts.items():
        cfg = settings.platform(name)
        assert len(post.hashtags) <= cfg.max_hashtags
        assert len(full_caption(post)) <= cfg.caption_max_chars
        assert post.hashtags[0] == game.hashtags[0], "the game's own tag always comes first"
    assert posts["youtube"].title and len(posts["youtube"].title) <= settings.platform("youtube").title_max_chars
    assert not posts["x"].title


def test_long_game_names_use_short_name_in_hooks(settings):
    """Generic hooks for a long name would be cut mid-word on screen: they use short_name or drop out."""
    from hce.copywriter import GENERIC_HOOKS, HOOK_MAX, template_copy

    game = settings.game("sky-raiders").model_copy(
        update={"name": "Max & Min: The Great Egg Swap Deluxe", "short_name": "Max & Min", "hooks": [],
                "tagline": ""})
    for pillar in GENERIC_HOOKS:
        for i in range(8):
            pack = template_copy(settings, game, pillar, ["youtube"], {"source": f"{i}.mp4", "start": i}, [])
            assert len(pack.hook_text) <= HOOK_MAX and "…" not in pack.hook_text, (pillar, pack.hook_text)
            assert game.name in pack.posts[0].title
    hero = {template_copy(settings, game, "hero", ["youtube"], {"source": f"{i}.mp4", "start": i}, [])
            .hook_text for i in range(12)}
    assert "Max & Min" in hero
    # without a short name, hooks that cannot fit are skipped rather than cut
    no_short = game.model_copy(update={"short_name": None})
    for i in range(8):
        hook = template_copy(settings, no_short, "highlight", ["tiktok"], {"source": f"{i}.mp4", "start": i}, []).hook_text
        assert len(hook) <= HOOK_MAX and "…" not in hook



def test_template_copy_avoids_recent_hooks(settings):
    game = settings.game("sky-raiders")
    first = write_copy(settings, game, "highlight", ["tiktok"], CLIP).hook_text
    second = write_copy(settings, game, "highlight", ["tiktok"], CLIP, recent_hooks=[first]).hook_text
    assert first != second


class FakeMessages:
    def __init__(self, pack=None, stop_reason="end_turn"):
        self.pack, self.stop_reason, self.calls = pack, stop_reason, []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(stop_reason=self.stop_reason, parsed_output=self.pack,
                               stop_details=SimpleNamespace(category="cyber"))


def fake_client(messages):
    return SimpleNamespace(beta=SimpleNamespace(messages=messages))


def test_claude_copy_is_used_and_cleaned(settings):
    settings.use_claude = True
    game = settings.game("sky-raiders")
    long_caption = "Grapple. Glide. Loot. " * 200
    pack = CopyPack(hook_text="The island fell and we kept looting anyway", thumbnail_text="ISLAND DROP",
                    cta_text="Play Sky Raiders free",
                    posts=[PlatformCopy(platform="x", caption=long_caption,
                                        hashtags=["SkyRaiders", "#vr gaming", "#a", "#b", "#c"]),
                           PlatformCopy(platform="tiktok", caption="Would you jump? 👀",
                                        hashtags=["#SkyRaiders", "#fyp"], title="")])
    messages = FakeMessages(pack)
    out = write_copy(settings, game, "highlight", ["x", "tiktok"], CLIP, client=fake_client(messages))
    call = messages.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in call["betas"]
    assert call["output_format"] is CopyPack
    assert len(out.hook_text) <= 38
    x = next(p for p in out.posts if p.platform == "x")
    assert len(full_caption(x)) <= settings.platform("x").caption_max_chars
    assert x.hashtags == ["#SkyRaiders", "#MetaHorizon"], "X keeps 2 tags: the game's and the studio's"
    tiktok = next(p for p in out.posts if p.platform == "tiktok")
    assert tiktok.hashtags[:2] == ["#SkyRaiders", "#MetaHorizon"] and "#fyp" in tiktok.hashtags
    assert tiktok.title, "TikTok gets a title even when the model leaves it empty"


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
def test_claude_refusal_or_cutoff_falls_back_to_templates(settings, stop_reason):
    settings.use_claude = True
    game = settings.game("sky-raiders")
    out = write_copy(settings, game, "highlight", ["tiktok"], CLIP,
                     client=fake_client(FakeMessages(None, stop_reason)))
    assert out.posts[0].caption and out.posts[0].platform == "tiktok"


def test_claude_errors_never_block_the_pipeline(settings):
    settings.use_claude = True

    class Boom:
        def parse(self, **_):
            raise ConnectionError("network down")

    out = write_copy(settings, settings.game("neon-drift"), "update", ["instagram"], CLIP, client=fake_client(Boom()))
    assert out.posts[0].caption


# ---------------------------------------------------------------------------- planner
def test_parse_slot():
    assert parse_slot("Fri 18:30") == ([4], datetime(2026, 1, 1, 18, 30).time())
    assert parse_slot("Weekends 11:00")[0] == [5, 6]
    with pytest.raises(ValueError):
        parse_slot("Someday 10:00")


def test_next_free_slot_uses_calendar_and_gap(settings):
    settings.calendar.slots = {"tiktok": ["Daily 12:00", "Daily 18:00"]}
    settings.calendar.min_gap_hours = 3
    tz = ZoneInfo(settings.calendar.timezone)
    now = datetime(2026, 3, 2, 9, 0, tzinfo=tz)  # a Monday morning
    first = next_free_slot(settings, "tiktok", [], now=now)
    assert first.astimezone(tz) == datetime(2026, 3, 2, 12, 0, tzinfo=tz)
    second = next_free_slot(settings, "tiktok", [first], now=now)
    assert second.astimezone(tz) == datetime(2026, 3, 2, 18, 0, tzinfo=tz)
    third = next_free_slot(settings, "tiktok", [first, second], now=now)
    assert third.astimezone(tz) == datetime(2026, 3, 3, 12, 0, tzinfo=tz)
    assert third.tzinfo is not None and third.utcoffset() == timedelta(0)


def test_learned_slots_are_added(settings):
    settings.calendar.slots = {"x": ["Daily 18:00"]}
    tz = ZoneInfo(settings.calendar.timezone)
    now = datetime(2026, 3, 2, 9, 0, tzinfo=tz)
    slot = next_free_slot(settings, "x", [], now=now, learned=[(0, 10)])  # Monday 10:00 performs best
    assert slot.astimezone(tz) == datetime(2026, 3, 2, 10, 0, tzinfo=tz)


def test_full_calendar_queues_after_last_post(settings):
    settings.calendar.slots = {"x": ["Mon 18:00"]}
    settings.calendar.horizon_days = 2
    now = datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc)
    taken = [next_free_slot(settings, "x", [], now=now)]
    later = next_free_slot(settings, "x", taken, now=now)
    assert later - taken[0] >= timedelta(hours=settings.calendar.min_gap_hours)
