"""Results: refresh views on published posts and estimate campaign earnings.

- YouTube: public view/like counts via the Data API key (works for any YouTube link, also ones you posted by hand)
- Instagram: `views` insight (+ like count) via the connected Page token (needs instagram_manage_insights)
- Others: type views in on the Posts page
Earnings estimate = views / 1000 x the creator's campaign rate (CPM) for campaign creators, before platform fees.
"""
from __future__ import annotations

import logging
import re
from datetime import timedelta

import requests
from sqlmodel import select

from .config import settings
from .db import Account, Carousel, Clip, Creator, Post, Source, session, utcnow

log = logging.getLogger(__name__)
_YT_ID = re.compile(r"(?:youtube\.com/(?:shorts/|watch\?v=|live/)|youtu\.be/)([\w-]{11})")


def youtube_id(post: Post) -> str:
    if post.external_id and len(post.external_id) == 11:
        return post.external_id
    m = _YT_ID.search(post.external_url or "")
    return m.group(1) if m else ""


def refresh_youtube(posts: list[Post]) -> int:
    if not settings.youtube_api_key:
        return 0
    from . import guard

    ids = {youtube_id(p): p for p in posts if youtube_id(p)}
    done = 0
    keys = list(ids)
    for i in range(0, len(keys), 50):
        batch = keys[i:i + 50]
        try:
            r = requests.get("https://www.googleapis.com/youtube/v3/videos", timeout=30, params={
                "part": "statistics,status,contentDetails", "id": ",".join(batch), "key": settings.youtube_api_key})
        except requests.RequestException as e:
            log.warning("YouTube stats failed: %s", e)
            continue
        if not r.ok:
            log.warning("YouTube stats failed: %s", r.text[:200])
            continue  # an API problem says nothing about the videos
        found = set()
        for item in r.json().get("items", []):
            post = ids[item["id"]]
            found.add(item["id"])
            st, status = item.get("statistics", {}), item.get("status", {})
            _store(post, int(st.get("viewCount", 0) or 0), int(st.get("likeCount", 0) or 0), missing=0)
            done += 1
            if status.get("uploadStatus") == "rejected":
                guard.report(post, "removed", f"YouTube rejected/removed it ({status.get('rejectionReason', 'no reason given')}). "
                                              "Check YouTube Studio for a copyright notice.")
                continue
            rr = item.get("contentDetails", {}).get("regionRestriction", {})
            if rr.get("blocked") or "allowed" in rr:
                n = len(rr.get("blocked", [])) if rr.get("blocked") else "most"
                guard.report(post, "claimed", f"YouTube blocks it in {n} countries, which usually means a Content ID "
                                              "claim. See YouTube Studio > Content > Copyright.")
        for vid in set(batch) - found:
            post = ids[vid]
            misses = post.missing_checks + 1
            _store(post, post.views, post.likes, missing=misses)
            if misses >= guard.MISSING_CHECKS:
                guard.report(post, "removed", "The video is no longer on YouTube (deleted, made private or taken "
                                              "down). Check YouTube Studio for a copyright notice.")
    return done


def refresh_instagram(post: Post, account: Account) -> bool:
    from .publish.meta import MetaError, graph

    if not (post.external_id and account.access_token):
        return False
    views = likes = None
    try:
        data = graph("GET", f"{post.external_id}/insights", account.access_token, metric="views")
        for m in data.get("data", []):
            if m.get("name") == "views":
                views = int((m.get("values") or [{}])[0].get("value", 0) or m.get("total_value", {}).get("value", 0))
    except MetaError as e:
        log.info("Instagram views unavailable for post %s: %s", post.id, e)
    try:
        likes = int(graph("GET", post.external_id, account.access_token, fields="like_count").get("like_count", 0))
    except MetaError as e:
        if e.not_found:
            from . import guard

            guard.report(post, "removed", f"The post is gone from Instagram {account.handle} (deleted or taken "
                                          "down). Check the app's notifications for a copyright notice.")
            return False
    if views is None and likes is None:
        return False
    _store(post, views if views is not None else post.views, likes if likes is not None else post.likes)
    return True


def _store(post: Post, views: int, likes: int, missing: int | None = None) -> None:
    with session() as s:
        row = s.get(Post, post.id)
        row.views, row.likes, row.stats_at = max(row.views, views), likes, utcnow()
        if missing is not None:
            row.missing_checks = missing
        s.add(row)
        s.commit()


