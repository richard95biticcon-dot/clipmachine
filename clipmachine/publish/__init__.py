"""Publishers: one interface, several backends.

  manual       - export package (mp4 + caption) to post by hand / phone; works on every platform today
  youtube_api  - YouTube Data API upload with the account's own OAuth token

TikTok and Instagram API publishing need an approved app (TikTok Direct Post audit,
Meta app review). Until then use `manual`, or plug in an already-approved aggregator
by adding a class here with the same `publish()` signature.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..db import Account, Clip, Post


@dataclass
class PublishResult:
    status: str  # posted | exported
    external_url: str = ""
    note: str = ""


class Publisher(Protocol):
    name: str

    def publish(self, clip: Clip, account: Account, post: Post, title: str, description: str, tags: list[str]) -> PublishResult: ...


def get_publisher(name: str) -> Publisher:
    if name == "youtube_api":
        from .youtube import YouTubePublisher

        return YouTubePublisher()
    from .manual import ManualPublisher

    return ManualPublisher()


PUBLISHERS = {
    "manual": "Export package (post by hand, any platform)",
    "youtube_api": "YouTube Data API (one-click upload)",
}
