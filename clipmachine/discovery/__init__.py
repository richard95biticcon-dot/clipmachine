"""Discovery: keep the source feed fresh for every niche.

Runs per niche over the creator watchlist and upserts Source rows (and, for Twitch,
crowd-made clips as ready candidates). Safe to run on a timer: everything is idempotent.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Optional

from sqlmodel import select

from ..config import settings
from ..db import Clip, Creator, Niche, Source, session, utcnow
from . import twitch as tw
from . import youtube as yt

log = logging.getLogger(__name__)

MAX_AGE = timedelta(days=7)
MIN_VOD_SECONDS = 8 * 60  # skip shorts / trailers as clip sources


def _upsert_source(niche_id: int, url: str, **fields) -> tuple[Source, bool]:
    with session() as s:
        src = s.exec(select(Source).where(Source.niche_id == niche_id, Source.url == url)).first()
        created = src is None
        if src is None:
            src = Source(niche_id=niche_id, url=url)
        for k, v in fields.items():
            if v is None:
                continue
            if k == "status" and not created:
                continue  # never reset a source's pipeline state
            setattr(src, k, v)
        s.add(src)
        s.commit()
        s.refresh(src)
        return src, created


def _youtube_creator(creator: Creator, report: dict) -> None:
    vids = yt.channel_uploads(creator.channel_ref)
    cutoff = utcnow() - MAX_AGE
    vids = [v for v in vids if not v.published_at or v.published_at >= cutoff]
    vids = yt.enrich(vids, settings.youtube_api_key)
    for v in vids:
        if v.duration and v.duration < MIN_VOD_SECONDS and v.live != "live":
            continue
        kind = "live" if v.live == "live" else ("upcoming" if v.live == "upcoming" else "upload")
        _, created = _upsert_source(
            creator.niche_id, v.url,
            creator_id=creator.id, platform="youtube", kind=kind, title=v.title, channel=v.channel,
            thumbnail=v.thumbnail, duration=v.duration or None, published_at=v.published_at,
            viewers=v.viewers, discovered_via="youtube_rss", status="new",
        )
        report["new_sources"] += int(created)


def _twitch_creators(creators: list[Creator], report: dict) -> None:
    if not (settings.twitch_client_id and settings.twitch_client_secret) or not creators:
        if creators:
            report["warnings"].append("Twitch creators skipped: set TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET")
        return
    client = tw.TwitchClient(settings.twitch_client_id, settings.twitch_client_secret)
    by_login = {c.channel_ref.lower(): c for c in creators}
    users = client.users(list(by_login))

    # Live now
    live_logins = set()
    for st in client.live_streams(list(by_login)):
        login = st["user_login"].lower()
        live_logins.add(login)
        c = by_login[login]
        _, created = _upsert_source(
            c.niche_id, f"https://www.twitch.tv/{login}",
            creator_id=c.id, platform="twitch", kind="live", title=st.get("title", ""), channel=st.get("user_name", login),
            thumbnail=st.get("thumbnail_url", "").replace("{width}", "640").replace("{height}", "360"),
            viewers=int(st.get("viewer_count", 0)), published_at=tw.ts(st.get("started_at")),
            discovered_via="twitch_live", status="new",
        )
        report["new_sources"] += int(created)
    # Streams that went offline: flip their live row back so the UI doesn't lie.
    with session() as s:
        for c in creators:
            if c.channel_ref.lower() in live_logins:
                continue
            row = s.exec(select(Source).where(Source.url == f"https://www.twitch.tv/{c.channel_ref.lower()}")).first()
            if row and row.kind == "live":
                row.kind, row.viewers = "offline", 0
                s.add(row)
        s.commit()

    for login, user in users.items():
        c = by_login[login]
        # Past broadcasts (full analysis candidates)
        vods = {v["id"]: v for v in client.recent_vods(user["id"])}
        for v in vods.values():
            _, created = _upsert_source(
                c.niche_id, v["url"],
                creator_id=c.id, platform="twitch", kind="vod", title=v.get("title", ""), channel=user.get("display_name", login),
                thumbnail=v.get("thumbnail_url", "").replace("%{width}", "640").replace("%{height}", "360"),
                duration=tw.parse_twitch_duration(v.get("duration", "")), viewers=int(v.get("view_count", 0)),
                published_at=tw.ts(v.get("created_at")), discovered_via="twitch_vods", status="new",
            )
            report["new_sources"] += int(created)
        # Crowd-made clips -> candidates on their VOD (or standalone clip sources)
        for clip in client.top_clips(user["id"]):
            report["community_clips"] += _import_community_clip(c, clip, vods)


def _import_community_clip(c: Creator, clip: dict, vods: dict) -> int:
    vod_id, offset = clip.get("video_id"), clip.get("vod_offset")
    dur = float(clip.get("duration", 30))
    if vod_id and offset is not None:
        url = f"https://www.twitch.tv/videos/{vod_id}"
        vod = vods.get(vod_id, {})
        src, _ = _upsert_source(
            c.niche_id, url, creator_id=c.id, platform="twitch", kind="vod",
            title=vod.get("title") or clip.get("title", ""), channel=clip.get("broadcaster_name", ""),
            discovered_via="twitch_clips", status="new",
        )
        # Twitch clips are short (<=60s); give the editor some lead-in/out to trim.
        start, end = max(0.0, float(offset) - 8), float(offset) + dur + 8
    else:
        src, _ = _upsert_source(
            c.niche_id, clip["url"], creator_id=c.id, platform="twitch", kind="clip",
            title=clip.get("title", ""), channel=clip.get("broadcaster_name", ""), duration=dur,
            thumbnail=clip.get("thumbnail_url", ""), discovered_via="twitch_clips", status="new",
        )
        start, end = 0.0, dur
    with session() as s:
        exists = s.exec(select(Clip).where(Clip.source_id == src.id, Clip.origin == "community_clip",
                                           Clip.start == start)).first()
        if exists:
            return 0
        views = int(clip.get("view_count", 0))
        s.add(Clip(
            source_id=src.id, start=start, end=end, title=clip.get("title", ""), hook=clip.get("title", "")[:60],
            reason=f"Viewers clipped this on Twitch ({views:,} views)", score=min(100.0, 40 + views / 50),
            origin="community_clip", layout=c.default_layout,
        ))
        s.commit()
    return 1


def discover_niche(niche_id: int) -> dict:
    report = {"niche_id": niche_id, "new_sources": 0, "community_clips": 0, "warnings": [], "errors": []}
    with session() as s:
        creators = s.exec(select(Creator).where(Creator.niche_id == niche_id, Creator.active == True)).all()  # noqa: E712
    for c in creators:
        if c.platform != "youtube":
            continue
        try:
            _youtube_creator(c, report)
        except Exception as e:  # keep going for the other creators
            log.exception("youtube discovery failed for %s", c.name)
            report["errors"].append(f"{c.name}: {e}")
    try:
        _twitch_creators([c for c in creators if c.platform == "twitch"], report)
    except Exception as e:
        log.exception("twitch discovery failed")
        report["errors"].append(f"twitch: {e}")
    if any(c.platform == "kick" for c in creators):
        report["warnings"].append("Kick: auto-discovery not wired yet; paste Kick VOD URLs manually")
    try:  # free: weekly re-read of each creator's channel text + Creative Commons licenses of new videos
        from ..permissions import check_niche

        report["permissions"] = check_niche(niche_id)
    except Exception as e:  # noqa: BLE001 - never let this break discovery
        log.warning("permission check failed: %s", e)
    return report


def find_live_now(niche_id: int, region: str = "US") -> dict:
    """Keyword live search for a niche (YouTube). Costs 100 API units per keyword."""
    report = {"new_sources": 0, "errors": []}
    with session() as s:
        niche: Optional[Niche] = s.get(Niche, niche_id)
    if not niche or not settings.youtube_api_key:
        report["errors"].append("Needs YOUTUBE_API_KEY and niche keywords")
        return report
    for kw in [k.strip() for k in niche.keywords.split(",") if k.strip()][:5]:
        try:
            for v in yt.search_live(settings.youtube_api_key, query=kw, region=region, max_results=10):
                _, created = _upsert_source(
                    niche_id, v.url, platform="youtube", kind="live", title=v.title, channel=v.channel,
                    thumbnail=v.thumbnail, viewers=v.viewers, published_at=v.published_at,
                    discovered_via=f"live_search:{kw}", status="new",
                )
                report["new_sources"] += int(created)
        except Exception as e:
            report["errors"].append(f"{kw}: {e}")
    return report


def discover_all() -> list[dict]:
    with session() as s:
        ids = [n.id for n in s.exec(select(Niche)).all()]
    return [discover_niche(i) for i in ids]


__all__ = ["discover_niche", "discover_all", "find_live_now"]
