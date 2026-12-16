"""Watch folder: videos you drop into CM_WATCH_FOLDER are added as your own content and analyzed.

Files are picked up once they've stopped changing for a minute (so half-copied files are skipped).
They go to the niche named in CM_WATCH_NICHE (id or name), else your first niche.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from sqlmodel import select

from .db import Niche, Source, enqueue, session

log = logging.getLogger(__name__)
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".ts"}


def folder() -> Path | None:
    raw = os.environ.get("CM_WATCH_FOLDER", "").strip().strip('"')
    return Path(raw) if raw else None


def _niche_id() -> int | None:
    want = os.environ.get("CM_WATCH_NICHE", "").strip()
    with session() as s:
        niches = s.exec(select(Niche).order_by(Niche.id)).all()
    for n in niches:
        if want and (str(n.id) == want or n.name.lower() == want.lower()):
            return n.id
    return niches[0].id if niches else None


def scan(settle_seconds: float = 60.0) -> list[int]:
    """Add new finished video files; returns the new source ids (each queued for analysis)."""
    base = folder()
    if base is None or not base.is_dir():
        return []
    niche_id = _niche_id()
    if niche_id is None:
        return []
    with session() as s:
        known = {src.url for src in s.exec(select(Source).where(Source.discovered_via == "folder")).all()}
    added = []
    now = time.time()
    for f in sorted(base.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in VIDEO_EXT or str(f) in known:
            continue
        try:
            if now - f.stat().st_mtime < settle_seconds:
                continue  # still being copied / recorded
        except OSError:
            continue
        with session() as s:
            src = Source(niche_id=niche_id, url=str(f), platform="other", kind="upload", title=f.stem,
                         channel="My content", discovered_via="folder", status="queued",
                         meta_json=json.dumps({"rights": "own"}))
            s.add(src)
            s.commit()
            s.refresh(src)
        enqueue("analyze_source", src.id)
        added.append(src.id)
        log.info("watch folder: added %s", f.name)
    return added
