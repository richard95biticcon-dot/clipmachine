"""Autopilot (mass clipping), per niche:

  1. analyze new videos from creators you have rights to (campaign / permission / own),
     up to `auto_daily_analyses` a day and never past the daily AI cap
  2. approve the best clips (score >= `auto_min_score`, at most `auto_per_source` per video) -> render
  3. if `auto_publish`: schedule each rendered clip to the niche's direct-posting pages, spread through the day
     within each page's daily limit (download-and-post pages are skipped: nobody would post them)
"""
from __future__ import annotations

import json
import logging
from datetime import datetime

from sqlmodel import select

from . import costs
from .db import RIGHTS, Account, Clip, Creator, Niche, Post, Source, enqueue, session
from .pipeline import source_rights

log = logging.getLogger(__name__)
TYPICAL_VIDEO_SECONDS = 90 * 60


def _today() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def daily_cost_ceiling(niche: Niche) -> float:
    return niche.auto_daily_analyses * costs.estimate_analyze(TYPICAL_VIDEO_SECONDS)


def analyzed_today(niche_id: int) -> int:
    with session() as s:
        rows = s.exec(select(Source).where(Source.niche_id == niche_id, Source.meta_json.contains(_today()))).all()
    return sum(1 for r in rows if r.meta.get("autopilot_day") == _today())


def tick() -> list[str]:
    """Queue analyses for every autopilot niche. Called by the worker every couple of minutes."""
    actions: list[str] = []
    with session() as s:
        niches = s.exec(select(Niche).where(Niche.autopilot == True)).all()  # noqa: E712
    for niche in niches:
        room = niche.auto_daily_analyses - analyzed_today(niche.id)
        if room <= 0:
            continue
        with session() as s:
            creators = {c.id: c for c in s.exec(select(Creator).where(Creator.niche_id == niche.id, Creator.active == True)).all()}  # noqa: E712
            candidates = s.exec(select(Source).where(Source.niche_id == niche.id, Source.status == "new",
                                                     Source.kind.in_(("vod", "upload")))
                                .order_by(Source.viewers.desc())).all()
        for src in candidates:
            if room <= 0:
                break
            c = creators.get(src.creator_id)
            if src.creator_id and c is None:
                continue  # paused (e.g. by the takedown guard) or removed
            if source_rights(src, c) not in RIGHTS:
                continue
            try:
                costs.check_budget()
            except costs.BudgetExceeded as e:
                actions.append(f"{niche.name}: paused, {e}")
                break
            meta = src.meta
            meta["autopilot_day"] = _today()
            with session() as s:
                row = s.get(Source, src.id)
                row.status, row.meta_json = "queued", json.dumps(meta)
                s.add(row)
                s.commit()
            enqueue("analyze_source", src.id)
            room -= 1
            actions.append(f"{niche.name}: analyzing '{src.title[:50]}'")
    for a in actions:
        log.info("autopilot: %s", a)
    return actions


def after_analysis(source_id: int) -> int:
    """Approve the best clips of a freshly analyzed video. Returns how many were approved."""
    with session() as s:
        src = s.get(Source, source_id)
        niche = s.get(Niche, src.niche_id) if src else None
        if not niche or not niche.autopilot or src.kind == "capture":
            return 0
        clips = s.exec(select(Clip).where(Clip.source_id == source_id, Clip.status == "suggested",
                                          Clip.score >= niche.auto_min_score, Clip.duplicate_of == None)  # noqa: E711
                       .order_by(Clip.score.desc()).limit(niche.auto_per_source)).all()
        for c in clips:
            c.status, c.auto = "approved", True
            s.add(c)
        s.commit()
    for c in clips:
        enqueue("render_clip", c.id)
    return len(clips)


def direct_accounts(niche_id: int) -> list[Account]:
    from .publish import DIRECT, ready

    with session() as s:
        accounts = s.exec(select(Account).where(Account.niche_id == niche_id, Account.active == True)).all()  # noqa: E712
    return [a for a in accounts if a.publisher in DIRECT and ready(a)]


def schedule_clip(clip_id: int, accounts: list[Account], auto: bool = True, trial: bool = False,
                  ab: bool = True) -> list[Post]:
    """One post per account at that account's next free slot. With ab=True and alternative hooks available, the
    pages get different hooks (A/B test) so the winner can be learned from views."""
    from .pipeline import clip_hooks, rendered_seconds
    from .rules import parse, problems
    from .schedule import clip_times, next_slot, stagger_for

    with session() as s:
        clip = s.get(Clip, clip_id)
        src = s.get(Source, clip.source_id)
        creator = s.get(Creator, src.creator_id) if src and src.creator_id else None
    rules = parse(creator.campaign_rules if creator else "")
    seconds = rendered_seconds(clip)
    accounts = [a for a in accounts if not problems(rules, seconds, a.platform)]  # only posts that can earn
    n_hooks = len(clip_hooks(clip)) if ab else 1
    avoid, gap = clip_times(clip_id), stagger_for(len(accounts))
    posts = []
    for i, a in enumerate(accounts):
        if a.publisher == "meta_facebook" and clip.duration > 90:
            continue  # Facebook Reels max 90 s
        when = next_slot(a.id, a.daily_cap, avoid=avoid, avoid_gap=gap)
        avoid.append(when)
        with session() as s:
            p = Post(clip_id=clip_id, account_id=a.id, scheduled_at=when, auto=auto,
                     trial=trial and a.platform == "instagram", hook_variant=i % n_hooks if n_hooks > 1 else 0)
            s.add(p)
            s.commit()
            s.refresh(p)
        enqueue("publish_post", p.id, run_after=when)
        posts.append(p)
    return posts


def after_render(clip_id: int) -> int:
    """Schedule an autopilot clip to the niche's direct-posting pages."""
    with session() as s:
        clip = s.get(Clip, clip_id)
        src = s.get(Source, clip.source_id) if clip else None
        niche = s.get(Niche, src.niche_id) if src else None
        already = s.exec(select(Post).where(Post.clip_id == clip_id)).first()
        creator = s.get(Creator, src.creator_id) if src and src.creator_id else None
    if not clip or not clip.auto or not niche or not niche.auto_publish or already:
        return 0
    if creator and not creator.active:
        return 0  # paused: don't post more of their clips
    return len(schedule_clip(clip_id, direct_accounts(niche.id)))


__all__ = ["after_analysis", "after_render", "daily_cost_ceiling", "direct_accounts", "schedule_clip", "tick"]
