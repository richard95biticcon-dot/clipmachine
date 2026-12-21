"""Posting slots: spread each page's posts evenly through the day, within its daily limit.

Posting window is 9:00-23:00 in this computer's local time (CM_POST_WINDOW="9-23"). With a daily cap of
4 a page gets posts at ~10:45, 14:15, 17:45 and 21:15, never two closer than half a slot apart.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from sqlmodel import select

from .db import Post, session, utcnow


def window() -> tuple[int, int]:
    raw = os.environ.get("CM_POST_WINDOW", "9-23")
    try:
        a, b = (int(x) for x in raw.split("-"))
        if 0 <= a < b <= 24:
            return a, b
    except ValueError:
        pass
    return 9, 23


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def busy_times(account_id: int, since: datetime) -> list[datetime]:
    with session() as s:
        rows = s.exec(select(Post).where(Post.account_id == account_id,
                                         Post.status.in_(("queued", "publishing", "posted", "exported", "inbox")))).all()
    out = []
    for p in rows:
        t = p.scheduled_at or p.posted_at or p.created_at
        if t and _aware(t) >= since:
            out.append(_aware(t))
    return out


def stagger() -> timedelta:
    """Gap between copies of the same clip on different pages (CM_STAGGER_HOURS, default 2)."""
    try:
        return timedelta(hours=float(os.environ.get("CM_STAGGER_HOURS", "2")))
    except ValueError:
        return timedelta(hours=2)


def clip_times(clip_id: int) -> list[datetime]:
    """When this clip is already scheduled or posted (any page)."""
    with session() as s:
        posts = s.exec(select(Post).where(Post.clip_id == clip_id, Post.status.not_in(("cancelled", "failed")))).all()
    return [_aware(p.posted_at or p.scheduled_at) for p in posts if (p.posted_at or p.scheduled_at)]


def stagger_for(n_pages: int) -> timedelta:
    """The stagger, shrunk when many pages share a clip so all copies still go out within about a day."""
    start_h, end_h = window()
    return min(stagger(), timedelta(hours=(end_h - start_h) / max(1, n_pages)))


def next_slot(account_id: int, daily_cap: int, after: datetime | None = None, extra_busy: list[datetime] | None = None,
              avoid: list[datetime] | None = None, avoid_gap: timedelta | None = None) -> datetime:
    """The first free slot (UTC) for this account at least 10 minutes from `after` (default: now), and at least
    `avoid_gap` away from every time in `avoid` (other pages posting the same clip)."""
    cap = max(1, daily_cap)
    start_h, end_h = window()
    spacing = timedelta(seconds=(end_h - start_h) * 3600 / cap)
    earliest = _aware(after or utcnow()) + timedelta(minutes=10)
    busy = busy_times(account_id, earliest - timedelta(days=1)) + list(extra_busy or [])
    local_earliest = earliest.astimezone()
    for d in range(0, 30):
        day = (local_earliest + timedelta(days=d)).replace(hour=start_h, minute=0, second=0, microsecond=0)
        day_end = day + timedelta(hours=end_h - start_h)
        used_today = sum(1 for b in busy if day <= b.astimezone() < day_end)
        if used_today >= cap:
            continue
        for i in range(cap):
            slot = day + spacing * (i + 0.5)
            if slot < local_earliest:
                continue
            if any(abs(slot - b) < spacing / 2 for b in busy):
                continue
            if avoid and avoid_gap and any(abs(slot - _aware(a)) < avoid_gap for a in avoid):
                continue
            return slot.astimezone(timezone.utc)
    return earliest + timedelta(days=1)


def local_label(d: datetime | None) -> str:
    if not d:
        return ""
    local = _aware(d).astimezone()
    today = datetime.now().astimezone().date()
    day = "today" if local.date() == today else ("tomorrow" if local.date() == today + timedelta(days=1)
                                                 else local.strftime("%a %b %d"))
    return f"{day} {local.strftime('%I:%M %p').lstrip('0')}"
