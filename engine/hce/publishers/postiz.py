"""Postiz (gitroomhq/postiz-app) public API publisher.

Endpoints (``{base}`` is e.g. ``https://postiz.example.com/api/public/v1`` self-hosted, or
``https://api.postiz.com/public/v1`` on Postiz Cloud):

* ``GET  {base}/integrations``  connected channels (id, identifier, disabled...)
* ``POST {base}/upload``        multipart ``file`` -> media ``{id, path}``
* ``POST {base}/posts``         ``{type, date, shortLink, tags, posts:[{integration:{id}, value:[...], settings}]}``

``Authorization`` carries the API key from Postiz Settings -> Public API. Each channel's
``settings`` carries ``__type`` (the provider identifier) plus that provider's required fields.
Extra ``value`` entries after the first become comments/thread replies on the platform.
"""

from __future__ import annotations

import mimetypes
from datetime import datetime, timezone
from typing import Optional

import httpx

from hce.config import PlatformConfig
from hce.publishers.base import PublishRequest, PublishResult, PublisherError

PROVIDERS = {
    "tiktok": ["tiktok", "tiktok-business"],
    "instagram": ["instagram", "instagram-standalone"],
    "youtube": ["youtube"],
    "x": ["x"],
    "facebook": ["facebook"],
    "threads": ["threads"],
    "linkedin": ["linkedin", "linkedin-page"],
    "bluesky": ["bluesky"],
    "discord": ["discord"],
    "reddit": ["reddit"],
    "mastodon": ["mastodon"],
}


def provider_settings(identifier: str, req: PublishRequest, overrides: dict) -> dict:
    title = req.title or req.caption.split("\n", 1)[0]
    if identifier in ("tiktok", "tiktok-business"):
        base = {
            "title": title[:90], "privacy_level": "PUBLIC_TO_EVERYONE", "duet": True, "stitch": True,
            "comment": True, "brand_content_toggle": False, "brand_organic_toggle": False,
            "video_made_with_ai": False, "content_posting_method": "DIRECT_POST",
        }
    elif identifier == "youtube":
        tags = [t.lstrip("#") for t in req.hashtags][:8]
        base = {"title": title[:100], "type": "public", "tags": [{"value": t, "label": t} for t in tags]}
    elif identifier in ("instagram", "instagram-standalone"):
        base = {"post_type": "post", "collaborators": []}
    elif identifier == "x":
        base = {"who_can_reply_post": "everyone"}
    else:
        base = {}
    base.update(overrides or {})
    base["__type"] = identifier
    return base


class PostizPublisher:
    name = "postiz"

    def __init__(self, base_url: str, api_key: Optional[str], platforms: dict[str, PlatformConfig],
                 client: Optional[httpx.Client] = None, timeout: float = 600):
        if not api_key:
            raise PublisherError("POSTIZ_API_KEY is not set (Postiz -> Settings -> Public API)")
        self.base = base_url.rstrip("/")
        self.platforms = platforms
        self.http = client or httpx.Client(timeout=timeout)
        self.headers = {"Authorization": api_key}
        self._channels: Optional[list[dict]] = None

    def _check(self, resp: httpx.Response, what: str) -> httpx.Response:
        if resp.status_code >= 400:
            raise PublisherError(f"Postiz {what} failed ({resp.status_code}): {resp.text[:500]}")
        return resp

    def list_channels(self) -> list[dict]:
        if self._channels is None:
            resp = self._check(self.http.get(f"{self.base}/integrations", headers=self.headers), "integrations")
            self._channels = resp.json()
        return self._channels

    def channel_for(self, platform: str) -> tuple[str, str]:
        cfg = self.platforms.get(platform) or PlatformConfig()
        channels = self.list_channels()
        if cfg.postiz_integration_id:
            for ch in channels:
                if ch.get("id") == cfg.postiz_integration_id:
                    return ch["id"], ch.get("identifier", platform)
            raise PublisherError(f"Postiz integration {cfg.postiz_integration_id} for {platform} not found")
        for ident in PROVIDERS.get(platform, [platform]):
            for ch in channels:
                if ch.get("identifier") == ident and not ch.get("disabled"):
                    return ch["id"], ident
        raise PublisherError(
            f"no connected Postiz channel for {platform}; connect one in Postiz or set "
            f"platforms.{platform}.postiz_integration_id (see `hce channels`)"
        )

    def upload(self, path) -> dict:
        mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        with open(path, "rb") as fh:
            resp = self.http.post(f"{self.base}/upload", headers=self.headers,
                                  files={"file": (path.name, fh, mime)})
        data = self._check(resp, "upload").json()
        if not data.get("id") or not data.get("path"):
            raise PublisherError(f"Postiz upload returned no id/path: {data}")
        return {"id": data["id"], "path": data["path"]}

    def build_body(self, req: PublishRequest, integration_id: str, identifier: str, media: list[dict]) -> dict:
        cfg = self.platforms.get(req.platform) or PlatformConfig()
        values = [{"content": req.caption, "image": media}]
        if req.first_comment:
            values.append({"content": req.first_comment, "image": []})
        when = req.scheduled_at if req.mode != "now" else datetime.now(timezone.utc)
        return {
            "type": req.mode,
            "date": when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "shortLink": False,
            "tags": [],
            "posts": [{
                "integration": {"id": integration_id},
                "value": values,
                "settings": provider_settings(identifier, req, cfg.settings),
            }],
        }

    def publish(self, req: PublishRequest) -> PublishResult:
        integration_id, identifier = self.channel_for(req.platform)
        media = [self.upload(p) for p in req.media]
        body = self.build_body(req, integration_id, identifier, media)
        data = self._check(self.http.post(f"{self.base}/posts", headers=self.headers, json=body), "create post").json()
        remote = None
        if isinstance(data, list) and data:
            remote = data[0].get("postId") or data[0].get("id")
        elif isinstance(data, dict):
            remote = data.get("postId") or data.get("id")
        status = {"draft": "draft", "schedule": "scheduled", "now": "published"}[req.mode]
        return PublishResult(ok=True, remote_id=remote, status=status, detail=f"postiz:{identifier}")
