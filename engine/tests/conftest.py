from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from hce.config import load_settings
from hce.publishers.base import PublishResult

ROOT = Path(__file__).resolve().parents[2]
CHROMIUM = os.environ.get("HCE_CHROMIUM_PATH") or next(
    (p for p in ("/opt/pw-browsers/chromium",) if Path(p).exists()), None)


def _has_playwright_browser() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            b = pw.chromium.launch(**({"executable_path": CHROMIUM} if CHROMIUM else {}))
            b.close()
        return True
    except Exception:
        return False


needs_browser = pytest.mark.skipif(not _has_playwright_browser(), reason="Playwright Chromium not available")


@pytest.fixture(scope="session")
def footage(tmp_path_factory) -> Path:
    """30 s synthetic recording: calm test pattern with loud, strobing bursts at 9-11.5 s and 21-23.5 s."""
    out = tmp_path_factory.mktemp("footage") / "raid.mp4"
    burst = "(between(t,9,11.5)+between(t,21,23.5))"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=30",
        "-f", "lavfi", "-i", f"aevalsrc='0.03*sin(2*PI*220*t)+{burst}*0.7*sin(2*PI*660*t)*sin(2*PI*3*t)':s=48000:d=30",
        "-filter_complex", f"[0:v]negate=enable='{burst}*lt(mod(t,0.4),0.2)'[v]",
        "-map", "[v]", "-map", "1:a", "-ac", "2", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out),
    ], check=True)
    return out


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("HCE_", "POSTIZ_", "MIXPOST_", "HYPERFRAMES_")) or key == "INSTAGRAM_USERNAME":
            monkeypatch.delenv(key)
    cfg = tmp_path / "config"
    shutil.copytree(ROOT / "config", cfg)
    # the suite runs against two fixed test games, not the studio's real catalog
    shutil.copy(Path(__file__).parent / "fixtures" / "games.yaml", cfg / "games.yaml")
    s = load_settings(cfg, tmp_path / "data")
    s.transcribe = False
    s.use_claude = False
    s.motion_graphics = "ffmpeg"
    s.publisher = "none"
    s.x264_preset = "ultrafast"
    s.public_base_url = "http://testserver"
    s.chromium_path = CHROMIUM
    s.api_token = "test-token"
    s.ensure_dirs()
    return s


class RecordingPublisher:
    name = "recording"

    def __init__(self):
        self.requests = []

    def publish(self, req):
        self.requests.append(req)
        status = {"draft": "draft", "schedule": "scheduled", "now": "published"}[req.mode]
        return PublishResult(ok=True, remote_id=f"remote-{req.post_id}", status=status)

    def list_channels(self):
        return [{"id": "c1", "name": "test"}]


@pytest.fixture
def publisher():
    return RecordingPublisher()
