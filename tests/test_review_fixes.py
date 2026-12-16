"""Regression tests for the issues found in the code review."""
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import costs, pipeline, worker
from clipmachine.db import Account, ApiUsage, Clip, Job, Niche, Post, Source, enqueue, session, utcnow
from clipmachine.errors import LLMError, NonRetryable
from clipmachine.highlights import PickRequest, _ClipOut, _Response, pick_clips
from clipmachine.transcript import Word
from clipmachine.web.app import app


def _niche(name="Fix"):
    with session() as s:
        n = Niche(name=name)
        s.add(n); s.commit(); s.refresh(n)
        return n


def test_job_can_requeue_itself_while_running():
    j = enqueue("publish_post", 424242)
    with session() as s:
        row = s.get(Job, j.id)
        row.status = "running"
        s.add(row); s.commit()
    assert enqueue("publish_post", 424242).id == j.id  # double click while running: no duplicate
    again = enqueue("publish_post", 424242, run_after=utcnow() + timedelta(hours=1), requeue=True)
    assert again.id != j.id and again.status == "pending"


def test_failed_windows_still_count_and_keep_good_ones():
    words = [Word(i * 0.5, i * 0.5 + 0.4, "w") for i in range(12000)]  # 3 windows
    n = {"i": 0}

    def call(client, system, user):
        n["i"] += 1
        if n["i"] == 2:
            raise LLMError("declined", {"input_tokens": 500, "output_tokens": 100})
        r = _Response(clips=[_ClipOut(start="00:10", end="00:40", title="t", hook="h", context_note="c", caption="",
                                      hashtags=[], score=50, reason="r")])
        r._usage = {"input_tokens": 1000, "output_tokens": 200}
        return r

    req = PickRequest(words=words, source_title="x", min_seconds=10, max_seconds=60)
    out = pick_clips(req, client=object(), call=call)
    assert out and req.usage == {"input_tokens": 2500, "output_tokens": 500}  # the failed window is billed too

    def always_fail(client, system, user):
        raise LLMError("declined", {"input_tokens": 100, "output_tokens": 0})

    req2 = PickRequest(words=words, source_title="x")
    with pytest.raises(LLMError):
        pick_clips(req2, client=object(), call=always_fail)
    assert req2.usage["input_tokens"] == 300


def test_llm_errors_are_not_retried(monkeypatch):
    monkeypatch.setattr(worker, "_run", lambda job: (_ for _ in ()).throw(LLMError("refused", {})))
    with session() as s:
        for j in s.exec(select(Job).where(Job.status == "pending")).all():
            j.status = "done"; s.add(j)
        s.commit()
    j = enqueue("analyze_source", 535353)
    assert worker.run_one()
    with session() as s:
        row = s.get(Job, j.id)
    assert row.status == "failed" and row.attempts == 1


def test_carousel_plan_failure_is_billed(sample_video):
    from clipmachine.carousel import plan_carousel
    from clipmachine.db import Carousel
    from clipmachine.transcript import save_words

    n = _niche()
    with session() as s:
        src = Source(niche_id=n.id, url=str(sample_video))
        s.add(src); s.commit(); s.refresh(src)
        car = Carousel(niche_id=n.id, source_id=src.id)
        s.add(car); s.commit(); s.refresh(car)
    save_words([Word(1, 2, "hi")], pipeline.work_dir(src.id) / "words.json")

    def bad(system, user):
        raise LLMError("bad json", {"input_tokens": 10_000, "output_tokens": 1_000})

    with pytest.raises(LLMError):
        plan_carousel(car.id, call=bad)
    with session() as s:
        u = s.exec(select(ApiUsage).where(ApiUsage.purpose == "carousel", ApiUsage.ref_id == src.id)).one()
    assert abs(u.cost_usd - 0.06) < 1e-9


