"""Disk cleanup: mass clipping downloads a lot. Old working files go; anything still needed stays.

Deleted after CM_KEEP_DAYS (default 7) days:
  - downloaded clip sections, audio tracks, frame grabs and speech-to-text temp files in data/work
  - live-stream captures whose clip is already rendered, posted or rejected
  - rendered clips that were posted / exported, or rejected
  - export packages (video + caption copies, carousel ZIPs)
Kept: transcripts (words.json, tiny, reused for carousels), renders of clips not posted yet, the database.
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path

from sqlmodel import select

from .config import settings
from .db import Clip, Post, Source, session

log = logging.getLogger(__name__)
WORK_PATTERNS = ("*_section.*", "audio.*", "region_*.wav", "clip_*.mp4", "frame_*.jpg", "frame_*_src.mp4")


def keep_days() -> float:
    try:
        return float(os.environ.get("CM_KEEP_DAYS", "7") or 7)
    except ValueError:
        return 7.0


def disk_usage(path: Path | None = None) -> int:
    base = path or settings.data_dir
    total = 0
    for root, _dirs, files in os.walk(base):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def _old(p: Path, cutoff: float) -> bool:
    try:
        return p.stat().st_mtime < cutoff
    except OSError:
        return False


def _remove(p: Path) -> int:
    try:
        size = p.stat().st_size if p.is_file() else sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        shutil.rmtree(p) if p.is_dir() else p.unlink()
        return size
    except OSError as e:  # e.g. Windows: file still open by ffmpeg
        log.info("cleanup skipped %s: %s", p, e)
        return 0


def cleanup(days: float | None = None) -> int:
    """Delete old working files. Returns bytes freed."""
    days = keep_days() if days is None else days
    cutoff = time.time() - days * 86400
    freed = 0
    work = settings.work_dir
    with session() as s:
        clips = s.exec(select(Clip)).all()
        posts = s.exec(select(Post)).all()
        captures = s.exec(select(Source).where(Source.kind == "capture")).all()
    done_statuses = {"posted", "exported", "inbox"}
    posted_clips = {p.clip_id for p in posts if p.status in done_statuses}
    pending_clips = {p.clip_id for p in posts if p.status not in done_statuses}
    finished = {c.id for c in clips if (c.id in posted_clips and c.id not in pending_clips) or c.status == "rejected"}
    capture_done = {c.source_id for c in clips if c.status in ("rendered", "rejected") or c.id in posted_clips}

    if work.exists():
        for src_dir in work.glob("source_*"):
            for pattern in WORK_PATTERNS:
                for f in src_dir.glob(pattern):
                    if _old(f, cutoff):
                        freed += _remove(f)
            frames = src_dir / "frames"
            if frames.exists() and _old(frames, cutoff):
                freed += _remove(frames)
    for cap in captures:
        f = Path(cap.url)
        if cap.id in capture_done and f.exists() and _old(f, cutoff):
            freed += _remove(f)
    for c in clips:
        if c.id in finished and c.render_path:
            video = Path(c.render_path)
            if video.exists() and _old(video, cutoff):
                extra = list(video.parent.glob(f"{video.stem}_*.*"))  # A/B hook + translated versions
                for f in [video, video.with_suffix(".jpg"), video.with_suffix(".ass"), *extra]:
                    if f.exists():
                        freed += _remove(f)
                with session() as s:  # the video is gone: don't offer it in the queue any more
                    row = s.get(Clip, c.id)
                    if row and row.status == "rendered":
                        row.status, row.render_path = "archived", ""
                        s.add(row)
                        s.commit()
    if settings.exports_dir.exists():
        for f in settings.exports_dir.rglob("*"):
            if f.is_file() and _old(f, cutoff):
                freed += _remove(f)
    log.info("cleanup: freed %s", human(freed))
    return freed
