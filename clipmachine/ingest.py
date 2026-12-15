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
import os
import time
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


def cookie_opts() -> dict[str, Any]:
    """Optional: let yt-dlp use your browser's YouTube login when YouTube asks 'confirm you're not a bot'.
    CM_YTDLP_COOKIES_FROM_BROWSER=firefox (or edge/chrome) or CM_YTDLP_COOKIES_FILE=path/to/cookies.txt"""
    browser = os.environ.get("CM_YTDLP_COOKIES_FROM_BROWSER", "").strip()
    file = os.environ.get("CM_YTDLP_COOKIES_FILE", "").strip()
    if file:
        return {"cookiefile": file}
    if browser:
        return {"cookiesfrombrowser": (browser,)}
    return {}


def cookie_args() -> list[str]:
    """The same as command-line arguments, for the live recorder."""
    opts = cookie_opts()
    if "cookiefile" in opts:
        return ["--cookies", opts["cookiefile"]]
    if "cookiesfrombrowser" in opts:
        return ["--cookies-from-browser", opts["cookiesfrombrowser"][0]]
    return []


def ydl_opts(**extra: Any) -> dict[str, Any]:
    return {**_BASE_OPTS, **cookie_opts(), **extra}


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
    caption_tracks: list[tuple[str, list[dict[str, Any]]]]  # (label, formats), best first
    raw: dict[str, Any]


def _platform(info: dict[str, Any]) -> str:
    key = (info.get("extractor_key") or info.get("extractor") or "").lower()
    for p in ("youtube", "twitch", "kick", "tiktok", "instagram"):
        if p in key:
            return p
    return "other"


def rank_caption_tracks(info: dict[str, Any], lang: str = "en") -> list[tuple[str, list[dict[str, Any]]]]:
    """English caption tracks, best first: human-made, then the original-language auto captions.

    Machine-translated tracks (URL has tlang=) are what YouTube rate-limits hardest (HTTP 429), so
    they are left out entirely; if only those exist we transcribe the audio ourselves instead.
    """
    def translated(fmts: list[dict[str, Any]]) -> bool:
        return any("tlang=" in (f.get("url") or "") for f in fmts)

    ranked: list[tuple[int, str, list[dict[str, Any]]]] = []
    for kind, base in (("subtitles", 0), ("automatic_captions", 10)):
        for key, fmts in (info.get(kind) or {}).items():
            if not key.lower().startswith(lang) or not fmts or translated(fmts):
                continue
            score = base + (0 if key.endswith("-orig") else 1) + (0 if key == lang or key.startswith(lang + "-") else 2)
            ranked.append((score, f"{kind}:{key}", fmts))
    return [(label, fmts) for _, label, fmts in sorted(ranked, key=lambda r: r[0])]


def fetch_info(url: str) -> MediaInfo:
    with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
        info = ydl.extract_info(url, download=False)
    tracks = rank_caption_tracks(info)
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


def platform_transcript(info: MediaInfo, fetch=None) -> list[Word]:
    """Word-timed transcript from the platform's own captions (json3). Never raises: if YouTube blocks or
    rate-limits caption downloads (HTTP 429 is common), returns [] and the caller transcribes the audio."""
    def default_fetch(url: str) -> str:
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            return ydl.urlopen(url).read().decode("utf-8")

    fetch = fetch or default_fetch
    for label, fmts in info.caption_tracks[:3]:
        fmt = next((f for f in fmts if f.get("ext") == "json3"), None)
        if not fmt:
            continue
        for attempt in range(2):
            try:
                words = parse_json3(json.loads(fetch(fmt["url"])))
                if words:
                    log.info("captions from %s (%d words)", label, len(words))
                    return words
                break
            except Exception as e:
                log.warning("captions %s failed (%s)%s", label, e, ", retrying" if attempt == 0 else "")
                if attempt == 0 and "429" in str(e):
                    time.sleep(3)
                else:
                    break
    return []


def download_audio(url: str, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        **ydl_opts(),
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
        **ydl_opts(),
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
