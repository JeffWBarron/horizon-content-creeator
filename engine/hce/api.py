"""HTTP API for n8n and reviewers.

Every route except /health and /review needs the ``X-HCE-Token`` header when HCE_API_TOKEN is set.
/review pages are opened from a chat message, so they are authorised by a per-post signature in the
link instead (see Engine.sign).

Long work (ingest, inbox scan, captures, Instagram sync, kits) runs as a job on one background worker,
so renders never compete for the CPU: POST returns ``{"job_id"}``, poll ``GET /jobs/{id}``, or pass
``callback_url`` to have the result POSTed back (an n8n Webhook node, for example).
"""

from __future__ import annotations

import html
import logging
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

from hce import __version__
from hce.config import Settings, get_settings
from hce.db import Ledger, utcnow
from hce.media import VIDEO_EXTENSIONS
from hce.pipeline import Engine

log = logging.getLogger(__name__)


class IngestRequest(BaseModel):
    game_id: str
    path: Optional[str] = Field(None, description="file already on the engine's disk (e.g. under data/inbox)")
    url: Optional[str] = Field(None, description="http(s) link to download first (Drive export, Dropbox ?dl=1...)")
    pillar: Optional[str] = None
    platforms: Optional[list[str]] = None
    clips: Optional[int] = Field(None, ge=1, le=10)
    force: bool = False
    callback_url: Optional[str] = None


class JobRequest(BaseModel):
    callback_url: Optional[str] = None


class CaptureRequest(JobRequest):
    game_ids: Optional[list[str]] = None


class SyncRequest(JobRequest):
    accounts: Optional[list[str]] = None


class KitRequest(JobRequest):
    kind: Literal["video-use", "openmontage", "shotcraft", "hyperframes", "reav"]
    game_id: str
    goal: Optional[str] = None
    sources: list[str] = Field(default_factory=list)
    preset: str = "vertical"
    options: dict[str, Any] = Field(default_factory=dict)


