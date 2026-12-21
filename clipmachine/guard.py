"""Takedown guard: protect your pages when a post gets taken down or claimed.

Found during the 3-hourly view refresh (stats.py):
- removed: the video is gone (deleted, made private, or removed for copyright). YouTube: missing from the API twice in a
  row, or upload status "rejected"; Instagram: the media no longer exists.
- claimed: YouTube blocks the video in some countries (typical for a Content ID claim).

What happens: the post is marked, you get a phone alert, the creator is paused (no autopilot analyses or posts), and
their queued posts are held until you decide (Resume, or Block the creator for good). Nothing is deleted.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlmodel import select

from .db import Carousel, Clip, Creator, Job, Post, Source, session, utcnow

log = logging.getLogger(__name__)
MISSING_CHECKS = 2  # a video missing this many refreshes in a row counts as removed (not a passing API hiccup)


def creator_of(post: Post) -> tuple[Creator | None, Source | None]:
    with session() as s:
        if post.carousel_id:
            car = s.get(Carousel, post.carousel_id)
            src = s.get(Source, car.source_id) if car else None
        else:
            clip = s.get(Clip, post.clip_id)
            src = s.get(Source, clip.source_id) if clip else None
        creator = s.get(Creator, src.creator_id) if src and src.creator_id else None
    return creator, src


def _creator_posts(creator_id: int) -> list[Post]:
    with session() as s:
        src_ids = [x.id for x in s.exec(select(Source).where(Source.creator_id == creator_id)).all()]
        if not src_ids:
            return []
        clip_ids = [c.id for c in s.exec(select(Clip).where(Clip.source_id.in_(src_ids))).all()]
        car_ids = [c.id for c in s.exec(select(Carousel).where(Carousel.source_id.in_(src_ids))).all()]
        posts = s.exec(select(Post).where(Post.clip_id.in_(clip_ids or [-1]))).all()
        posts += s.exec(select(Post).where(Post.carousel_id.in_(car_ids or [-1]))).all()
    return posts


def hold_queued(creator_id: int, why: str) -> int:
    """Queued posts of this creator's clips wait ("held") until you resume or cancel them."""
    held = 0
    with session() as s:
        for p in _creator_posts(creator_id):
            row = s.get(Post, p.id)
            if row.status != "queued":
                continue
            row.status, row.error = "held", why
            s.add(row)
            for job in s.exec(select(Job).where(Job.kind == "publish_post", Job.ref_id == row.id, Job.status == "pending")).all():
                job.status, job.error = "done", "held"
                s.add(job)
            held += 1
        s.commit()
    return held


def report(post: Post, kind: str, reason: str) -> bool:
    """A post was taken down ("removed") or claimed. Returns False if it was already handled."""
    from . import notify

    with session() as s:
        row = s.get(Post, post.id)
        if row is None or row.takedown:
            return False
        row.takedown, row.takedown_at = kind, utcnow()
        if kind == "removed":
            row.status = "removed"
        row.error = reason
        s.add(row)
        s.commit()
    creator, src = creator_of(post)
    what = "taken down" if kind == "removed" else "claimed"
    msg = f"🛡 A post was {what}: {reason}"
    if creator and creator.rights != "blocked":
        with session() as s:
            c = s.get(Creator, creator.id)
            already_paused = not c.active and c.paused_reason
            c.active = False
            if not already_paused:
                c.paused_reason = f"Post #{post.id} was {what} ({utcnow().astimezone().strftime('%b %d')})"
            s.add(c)
            s.commit()
        held = hold_queued(creator.id, f"Held: a post from {creator.name} was {what}")
        msg += f"\nPaused {creator.name}" + (f" and held {held} queued post(s)" if held else "") + \
            ". Open the dashboard to resume or block them."
    log.warning(msg)
    notify.send(msg)
    return True


def resume(creator_id: int, release: bool = True) -> int:
    """Un-pause a creator; release=True puts their held posts back in the schedule. Returns posts released."""
    from .db import Account, enqueue
    from .schedule import next_slot

    with session() as s:
        c = s.get(Creator, creator_id)
        c.active, c.paused_reason = True, ""
        s.add(c)
        s.commit()
    released = 0
    for p in _creator_posts(creator_id):
        if p.status != "held":
            continue
        with session() as s:
            row = s.get(Post, p.id)
            if release:
                a = s.get(Account, row.account_id)
                when = next_slot(a.id, a.daily_cap) if a else utcnow()
                row.status, row.error, row.scheduled_at = "queued", "", when
            else:
                row.status, row.error = "cancelled", "cancelled: creator blocked"
            s.add(row)
            s.commit()
        if release:
            enqueue("publish_post", p.id, run_after=row.scheduled_at, requeue=True)
            released += 1
    return released


def block(creator_id: int) -> None:
    """Never clip this creator again; their held posts are cancelled."""
    resume(creator_id, release=False)
    with session() as s:
        c = s.get(Creator, creator_id)
        c.rights, c.active = "blocked", False
        s.add(c)
        s.commit()


def summary(days: int = 30) -> dict:
    since = utcnow() - timedelta(days=days)
    with session() as s:
        hits = s.exec(select(Post).where(Post.takedown != "", Post.takedown_at >= since).order_by(Post.takedown_at.desc())).all()
        paused = s.exec(select(Creator).where(Creator.paused_reason != "", Creator.active == False)).all()  # noqa: E712
    held: dict[int, int] = {c.id: sum(1 for p in _creator_posts(c.id) if p.status == "held") for c in paused}
    return {"hits": hits, "paused": paused, "held": held}
