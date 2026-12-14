"""YouTube discovery.

- Channel RSS feed: newest ~15 uploads/streams per channel, free, no API quota.
- Data API videos.list (1 quota unit per 50 videos): live status, concurrent viewers, duration.
- Data API search.list eventType=live (100 units per call): "who is live right now in my niche".
  Default quota is 10,000 units/day, so keyword live-search is on-demand, not on a timer.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import requests

API = "https://www.googleapis.com/youtube/v3"
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015", "media": "http://search.yahoo.com/mrss/"}


@dataclass
class YTVideo:
    video_id: str
    title: str
    channel: str
    channel_id: str
    published_at: Optional[datetime]
    thumbnail: str = ""
    live: str = "none"  # none | live | upcoming
    viewers: int = 0
    duration: float = 0.0

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def _dt(value: str | None) -> Optional[datetime]:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def iso_duration(value: str) -> float:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not m:
        return 0.0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return float(d * 86400 + h * 3600 + mi * 60 + s)


def parse_rss(xml_text: str) -> list[YTVideo]:
    root = ET.fromstring(xml_text)
    out: list[YTVideo] = []
    for entry in root.findall("a:entry", NS):
        vid = entry.findtext("yt:videoId", default="", namespaces=NS)
        thumb = entry.find("media:group/media:thumbnail", NS)
        out.append(
            YTVideo(
                video_id=vid,
                title=entry.findtext("a:title", default="", namespaces=NS),
                channel=entry.findtext("a:author/a:name", default="", namespaces=NS),
                channel_id=entry.findtext("yt:channelId", default="", namespaces=NS),
                published_at=_dt(entry.findtext("a:published", default="", namespaces=NS)),
                thumbnail=thumb.get("url", "") if thumb is not None else "",
            )
        )
    return out


def channel_uploads(channel_id: str, timeout: float = 15) -> list[YTVideo]:
    r = requests.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": channel_id}, timeout=timeout)
    r.raise_for_status()
    return parse_rss(r.text)


def enrich(videos: list[YTVideo], api_key: str) -> list[YTVideo]:
    """Fill live status / viewers / duration via videos.list (1 unit per 50 ids)."""
    if not api_key or not videos:
        return videos
    by_id = {v.video_id: v for v in videos}
    ids = list(by_id)
    for i in range(0, len(ids), 50):
        r = requests.get(
            f"{API}/videos",
            params={"part": "snippet,liveStreamingDetails,statistics,contentDetails", "id": ",".join(ids[i:i + 50]), "key": api_key},
            timeout=20,
        )
        r.raise_for_status()
        for item in r.json().get("items", []):
            v = by_id[item["id"]]
            v.live = item.get("snippet", {}).get("liveBroadcastContent", "none")
            lsd = item.get("liveStreamingDetails", {})
            if v.live == "live":
                v.viewers = int(lsd.get("concurrentViewers", 0) or 0)
            else:
                v.viewers = int(item.get("statistics", {}).get("viewCount", 0) or 0)
            v.duration = iso_duration(item.get("contentDetails", {}).get("duration", ""))
    return videos


def search_live(api_key: str, query: str = "", channel_id: str = "", max_results: int = 25, region: str = "US") -> list[YTVideo]:
    """Live-now search by keyword or channel (100 quota units per call)."""
    params = {
        "part": "snippet", "type": "video", "eventType": "live", "order": "viewCount",
        "maxResults": max_results, "regionCode": region, "key": api_key,
    }
    if query:
        params["q"] = query
    if channel_id:
        params["channelId"] = channel_id
    r = requests.get(f"{API}/search", params=params, timeout=20)
    r.raise_for_status()
    vids = [
        YTVideo(
            video_id=it["id"]["videoId"],
            title=it["snippet"]["title"],
            channel=it["snippet"]["channelTitle"],
            channel_id=it["snippet"]["channelId"],
            published_at=_dt(it["snippet"].get("publishedAt")),
            thumbnail=it["snippet"].get("thumbnails", {}).get("high", {}).get("url", ""),
            live="live",
        )
        for it in r.json().get("items", [])
        if it.get("id", {}).get("videoId")
    ]
    return enrich(vids, api_key)
