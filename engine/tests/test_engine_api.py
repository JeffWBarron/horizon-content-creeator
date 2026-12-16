"""Footage in, reviewed and published posts out, through the HTTP API n8n uses."""

import html
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from hce.api import create_app
from hce.pipeline import Engine
from hce.planner import _parse

H = {"X-HCE-Token": "test-token"}


def wait_for(client, job_id, timeout=240):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/jobs/{job_id}", headers=H).json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.5)
    raise TimeoutError(job_id)


@pytest.fixture
def api(settings, publisher):
    engine = Engine(settings, publisher=publisher)
    with TestClient(create_app(settings, engine)) as client:
        yield client, engine


def test_auth_and_health(api):
    client, _ = api
    assert client.get("/health").json()["ok"] is True
    assert client.get("/posts").status_code == 401
    assert client.get("/posts", headers={"X-HCE-Token": "wrong"}).status_code == 401
    assert client.post("/ingest", headers=H, json={"game_id": "nope", "path": "x.mp4"}).status_code == 404


def test_ingest_review_approve_publish(api, footage, publisher):
    client, engine = api
    job = client.post("/ingest", headers=H, json={"game_id": "sky-raiders", "path": str(footage), "clips": 2,
                                                   "platforms": ["tiktok", "x"]}).json()
    result = wait_for(client, job["job_id"])
    assert result["status"] == "done", result.get("error")
    clips = result["result"]["clips"]
    assert len(clips) == 2
    pending = client.get("/posts?status=pending_approval", headers=H).json()
    assert len(pending) == 4 and {p["platform"] for p in pending} == {"tiktok", "x"}
    assert not publisher.requests, "nothing is published before approval"

    # the same file again is skipped by fingerprint
    again = wait_for(client, client.post("/ingest", headers=H, json={"game_id": "sky-raiders",
                                                                      "path": str(footage)}).json()["job_id"])
    assert again["result"]["skipped"] == "already processed"

    # each post is announced once
    announced = client.post("/posts/notify", headers=H).json()
    assert len(announced) == 4 and client.post("/posts/notify", headers=H).json() == []

    # tiktok slots never collide within the minimum gap
    times = sorted(_parse(p["scheduled_at"]) for p in pending if p["platform"] == "tiktok")
    assert times[1] - times[0] >= timedelta(hours=3)

    post = next(p for p in pending if p["platform"] == "tiktok")
    review = post["review_url"].replace("http://testserver", "")
    page = client.get(review)
    assert page.status_code == 200 and "Approve" in page.text
    assert html.escape(post["caption"].split("\n")[0]) in page.text
    assert client.get(review[:-4] + "0000").status_code == 403
    video = client.get(review.replace("?sig", "/video?sig"))
    assert video.status_code == 200 and video.headers["content-type"] == "video/mp4"
    assert client.get(review.replace("?sig", "/thumb?sig")).status_code == 200

    done = client.post(review.replace("?sig", "/approve?sig"))
    assert done.status_code == 200 and "scheduled" in done.text
    req = publisher.requests[-1]
    assert req.platform == "tiktok" and req.mode == "schedule"
    assert req.media[0].is_file() and req.media[0].suffix == ".mp4"
    assert post["hashtags"][0] in req.caption, "hashtags are appended to the caption"
    assert req.scheduled_at > datetime.now(timezone.utc) + timedelta(minutes=9)

    other = next(p for p in pending if p["platform"] == "x")
    assert client.post(f"/posts/{other['id']}/reject", headers=H).json()["status"] == "rejected"
    statuses = {p["id"]: p["status"] for p in client.get("/posts", headers=H).json()}
    assert statuses[post["id"]] == "scheduled" and statuses[other["id"]] == "rejected"

    report = client.get("/analytics/report?format=markdown", headers=H)
    assert "weekly content report" in report.text


def test_publish_failure_is_recorded_and_retryable(settings, footage):
    class Flaky:
        name = "flaky"
        calls = 0

        def publish(self, req):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise RuntimeError("Postiz is down")
            from hce.publishers.base import PublishResult
            return PublishResult(ok=True, remote_id="r1", status="scheduled")

        def list_channels(self):
            return []

    settings.approval_required = False
    engine = Engine(settings, publisher=Flaky())
    out = engine.ingest(footage, "neon-drift", "highlight", ["instagram"], clips=1)
    post = out["clips"][0]["posts"][0]
    assert post["status"] == "failed" and "Postiz is down" in post["error"]
    assert engine.approve(post["id"])["status"] == "scheduled"


def test_inbox_scan_routes_pillars_and_archives(settings, footage):
    engine = Engine(settings)
    hero = settings.inbox_dir / "neon-drift" / "hero"
    hero.mkdir(parents=True)
    (hero / "trailer.mp4").write_bytes(footage.read_bytes())
    (settings.inbox_dir / "not-a-game").mkdir()
    report = engine.scan_inbox(quiet_seconds=0)
    assert not report["failed"]
    assert report["processed"][0]["pillar"] == "hero"
    clip = report["processed"][0]["clips"][0]
    assert (clip["start"], clip["end"]) == (0.0, pytest.approx(30.0, abs=0.2)), "hero films are never re-cut"
    assert any(s.get("reason") == "folder name is not a game id" for s in report["skipped"])
    assert not (hero / "trailer.mp4").exists()
    assert list((settings.inbox_dir / "_done" / "neon-drift").glob("*trailer.mp4"))


def test_unpublished_game_holds_footage(settings, footage):
    settings.games["sky-raiders"] = settings.games["sky-raiders"].model_copy(update={"status": "unpublished"})
    engine = Engine(settings)
    clip = settings.inbox_dir / "sky-raiders" / "run.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(footage.read_bytes())
    report = engine.scan_inbox(quiet_seconds=0)
    assert not report["processed"] and not report["failed"]
    assert any(s.get("reason", "").startswith("game is unpublished") for s in report["skipped"])
    assert clip.exists(), "held footage stays in the inbox for when the world is back"
    with pytest.raises(ValueError, match="unpublished"):
        engine.ingest(clip, "sky-raiders")
    assert engine.ledger.posts() == []


def test_broken_file_goes_to_failed(settings):
    engine = Engine(settings)
    bad = settings.inbox_dir / "sky-raiders" / "broken.mp4"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"not a video")
    report = engine.scan_inbox(quiet_seconds=0)
    assert report["failed"] and report["failed"][0]["path"].endswith("broken.mp4")
    errors = list((settings.inbox_dir / "_failed" / "sky-raiders").glob("*.error.txt"))
    assert errors
