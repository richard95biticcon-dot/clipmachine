"""What's working: learn from your own view numbers (free, no AI).

Groups posted clips by AI score, posting hour, length, caption style and platform and compares median views
(medians, because one viral clip shouldn't decide everything). Suggests an auto-approve score once there's data.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta, timezone
from statistics import median
from typing import Callable, Optional

from sqlmodel import select

from .db import Account, Clip, Niche, Post, Source, session, utcnow

MIN_POSTS = 8  # below this, any pattern is noise
MIN_GROUP = 2


@dataclass
class Group:
    label: str
    posts: int
    median_views: float
    best: bool = False


@dataclass
class Insight:
    title: str
    groups: list[Group]
    tip: str = ""


@dataclass
class Report:
    posts_with_views: int
    insights: list[Insight] = field(default_factory=list)
    suggested_min_score: Optional[int] = None
    needed: int = MIN_POSTS

    @property
    def ready(self) -> bool:
        return self.posts_with_views >= MIN_POSTS


@dataclass
class Row:
    post: Post
    clip: Clip
    platform: str
    style: str


def _rows(niche_id: Optional[int], days: int) -> list[Row]:
    since = utcnow() - timedelta(days=days)
    with session() as s:
        posts = s.exec(select(Post).where(Post.clip_id > 0, Post.views > 0, Post.status.in_(("posted", "exported")),
                                          Post.posted_at >= since)).all()
        clips = {c.id: c for c in s.exec(select(Clip).where(Clip.id.in_({p.clip_id for p in posts}))).all()}
        sources = {x.id: x for x in s.exec(select(Source).where(Source.id.in_({c.source_id for c in clips.values()}))).all()}
        niches = {n.id: n for n in s.exec(select(Niche)).all()}
        accounts = {a.id: a for a in s.exec(select(Account)).all()}
    rows = []
    for p in posts:
        c = clips.get(p.clip_id)
        src = sources.get(c.source_id) if c else None
        if not c or not src or (niche_id and src.niche_id != niche_id):
            continue
        n = niches.get(src.niche_id)
        a = accounts.get(p.account_id)
        rows.append(Row(p, c, a.platform if a else "?", c.caption_style or (n.caption_style if n else "") or "karaoke"))
    return rows


def _group(rows: list[Row], key: Callable[[Row], Optional[str]], order: Optional[list[str]] = None) -> list[Group]:
    buckets: dict[str, list[int]] = {}
    for r in rows:
        k = key(r)
        if k is not None:
            buckets.setdefault(k, []).append(r.post.views)
    groups = [Group(k, len(v), median(v)) for k, v in buckets.items() if len(v) >= MIN_GROUP]
    if order:
        groups.sort(key=lambda g: order.index(g.label) if g.label in order else 99)
    if len(groups) >= 2:
        max(groups, key=lambda g: g.median_views).best = True
    return groups


SCORE_BUCKETS = ["under 70", "70-79", "80-89", "90+"]


def _score_bucket(score: float) -> str:
    return "under 70" if score < 70 else "70-79" if score < 80 else "80-89" if score < 90 else "90+"


def _hour_bucket(r: Row) -> Optional[str]:
    if not r.post.posted_at:
        return None
    at = r.post.posted_at
    h = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone().hour
    start = h // 3 * 3
    return f"{start:02d}:00-{start + 3:02d}:00"


LENGTHS = ["under 20s", "20-34s", "35-49s", "50s+"]


def _length(r: Row) -> str:
    d = r.clip.duration
    return "under 20s" if d < 20 else "20-34s" if d < 35 else "35-49s" if d < 50 else "50s+"


def suggest_min_score(rows: list[Row]) -> Optional[int]:
    """The lowest score whose clips still get at least ~60% of the views of the best-scored clips."""
    groups = {g.label: g for g in _group(rows, lambda r: _score_bucket(r.clip.score))}
    if len(groups) < 2:
        return None
    top = max(g.median_views for g in groups.values())
    for label, start in (("under 70", 60), ("70-79", 70), ("80-89", 80), ("90+", 90)):
        g = groups.get(label)
        if g and g.median_views >= 0.6 * top:
            return start
    return None


def report(niche_id: Optional[int] = None, days: int = 60) -> Report:
    rows = _rows(niche_id, days)
    rep = Report(len(rows))
    if not rep.ready:
        return rep
    hours = sorted({b for b in (_hour_bucket(r) for r in rows) if b})
    candidates = [
        ("AI score vs real views", _group(rows, lambda r: _score_bucket(r.clip.score), SCORE_BUCKETS)),
        ("Posting time (your clock)", _group(rows, _hour_bucket, hours)),
        ("Clip length", _group(rows, _length, LENGTHS)),
        ("Caption style", _group(rows, lambda r: r.style)),
        ("Platform", _group(rows, lambda r: r.platform)),
        ("Jump cuts (tighten pauses)", _group(rows, lambda r: "on" if r.clip.tighten else "off", ["on", "off"])),
    ]
    for title, groups in candidates:
        if len(groups) < 2:
            continue
        best = next(g for g in groups if g.best)
        worst = min(groups, key=lambda g: g.median_views)
        ratio = best.median_views / worst.median_views if worst.median_views else 0
        tip = f"{best.label} gets {ratio:.1f}× the views of {worst.label}" if ratio >= 1.3 else "no clear difference yet"
        rep.insights.append(Insight(title, groups, tip))
    rep.suggested_min_score = suggest_min_score(rows)
    return rep
