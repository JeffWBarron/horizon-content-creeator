"""Highlights, captions and the FFmpeg renderer on synthetic footage."""

from hce.captions import ass_escape, chunk_words, strip_emoji
from hce.highlights import detect
from hce.media import probe
from hce.render import RenderJob, SourceSegment, render
from hce.transcribe import Segment, Transcript, Word, to_scribe_json, to_srt


def test_detects_the_planted_action_bursts(footage):
    info = probe(footage)
    found = detect(footage, info.duration, None, [], 2, (6, 14), None)
    assert len(found) == 2
    peaks = sorted(h.peak for h in found)
    assert 8.5 <= peaks[0] <= 12.5
    assert 20.5 <= peaks[1] <= 24.5
    for h in found:
        assert 6 <= h.duration <= 14
        assert h.reasons


def test_highlights_do_not_overlap(footage):
    info = probe(footage)
    found = sorted(detect(footage, info.duration, None, [], 4, (6, 10), None), key=lambda h: h.start)
    for a, b in zip(found, found[1:]):
        assert a.end <= b.start + 0.01


def test_markers_file_wins(footage, tmp_path):
    clip = tmp_path / "marked.mp4"
    clip.symlink_to(footage)
    (tmp_path / "marked.markers.txt").write_text("0:04 boss kill\n")
    info = probe(clip)
    found = detect(clip, info.duration, None, [], 3, (6, 8), None)
    marked = [h for h in found if h.start <= 4.0 <= h.end]
    assert marked, "the creator marker should always produce a clip"
    assert "creator marker: boss kill" in marked[0].reasons


def test_caption_helpers():
    assert strip_emoji("WAIT FOR THE CHEST 👀") == "WAIT FOR THE CHEST"
    assert "\\{" not in ass_escape("{bold}") and "{" not in ass_escape("{bold}")
    words = [Word(0.0, 0.3, "no"), Word(0.3, 0.6, "way"), Word(0.6, 0.9, "look"), Word(2.0, 2.4, "there")]
    chunks = chunk_words(words, max_words=3)
    assert [c[2] for c in chunks] == ["no way look", "there"]


def test_transcript_formats():
    t = Transcript("en", 5.0, [Segment(1.0, 2.0, "nice shot", [Word(1.0, 1.4, " nice"), Word(1.6, 2.0, " shot")])])
    scribe = to_scribe_json(t)
    assert [w["type"] for w in scribe["words"]] == ["word", "spacing", "word"]
    assert scribe["words"][0]["text"] == "nice"
    assert "00:00:00,000 --> 00:00:01,000" in to_srt(t, start=1.0)


def test_render_vertical_with_cold_open_captions_and_end_card(footage, settings, tmp_path):
    words = [Word(10.0, 10.4, "no"), Word(10.4, 10.8, "way"), Word(10.8, 11.2, "look")]
    job = RenderJob(
        segments=[SourceSegment(footage, 10.0, 1.0), SourceSegment(footage, 8.0, 6.0)],
        preset=settings.presets["vertical"], out_path=tmp_path / "out.mp4", brand=settings.brand,
        style=settings.style, game_name="Sky Raiders", hook_text="WAIT FOR IT 👀", cta_text="Play free",
        words=words, end_card_seconds=2.0, x264_preset="ultrafast", thumb_at=10.0, thumb_text="LOOT",
    )
    result = render(job)
    info = probe(result.path)
    assert (info.width, info.height) == (1080, 1920)
    assert abs(info.duration - 9.0) < 0.35
    assert info.has_audio
    assert result.thumb_path and result.thumb_path.stat().st_size > 1000


def test_render_landscape_fit(footage, settings, tmp_path):
    job = RenderJob(segments=[SourceSegment(footage, 0.0, 3.0)], preset=settings.presets["landscape"],
                    out_path=tmp_path / "wide.mp4", brand=settings.brand, style=settings.style,
                    x264_preset="ultrafast", watermark=False)
    info = probe(render(job).path)
    assert (info.width, info.height) == (1920, 1080)
