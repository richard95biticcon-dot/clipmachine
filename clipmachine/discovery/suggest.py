"""Find the top channels, videos and live streams for a niche (free: YouTube/Twitch quota only, no AI).

YouTube quota per search term: channel search 100 + video search 100 + details 2 = ~202 of the free 10,000/day.
Twitch: free, no meaningful limit for this.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from sqlmodel import select

from ..config import settings
from ..db import Niche, Suggestion, session, utcnow
from . import twitch as tw
from .youtube import API, iso_duration

log = logging.getLogger(__name__)
YT_UNITS_PER_TERM = 202
MAX_TERMS = 4

_running: dict[int, str] = {}  # niche_id -> query being searched
_errors: dict[int, list[str]] = {}
_lock = threading.Lock()


def terms_for(niche: Niche, query: str = "") -> list[str]:
    raw = query or niche.keywords or niche.name
    return [t.strip() for t in raw.split(",") if t.strip()][:MAX_TERMS]


def quota_estimate(n_terms: int) -> int:
    return n_terms * YT_UNITS_PER_TERM


def _upsert(niche_id: int, platform: str, kind: str, ref: str, **fields) -> None:
    with session() as s:
        row = s.exec(select(Suggestion).where(Suggestion.niche_id == niche_id, Suggestion.platform == platform,
                                              Suggestion.kind == kind, Suggestion.ref == ref)).first()
        if row is None:
            row = Suggestion(niche_id=niche_id, platform=platform, kind=kind, ref=ref)
        for k, v in fields.items():
            if v not in (None, ""):
                setattr(row, k, v)
        row.updated_at = utcnow()
        s.add(row)
        s.commit()


def _yt_get(path: str, params: dict) -> dict:
    r = requests.get(f"{API}/{path}", params={**params, "key": settings.youtube_api_key}, timeout=20)
    if not r.ok:
        try:
            msg = r.json()["error"]["message"]
        except Exception:
            msg = r.text[:200]
        raise RuntimeError(f"YouTube: {msg}")
    return r.json()


def wrong_language(snippet: dict) -> bool:
    """True when YouTube says the video/channel is in another language than CM_LANGUAGE (unknown = keep)."""
    lang = (snippet.get("defaultAudioLanguage") or snippet.get("defaultLanguage") or "").lower()
    return bool(lang and settings.language and not lang.startswith(settings.language.lower()))


def youtube_search(niche_id: int, term: str, cc: bool = False) -> int:
    """cc=True: only Creative Commons videos (free to clip with credit), from the last year, no channel search."""
    from ..permissions import read_signal

    found = 0
    chans = {} if cc else _yt_get("search", {"part": "snippet", "type": "channel", "q": term, "maxResults": 10,
                                             "regionCode": settings.region, "relevanceLanguage": settings.language})
    since = (datetime.now(timezone.utc) - timedelta(days=365 if cc else 30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {"part": "snippet", "type": "video", "q": term, "maxResults": 12, "order": "viewCount",
              "videoDuration": "long", "publishedAfter": since, "regionCode": settings.region,
              "relevanceLanguage": settings.language}
    if cc:
        params.update(videoLicense="creativeCommon", videoDuration="any", maxResults=25)
    vids = _yt_get("search", params)
    video_ids = [it["id"]["videoId"] for it in vids.get("items", []) if it.get("id", {}).get("videoId")]
    kept_video_channels: list[str] = []
    if video_ids:
        details = _yt_get("videos", {"part": "snippet,statistics,contentDetails,status", "id": ",".join(video_ids)})
        for v in details.get("items", []):
            sn, st = v["snippet"], v.get("statistics", {})
            if wrong_language(sn):
                continue
            duration = iso_duration(v.get("contentDetails", {}).get("duration", ""))
            if cc and duration < 4 * 60:
                continue  # Shorts / trailers aren't worth clipping
            kept_video_channels.append(sn.get("channelId", ""))
            live = sn.get("liveBroadcastContent") == "live"
            _upsert(niche_id, "youtube", "live" if live else "video", f"https://www.youtube.com/watch?v={v['id']}",
                    title=sn.get("title", ""), channel=sn.get("channelTitle", ""), channel_ref=sn.get("channelId", ""),
                    thumbnail=sn.get("thumbnails", {}).get("medium", {}).get("url", ""),
                    views=int(st.get("viewCount", 0) or 0), duration=duration, query=term,
                    license=v.get("status", {}).get("license", ""))
            found += 1
    if cc:
        return found
    channel_ids = list(dict.fromkeys(
        [it["id"]["channelId"] for it in chans.get("items", []) if it.get("id", {}).get("channelId")]
        + [c for c in kept_video_channels if c]
    ))
    if channel_ids:
        details = _yt_get("channels", {"part": "snippet,statistics", "id": ",".join(channel_ids[:50])})
        top_video_channels = set(kept_video_channels)
        for c in details.get("items", []):
            sn, st = c["snippet"], c.get("statistics", {})
            if wrong_language(sn):
                continue
            subs = int(st.get("subscriberCount", 0) or 0)
            note = "has a top video this month" if c["id"] in top_video_channels else ""
            sig = read_signal([("channel description", sn.get("description", ""))])
            _upsert(niche_id, "youtube", "channel", c["id"], title=sn.get("title", ""), channel=sn.get("title", ""),
                    permission=sig.verdict if sig.verdict != "none" else "", permission_quote=sig.quote,
                    channel_ref=c["id"], thumbnail=sn.get("thumbnails", {}).get("default", {}).get("url", ""),
                    subscribers=subs, views=int(st.get("viewCount", 0) or 0),
                    detail=f"{int(st.get('videoCount', 0) or 0):,} videos" + (f" · {note}" if note else ""), query=term)
            found += 1
    return found


def twitch_search(niche_id: int, term: str, client: tw.TwitchClient) -> int:
    found = 0
    cats = client.get("search/categories", {"query": term, "first": 5})
    t = term.lower()
    matched = [c for c in cats if c["name"].lower() == t or c["name"].lower() in t.split() or c["name"].lower() in t]
    for cat in matched[:2]:
        streams = client.get("streams", {"game_id": cat["id"], "first": 20, "language": settings.language})
        for st in streams:
            _upsert(niche_id, "twitch", "live", st["user_login"], title=st.get("title", ""),
                    channel=st.get("user_name", st["user_login"]), channel_ref=st["user_login"],
                    thumbnail=st.get("thumbnail_url", "").replace("{width}", "320").replace("{height}", "180"),
                    viewers=int(st.get("viewer_count", 0)), detail=f"{cat['name']} · live", query=term)
            found += 1
    if not matched:
        for ch in client.get("search/channels", {"query": term, "first": 15}):
            if settings.language and ch.get("broadcaster_language") not in ("", settings.language):
                continue
            _upsert(niche_id, "twitch", "live" if ch.get("is_live") else "channel", ch["broadcaster_login"],
                    title=ch.get("title", "") or ch.get("display_name", ""), channel=ch.get("display_name", ""),
                    channel_ref=ch["broadcaster_login"], thumbnail=ch.get("thumbnail_url", ""),
                    detail=(ch.get("game_name") or "") + (" · live now" if ch.get("is_live") else ""), query=term)
            found += 1
    return found


def suggest_for_niche(niche_id: int, query: str = "", cc: bool = False) -> dict:
    with session() as s:
        niche: Optional[Niche] = s.get(Niche, niche_id)
    report = {"found": 0, "errors": [], "terms": []}
    if niche is None:
        return report
    terms = terms_for(niche, query)
    report["terms"] = terms
    client = tw.TwitchClient(settings.twitch_client_id, settings.twitch_client_secret) \
        if settings.twitch_client_id and settings.twitch_client_secret else None
    if not settings.youtube_api_key:
        report["errors"].append("YouTube search skipped: add YOUTUBE_API_KEY to .env")
    if client is None and not cc:
        report["errors"].append("Twitch search skipped: add TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET to .env")
    for term in terms:
        if settings.youtube_api_key:
            try:
                report["found"] += youtube_search(niche_id, term, cc=cc)
            except Exception as e:
                report["errors"].append(f"{term}: {e}")
        if client is not None and not cc:
            try:
                report["found"] += twitch_search(niche_id, term, client)
            except Exception as e:
                report["errors"].append(f"Twitch '{term}': {e}")
    return report


def start_background(niche_id: int, query: str = "", cc: bool = False) -> bool:
    """Run a search without blocking the page. False if one is already running for this niche."""
    with _lock:
        if niche_id in _running:
            return False
        _running[niche_id] = query

    def run() -> None:
        try:
            report = suggest_for_niche(niche_id, query, cc=cc)
            _errors[niche_id] = report["errors"]
        except Exception as e:
            log.exception("suggestion search failed")
            _errors[niche_id] = [str(e)]
        finally:
            with _lock:
                _running.pop(niche_id, None)

    threading.Thread(target=run, name=f"suggest-{niche_id}", daemon=True).start()
    return True


def is_running(niche_id: int) -> bool:
    return niche_id in _running


def last_errors(niche_id: int) -> list[str]:
    return _errors.get(niche_id, [])
