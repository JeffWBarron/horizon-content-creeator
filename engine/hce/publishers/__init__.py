from __future__ import annotations

from hce.config import Settings
from hce.publishers.base import NullPublisher, Publisher, PublisherError, PublishRequest, PublishResult


def get_publisher(settings: Settings) -> Publisher:
    if settings.publisher == "postiz":
        from hce.publishers.postiz import PostizPublisher

        return PostizPublisher(settings.postiz_api_base, settings.postiz_api_key, settings.platforms)
    if settings.publisher == "mixpost":
        from hce.publishers.mixpost import MixpostPublisher

        return MixpostPublisher(
            settings.mixpost_url, settings.mixpost_email, settings.mixpost_password, settings.platforms,
            timezone_name=settings.calendar.timezone, login_path=settings.mixpost_login_path,
            chromium_path=settings.chromium_path,
        )
    return NullPublisher()


__all__ = ["get_publisher", "Publisher", "PublisherError", "PublishRequest", "PublishResult", "NullPublisher"]
