"""Data model.

Niche ──< Creator          (who we clip, and the rights we hold to do it)
  │   ──< Account          (our pages: one angle per account, per platform)
  │   ──< Source ──< Clip ──< Post
Job: background work queue (discover, analyze, render, publish).
LiveEvent: a moment during a live stream (chat spike, loud moment, "clip that" press) to capture.
Suggestion: a channel / video / live stream found by searching a niche, waiting to be added or dismissed.
ApiUsage: every paid Claude call with its tokens and dollar cost.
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
RIGHTS = ("campaign", "permission", "own", "public_domain", "cc_by")
RIGHTS_ALL = RIGHTS + ("unverified", "blocked")
RIGHTS_LABELS = {
    "campaign": "campaign: they pay clippers",
    "permission": "permission: they said yes",
    "own": "own: your content",
    "public_domain": "public domain",
    "cc_by": "Creative Commons: free with credit",
    "unverified": "unverified: can't post yet",
    "blocked": "blocked: never clip",
}
LAYOUTS = ("auto", "blur", "crop", "stack")  # auto = center on the speaker's face, else blur


class Niche(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    description: str = ""
    # What makes a great clip in this niche: fed straight to the clip-picker.
    style_prompt: str = ""
    default_hashtags: str = ""
    keywords: str = ""  # comma-separated: used for live / trending search
    # Autopilot (mass clipping): analyze -> approve -> render -> schedule, within limits.
    autopilot: bool = False
    auto_min_score: int = 75  # clips scoring at least this are approved automatically
    auto_per_source: int = 3  # max clips approved per video
    auto_daily_analyses: int = 10  # max videos analyzed per day by autopilot
    auto_publish: bool = False  # schedule approved clips to this niche's direct-posting pages
    tighten_pauses: bool = False  # jump-cut pauses out of clips (great for podcasts, can hurt comedic timing)
    punch_in: bool = False  # alternate ~10% zoom each sentence / cut
    caption_style: str = "karaoke"  # karaoke | pop | keywords | clean
    watermark: str = ""  # small text in the corner of every clip, e.g. @yourpage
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
    default_layout: str = "auto"
    live_clip: bool = False  # record + auto-clip this creator while they are live
    active: bool = True
    permission_hint: str = ""  # yes | no | none: what their channel text says about clipping (permissions.py)
    permission_evidence: str = ""  # JSON: the quote and where it was found
    permission_checked_at: Optional[datetime] = None
    paused_reason: str = ""  # set by the takedown guard: why this creator was paused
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
    publisher: str = "manual"  # manual | youtube_api | meta_instagram | meta_facebook
    token_file: str = ""  # OAuth token path for API publishers (YouTube)
    external_id: str = ""  # YouTube channel id / Instagram user id / Facebook Page id
    access_token: str = ""  # Meta Page access token (long-lived), stored locally only
    page_id: str = ""  # Instagram: the linked Facebook Page (used to host carousel images)
    avatar: str = ""
    daily_cap: int = 3
    language: str = ""  # "" = the video's own language; "es", "pt"...: posts get translated captions + hook
    active: bool = True
    created_at: datetime = Field(default_factory=utcnow)


class Source(SQLModel, table=True):
    """A long-form video, VOD or live stream that we might clip from."""

    id: Optional[int] = Field(default=None, primary_key=True)
    niche_id: int = Field(foreign_key="niche.id", index=True)
    creator_id: Optional[int] = Field(default=None, foreign_key="creator.id")
    url: str = Field(index=True)
    platform: str = "youtube"
    kind: str = "vod"  # vod | live | offline | upload | clip | capture (piece of a live stream)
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
    origin: str = "ai"  # ai | community_clip | manual | live
    auto: bool = False  # approved by autopilot
    layout: str = "auto"
    crop_x: float = 0.5  # horizontal focus for "crop" layout, 0..1
    captions: bool = True
    tighten: bool = False  # cut pauses (jump cuts) when rendering
    zoom: bool = False  # punch-in zooms when rendering
    caption_style: str = ""  # "" = the niche's style
    emphasis: str = ""  # comma-separated key words to color
    alt_hooks: str = ""  # one alternative hook per line (A/B tests across pages)
    duplicate_of: Optional[int] = None  # an earlier clip with (almost) the same words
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
    clip_id: int = Field(default=0, index=True)  # 0 for carousel posts
    carousel_id: Optional[int] = Field(default=None, index=True)
    account_id: int = Field(foreign_key="account.id", index=True)
    # queued -> publishing -> posted | exported | failed
    status: str = "queued"
    trial: bool = False  # Instagram trial reel: shown to non-followers first
    auto: bool = False  # scheduled by autopilot
    scheduled_at: Optional[datetime] = None
    external_url: str = ""
    external_id: str = ""  # YouTube video id / Instagram media id / Facebook video id
    error: str = ""
    views: int = 0
    likes: int = 0
    stats_at: Optional[datetime] = None
    submitted: bool = False  # submitted to the creator's clipping campaign
    paid_usd: float = 0.0  # payout received for this post
    hook_variant: int = 0  # which on-screen hook this post used (0 = main, 1+ = A/B alternatives)
    hook_used: str = ""  # the exact hook text this post went out with (A/B results survive hook edits)
    caption: str = ""  # the full caption this post went out with (copy it when finishing a TikTok draft)
    takedown: str = ""  # "" | removed | claimed (guard.py)
    takedown_at: Optional[datetime] = None
    missing_checks: int = 0  # view refreshes in a row that couldn't find the video
    created_at: datetime = Field(default_factory=utcnow)
    posted_at: Optional[datetime] = None


class Job(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    kind: str  # discover | analyze_source | render_clip | publish_post
    ref_id: int = 0
    status: str = "pending"  # pending | running | done | failed
    priority: int = 0  # live clips jump the queue (see worker.LIVE_PRIORITY)
    attempts: int = 0
    error: str = ""
    run_after: datetime = Field(default_factory=utcnow)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class LiveEvent(SQLModel, table=True):
    """A moment in a live stream to capture: detected automatically or requested with "Clip that"."""

    id: Optional[int] = Field(default=None, primary_key=True)
    source_id: int = Field(foreign_key="source.id", index=True)  # the live Source
    kind: str = "manual"  # chat_spike | loudness | manual
    at: datetime = Field(default_factory=utcnow)  # when the moment happened
    pre_roll: float = 45.0  # seconds kept before `at`
    post_roll: float = 15.0  # seconds kept after `at`
    score: float = 0.0
    detail: str = ""
    # requested -> captured | failed | merged
    status: str = "requested"
    capture_source_id: Optional[int] = None
    error: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class Suggestion(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    niche_id: int = Field(foreign_key="niche.id", index=True)
    platform: str  # youtube | twitch
    kind: str  # channel | video | live
    ref: str = Field(index=True)  # channel id / login / video URL
    title: str = ""
    channel: str = ""
    channel_ref: str = ""  # what goes into Creator.channel_ref
    thumbnail: str = ""
    subscribers: int = 0
    views: int = 0
    viewers: int = 0
    duration: float = 0.0
    detail: str = ""
    query: str = ""
    license: str = ""  # YouTube videos: creativeCommon | youtube
    permission: str = ""  # channels: yes | no (what their description says about clipping)
    permission_quote: str = ""
    status: str = "new"  # new | added | dismissed
    updated_at: datetime = Field(default_factory=utcnow)


class Carousel(SQLModel, table=True):
    """An Instagram-style carousel built from one source: cover, quote screenshots, captioned clips, CTA."""

    id: Optional[int] = Field(default=None, primary_key=True)
    niche_id: int = Field(foreign_key="niche.id", index=True)
    source_id: int = Field(foreign_key="source.id", index=True)
    title: str = ""  # the angle, e.g. "5 money rules from Alex"
    caption_text: str = ""
    hashtags: str = ""
    handle: str = ""  # shown on every slide, e.g. @yourpage
    accent: str = "#FFD400"
    score: float = 0.0  # how well the video suits a carousel (0-100)
    reason: str = ""
    # planning -> rendering -> ready | partial | failed ; exported when the ZIP was made
    status: str = "planning"
    error: str = ""
    export_path: str = ""
    post_url: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    exported_at: Optional[datetime] = None


class CarouselSlide(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    carousel_id: int = Field(foreign_key="carousel.id", index=True)
    position: int = 0
    kind: str = "quote"  # cover | quote (screenshot + quote) | clip (captioned video) | cta
    start: float = 0.0  # frame time for images, clip start for clips
    end: float = 0.0
    headline: str = ""
    body: str = ""
    status: str = "pending"  # pending | rendered | failed
    render_path: str = ""
    error: str = ""


class Translation(SQLModel, table=True):
    """A clip's subtitles, hooks, title and caption in another language (paid once, reused for every page)."""

    id: Optional[int] = Field(default=None, primary_key=True)
    clip_id: int = Field(index=True)
    lang: str
    key: str = ""  # fingerprint of what was translated: a changed clip gets a fresh translation
    data_json: str = "{}"
    created_at: datetime = Field(default_factory=utcnow)


