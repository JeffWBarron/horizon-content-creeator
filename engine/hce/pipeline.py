"""The engine: footage in, scheduled posts out.

ingest -> transcribe (faster-whisper) -> highlights -> copy (Claude) -> render (FFmpeg + HyperFrames)
-> plan slots -> approval -> publish (Postiz / Mixpost)

Footage arrives in ``data/inbox/<game_id>/[<pillar>/]<file>``. Finished films from the agent studio
(video-use, OpenMontage, video-shotcraft, HyperFrames) go to ``data/inbox/<game_id>/hero/`` and are
posted as they are: reframed if needed, never re-cut.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from hce import motion
from hce.analytics.insights import learned_slots, top_hashtags
from hce.config import Game, Settings
from hce.copywriter import full_caption, write_copy
from hce.db import Ledger, utcnow
from hce.highlights import Highlight, detect
from hce.media import VIDEO_EXTENSIONS, fingerprint, probe
from hce.planner import _parse, next_free_slot
from hce.publishers import Publisher, PublishRequest, get_publisher
from hce.render import RenderJob, SourceSegment, render
from hce.transcribe import Transcript, load_or_transcribe

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, settings: Settings, ledger: Optional[Ledger] = None, publisher: Optional[Publisher] = None,
                 copy_client=None):
        self.settings = settings
        settings.ensure_dirs()
        self.ledger = ledger or Ledger(settings.db_path)
        self._publisher = publisher
        self.copy_client = copy_client

    @property
    def publisher(self) -> Publisher:
        if self._publisher is None:
            self._publisher = get_publisher(self.settings)
        return self._publisher

    # ------------------------------------------------------------------ ingest
    def ingest(self, path: Path | str, game_id: str, pillar: Optional[str] = None,
               platforms: Optional[list[str]] = None, clips: Optional[int] = None,
               force: bool = False) -> dict:
        s = self.settings
        path = Path(path).resolve()
        game = s.game(game_id)
        if game.status == "unpublished":
            raise ValueError(f"{game.name} is unpublished in games.yaml: its posts would link to a world players "
                             "can't open. Set its status to live once it is back.")
        pillar = pillar or "highlight"
        if pillar not in s.calendar.pillars:
            raise ValueError(f"unknown pillar '{pillar}'. Pillars: {', '.join(s.calendar.pillars)}")
        pillar_cfg = s.calendar.pillars[pillar]
        wanted = platforms or pillar_cfg.platforms
        platforms = [p for p in wanted if s.platform(p).enabled]
        if not platforms:
            raise ValueError(f"none of {wanted} is enabled in engine.yaml")

        fp = fingerprint(path)
        existing = self.ledger.asset_by_fingerprint(fp)
        if existing and not force:
            return {"asset_id": existing["id"], "skipped": "already processed", "path": str(path)}
        info = probe(path)
        if not info.has_video or info.duration < 1:
            raise ValueError(f"{path.name} has no usable video stream")
        if existing:
            asset_id = existing["id"]
        else:
            asset_id = self.ledger.insert("assets", path=path, fingerprint=fp, game_id=game.id,
                                          kind="hero" if pillar == "hero" else "footage", duration=info.duration,
                                          width=info.width, height=info.height, status="processing")

        if pillar == "hero":
            transcript = None
            highlights = [Highlight(0.0, info.duration, info.duration / 2, 1.0, ["finished film"])]
        else:
            cache = s.data_dir / "transcripts" / f"{fp}.json"
            transcript = load_or_transcribe(path, cache, s)
            if transcript:
                self.ledger.update("assets", asset_id, transcript_path=cache)
            highlights = detect(path, info.duration, transcript, game.keywords, clips or s.clips_per_video,
                                pillar_cfg.clip_seconds, s.style.target_clip_seconds)

        key_art = self.key_art(game)
        learned = learned_slots(s, self.ledger)
        tags = [t["hashtag"] for t in top_hashtags(self.ledger, [s.instagram.username] if s.instagram.username else None)
                if t["lift"] > 1]
        summary = {"asset_id": asset_id, "path": str(path), "game_id": game.id, "pillar": pillar,
                   "duration": round(info.duration, 2), "transcribed": transcript is not None, "clips": []}
        for h in highlights:
            summary["clips"].append(self._make_clip(asset_id, path, info, game, pillar, platforms, h, transcript,
                                                    key_art, learned, tags))
        self.ledger.update("assets", asset_id, status="done")
        return summary

    def _make_clip(self, asset_id, path, info, game: Game, pillar, platforms, h: Highlight,
                   transcript: Optional[Transcript], key_art, learned, tags) -> dict:
        s = self.settings
        hero = pillar == "hero"
        clip_id = self.ledger.insert("clips", asset_id=asset_id, start=h.start, end=h.end, peak=h.peak,
                                     score=h.score, reasons=h.reasons, transcript=h.text, pillar=pillar)
        copy = write_copy(s, game, pillar, platforms, {
            "source": path.name, "start": h.start, "end": h.end, "duration": round(h.duration, 1),
            "why_it_was_picked": h.reasons, "transcript": h.text[:1500],
        }, recent_hooks=self.ledger.recent_hooks(game.id), top_hashtags=tags, client=self.copy_client)

        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out_dir = s.output_dir / stamp / game.id
        renders: dict[str, tuple[int, object]] = {}
        for preset_name in sorted({s.platform(p).preset for p in platforms}):
            segments = []
            pillar_cfg = s.calendar.pillars[pillar]
            if not hero and pillar_cfg.cold_open and s.style.cold_open_seconds > 0 and h.duration >= 8:
                co = s.style.cold_open_seconds
                segments.append(SourceSegment(path, max(min(h.peak - co / 2, info.duration - co), 0), co))
            segments.append(SourceSegment(path, h.start, h.duration))
            end_seconds = 0.0 if hero else s.style.end_card_seconds
            end_card = motion.end_card_video(s, game, preset_name, copy.cta_text, key_art) if end_seconds else None
            job = RenderJob(
                segments=segments, preset=s.presets[preset_name],
                out_path=out_dir / f"a{asset_id}-c{clip_id}-{preset_name}.mp4", brand=s.brand, style=s.style,
                game_name=game.name, hook_text="" if hero else copy.hook_text, cta_text=copy.cta_text,
                words=transcript.words if transcript else None, end_card_seconds=end_seconds,
                end_card_video=end_card, key_art=key_art, x264_preset=s.x264_preset, watermark=not hero,
                thumb_at=h.peak, thumb_text=copy.thumbnail_text,
            )
            result = render(job)
            render_id = self.ledger.insert("renders", clip_id=clip_id, preset=preset_name, path=result.path,
                                           thumb_path=result.thumb_path, duration=result.duration,
                                           hook=copy.hook_text)
            renders[preset_name] = (render_id, result)

        posts = []
        by_platform = {p.platform: p for p in copy.posts}
        for platform in platforms:
            cfg = s.platform(platform)
            render_id, result = renders[cfg.preset]
            post = by_platform[platform]
            if result.duration > cfg.max_seconds:
                posts.append({"platform": platform, "skipped": f"{result.duration:.0f}s > {cfg.max_seconds:.0f}s limit"})
                continue
            when = next_free_slot(s, platform, self.ledger.taken_slots(platform), learned=learned)
            status = "pending_approval" if s.approval_required else "approved"
            post_id = self.ledger.insert(
                "posts", render_id=render_id, game_id=game.id, pillar=pillar, platform=platform,
                caption=post.caption, hashtags=post.hashtags, title=post.title, first_comment=post.first_comment,
                scheduled_at=when, publisher=s.publisher, status=status,
            )
            if not s.approval_required:
                self.publish_post(post_id)
            posts.append(self.post_view(post_id))
        return {"clip_id": clip_id, "start": h.start, "end": h.end, "reasons": h.reasons, "hook": copy.hook_text,
                "renders": {k: str(v[1].path) for k, v in renders.items()}, "posts": posts}

    # ------------------------------------------------------------------ inbox
    def scan_inbox(self, quiet_seconds: float = 20) -> dict:
        s = self.settings
        report = {"processed": [], "skipped": [], "failed": []}
        for game_dir in sorted(p for p in s.inbox_dir.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))):
            if game_dir.name not in s.games:
                report["skipped"].append({"path": str(game_dir), "reason": "folder name is not a game id"})
                continue
            if s.games[game_dir.name].status == "unpublished":
                # leave the footage where it is: it gets processed once the world is live again
                report["skipped"].append({"path": str(game_dir), "reason": "game is unpublished; footage is held"})
                continue
            for f in sorted(game_dir.rglob("*")):
                if not f.is_file() or f.suffix.lower() not in VIDEO_EXTENSIONS or f.name.startswith("."):
                    continue
                if _still_writing(f, quiet_seconds):
                    report["skipped"].append({"path": str(f), "reason": "still being written"})
                    continue
                rel = f.relative_to(game_dir).parts
                pillar = rel[0] if len(rel) > 1 and rel[0] in s.calendar.pillars else "highlight"
                try:
                    result = self.ingest(f, game_dir.name, pillar)
                    self._archive(f, game_dir.name, "_done")
                    (report["skipped"] if result.get("skipped") else report["processed"]).append(result)
                except Exception as exc:
                    log.exception("failed to process %s", f)
                    dest = self._archive(f, game_dir.name, "_failed")
                    dest.with_suffix(dest.suffix + ".error.txt").write_text(str(exc), encoding="utf-8")
                    report["failed"].append({"path": str(f), "error": str(exc)})
        return report

    def _archive(self, f: Path, game_id: str, bucket: str) -> Path:
        dest_dir = self.settings.inbox_dir / bucket / game_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{f.name}"
        shutil.move(str(f), dest)
        markers = f.with_name(f.stem + ".markers.txt")
        if markers.exists():
            shutil.move(str(markers), dest.with_name(dest.stem + ".markers.txt"))
        # keep the asset row pointing at the file's new home
        for row in self.ledger.query("SELECT id FROM assets WHERE path = ?", (str(f.resolve()),)):
            self.ledger.update("assets", row["id"], path=dest)
        return dest

    # ------------------------------------------------------------------ posts
    def sign(self, post_id: int, action: str) -> str:
        key = (self.settings.api_token or "hce-dev").encode()
        return hmac.new(key, f"{post_id}:{action}".encode(), hashlib.sha256).hexdigest()[:32]

    def check_signature(self, post_id: int, action: str, sig: str) -> bool:
        return hmac.compare_digest(self.sign(post_id, action), sig or "")

    def post_view(self, post_id: int) -> dict:
        p = self.ledger.post_detail(post_id)
        if not p:
            raise KeyError(f"post {post_id} not found")
        out = {k: p.get(k) for k in ("id", "platform", "game_id", "pillar", "status", "scheduled_at", "caption",
                                     "hashtags", "title", "first_comment", "remote_id", "publisher", "error", "hook",
                                     "media_path", "thumb_path", "media_duration")}
        base = (self.settings.public_base_url or "").rstrip("/")
        sig = self.sign(post_id, "review")
        out["review_url"] = f"{base}/review/{post_id}?sig={sig}" if base else None
        out["thumb_url"] = f"{base}/review/{post_id}/thumb?sig={sig}" if base and p.get("thumb_path") else None
        return out

    def claim_notifications(self, limit: int = 20) -> list[dict]:
        """Posts waiting for approval that nobody has been told about yet; marks them as announced."""
        rows = self.ledger.query(
            "SELECT id FROM posts WHERE status = 'pending_approval' AND notified_at IS NULL ORDER BY id LIMIT ?",
            (limit,))
        out = []
        for r in rows:
            self.ledger.update("posts", r["id"], notified_at=utcnow())
            out.append(self.post_view(r["id"]))
        return out

    def approve(self, post_id: int) -> dict:
        post = self.ledger.get("posts", post_id)
        if not post:
            raise KeyError(f"post {post_id} not found")
        if post["status"] not in ("pending_approval", "failed", "approved"):
            return self.post_view(post_id)
        self.ledger.update("posts", post_id, status="approved", error=None)
        return self.publish_post(post_id)

    def reject(self, post_id: int) -> dict:
        if not self.ledger.get("posts", post_id):
            raise KeyError(f"post {post_id} not found")
        self.ledger.update("posts", post_id, status="rejected")
        return self.post_view(post_id)

    def publish_post(self, post_id: int) -> dict:
        s = self.settings
        p = self.ledger.post_detail(post_id)
        when = _parse(p["scheduled_at"]) if p["scheduled_at"] else datetime.now(timezone.utc)
        if s.publish_mode == "schedule" and when < datetime.now(timezone.utc) + timedelta(minutes=10):
            others = [t for t in self.ledger.taken_slots(p["platform"]) if t != p["scheduled_at"]]
            when = next_free_slot(s, p["platform"], others)
            self.ledger.update("posts", post_id, scheduled_at=when)
        caption = full_caption(_PostCopy(p["caption"], p.get("hashtags") or []))
        req = PublishRequest(
            post_id=post_id, platform=p["platform"], media=[Path(p["media_path"])], caption=caption,
            scheduled_at=when, mode=s.publish_mode, title=p.get("title") or "",
            first_comment=p.get("first_comment") or "", hashtags=p.get("hashtags") or [],
            thumbnail=Path(p["thumb_path"]) if p.get("thumb_path") else None,
        )
        try:
            result = self.publisher.publish(req)
            self.ledger.update("posts", post_id, status=result.status, remote_id=result.remote_id,
                               publisher=self.publisher.name, error=None)
        except Exception as exc:
            log.exception("publishing post %s failed", post_id)
            self.ledger.update("posts", post_id, status="failed", error=str(exc)[:1000])
        return self.post_view(post_id)

    # ------------------------------------------------------------------ worlds
    def key_art(self, game: Game) -> Optional[Path]:
        if game.key_art and Path(game.key_art).is_file():
            return Path(game.key_art)
        captured = sorted((self.settings.data_dir / "captures" / game.id).glob("key-art.*"))
        return captured[-1] if captured else None

    def capture_worlds(self, game_ids: Optional[list[str]] = None) -> list[dict]:
        from hce.capture import snapshot_world

        out = []
        for gid in game_ids or list(self.settings.games):
            game = self.settings.game(gid)
            if not game.world_url or game.status == "unpublished":
                continue
            try:
                snap = snapshot_world(self.settings, game)
                self.ledger.insert("world_stats", game_id=gid, captured_at=snap["captured_at"],
                                   title=snap["title"], stats=snap["stats"], image=snap["key_art"])
                out.append(snap)
            except Exception as exc:
                log.warning("world capture for %s failed: %s", gid, exc)
                out.append({"game_id": gid, "error": str(exc)})
        return out


class _PostCopy:
    def __init__(self, caption: str, hashtags: list[str]):
        self.caption, self.hashtags = caption, hashtags


def _still_writing(path: Path, quiet_seconds: float) -> bool:
    """Skip files modified in the last few seconds (an upload or sync still in progress)."""
    return (datetime.now().timestamp() - path.stat().st_mtime) < quiet_seconds
