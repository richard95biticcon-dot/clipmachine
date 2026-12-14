"""Getting media + metadata off platforms with yt-dlp.

Strategy for long streams (3-8h): never download the full video up front.
  1. metadata only (title, duration, "most replayed" heatmap, caption tracks)
  2. transcript from the platform's own captions when available (free, instant)
     otherwise audio-only download -> local Whisper
  3. after clips are picked, download *only those sections* of the video
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp.utils import download_range_func

from .transcript import Word, parse_json3

log = logging.getLogger(__name__)

_BASE_OPTS: dict[str, Any] = {
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "noplaylist": True,
}


@dataclass
class MediaInfo:
    url: str
    title: str
    channel: str
    duration: float
    thumbnail: str
    is_live: bool
    platform: str
    heatmap: list[dict[str, float]]  # [{start_time, end_time, value}] value 0..1
    chapters: list[dict[str, Any]]
    caption_tracks: dict[str, list[dict[str, Any]]]
    raw: dict[str, Any]


def _platform(info: dict[str, Any]) -> str:
    key = (info.get("extractor_key") or info.get("extractor") or "").lower()
    for p in ("youtube", "twitch", "kick", "tiktok", "instagram"):
        if p in key:
            return p
    return "other"


def fetch_info(url: str) -> MediaInfo:
    with yt_dlp.YoutubeDL(_BASE_OPTS) as ydl:
        info = ydl.extract_info(url, download=False)
    tracks: dict[str, list[dict[str, Any]]] = {}
    # Prefer human captions, then auto-generated.
    for kind in ("subtitles", "automatic_captions"):
        for lang, fmts in (info.get(kind) or {}).items():
            tracks.setdefault(lang, fmts)
    return MediaInfo(
        url=info.get("webpage_url") or url,
        title=info.get("title") or "",
        channel=info.get("channel") or info.get("uploader") or "",
        duration=float(info.get("duration") or 0),
        thumbnail=info.get("thumbnail") or "",
        is_live=bool(info.get("is_live")),
        platform=_platform(info),
        heatmap=info.get("heatmap") or [],
        chapters=info.get("chapters") or [],
        caption_tracks=tracks,
        raw={k: info.get(k) for k in ("id", "upload_date", "view_count", "like_count", "language")},
    )


def platform_transcript(info: MediaInfo, langs: tuple[str, ...] = ("en", "en-US", "en-orig", "en-GB")) -> list[Word]:
    """Word-timed transcript from the platform's own caption track (json3), if any."""
    chosen = None
    for lang in langs:
        if lang in info.caption_tracks:
            chosen = info.caption_tracks[lang]
            break
    if chosen is None:
        # Fall back to any English variant.
        for lang, fmts in info.caption_tracks.items():
            if lang.startswith("en"):
                chosen = fmts
                break
    if not chosen:
        return []
    fmt = next((f for f in chosen if f.get("ext") == "json3"), None)
    if not fmt:
        return []
    with yt_dlp.YoutubeDL(_BASE_OPTS) as ydl:
        raw = ydl.urlopen(fmt["url"]).read().decode("utf-8")
    return parse_json3(json.loads(raw))


def download_audio(url: str, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        **_BASE_OPTS,
        "format": "bestaudio/best",
        "outtmpl": str(out_dir / "audio.%(ext)s"),
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}],
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    return next(out_dir.glob("audio.m4a"))


def download_section(url: str, start: float, end: float, out_path: Path, max_height: int = 1080) -> Path:
    """Download just [start, end] of a video (keyframe-accurate cuts)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stem = out_path.with_suffix("")
    opts = {
        **_BASE_OPTS,
        "format": f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b",
        "merge_output_format": "mp4",
        "outtmpl": str(stem) + ".%(ext)s",
        "download_ranges": download_range_func(None, [(start, end)]),
        "force_keyframes_at_cuts": True,
        "overwrites": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    produced = sorted(out_path.parent.glob(stem.name + ".*"), key=lambda p: p.stat().st_mtime)
    produced = [p for p in produced if p.suffix in (".mp4", ".mkv", ".webm")]
    if not produced:
        raise RuntimeError(f"yt-dlp produced no file for section {start}-{end} of {url}")
    return produced[-1]