class ApiUsage(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    at: datetime = Field(default_factory=utcnow, index=True)
    purpose: str = "analyze"  # analyze | live
    ref_id: int = 0  # source id
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


_engine = None


def _sqlite_add_missing_columns(eng) -> None:
    """Tiny forward-only migration: add columns that newer code defines to older SQLite DBs."""
    from sqlalchemy import Boolean, Float, Integer, inspect, text

    insp = inspect(eng)
    with eng.begin() as conn:
        for table in SQLModel.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(dialect=eng.dialect)}'
                default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                if default is None and not col.nullable:
                    default = 0 if isinstance(col.type, (Boolean, Integer, Float)) else ""
                if default is not None:
                    lit = int(default) if isinstance(default, bool) else default
                    ddl += f" NOT NULL DEFAULT {lit!r}" if not isinstance(lit, str) else f" NOT NULL DEFAULT '{lit}'"
                conn.execute(text(ddl))


def engine():
    global _engine
    if _engine is None:
        settings.ensure_dirs()
        _engine = create_engine(
            settings.db_url,
            connect_args={"check_same_thread": False, "timeout": 30} if settings.db_url.startswith("sqlite") else {},
        )
        SQLModel.metadata.create_all(_engine)
        if settings.db_url.startswith("sqlite"):
            _sqlite_add_missing_columns(_engine)
    return _engine


def session() -> Session:
    return Session(engine(), expire_on_commit=False)


def enqueue(kind: str, ref_id: int = 0, run_after: datetime | None = None, priority: int = 0,
            requeue: bool = False) -> Job:
    """Add a job unless an identical one is already waiting.

    By default a *running* identical job also counts (double clicks don't double the work). requeue=True is for a
    job re-scheduling itself, or an edit made while a render runs: a new job is added to run after the current one.
    """
    statuses = ("pending",) if requeue else ("pending", "running")
    with session() as s:
        existing = s.exec(
            select(Job).where(Job.kind == kind, Job.ref_id == ref_id, Job.status.in_(statuses))
        ).first()
        if existing:
            return existing
        job = Job(kind=kind, ref_id=ref_id, run_after=run_after or utcnow(), priority=priority)
        s.add(job)
        s.commit()
        s.refresh(job)
        return job


def iter_rows(model, *where) -> Iterator[Any]:
    with session() as s:
        yield from s.exec(select(model).where(*where)).all()
