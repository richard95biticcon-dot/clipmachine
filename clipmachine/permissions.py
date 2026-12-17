"""Who can we clip? Automatic signals (free, official APIs only).

1. YouTube Creative Commons: a video's own license (videos.list `status.license == "creativeCommon"`). The uploader
   chose CC BY, which allows reuse with credit. Reliable, per video, set automatically -> rights "cc_by".
2. What creators say: channel description + recent video descriptions (YouTube), channel bio (Twitch). Phrases like
   "feel free to clip", a clipping-program / Content Rewards / Whop link ("yes"), or "no reuploads" ("no").
   Shown with the exact quote; you confirm with one click (a sentence can be misread, a strike can't be undone).
3. After posting, a page owner's claim is the final word: mark the creator "blocked" (never clipped again).
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

import requests
from sqlmodel import select

from .config import settings
from .db import Creator, Source, session, utcnow

log = logging.getLogger(__name__)
API = "https://www.googleapis.com/youtube/v3"
_YT_ID = re.compile(r"(?:youtube\.com/(?:watch\?v=|live/|shorts/)|youtu\.be/)([\w-]{11})")

# "no" beats "yes": a creator who invites clippers but forbids reuploads gets a human look anyway.
NO = [
    r"\b(?:do not|don'?t|dont|please don'?t|no)\s+(?:re-?upload|repost|re-?post|clip|steal)\w*",
    r"\bno\s+(?:re-?uploads?|reposts?|clip(?:s|ping)?\s+channels?|clippers?)\b",
    r"\b(?:clips?|clipping|re-?uploads?|reposts?)\s+(?:are|is)\s+not\s+(?:allowed|permitted)",
    r"\b(?:not|never)\s+(?:allowed|permitted)\s+to\s+(?:clip|re-?upload|repost)",
    r"\bunauthori[sz]ed\s+(?:re-?uploads?|use|clips?)",
    r"\bwill\s+(?:be\s+)?(?:copyright\s+)?(?:strike|claim|take\s*down)",
]
YES = [
    r"\b(?:feel\s+)?free\s+to\s+(?:clip|re-?upload|repost|use\s+(?:my|our|the)\s+(?:clips?|content|videos?|streams?))",
    r"\b(?:you\s+(?:can|may)|anyone\s+can)\s+(?:clip|repost|re-?upload)",
    r"\bclip(?:ping|s)?\s+(?:is|are)\s+(?:allowed|welcome|encouraged|permitted)",
    r"\bclippers?\s+(?:welcome|wanted|needed|program)",
    r"\b(?:paid\s+)?clipping\s+(?:program|campaign)",
    r"\bget\s+paid\s+(?:to|for)\s+clip",
    r"\bclip\s+(?:my|our|the)\s+(?:streams?|videos?|content|podcast)\s+(?:and|&)\s+(?:get\s+paid|earn|post)",
    r"\bcreative\s+commons\b",
]
CAMPAIGN_LINK = re.compile(r"https?://(?:www\.)?(?:contentrewards\.(?:com|cc)|whop\.com)/[^\s)\"'<>]+", re.I)


@dataclass
class Signal:
    verdict: str  # yes | no | none
    quote: str = ""
    where: str = ""
    campaign_url: str = ""


def _quote(text: str, m: re.Match, pad: int = 60) -> str:
    a, b = max(0, m.start() - pad), min(len(text), m.end() + pad)
    return ("…" if a else "") + " ".join(text[a:b].split()) + ("…" if b < len(text) else "")


def read_signal(texts: list[tuple[str, str]]) -> Signal:
    """texts: [(where, text)]. The first "no" wins; else the first "yes" or campaign link; else none."""
    for where, text in texts:
        for pat in NO:
            m = re.search(pat, text or "", re.I)
            if m:
                return Signal("no", _quote(text, m), where)
    for where, text in texts:
        link = CAMPAIGN_LINK.search(text or "")
        if link:
            return Signal("yes", _quote(text, link), where, campaign_url=link.group(0).rstrip(".,;"))
        for pat in YES:
            m = re.search(pat, text or "", re.I)
            if m:
                return Signal("yes", _quote(text, m), where)
    return Signal("none")


# --- 1. Creative Commons --------------------------------------------------------------------------


def youtube_licenses(video_ids: list[str], api_key: Optional[str] = None) -> dict[str, str]:
    """{video id: "creativeCommon" | "youtube"} (1 quota unit per 50 videos)."""
    api_key = api_key or settings.youtube_api_key
    out: dict[str, str] = {}
    if not api_key:
        return out
    ids = list(dict.fromkeys(video_ids))
    for i in range(0, len(ids), 50):
        try:
            r = requests.get(f"{API}/videos", timeout=20,
                             params={"part": "status", "id": ",".join(ids[i:i + 50]), "key": api_key})
        except requests.RequestException as e:
            log.warning("license check failed: %s", e)
            continue
        if not r.ok:
            log.warning("license check failed: %s", r.text[:200])
            continue
        for item in r.json().get("items", []):
            out[item["id"]] = item.get("status", {}).get("license", "youtube")
    return out


def mark_creative_commons(niche_id: Optional[int] = None) -> int:
    """Give YouTube videos licensed CC BY the rights "cc_by" (unless the creator is blocked). Returns how many."""
    with session() as s:
        q = select(Source).where(Source.platform == "youtube")
        if niche_id:
            q = q.where(Source.niche_id == niche_id)
        sources = [x for x in s.exec(q).all() if "license" not in x.meta]
    ids = {m.group(1): src for src in sources if (m := _YT_ID.search(src.url or ""))}
    if not ids:
        return 0
    licenses = youtube_licenses(list(ids))
    marked = 0
    with session() as s:
        for vid, lic in licenses.items():
            row = s.get(Source, ids[vid].id)
            meta = row.meta
            meta["license"] = lic
            if lic == "creativeCommon" and meta.get("rights") in (None, "", "unverified"):
                meta["rights"] = "cc_by"
                marked += 1
            row.meta_json = json.dumps(meta)
            s.add(row)
        s.commit()
    return marked


# --- 2. What creators say -------------------------------------------------------------------------


def _youtube_texts(channel_id: str, api_key: str) -> list[tuple[str, str]]:
    texts: list[tuple[str, str]] = []
    r = requests.get(f"{API}/channels", timeout=20, params={"part": "snippet", "id": channel_id, "key": api_key})
    if r.ok and r.json().get("items"):
        texts.append(("channel description", r.json()["items"][0]["snippet"].get("description", "")))
    from .discovery.youtube import channel_uploads

    try:
        vids = channel_uploads(channel_id)[:5]
    except Exception:  # noqa: BLE001 - RSS hiccup: the channel description alone still helps
        vids = []
    if vids:
        r = requests.get(f"{API}/videos", timeout=20,
                         params={"part": "snippet", "id": ",".join(v.video_id for v in vids), "key": api_key})
        if r.ok:
            for item in r.json().get("items", []):
                texts.append((f"description of \"{item['snippet'].get('title', '')[:50]}\"",
                              item["snippet"].get("description", "")))
    return texts


def _twitch_texts(login: str) -> list[tuple[str, str]]:
    from .discovery.twitch import TwitchClient

    if not (settings.twitch_client_id and settings.twitch_client_secret):
        return []
    user = TwitchClient(settings.twitch_client_id, settings.twitch_client_secret).users([login]).get(login.lower())
    return [("Twitch bio", user.get("description", ""))] if user else []


def check_creator(creator_id: int) -> Signal:
    with session() as s:
        c = s.get(Creator, creator_id)
    texts: list[tuple[str, str]] = []
    try:
        if c.platform == "youtube" and settings.youtube_api_key:
            texts = _youtube_texts(c.channel_ref, settings.youtube_api_key)
        elif c.platform == "twitch":
            texts = _twitch_texts(c.channel_ref)
    except requests.RequestException as e:
        log.info("permission check for %s failed: %s", c.name, e)
        return Signal("none")
    sig = read_signal(texts)
    with session() as s:
        row = s.get(Creator, creator_id)
        row.permission_hint, row.permission_evidence = sig.verdict, json.dumps(sig.__dict__)
        row.permission_checked_at = utcnow()
        if sig.campaign_url and not row.campaign_url:
            row.campaign_url = sig.campaign_url
        s.add(row)
        s.commit()
    return sig


def check_niche(niche_id: int, max_age: timedelta = timedelta(days=7), force: bool = False) -> dict:
    """Check every creator not checked in the last week; mark Creative Commons videos. Free (a few quota units)."""
    since = utcnow() - max_age
    with session() as s:
        creators = s.exec(select(Creator).where(Creator.niche_id == niche_id)).all()
    counts = {"yes": 0, "no": 0, "none": 0}
    for c in creators:
        if c.rights == "blocked":
            continue
        if not force and c.permission_checked_at and c.permission_checked_at >= since:
            counts[c.permission_hint or "none"] = counts.get(c.permission_hint or "none", 0) + 1
            continue
        counts[check_creator(c.id).verdict] += 1
    counts["cc_videos"] = mark_creative_commons(niche_id)
    return counts


def evidence(creator: Creator) -> Signal:
    try:
        return Signal(**json.loads(creator.permission_evidence)) if creator.permission_evidence else Signal("none")
    except (TypeError, ValueError):
        return Signal("none")
