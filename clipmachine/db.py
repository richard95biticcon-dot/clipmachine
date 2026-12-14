"""Data model.

Niche ──< Creator          (who we clip, and the rights we hold to do it)
  │   ──< Account          (our pages: one angle per account, per platform)
  │   ──< Source ──< Clip ──< Post
Job: background work queue (discover, analyze, render, publish).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from sqlmodel import Field, Session, SQLModel, create_engine, select

from .config import settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- Enumerations (plain strings keep SQLite + forms simple) -----------------

PLATFORMS = ("youtube", "twitch", "kick", "tiktok", "instagram", "other")
PUBLISH_PLATFORMS = ("youtube", "tiktok", "instagram")
# Rights you hold to clip a creator. Only these may be published.
RIGHTS = ("campaign", "permission", "own", "public_domain")
RIGHTS_ALL = RIGHTS + ("unverified",)
LAYOUTS = ("blur", "crop", "stack")


class Niche(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    description: str = ""
    # What makes a great clip in this niche: fed straight to the clip-picker.
    style_prompt: str = ""
    default_hashtags: str = ""
    keywords: str = ""  # comma-separated: used for live / trending search
    created_at: datetime = Field(default_factory=utcnow)


class Creator(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    niche_id: int = Field(foreign_key="niche.id", index=True)
    name: str
    platform: str = "youtube"  # youtube | twitch | kick
    # youtube: channel id (UC...) ; twitch/kick: login name
    channel_ref: str
    rights: str = "unverified"
    campaign_url: str = ""
    cpm_usd: float = 0.0  # campaign payout per 1k views, for prioritisation
    campaign_rules: str = ""  # e.g. "must tag @x, no music, 9:16, min 15s"
    # Facecam rectangle for the "stack" layout, as fractions "x,y,w,h" of the frame.
    facecam_rect: str = ""
    default_layout: str = "blur"
    active: bool = True
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def can_publish(self) -> bool:
        return self.rights in RIGHTS


class Account(SQLModel, table=True):
    """One of *our* pages. Created by a human on the platform, then connected here."""

    id: Optional[int] = Field(default=None, primary_key=True)
    niche_id: int = Field(foreign_key="niche.id", index=True)
    platform: str  # youtube | tiktok | instagram
    handle: str
    angle: str = ""  # what this page is about, e.g. "best of <streamer>" / "money advice clips"
    creator_id: Optional[int] = Field(default=None, foreign_key="creator.id")  # dedicated page
    publisher: str = "manual"  # manual | youtube_api
    token_file: str = ""  # OAuth token path for API publishers
    daily_cap: int = 3
    active: bool = True
    created_at: datetime = Field(default_factory=utcnow)


class Source(SQLModel, table=True):
    """A long-form video, VOD or live stream that we might clip from."""

    id: Optional[int] = Field(default=None, primary_key=True)
    niche_id: int = Field(foreign_key="niche.id", index=True)
    creator_id: Optional[int] = Field(default=None, foreign_key="creator.id")
    url: str = Field(index=True)
    platform: str = "youtube"
    kind: str = "vod"  # vod | live | upload | clip
    title: str = ""
    channel: str = ""
    thumbnail: str = ""
    duration: float = 0.0
    published_at: Optional[datetime] = None
    viewers: int = 0  # concurrent viewers (live) or view count
    discovered_via: str = "manual"
    # new -> queued -> analyzing -> ready | failed | skipped
    status: str = "new"
    error: str = ""
    meta_json: str = "{}"
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def meta(self) -> dict[str, Any]:
        return json.loads(self.meta_json or "{}")


class Clip(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    source_id: int = Field(foreign_key="source.id", index=True)
    start: float
    end: float
    title: str = ""
    hook: str = ""  # on-screen text in the first seconds
    reason: str = ""  # why the picker chose it
    context_note: str = ""  # added commentary/context (originality layer)
    transcript: str = ""
    score: float = 0.0
    origin: str = "ai"  # ai | community_clip | manual
    layout: str = "blur"
    crop_x: float = 0.5  # horizontal focus for "crop" layout, 0..1
    captions: bool = True
    caption_text: str = ""  # post caption / description
    hashtags: str = ""
    # suggested -> approved -> rendering -> rendered | rejected | failed
    status: str = "suggested"
    render_path: str = ""
    error: str = ""
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


class Post(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    clip_id: int = Field(foreign_key="clip.id", index=True)
    account_id: int = Field(foreign_key="account.id", index=True)
    # queued -> publishing -> posted | exported | failed
    status: str = "queued"
    scheduled_at: Optional[datetime] = None
    external_url: str = ""
    error: str = ""
    views: int = 0
    created_at: datetime = Field(default_factory=utcnow)
    posted_at: Optional[datetime] = None


class Job(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    kind: str  # discover | analyze_source | render_clip | publish_post
    ref_id: int = 0
    status: str = "pending"  # pending | running | done | failed
    attempts: int = 0
    error: str = ""
    run_after: datetime = Field(default_factory=utcnow)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


_engine = None


def engine():
    global _engine
    if _engine is None:
        settings.ensure_dirs()
        _engine = create_engine(
            settings.db_url,
            connect_args={"check_same_thread": False, "timeout": 30} if settings.db_url.startswith("sqlite") else {},
        )
        SQLModel.metadata.create_all(_engine)
    return _engine


def session() -> Session:
    return Session(engine(), expire_on_commit=False)


def enqueue(kind: str, ref_id: int = 0, run_after: datetime | None = None) -> Job:
    """Add a job unless an identical one is already pending/running."""
    with session() as s:
        existing = s.exec(
            select(Job).where(Job.kind == kind, Job.ref_id == ref_id, Job.status.in_(("pending", "running")))
        ).first()
        if existing:
            return existing
        job = Job(kind=kind, ref_id=ref_id, run_after=run_after or utcnow())
        s.add(job)
        s.commit()
        s.refresh(job)
        return job


def iter_rows(model, *where) -> Iterator[Any]:
    with session() as s:
        yield from s.exec(select(model).where(*where)).all()
