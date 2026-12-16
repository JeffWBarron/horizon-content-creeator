"""Mixpost (inovector/mixpost) publisher.

Mixpost Lite has no public API: its UI is an Inertia app behind a session login. This publisher signs
in with Playwright, then calls the same endpoints the UI uses, sharing the browser's session cookies
and Laravel's XSRF token:

* ``POST /mixpost/media/upload``         multipart ``file`` -> media ``{id, ...}``
* ``POST /mixpost/posts/store``          creates a draft, redirects to ``/mixpost/posts/{uuid}``
* ``POST /mixpost/posts/schedule/{uuid}`` ``{postNow: bool}`` schedules it

Mixpost Lite connects Facebook Pages, X and Mastodon. Instagram, TikTok, YouTube and others need
Mixpost Pro (which also has a REST API); use Postiz for those, or map them here once on Pro.
Dates are sent in the calendar timezone (calendar.yaml); set Mixpost's own timezone to match.
"""

from __future__ import annotations

import json
import mimetypes
import re
import urllib.parse
from datetime import timezone
from html import unescape
from typing import Optional
from zoneinfo import ZoneInfo

from hce.config import PlatformConfig
from hce.publishers.base import PublishRequest, PublishResult, PublisherError

PROVIDERS = {
    "x": ["twitter", "x"],
    "facebook": ["facebook_page", "facebook"],
    "mastodon": ["mastodon"],
    "instagram": ["instagram", "facebook_instagram"],
    "threads": ["threads"],
    "tiktok": ["tiktok"],
    "youtube": ["youtube"],
    "linkedin": ["linkedin", "linkedin_page"],
}

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


class MixpostPublisher:
    name = "mixpost"

    def __init__(self, base_url: str, email: Optional[str], password: Optional[str],
                 platforms: dict[str, PlatformConfig], timezone_name: str, login_path: str = "/mixpost/login",
                 chromium_path: Optional[str] = None, headless: bool = True):
        if not email or not password:
            raise PublisherError("MIXPOST_EMAIL and MIXPOST_PASSWORD must be set for the Mixpost publisher")
        self.base = base_url.rstrip("/")
        self.email, self.password = email, password
        self.platforms = platforms
        self.tz = ZoneInfo(timezone_name)
        self.login_path = login_path
        self.chromium_path = chromium_path
        self.headless = headless

    # session -------------------------------------------------------------
    def _session(self):
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        kwargs = {"headless": self.headless}
        if self.chromium_path:
            kwargs["executable_path"] = self.chromium_path
        browser = pw.chromium.launch(**kwargs)
        context = browser.new_context()
        page = context.new_page()
        page.goto(self.base + self.login_path, wait_until="domcontentloaded")
        if page.locator("input[type=password]").count() == 0:
            self._close(pw, browser)
            raise PublisherError(f"no login form at {self.base + self.login_path}; set MIXPOST_LOGIN_PATH")
        page.locator("input[type=email], input[name=email]").first.fill(self.email)
        page.locator("input[type=password]").first.fill(self.password)
        page.locator("button[type=submit], input[type=submit]").first.click()
        try:
            page.wait_for_url(lambda url: "login" not in url, timeout=20000)
        except Exception as exc:
            self._close(pw, browser)
            raise PublisherError("Mixpost login failed; check MIXPOST_EMAIL / MIXPOST_PASSWORD") from exc
        return pw, browser, context

    @staticmethod
    def _close(pw, browser) -> None:
        try:
            browser.close()
        finally:
            pw.stop()

    def _headers(self, context) -> dict:
        token = next((c["value"] for c in context.cookies() if c["name"] == "XSRF-TOKEN"), None)
        if not token:
            raise PublisherError("Mixpost session has no XSRF-TOKEN cookie")
        return {"X-XSRF-TOKEN": urllib.parse.unquote(token), "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json"}

    # API -----------------------------------------------------------------
    def _accounts(self, context) -> list[dict]:
        resp = context.request.get(self.base + "/mixpost/accounts")
        match = re.search(r'data-page="([^"]+)"', resp.text())
        if not match:
            raise PublisherError("could not read Mixpost accounts page")
        page = json.loads(unescape(match.group(1)))
        accounts = page.get("props", {}).get("accounts", [])
        return accounts.get("data", accounts) if isinstance(accounts, dict) else accounts

    def list_channels(self) -> list[dict]:
        pw, browser, context = self._session()
        try:
            return [{"id": a.get("id"), "name": a.get("name"), "provider": a.get("provider")}
                    for a in self._accounts(context)]
        finally:
            self._close(pw, browser)

    def _account_for(self, platform: str, accounts: list[dict]) -> int:
        cfg = self.platforms.get(platform) or PlatformConfig()
        if cfg.mixpost_account_id:
            return int(cfg.mixpost_account_id)
        for provider in PROVIDERS.get(platform, [platform]):
            for acct in accounts:
                if acct.get("provider") == provider:
                    return int(acct["id"])
        raise PublisherError(f"no Mixpost account for {platform} (providers {PROVIDERS.get(platform)})")

    def publish(self, req: PublishRequest) -> PublishResult:
        pw, browser, context = self._session()
        try:
            headers = self._headers(context)
            account_id = self._account_for(req.platform, self._accounts(context))
            media_ids = []
            for path in req.media:
                mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                resp = context.request.post(self.base + "/mixpost/media/upload", headers=headers, multipart={
                    "file": {"name": path.name, "mimeType": mime, "buffer": path.read_bytes()}})
                if not resp.ok:
                    raise PublisherError(f"Mixpost upload failed ({resp.status}): {resp.text()[:300]}")
                media_ids.append(int(resp.json()["id"]))
            local = req.scheduled_at.astimezone(self.tz)
            content = [{"body": req.caption, "media": media_ids}]
            if req.first_comment:
                content.append({"body": req.first_comment, "media": []})
            body = {
                "accounts": [account_id], "tags": [],
                "date": local.strftime("%Y-%m-%d"), "time": local.strftime("%H:%M"),
                "versions": [{"account_id": 0, "is_original": True, "content": content}],
            }
            resp = context.request.post(self.base + "/mixpost/posts/store", headers=headers, data=body,
                                        max_redirects=0)
            location = resp.headers.get("location", "")
            if resp.status not in (301, 302, 303) or "/posts/" not in location:
                raise PublisherError(f"Mixpost store failed ({resp.status}): {resp.text()[:300]}")
            uuid = location.rstrip("/").rsplit("/", 1)[-1]
            if not UUID_RE.fullmatch(uuid):  # Laravel redirects back to the form on validation errors
                raise PublisherError(f"Mixpost did not create the post (redirected to {location})")
            if req.mode == "draft":
                return PublishResult(ok=True, remote_id=uuid, status="draft", detail="mixpost draft")
            resp = context.request.post(self.base + f"/mixpost/posts/schedule/{uuid}", headers=headers,
                                        data={"postNow": req.mode == "now"})
            if not resp.ok:
                raise PublisherError(f"Mixpost schedule failed ({resp.status}): {resp.text()[:300]}")
            try:
                detail = str(resp.json())
            except Exception:
                detail = resp.text()[:300]
            return PublishResult(ok=True, remote_id=uuid, status="published" if req.mode == "now" else "scheduled",
                                 detail=detail)
        finally:
            self._close(pw, browser)
