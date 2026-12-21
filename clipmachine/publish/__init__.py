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
    status: str  # posted | exported | inbox (TikTok draft waiting for your tap)
    external_url: str = ""
    note: str = ""
    external_id: str = ""


class Publisher(Protocol):
    name: str

    def publish(self, clip: Clip, account: Account, post: Post, title: str, description: str, tags: list[str]) -> PublishResult: ...


def get_publisher(name: str) -> Publisher:
    if name == "youtube_api":
        from .youtube import YouTubePublisher

        return YouTubePublisher()
    if name == "meta_instagram":
        from .meta import MetaInstagramPublisher

        return MetaInstagramPublisher()
    if name == "meta_facebook":
        from .meta import MetaFacebookPublisher

        return MetaFacebookPublisher()
    if name == "tiktok_api":
        from .tiktok import TikTokPublisher

        return TikTokPublisher()
    from .manual import ManualPublisher

    return ManualPublisher()


PUBLISHERS = {
    "manual": "Download & post (any platform)",
    "youtube_api": "YouTube: posts directly",
    "meta_instagram": "Instagram: posts directly",
    "meta_facebook": "Facebook Page: posts directly",
    "tiktok_api": "TikTok: uploads directly (draft or post)",
}
DIRECT = {"youtube_api", "meta_instagram", "meta_facebook", "tiktok_api"}


def ready(account) -> bool:
    """Can this account publish right now? Direct publishers need a completed connection."""
    if account.publisher in ("youtube_api", "tiktok_api"):
        return bool(account.token_file)
    if account.publisher in ("meta_instagram", "meta_facebook"):
        return bool(account.access_token and account.external_id)
    return True
