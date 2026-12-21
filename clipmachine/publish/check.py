"""Test a connected page without posting anything: is the login still valid, and can it post?"""
from __future__ import annotations

from ..db import Account


def test_account(account: Account) -> tuple[bool, str]:
    try:
        return True, _test(account)
    except Exception as e:  # noqa: BLE001 - the message is the result
        return False, f"{account.platform} {account.handle}: {e}"


def _test(a: Account) -> str:
    if a.publisher == "youtube_api":
        from googleapiclient.discovery import build

        from .youtube import _credentials

        if not a.token_file:
            raise RuntimeError("not connected yet: click connect")
        yt = build("youtube", "v3", credentials=_credentials(a.token_file), cache_discovery=False)
        items = yt.channels().list(part="snippet", mine=True).execute().get("items", [])
        if not items:
            raise RuntimeError("signed in, but this Google account has no YouTube channel")
        return f"YouTube OK: signed in as \"{items[0]['snippet']['title']}\", uploads will go to this channel."
    if a.publisher == "meta_instagram":
        from .meta import graph

        me = graph("GET", a.external_id, a.access_token, fields="username")
        limit = graph("GET", f"{a.external_id}/content_publishing_limit", a.access_token, fields="quota_usage,config")
        row = (limit.get("data") or [{}])[0]
        total = (row.get("config") or {}).get("quota_total", 100)
        return (f"Instagram OK: @{me.get('username', a.handle)} can post "
                f"({row.get('quota_usage', 0)} of {total} API posts used in the last 24 h).")
    if a.publisher == "meta_facebook":
        from .meta import graph

        page = graph("GET", a.external_id, a.access_token, fields="name")
        return f"Facebook OK: Page \"{page.get('name', a.handle)}\" can post Reels."
    if a.publisher == "tiktok_api":
        from . import tiktok

        token = tiktok.access_token(a)  # also proves the refresh works
        user = tiktok.user_info(token)
        who = f"@{user['username']}" if user.get("username") else user.get("display_name", a.handle)
        if tiktok.mode() == "direct":
            info = tiktok.creator_info(token)
            options = info.get("privacy_level_options") or []
            public = "PUBLIC_TO_EVERYONE" in options
            return (f"TikTok OK: {who}, direct posting with privacy {tiktok.settings.tiktok_privacy}"
                    + ("" if public else " (this account can't post publicly: private account or app not audited)")
                    + f"; max video length {info.get('max_video_post_duration_sec', '?')} s.")
        return f"TikTok OK: {who}. Clips arrive in your TikTok inbox as drafts: tap the notification and Post."
    return f"{a.platform} {a.handle}: download & post (nothing to test: the app prepares the files for you)."