def refresh_all(max_age_days: int = 30) -> int:
    since = utcnow() - timedelta(days=max_age_days)
    with session() as s:
        posts = s.exec(select(Post).where(Post.status.in_(("posted", "exported", "inbox")), Post.posted_at >= since)).all()
        accounts = {a.id: a for a in s.exec(select(Account)).all()}
    n = refresh_youtube([p for p in posts if youtube_id(p)])
    for p in posts:
        a = accounts.get(p.account_id)
        if a and a.publisher == "meta_instagram" and p.external_id:
            try:
                n += int(refresh_instagram(p, a))
            except Exception as e:  # noqa: BLE001 - a network hiccup on one post must not stop the others
                log.info("Instagram refresh failed for post %s: %s", p.id, e)
    from .publish import tiktok

    by_account: dict[int, list] = {}
    for p in posts:
        a = accounts.get(p.account_id)
        if a and a.publisher == "tiktok_api" and p.external_id:
            by_account.setdefault(a.id, []).append(p)
    for aid, tposts in by_account.items():
        try:
            n += tiktok.refresh_account(accounts[aid], tposts)
        except Exception as e:  # noqa: BLE001 - one account's problem must not stop the others
            log.info("TikTok refresh failed for %s: %s", accounts[aid].handle, e)
    log.info("stats: refreshed %s post(s)", n)
    return n


# --- earnings --------------------------------------------------------------------------------


def creator_for_post(post: Post, cache: dict) -> Creator | None:
    key = ("c", post.clip_id, post.carousel_id)
    if key in cache:
        return cache[key]
    with session() as s:
        source_id = None
        if post.carousel_id:
            car = s.get(Carousel, post.carousel_id)
            source_id = car.source_id if car else None
        elif post.clip_id:
            clip = s.get(Clip, post.clip_id)
            source_id = clip.source_id if clip else None
        src = s.get(Source, source_id) if source_id else None
        creator = s.get(Creator, src.creator_id) if src and src.creator_id else None
    cache[key] = creator
    return creator


def earnings(post: Post, cache: dict) -> float:
    c = creator_for_post(post, cache)
    if not c or c.rights != "campaign" or not c.cpm_usd:
        return 0.0
    return post.views / 1000 * c.cpm_usd


def summary(days: int = 30) -> dict:
    since = utcnow() - timedelta(days=days)
    with session() as s:
        posts = s.exec(select(Post).where(Post.status.in_(("posted", "exported")))).all()
    recent = [p for p in posts if p.posted_at and (p.posted_at if p.posted_at.tzinfo else p.posted_at.replace(tzinfo=since.tzinfo)) >= since]
    cache: dict = {}
    top = sorted(recent, key=lambda p: p.views, reverse=True)[:5]
    return {
        "posts": len(recent), "views": sum(p.views for p in recent), "likes": sum(p.likes for p in recent),
        "earnings": sum(earnings(p, cache) for p in recent), "top": top, "days": days,
        "all_views": sum(p.views for p in posts), "all_earnings": sum(earnings(p, cache) for p in posts),
    }


def hook_tests(limit: int = 8) -> list[dict]:
    """A/B hook results: clips whose posts used 2+ different hooks, with views per hook and the winner."""
    from .pipeline import clip_hooks

    with session() as s:
        posts = s.exec(select(Post).where(Post.clip_id > 0, Post.status.in_(("posted", "exported")))).all()
        by_clip: dict[int, list[Post]] = {}
        for p in posts:
            by_clip.setdefault(p.clip_id, []).append(p)
        clips = {c.id: c for c in s.exec(select(Clip).where(Clip.id.in_(list(by_clip)))).all()} if by_clip else {}
    out = []
    for cid, ps in by_clip.items():
        if cid not in clips:
            continue
        hooks = clip_hooks(clips[cid])
        by_hook: dict[str, list[Post]] = {}
        for p in ps:
            text = p.hook_used or (hooks[p.hook_variant] if p.hook_variant < len(hooks) else "?")
            by_hook.setdefault(text, []).append(p)
        if len(by_hook) < 2:
            continue
        rows = []
        for text, vp in sorted(by_hook.items(), key=lambda kv: min(p.hook_variant for p in kv[1])):
            views = sum(p.views for p in vp)
            rows.append({"variant": min(p.hook_variant for p in vp), "hook": text, "posts": len(vp), "views": views,
                         "avg": views / len(vp)})
        best = max(rows, key=lambda r: r["avg"])
        for r in rows:
            r["winner"] = r is best and best["avg"] > 0
        out.append({"clip": clips[cid], "rows": rows, "total": sum(r["views"] for r in rows)})
    return sorted(out, key=lambda x: x["total"], reverse=True)[:limit]