def test_daily_cap_moves_post_to_next_free_slot(sample_video):
    n = _niche()
    with session() as s:
        a = Account(niche_id=n.id, platform="tiktok", handle="@cap", daily_cap=1)
        s.add(a); s.commit(); s.refresh(a)
        src = Source(niche_id=n.id, url=str(sample_video), meta_json='{"rights": "own"}')
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=0, end=5, status="rendered", render_path=str(sample_video))
        s.add(clip); s.commit(); s.refresh(clip)
        s.add(Post(clip_id=clip.id, account_id=a.id, status="posted", posted_at=utcnow()))
        p = Post(clip_id=clip.id, account_id=a.id)
        s.add(p); s.commit(); s.refresh(p)
    running = enqueue("publish_post", p.id)
    with session() as s:
        r = s.get(Job, running.id); r.status = "running"; s.add(r); s.commit()
    assert pipeline.publish_post(p.id) == "deferred"
    with session() as s:
        row = s.get(Post, p.id)
        jobs = s.exec(select(Job).where(Job.kind == "publish_post", Job.ref_id == p.id, Job.status == "pending")).all()
    assert row.status == "queued" and "Daily limit" in row.error
    when = row.scheduled_at if row.scheduled_at.tzinfo else row.scheduled_at.replace(tzinfo=timezone.utc)
    assert when.astimezone().date() > datetime.now().astimezone().date()  # tomorrow or later, not +1h
    assert len(jobs) == 1  # really re-queued (the running job didn't swallow it)


def test_interrupted_or_failed_publish_is_not_repeated(sample_video):
    n = _niche()
    with session() as s:
        a = Account(niche_id=n.id, platform="tiktok", handle="@p", publisher="manual")
        s.add(a); s.commit(); s.refresh(a)
        p = Post(clip_id=1, account_id=a.id, status="publishing")
        s.add(p); s.commit(); s.refresh(p)
    with pytest.raises(NonRetryable, match="interrupted"):
        pipeline.publish_post(p.id)
    with pytest.raises(NonRetryable, match="click Retry"):
        pipeline._guarded(p, lambda: (_ for _ in ()).throw(ConnectionError("reset by peer")))


def test_recover_stuck_retires_crash_loops():
    with session() as s:
        j = Job(kind="analyze_source", ref_id=0, status="running", attempts=3)
        k = Job(kind="analyze_source", ref_id=0, status="running", attempts=1)
        s.add(j); s.add(k); s.commit(); s.refresh(j); s.refresh(k)
    worker.recover_stuck()
    with session() as s:
        assert s.get(Job, j.id).status == "failed" and "crashed" in s.get(Job, j.id).error
        assert s.get(Job, k.id).status == "pending"


def test_source_not_left_transcribing(monkeypatch):
    from clipmachine.ingest import MediaInfo

    n = _niche()
    with session() as s:
        src = Source(niche_id=n.id, url="https://www.youtube.com/watch?v=zzzzzzzzzzz", status="ready", duration=600)
        s.add(src); s.commit(); s.refresh(src)
    info = MediaInfo(url=src.url, title="t", channel="c", duration=600, thumbnail="", is_live=False, platform="youtube",
                     heatmap=[], chapters=[], caption_tracks=[], raw={})
    monkeypatch.setattr(pipeline, "fetch_info", lambda u: info)
    monkeypatch.setattr(pipeline, "platform_transcript", lambda i: [])
    monkeypatch.setattr(pipeline, "download_audio", lambda u, wd: (_ for _ in ()).throw(RuntimeError("HTTP 429")))
    with pytest.raises(RuntimeError):
        pipeline.prepare_source(src, status_after="ready")
    with session() as s:
        assert s.get(Source, src.id).status == "ready"


def test_channel_links_are_not_analyzed():
    n = _niche()
    with session() as s:
        src = Source(niche_id=n.id, url="https://www.twitch.tv/somechannel", platform="twitch", kind="offline")
        s.add(src); s.commit(); s.refresh(src)
    with pytest.raises(NonRetryable, match="live clipping"):
        pipeline.analyze_source(src.id)
    vod = Source(niche_id=n.id, url="https://www.twitch.tv/videos/123", platform="twitch")
    assert not pipeline.is_channel_link(vod)