def create_app(settings: Optional[Settings] = None, engine: Optional[Engine] = None) -> FastAPI:
    settings = settings or get_settings()
    engine = engine or Engine(settings)
    ledger: Ledger = engine.ledger
    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hce-job")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        worker.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="Horizon Content Engine", version=__version__, lifespan=lifespan)
    app.state.engine = engine
    app.state.worker = worker

    def auth(x_hce_token: Optional[str] = Header(None)) -> None:
        if settings.api_token and x_hce_token != settings.api_token:
            raise HTTPException(401, "missing or wrong X-HCE-Token")

    def require_game(game_id: str) -> None:
        if game_id not in settings.games:
            raise HTTPException(404, f"unknown game '{game_id}'. Known: {', '.join(settings.games)}")

    def submit(kind: str, payload: dict, fn: Callable[[], Any], callback_url: Optional[str] = None) -> dict:
        job_id = uuid.uuid4().hex[:12]
        ledger.insert("jobs", id=job_id, kind=kind, status="queued", payload=payload)

        def run() -> None:
            ledger.update("jobs", job_id, status="running")
            try:
                result = fn()
                ledger.update("jobs", job_id, status="done", result=result)
            except Exception as exc:
                log.exception("job %s (%s) failed", job_id, kind)
                ledger.update("jobs", job_id, status="failed", error=str(exc)[:2000])
            if callback_url:
                try:
                    httpx.post(callback_url, json=ledger.get("jobs", job_id), timeout=20)
                except Exception as exc:
                    log.warning("callback to %s failed: %s", callback_url, exc)

        worker.submit(run)
        return {"job_id": job_id, "status": "queued"}

    def view(post_id: int) -> dict:
        try:
            return engine.post_view(post_id)
        except KeyError:
            raise HTTPException(404, f"post {post_id} not found") from None

    # ------------------------------------------------------------------ status
    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "version": __version__, "publisher": settings.publisher,
                "publish_mode": settings.publish_mode, "approval_required": settings.approval_required,
                "games": list(settings.games), "platforms": settings.enabled_platforms()}

    @app.get("/jobs/{job_id}", dependencies=[Depends(auth)])
    def job(job_id: str) -> dict:
        row = ledger.get("jobs", job_id)
        if not row:
            raise HTTPException(404, "job not found")
        return row

    @app.get("/jobs", dependencies=[Depends(auth)])
    def jobs(limit: int = 20) -> list[dict]:
        return ledger.query("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ footage
    @app.post("/ingest", dependencies=[Depends(auth)])
    def ingest(req: IngestRequest) -> dict:
        require_game(req.game_id)
        if not req.path and not req.url:
            raise HTTPException(422, "give path or url")
        if req.path:
            path = Path(req.path)
            if not path.is_absolute():
                path = settings.data_dir / path
            if not path.is_file():
                raise HTTPException(404, f"{path} not found on the engine")

        def work() -> dict:
            src = Path(req.path) if req.path else download(settings, req.url, req.game_id)
            if not src.is_absolute():
                src = settings.data_dir / src
            return engine.ingest(src, req.game_id, req.pillar, req.platforms, req.clips, req.force)

        return submit("ingest", req.model_dump(), work, req.callback_url)

    @app.post("/inbox/scan", dependencies=[Depends(auth)])
    def scan(req: Optional[JobRequest] = None) -> dict:
        return submit("inbox_scan", {}, engine.scan_inbox, req.callback_url if req else None)

    @app.get("/inbox", dependencies=[Depends(auth)])
    def inbox() -> dict:
        files = [str(p.relative_to(settings.inbox_dir)) for p in sorted(settings.inbox_dir.rglob("*"))
                 if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
                 and not p.relative_to(settings.inbox_dir).parts[0].startswith("_")]
        return {"waiting": files, "count": len(files)}

    # ------------------------------------------------------------------ posts
    @app.get("/posts", dependencies=[Depends(auth)])
    def posts(status: Optional[str] = None, limit: int = Query(100, le=500)) -> list[dict]:
        return [view(p["id"]) for p in ledger.posts(status, limit)]

    @app.get("/posts/{post_id}", dependencies=[Depends(auth)])
    def post(post_id: int) -> dict:
        return view(post_id)

    @app.post("/posts/notify", dependencies=[Depends(auth)])
    def notify(limit: int = 20) -> list[dict]:
        """Pending posts not yet announced (each is returned once). n8n turns these into chat messages."""
        return engine.claim_notifications(limit)

    @app.post("/posts/{post_id}/approve", dependencies=[Depends(auth)])
    def approve(post_id: int) -> dict:
        view(post_id)
        return engine.approve(post_id)

    @app.post("/posts/{post_id}/reject", dependencies=[Depends(auth)])
    def reject(post_id: int) -> dict:
        view(post_id)
        return engine.reject(post_id)

    @app.post("/posts/{post_id}/publish", dependencies=[Depends(auth)])
    def publish(post_id: int) -> dict:
        """Retry a failed post (or push an approved one again)."""
        view(post_id)
        return engine.approve(post_id)

    @app.get("/channels", dependencies=[Depends(auth)])
    def channels() -> list[dict]:
        try:
            return engine.publisher.list_channels()
        except Exception as exc:
            raise HTTPException(502, f"{settings.publisher}: {exc}") from exc

    # ------------------------------------------------------------------ review pages
    def check(post_id: int, sig: str) -> dict:
        if not engine.check_signature(post_id, "review", sig):
            raise HTTPException(403, "bad or expired link")
        return view(post_id)

    @app.get("/review/{post_id}", response_class=HTMLResponse)
    def review(post_id: int, sig: str = "") -> str:
        return review_page(check(post_id, sig), sig, tz=settings.calendar.timezone)

    @app.post("/review/{post_id}/{action}", response_class=HTMLResponse)
    def review_action(post_id: int, action: Literal["approve", "reject"], sig: str = "") -> str:
        check(post_id, sig)
        result = engine.approve(post_id) if action == "approve" else engine.reject(post_id)
        return review_page(result, sig, done=action, tz=settings.calendar.timezone)

    @app.get("/review/{post_id}/video")
    def review_video(post_id: int, sig: str = "") -> FileResponse:
        p = check(post_id, sig)
        if not p.get("media_path") or not Path(p["media_path"]).is_file():
            raise HTTPException(404, "render missing")
        return FileResponse(p["media_path"], media_type="video/mp4")

    @app.get("/review/{post_id}/thumb")
    def review_thumb(post_id: int, sig: str = "") -> FileResponse:
        p = check(post_id, sig)
        if not p.get("thumb_path") or not Path(p["thumb_path"]).is_file():
            raise HTTPException(404, "thumbnail missing")
        return FileResponse(p["thumb_path"], media_type="image/jpeg")

    # ------------------------------------------------------------------ worlds, analytics, kits
    @app.post("/capture/worlds", dependencies=[Depends(auth)])
    def capture(req: Optional[CaptureRequest] = None) -> dict:
        req = req or CaptureRequest()
        return submit("capture_worlds", req.model_dump(), lambda: engine.capture_worlds(req.game_ids),
                      req.callback_url)

    @app.post("/analytics/instagram/sync", dependencies=[Depends(auth)])
    def ig_sync(req: Optional[SyncRequest] = None) -> dict:
        req = req or SyncRequest()

        def work() -> dict:
            from hce.analytics.instagram import sync

            return sync(settings, ledger, req.accounts)

        return submit("instagram_sync", req.model_dump(), work, req.callback_url)

    @app.get("/analytics/report", dependencies=[Depends(auth)])
    def report(format: Literal["json", "markdown"] = "json"):
        from hce.analytics.insights import weekly_report

        data = weekly_report(settings, ledger)
        if format == "markdown":
            return PlainTextResponse(data["markdown"], media_type="text/markdown")
        return data

    @app.post("/kits", dependencies=[Depends(auth)])
    def kit(req: KitRequest) -> dict:
        from hce.kits import make_kit

        require_game(req.game_id)
        return submit("kit", req.model_dump(), lambda: make_kit(
            settings, ledger, req.kind, req.game_id, req.goal, [Path(s) for s in req.sources], req.preset,
            **req.options), req.callback_url)

    return app


def download(settings: Settings, url: str, game_id: str) -> Path:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("only http(s) links can be downloaded")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(parsed.path).name or "clip") or "clip"
    if Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
        name += ".mp4"
    dest_dir = settings.inbox_dir / "_downloads" / game_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{utcnow().replace(':', '')}-{name}"
    limit = 4 * 1024**3
    with httpx.stream("GET", url, follow_redirects=True, timeout=httpx.Timeout(30, read=300)) as r:
        r.raise_for_status()
        size = 0
        with dest.open("wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                size += len(chunk)
                if size > limit:
                    raise ValueError("download is larger than 4 GB")
                f.write(chunk)
    return dest


def _local_time(ts: Optional[str], tz: str) -> str:
    if not ts:
        return "when approved"
    from hce.planner import _parse

    return _parse(ts).astimezone(ZoneInfo(tz)).strftime("%a %b %-d, %-I:%M %p %Z")


def review_page(p: dict, sig: str, done: Optional[str] = None, tz: str = "UTC") -> str:
    e = html.escape
    tags = " ".join(p.get("hashtags") or [])
    banner = ""
    if done:
        banner = f'<p class="banner">{"Approved" if done == "approve" else "Rejected"}: status is now ' \
                 f'<b>{e(p["status"])}</b>{" (" + e(p["error"]) + ")" if p.get("error") else ""}</p>'
    pending = p["status"] in ("pending_approval", "failed")
    buttons = "" if not pending else f"""<div class="actions">
      <form method="post" action="/review/{p['id']}/approve?sig={e(sig)}"><button class="ok">Approve</button></form>
      <form method="post" action="/review/{p['id']}/reject?sig={e(sig)}"><button class="no">Reject</button></form></div>"""
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Review post {p['id']}</title>
<style>
 body{{font:16px/1.45 system-ui,sans-serif;margin:0;background:#111;color:#eee}}
 main{{max-width:760px;margin:auto;padding:16px;display:grid;gap:16px;grid-template-columns:minmax(0,320px) 1fr}}
 video{{width:100%;max-height:62vh;border-radius:12px;background:#000}} h1{{font-size:20px;margin:0 0 8px}}
 .meta{{color:#aaa;font-size:14px}}
 pre{{white-space:pre-wrap;font:inherit;background:#1c1c1c;padding:12px;border-radius:8px}}
 form{{display:inline}} button{{font-size:16px;padding:10px 22px;border:0;border-radius:8px;margin-right:8px;cursor:pointer}}
 .actions{{position:sticky;bottom:0;background:#111;padding:12px 0;display:flex;gap:8px}}
 .actions form{{flex:1}} .actions button{{width:100%;margin:0}}
 .ok{{background:#22c55e;color:#04210f}} .no{{background:#ef4444;color:#fff}}
 .banner{{grid-column:1/-1;background:#1e293b;padding:10px;border-radius:8px}}
 @media(max-width:640px){{main{{grid-template-columns:1fr}}}}
</style></head><body><main>
 {banner}
 <video src="/review/{p['id']}/video?sig={e(sig)}" controls playsinline></video>
 <section>
  <h1>{e(p['platform'])} · {e(p['game_id'])} · {e(p['pillar'] or '')}</h1>
  <p class="meta">Status <b>{e(p['status'])}</b> · goes out {e(_local_time(p['scheduled_at'], tz))}
   · {p.get('media_duration') or 0:.1f}s</p>
  {f"<p><b>Title:</b> {e(p['title'])}</p>" if p.get('title') else ""}
  <pre>{e(p['caption'] or '')}{chr(10) * 2 + e(tags) if tags else ''}</pre>
  {f"<p><b>First comment:</b> {e(p['first_comment'])}</p>" if p.get('first_comment') else ""}
  {buttons}
 </section>
</main></body></html>"""


app = None


def get_app() -> FastAPI:  # uvicorn hce.api:get_app --factory
    global app
    if app is None:
        app = create_app()
    return app
