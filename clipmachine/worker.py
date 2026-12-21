"""Background job runner (SQLite-backed queue, no Redis needed).

Runs in-process with the web app by default, or standalone: `python -m clipmachine worker`.
Also schedules discovery for every niche every CM_DISCOVERY_MINUTES (default 30).
Two lanes: the general lane takes any job (highest priority first); the fast lane only takes
live-clip jobs, so a 6-hour VOD analysis never delays a live moment.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import traceback
from datetime import timedelta

from sqlalchemy import update
from sqlmodel import select

from .db import Carousel, Clip, Job, Niche, Post, Source, enqueue, session, utcnow
from .errors import NonRetryable

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
LIVE_PRIORITY = 10
_claim_lock = threading.Lock()
DISCOVERY_EVERY = timedelta(minutes=int(os.environ.get("CM_DISCOVERY_MINUTES", "30")))


def _run(job: Job) -> str:
    from . import pipeline
    from .discovery import discover_niche

    if job.kind == "discover":
        return str(discover_niche(job.ref_id))
    if job.kind == "analyze_source":
        return f"{pipeline.analyze_source(job.ref_id)} candidates"
    if job.kind == "render_clip":
        return str(pipeline.render_clip(job.ref_id))
    if job.kind == "publish_post":
        return pipeline.publish_post(job.ref_id)
    if job.kind == "check_permissions":
        from .permissions import check_niche

        r = check_niche(job.ref_id, force=True)
        return (f"{r['yes']} say yes, {r['no']} say no, {r['none']} say nothing; "
                f"{r['cc_videos']} Creative Commons video(s) marked")
    if job.kind == "translate_clip":
        from . import translate

        with session() as s:
            clip = s.get(Clip, job.ref_id)
        done = [lang for lang in translate.languages_for(clip) if translate.ensure_render(clip.id, lang)]
        return "translated: " + (", ".join(done) or "no pages in other languages")
    if job.kind == "rehook_clip":
        return pipeline.rehook_clip(job.ref_id)
    if job.kind == "plan_carousel":
        from .carousel import plan_and_render

        return plan_and_render(job.ref_id)
    if job.kind == "render_carousel":
        from .carousel import render_carousel

        return f"{render_carousel(job.ref_id)} slides rendered"
    raise ValueError(f"unknown job kind {job.kind}")


def friendly_error(err: str) -> str:
    """Turn common platform errors into an explanation and a next step."""
    low = err.lower()
    if ("429" in err or "too many requests" in low) and "tiktok" not in low and "instagram" not in low:
        return ("YouTube is rate-limiting this computer (HTTP 429). Wait 30-60 minutes and click Analyze again. "
                "If it keeps happening: run update.bat (installs Deno + the latest yt-dlp), and if YouTube asks you to "
                "sign in, add CM_YTDLP_COOKIES_FROM_BROWSER=firefox to .env.  Details: " + err[-300:])
    if "sign in to confirm" in low or "not a bot" in low:
        return ("YouTube wants a signed-in browser. Add CM_YTDLP_COOKIES_FROM_BROWSER=firefox (or edge) to .env, "
                "make sure you're logged in to YouTube in that browser, restart, and try again.  Details: " + err[-300:])
    if "javascript runtime" in low or "n challenge" in low or "signature" in low:
        return "yt-dlp needs Deno for YouTube: run update.bat (or: winget install DenoLand.Deno), then restart.  Details: " + err[-300:]
    if "faster-whisper is not installed" in low:
        return "This video has no usable captions and speech-to-text isn't installed: run setup.bat again."
    return err


def _mark_failed(job: Job, err: str) -> None:
    if job.kind == "publish_post":
        from . import notify

        notify.send(f"❌ A post failed (post #{job.ref_id}): {friendly_error(err)[:300]}")
    model = {"analyze_source": Source, "render_clip": Clip, "publish_post": Post,
             "plan_carousel": Carousel, "render_carousel": Carousel}.get(job.kind)
    if not model:
        return
    with session() as s:
        row = s.get(model, job.ref_id)
        if row is not None:
            row.status, row.error = "failed", friendly_error(err)[-2000:]
            s.add(row)
            s.commit()


def claim_next(min_priority: int | None = None, kinds: tuple[str, ...] | None = None) -> Job | None:
    with _claim_lock, session() as s:
        q = select(Job).where(Job.status == "pending", Job.run_after <= utcnow())
        if min_priority is not None:
            q = q.where(Job.priority >= min_priority)
        if kinds:
            q = q.where(Job.kind.in_(kinds))
        job = s.exec(q.order_by(Job.priority.desc(), Job.id)).first()
        if job is None:
            return None
        # Conditional update so two worker processes can never both take the same job.
        res = s.execute(
            update(Job).where(Job.id == job.id, Job.status == "pending")
            .values(status="running", attempts=Job.attempts + 1, updated_at=utcnow())
        )
        s.commit()
        if res.rowcount != 1:
            return None
        s.refresh(job)
        return job


def run_one(min_priority: int | None = None, kinds: tuple[str, ...] | None = None) -> bool:
    job = claim_next(min_priority, kinds)
    if job is None:
        return False
    log.info("job %s %s(%s) attempt %s", job.id, job.kind, job.ref_id, job.attempts)
    try:
        result = _run(job)
        job.status, job.error = "done", result[:2000]
    except (PermissionError, NonRetryable) as e:  # not retryable
        job.status, job.error = "failed", str(e)
        _mark_failed(job, str(e))
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        log.error("job %s failed: %s\n%s", job.id, err, traceback.format_exc())
        if job.attempts < MAX_ATTEMPTS:
            job.status, job.error = "pending", err
            job.run_after = utcnow() + timedelta(minutes=2 * job.attempts)
        else:
            job.status, job.error = "failed", err
            _mark_failed(job, err)
    job.updated_at = utcnow()
    with session() as s:
        s.add(job)
        s.commit()
    return True


def recover_stuck() -> None:
    """After a crash/restart, put interrupted jobs back in the queue, unless they keep killing the app."""
    with session() as s:
        jobs = s.exec(select(Job).where(Job.status == "running")).all()
        retired = []
        for job in jobs:
            if job.attempts >= MAX_ATTEMPTS:
                job.status = "failed"
                job.error = (f"Stopped after {job.attempts} tries: the app closed or crashed while running this job each "
                             "time (often speech-to-text running out of memory on a very long video). Try a smaller "
                             "speech-to-text model in Settings, then Retry.")
                retired.append(job)
            else:
                job.status = "pending"
            s.add(job)
        s.commit()
    for job in retired:
        _mark_failed(job, job.error)


_last_autopilot = [0.0]
_last_stats = [0.0]
_last_cleanup = [0.0]


_last_watch = [0.0]


def run_periodic() -> None:
    """Every 2 min check the watch folder; every 3 h refresh post views; once a day clean old working files."""
    import time as _t

    now = _t.time()
    if now - _last_watch[0] > 120:
        _last_watch[0] = now
        try:
            from .watchfolder import scan

            scan()
        except Exception:
            log.exception("watch folder scan failed")
    if now - _last_stats[0] > 3 * 3600:
        _last_stats[0] = now
        try:
            from .stats import refresh_all

            refresh_all()
        except Exception:
            log.exception("stats refresh failed")
    if now - _last_cleanup[0] > 24 * 3600:
        first_run = _last_cleanup[0] == 0.0
        _last_cleanup[0] = now
        if not first_run:
            try:
                daily_summary()
            except Exception:
                log.exception("daily summary failed")
        try:
            from .housekeeping import cleanup

            cleanup()
        except Exception:
            log.exception("cleanup failed")


def run_autopilot(every: float = 120.0) -> None:
    import time as _t

    if _t.time() - _last_autopilot[0] < every:
        return
    _last_autopilot[0] = _t.time()
    from . import autopilot

    autopilot.tick()


def daily_summary() -> str:
    """One message a day: what got posted, what failed, views, earnings, AI spend."""
    from datetime import timedelta as _td

    from . import costs, notify, stats

    since = utcnow() - _td(hours=24)
    with session() as s:
        posts = s.exec(select(Post).where(Post.posted_at >= since)).all()
        failed = s.exec(select(Post).where(Post.status == "failed", Post.created_at >= since)).all()
        queued = s.exec(select(Post).where(Post.status == "queued")).all()
    res = stats.summary(30)
    text = (f"📊 Clip Machine, last 24 h: {len([p for p in posts if p.status == 'posted'])} posted, "
            f"{len([p for p in posts if p.status == 'exported'])} ready to post by hand, {len(failed)} failed, "
            f"{len(queued)} scheduled next.\n30 days: {res['views']:,} views, est. ${res['earnings']:.2f} from campaigns. "
            f"AI today ${costs.spent_today():.2f}.")
    notify.send(text)
    return text


def schedule_discovery() -> None:
    with session() as s:
        niche_ids = [n.id for n in s.exec(select(Niche)).all()]
        last = s.exec(select(Job).where(Job.kind == "discover").order_by(Job.id.desc())).first()
    if last and last.created_at > utcnow() - DISCOVERY_EVERY:
        return
    for nid in niche_ids:
        enqueue("discover", nid)


def loop(stop: threading.Event | None = None, idle_sleep: float = 2.0, fast_lane: bool = False, lead: bool = True,
         kinds: tuple[str, ...] | None = None) -> None:
    stop = stop or threading.Event()
    if not fast_lane and lead:
        recover_stuck()
        from .autostart import keep_awake

        if keep_awake():  # Windows: no sleep while the app runs, so schedules and autopilot keep going
            log.info("keeping the PC awake while Clip Machine runs (CM_KEEP_AWAKE=0 to turn off)")
    while not stop.is_set():
        try:
            if not fast_lane and lead:
                schedule_discovery()
                run_autopilot()
                run_periodic()
            if not run_one(LIVE_PRIORITY if fast_lane else None, kinds):
                stop.wait(1.0 if fast_lane else idle_sleep)
        except Exception:  # never let the loop die
            log.exception("worker loop error")
            stop.wait(5)


def start_background() -> threading.Event:
    """CM_WORKERS general lanes (default 2: analyze/render in parallel) + 1 fast lane for live clips."""
    stop = threading.Event()
    lanes = max(1, int(os.environ.get("CM_WORKERS", "2")))
    for i in range(lanes):
        threading.Thread(target=loop, args=(stop,), kwargs={"lead": i == 0}, name=f"clipmachine-worker{i}", daemon=True).start()
    threading.Thread(target=loop, args=(stop,), kwargs={"fast_lane": True}, name="clipmachine-fastlane", daemon=True).start()
    # Posts go out on time even while long analyses keep the general lanes busy.
    threading.Thread(target=loop, args=(stop,), kwargs={"lead": False, "kinds": ("publish_post",)},
                     name="clipmachine-publisher", daemon=True).start()
    return stop


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    loop()
