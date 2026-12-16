"""Postiz against a mocked public API; Mixpost against a fake Mixpost driven by real Playwright."""

import json
import socket
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from html import escape

import httpx
import pytest

from hce.publishers.base import PublisherError, PublishRequest
from hce.publishers.mixpost import MixpostPublisher
from hce.publishers.postiz import PostizPublisher

from .conftest import CHROMIUM, needs_browser

WHEN = datetime(2026, 3, 6, 23, 0, tzinfo=timezone.utc)


def make_request(tmp_path, platform="tiktok", mode="schedule", **kw) -> PublishRequest:
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 2048)
    defaults = dict(post_id=7, platform=platform, media=[media], caption="Would you jump? 👀\n\n#SkyRaiders",
                    scheduled_at=WHEN, mode=mode, title="WAIT FOR IT | Sky Raiders",
                    first_comment="Play here: https://example.com", hashtags=["#SkyRaiders", "#VRGaming"])
    defaults.update(kw)
    return PublishRequest(**defaults)


# ---------------------------------------------------------------------------- Postiz
class FakePostiz:
    def __init__(self):
        self.posts, self.uploads = [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "pk_test"
        path = request.url.path
        if path.endswith("/integrations"):
            return httpx.Response(200, json=[
                {"id": "tt-1", "name": "Studio TikTok", "identifier": "tiktok", "disabled": False},
                {"id": "yt-old", "name": "Old channel", "identifier": "youtube", "disabled": True},
                {"id": "yt-1", "name": "Studio YouTube", "identifier": "youtube", "disabled": False},
                {"id": "x-1", "name": "Studio X", "identifier": "x", "disabled": False},
            ])
        if path.endswith("/upload"):
            assert b'filename="clip.mp4"' in request.content
            self.uploads.append(request)
            return httpx.Response(200, json={"id": f"m{len(self.uploads)}", "path": "https://cdn/x/clip.mp4"})
        if path.endswith("/posts"):
            body = json.loads(request.content)
            self.posts.append(body)
            return httpx.Response(200, json=[{"postId": "post-99", "integration": body["posts"][0]["integration"]["id"]}])
        return httpx.Response(404, json={"error": path})


@pytest.fixture
def postiz(settings):
    fake = FakePostiz()
    client = httpx.Client(transport=httpx.MockTransport(fake))
    return fake, PostizPublisher("http://postiz/api/public/v1", "pk_test", settings.platforms, client=client)


def test_postiz_schedules_tiktok_with_required_settings(postiz, tmp_path):
    fake, pub = postiz
    result = pub.publish(make_request(tmp_path))
    assert (result.ok, result.remote_id, result.status) == (True, "post-99", "scheduled")
    body = fake.posts[0]
    assert body["type"] == "schedule" and body["date"] == "2026-03-06T23:00:00Z"
    post = body["posts"][0]
    assert post["integration"] == {"id": "tt-1"}
    assert post["value"][0]["image"] == [{"id": "m1", "path": "https://cdn/x/clip.mp4"}]
    assert post["value"][1]["content"].startswith("Play here"), "first comment becomes a reply"
    s = post["settings"]
    assert s["__type"] == "tiktok" and s["privacy_level"] and s["content_posting_method"]
    assert s["title"] == "WAIT FOR IT | Sky Raiders"


def test_postiz_skips_disabled_channels_and_sets_youtube_tags(postiz, tmp_path):
    fake, pub = postiz
    pub.publish(make_request(tmp_path, platform="youtube", mode="draft"))
    post = fake.posts[0]["posts"][0]
    assert fake.posts[0]["type"] == "draft"
    assert post["integration"]["id"] == "yt-1"
    assert {"value": "SkyRaiders", "label": "SkyRaiders"} in post["settings"]["tags"]


def test_postiz_config_overrides_and_pinned_channel(settings, tmp_path):
    fake = FakePostiz()
    settings.platforms["x"].postiz_integration_id = "x-1"
    settings.platforms["x"].settings = {"who_can_reply_post": "following"}
    pub = PostizPublisher("http://postiz/api/public/v1", "pk_test", settings.platforms,
                          client=httpx.Client(transport=httpx.MockTransport(fake)))
    pub.publish(make_request(tmp_path, platform="x", mode="now"))
    post = fake.posts[0]["posts"][0]
    assert fake.posts[0]["type"] == "now"
    assert post["settings"] == {"who_can_reply_post": "following", "__type": "x"}


def test_postiz_reports_missing_channel(postiz, tmp_path):
    _, pub = postiz
    with pytest.raises(PublisherError, match="no connected Postiz channel for threads"):
        pub.publish(make_request(tmp_path, platform="threads"))


def test_postiz_needs_a_key(settings):
    with pytest.raises(PublisherError, match="POSTIZ_API_KEY"):
        PostizPublisher("http://postiz", None, settings.platforms)


# ---------------------------------------------------------------------------- Mixpost
def _fake_mixpost():
    from fastapi import FastAPI, Form, Request
    from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

    app = FastAPI()
    state = {"uploads": [], "stored": [], "scheduled": [], "sessions": set()}
    xsrf = "eyJpdiI6IjEyMyJ9=="  # Laravel's cookie is URL-encoded; the header must carry the decoded value

    def authed(request: Request) -> bool:
        return request.cookies.get("mixpost_session") in state["sessions"]

    def check_xsrf(request: Request) -> None:
        assert request.headers.get("x-xsrf-token") == xsrf, "X-XSRF-TOKEN must match the cookie"

    @app.get("/mixpost/login", response_class=HTMLResponse)
    def login_form():
        resp = HTMLResponse('<form method="post" action="/mixpost/login"><input type="email" name="email">'
                            '<input type="password" name="password"><button type="submit">Log in</button></form>')
        resp.set_cookie("XSRF-TOKEN", urllib.parse.quote(xsrf))
        return resp

    @app.post("/mixpost/login")
    def login(email: str = Form(...), password: str = Form(...)):
        if (email, password) != ("studio@example.com", "secret"):
            return RedirectResponse("/mixpost/login", status_code=302)
        sid = uuid.uuid4().hex
        state["sessions"].add(sid)
        resp = RedirectResponse("/mixpost", status_code=302)
        resp.set_cookie("mixpost_session", sid)
        return resp

    @app.get("/mixpost", response_class=HTMLResponse)
    def dashboard():
        return "<h1>Dashboard</h1>"

    @app.get("/mixpost/accounts", response_class=HTMLResponse)
    def accounts(request: Request):
        if not authed(request):
            return RedirectResponse("/mixpost/login", status_code=302)
        page = {"component": "Accounts/Index", "props": {"accounts": [
            {"id": 3, "name": "Studio X", "provider": "twitter"},
            {"id": 4, "name": "Studio Page", "provider": "facebook_page"}]}}
        return f'<div id="app" data-page="{escape(json.dumps(page))}"></div>'

    @app.post("/mixpost/media/upload")
    async def upload(request: Request):
        assert authed(request)
        check_xsrf(request)
        form = await request.form()
        state["uploads"].append(form["file"].filename)
        return {"id": 41, "name": form["file"].filename}

    @app.post("/mixpost/posts/store")
    async def store(request: Request):
        assert authed(request)
        check_xsrf(request)
        body = await request.json()
        if not body.get("accounts"):
            return RedirectResponse("/mixpost/posts/create", status_code=302)
        state["stored"].append(body)
        return RedirectResponse(f"/mixpost/posts/{uuid.uuid4()}", status_code=302)

    @app.post("/mixpost/posts/schedule/{post_uuid}")
    async def schedule(post_uuid: str, request: Request):
        assert authed(request)
        check_xsrf(request)
        state["scheduled"].append((post_uuid, await request.json()))
        return JSONResponse({"scheduled": True})

    return app, state


@pytest.fixture(scope="module")
def mixpost_server():
    import uvicorn

    app, state = _fake_mixpost()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", state
    server.should_exit = True
    thread.join(timeout=5)


@needs_browser
def test_mixpost_logs_in_uploads_stores_and_schedules(settings, mixpost_server, tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    base, state = mixpost_server
    pub = MixpostPublisher(base, "studio@example.com", "secret", settings.platforms, "America/New_York",
                           chromium_path=CHROMIUM)
    assert {"id": 3, "name": "Studio X", "provider": "twitter"} in pub.list_channels()
    result = pub.publish(make_request(tmp_path, platform="x"))
    assert result.ok and result.status == "scheduled" and len(result.remote_id) == 36
    stored = state["stored"][-1]
    assert stored["accounts"] == [3]
    assert (stored["date"], stored["time"]) == ("2026-03-06", "18:00"), "sent in the calendar's timezone"
    content = stored["versions"][0]["content"]
    assert content[0] == {"body": make_request(tmp_path).caption, "media": [41]}
    assert content[1]["body"].startswith("Play here")
    assert state["scheduled"][-1][1] == {"postNow": False}


@needs_browser
def test_mixpost_draft_mode_stops_before_scheduling(settings, mixpost_server, tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    base, state = mixpost_server
    before = len(state["scheduled"])
    pub = MixpostPublisher(base, "studio@example.com", "secret", settings.platforms, "America/New_York",
                           chromium_path=CHROMIUM)
    result = pub.publish(make_request(tmp_path, platform="facebook", mode="draft", first_comment=""))
    assert result.status == "draft"
    assert state["stored"][-1]["accounts"] == [4]
    assert len(state["scheduled"]) == before


@needs_browser
def test_mixpost_bad_password(settings, mixpost_server, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    base, _ = mixpost_server
    pub = MixpostPublisher(base, "studio@example.com", "wrong", settings.platforms, "UTC", chromium_path=CHROMIUM)
    with pytest.raises(PublisherError, match="login failed"):
        pub.list_channels()


def test_mixpost_needs_credentials(settings):
    with pytest.raises(PublisherError):
        MixpostPublisher("http://mixpost", None, None, settings.platforms, "UTC")
