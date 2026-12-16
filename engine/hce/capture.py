"""Browser capture with Playwright (microsoft/playwright).

* ``snapshot_world``: open a game's Horizon world page, read its title/description/og:image and any
  visible counters (visits, favorites, players...), save a screenshot and the key art. The key art
  becomes the end-card background; the counters are tracked daily to see whether posting moves plays.
* ``record_page``: record a browser session (web build, trailer page, store page) as footage.
* ``capture_pages``: full-page and viewport screenshots of URLs, the input a video-shotcraft kit needs.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import urljoin

from hce.config import Game, Settings
from hce.media import transcode_to_mp4

log = logging.getLogger(__name__)

STAT_RE = re.compile(
    r"(\d[\d,.]*\s*[KkMmBb]?)\s*(visits|plays|players|favorites|favourites|likes|ratings|reviews|followers|online)",
    re.IGNORECASE,
)
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def parse_count(text: str) -> Optional[float]:
    text = text.strip().replace(",", "").replace(" ", "")
    mult = {"k": 1e3, "m": 1e6, "b": 1e9}.get(text[-1:].lower(), 1)
    try:
        return float(text.rstrip("KkMmBb")) * mult
    except ValueError:
        return None


def parse_stats(text: str) -> dict[str, float]:
    stats: dict[str, float] = {}
    for number, label in STAT_RE.findall(text):
        value = parse_count(number)
        key = label.lower().replace("favourites", "favorites")
        if value is not None and key not in stats:
            stats[key] = value
    return stats


@contextmanager
def browser(settings: Settings, headless: bool = True) -> Iterator:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        kwargs = {"headless": headless}
        if settings.chromium_path:
            kwargs["executable_path"] = settings.chromium_path
        b = pw.chromium.launch(**kwargs)
        try:
            yield b
        finally:
            b.close()


def snapshot_world(settings: Settings, game: Game, timeout_ms: int = 45000) -> dict:
    if not game.world_url:
        raise ValueError(f"game {game.id} has no world_url")
    out_dir = settings.data_dir / "captures" / game.id
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    with browser(settings) as b:
        context = b.new_context(viewport={"width": 1280, "height": 800}, user_agent=USER_AGENT)
        page = context.new_page()
        page.goto(game.world_url, wait_until="domcontentloaded", timeout=timeout_ms)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass  # pages with long-polling never go idle; the DOM is enough
        meta = page.evaluate(
            """() => {
                const m = (n) => (document.querySelector(`meta[property="${n}"]`) ||
                                  document.querySelector(`meta[name="${n}"]`) || {}).content || null;
                return {title: m('og:title') || document.title, description: m('og:description'),
                        image: m('og:image'), text: document.body ? document.body.innerText : ''};
            }"""
        )
        shot = out_dir / f"page-{stamp}.png"
        page.screenshot(path=str(shot), full_page=False)
        key_art = None
        if meta.get("image"):
            try:
                resp = context.request.get(urljoin(page.url, meta["image"]), timeout=30000)
                if resp.ok:
                    ext = ".png" if "png" in (resp.headers.get("content-type") or "") else ".jpg"
                    for old in out_dir.glob("key-art.*"):
                        old.unlink()
                    key_art = out_dir / f"key-art{ext}"
                    key_art.write_bytes(resp.body())
            except Exception as exc:
                log.warning("could not download og:image for %s: %s", game.id, exc)
        context.close()
    return {
        "game_id": game.id,
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "title": meta.get("title"),
        "description": meta.get("description"),
        "stats": parse_stats(meta.get("text") or ""),
        "screenshot": str(shot),
        "key_art": str(key_art) if key_art else None,
    }


def record_page(settings: Settings, url: str, seconds: float, out: Path, width: int = 1280, height: int = 720,
                clicks: Optional[list[str]] = None, storage_state: Optional[Path] = None) -> Path:
    """Record a page for ``seconds`` (optionally clicking selectors first) and save it as MP4."""
    tmp = Path(tempfile.mkdtemp(prefix="hce-rec-"))
    try:
        with browser(settings) as b:
            kwargs = {"viewport": {"width": width, "height": height}, "record_video_dir": str(tmp),
                      "record_video_size": {"width": width, "height": height}, "user_agent": USER_AGENT}
            if storage_state and storage_state.exists():
                kwargs["storage_state"] = str(storage_state)
            context = b.new_context(**kwargs)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded")
            for selector in clicks or []:
                page.click(selector, timeout=15000)
            page.wait_for_timeout(int(seconds * 1000))
            video = page.video
            context.close()
            webm = Path(video.path())
        out.parent.mkdir(parents=True, exist_ok=True)
        return transcode_to_mp4(webm, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def capture_pages(settings: Settings, urls: list[str], out_dir: Path, width: int = 1440, height: int = 900) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    shots = []
    with browser(settings) as b:
        context = b.new_context(viewport={"width": width, "height": height}, device_scale_factor=2,
                                user_agent=USER_AGENT)
        for i, url in enumerate(urls, 1):
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            for suffix, full in (("viewport", False), ("full", True)):
                path = out_dir / f"page{i:02d}-{suffix}.png"
                page.screenshot(path=str(path), full_page=full)
                shots.append(path)
            page.close()
        context.close()
    return shots
