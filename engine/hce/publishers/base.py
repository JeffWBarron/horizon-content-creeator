from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional, Protocol


@dataclass
class PublishRequest:
    post_id: int
    platform: str
    media: list[Path]
    caption: str
    scheduled_at: datetime
    mode: Literal["draft", "schedule", "now"] = "schedule"
    title: str = ""
    first_comment: str = ""
    hashtags: list[str] = field(default_factory=list)
    thumbnail: Optional[Path] = None


@dataclass
class PublishResult:
    ok: bool
    remote_id: Optional[str] = None
    status: str = "scheduled"
    detail: str = ""


class PublisherError(RuntimeError):
    pass


class Publisher(Protocol):
    name: str

    def publish(self, req: PublishRequest) -> PublishResult: ...

    def list_channels(self) -> list[dict]: ...


class NullPublisher:
    """publisher: none - keeps rendered posts in the ledger for manual upload."""

    name = "none"

    def publish(self, req: PublishRequest) -> PublishResult:
        return PublishResult(ok=True, remote_id=None, status="ready", detail="publisher disabled; upload manually")

    def list_channels(self) -> list[dict]:
        return []