def test_segment_names_survive_timezone_quirks(tmp_path):
    from clipmachine.live.recorder import _seg_start

    now = time.time()
    utc_name = datetime.fromtimestamp(now, timezone.utc).strftime("seg_%Y%m%dT%H%M%S.ts")
    f = tmp_path / utc_name
    f.write_bytes(b"x")
    os.utime(f, (now + 2, now + 2))
    assert abs(_seg_start(f) - now) < 1.5
    local_name = datetime.fromtimestamp(now).strftime("seg_%Y%m%dT%H%M%S.ts")
    g = tmp_path / "local" / local_name
    g.parent.mkdir()
    g.write_bytes(b"x")
    os.utime(g, (now + 2, now + 2))
    assert abs(_seg_start(g) - now) < 1.5  # ffmpeg ignored TZ: still read correctly


def test_cross_site_posts_are_blocked():
    with TestClient(app) as client:
        r = client.post("/cleanup", headers={"Origin": "https://evil.example"}, follow_redirects=False)
        assert r.status_code == 403
        r = client.post("/cleanup", headers={"Origin": "http://127.0.0.1:8000"}, follow_redirects=False)
        assert r.status_code == 303


def test_google_cancel_cleans_up():
    n = _niche()
    with session() as s:
        a = Account(niche_id=n.id, platform="youtube", handle="YouTube (connecting...)", publisher="youtube_api")
        s.add(a); s.commit(); s.refresh(a)
    with TestClient(app) as client:
        r = client.get(f"/oauth/google/callback?state=acct{a.id}&error=access_denied", follow_redirects=False)
    assert r.status_code == 303 and "cancelled" in r.headers["location"]
    with session() as s:
        assert s.get(Account, a.id) is None


def test_live_session_survives_one_failed_check():
    from clipmachine.db import Creator
    from clipmachine.live.manager import LiveManager

    n = _niche()
    with session() as s:
        c = Creator(niche_id=n.id, name="Kai", platform="twitch", channel_ref="kaifix", rights="campaign", live_clip=True)
        s.add(c); s.commit(); s.refresh(c)

    class FakeRec:
        def __init__(self, *a):
            self.started_at, self.running = time.time(), False

        def start(self): self.running = True
        def stop(self): self.running = False
        def alive(self): return self.running
        def complete_segments(self): return []
        def segments(self): return []
        def prune(self): pass
        def buffered_seconds(self): return 0

    live = {"on": True}
    mgr = LiveManager(probe=lambda cr: {"url": "https://www.twitch.tv/kaifix", "title": "t", "viewers": 1, "thumbnail": "",
                                        "channel": "Kai"} if live["on"] and cr.id == c.id else None,
                      recorder_factory=lambda url, d: FakeRec(), chat_enabled=False)
    mgr.refresh_live()
    assert len(mgr.sessions) == 1
    live["on"] = False
    mgr.refresh_live(); mgr.refresh_live()
    assert len(mgr.sessions) == 1  # two misses: still recording
    mgr.refresh_live()
    assert len(mgr.sessions) == 0  # third miss: the stream really ended


def test_cleanup_archives_deleted_clips(sample_video, tmp_path):
    from clipmachine import housekeeping
    from clipmachine.config import settings

    n = _niche()
    with session() as s:
        src = Source(niche_id=n.id, url=str(sample_video))
        s.add(src); s.commit(); s.refresh(src)
        a = Account(niche_id=n.id, platform="tiktok", handle="@arch")
        s.add(a); s.commit(); s.refresh(a)
        f = settings.renders_dir / "clip_arch.mp4"
        f.write_bytes(b"0" * 100)
        old = time.time() - 30 * 86400
        os.utime(f, (old, old))
        c = Clip(source_id=src.id, start=0, end=5, status="rendered", render_path=str(f))
        s.add(c); s.commit(); s.refresh(c)
        s.add(Post(clip_id=c.id, account_id=a.id, status="posted", posted_at=utcnow())); s.commit()
    housekeeping.cleanup(days=7)
    with session() as s:
        assert s.get(Clip, c.id).status == "archived"


__all__ = ["Path", "costs"]
