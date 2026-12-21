"""Takedown guard: removed / claimed posts pause the creator and hold their queued posts."""
import dataclasses

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import autopilot, guard, notify, pipeline, stats
from clipmachine.db import Account, Clip, Creator, Job, Niche, Post, Source, enqueue, session, utcnow
from clipmachine.publish.meta import MetaError
from clipmachine.web.app import app


class FakeResp:
    def __init__(self, data, ok=True):
        self._data, self.ok, self.text = data, ok, str(data)

    def json(self):
        return self._data


@pytest.fixture
def alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda text, wait=False: sent.append(text))
    return sent


def _setup():
    with session() as s:
        n = Niche(name="Guard", autopilot=True, auto_publish=True, auto_daily_analyses=5)
        s.add(n); s.commit(); s.refresh(n)
        c = Creator(niche_id=n.id, name="Kai", channel_ref="UCkai", rights="campaign")
        s.add(c); s.commit(); s.refresh(c)
        src = Source(niche_id=n.id, creator_id=c.id, url="https://www.youtube.com/watch?v=src00000001", kind="upload")
        new_src = Source(niche_id=n.id, creator_id=c.id, url="https://www.youtube.com/watch?v=src00000002", kind="upload")
        s.add(src); s.add(new_src); s.commit(); s.refresh(src); s.refresh(new_src)
        acc = Account(niche_id=n.id, platform="youtube", handle="@pg", daily_cap=10)
        s.add(acc); s.commit(); s.refresh(acc)
        clips = []
        for i in range(3):
            cl = Clip(source_id=src.id, start=i * 30, end=i * 30 + 20, title=f"c{i}", status="rendered")
            s.add(cl); s.commit(); s.refresh(cl)
            clips.append(cl)
        ok = Post(clip_id=clips[0].id, account_id=acc.id, status="posted", external_id="okvideo0001", posted_at=utcnow())
        claimed = Post(clip_id=clips[1].id, account_id=acc.id, status="posted", external_id="claimedvid1", posted_at=utcnow())
        gone = Post(clip_id=clips[0].id, account_id=acc.id, status="posted", external_id="gonevideo01", posted_at=utcnow())
        queued = Post(clip_id=clips[2].id, account_id=acc.id, status="queued", scheduled_at=utcnow())
        for p in (ok, claimed, gone, queued):
            s.add(p)
        s.commit()
        for p in (ok, claimed, gone, queued):
            s.refresh(p)
    enqueue("publish_post", queued.id, run_after=queued.scheduled_at)
    return n, c, src, new_src, acc, clips, ok, claimed, gone, queued


def _fake_youtube(monkeypatch, items, ok=True):
    monkeypatch.setattr(stats, "settings", dataclasses.replace(stats.settings, youtube_api_key="k"))
    calls = []

    def get(url, timeout=None, params=None):
        calls.append(params)
        assert "status" in params["part"] and "contentDetails" in params["part"]
        return FakeResp({"items": items} if ok else {"error": "quota"}, ok=ok)

    monkeypatch.setattr(stats.requests, "get", get)
    return calls


ITEMS = [
    {"id": "okvideo0001", "statistics": {"viewCount": "500"}, "status": {"uploadStatus": "processed"}, "contentDetails": {}},
    {"id": "claimedvid1", "statistics": {"viewCount": "90"}, "status": {"uploadStatus": "processed"},
     "contentDetails": {"regionRestriction": {"blocked": ["DE", "US", "GB"]}}},
]


def test_claim_and_removal_pause_creator_and_hold_posts(monkeypatch, alerts):
    n, c, src, new_src, acc, clips, ok, claimed, gone, queued = _setup()
    _fake_youtube(monkeypatch, ITEMS)
    posts = [ok, claimed, gone]
    stats.refresh_youtube(posts)
    with session() as s:
        cl, gn, q, cr = s.get(Post, claimed.id), s.get(Post, gone.id), s.get(Post, queued.id), s.get(Creator, c.id)
        job = s.exec(select(Job).where(Job.kind == "publish_post", Job.ref_id == queued.id)).one()
    assert cl.takedown == "claimed" and cl.status == "posted" and "3 countries" in cl.error
    assert gn.takedown == "" and gn.missing_checks == 1  # one miss could be a hiccup
    assert not cr.active and "was claimed" in cr.paused_reason
    assert q.status == "held" and job.status == "done"
    assert pipeline.publish_post(queued.id) == "held"
    assert len(alerts) == 1 and "Paused Kai" in alerts[0] and "held 1" in alerts[0]

    with session() as s:
        posts = [s.get(Post, p.id) for p in (ok, claimed, gone)]
    stats.refresh_youtube(posts)  # second miss: removed
    stats.refresh_youtube(posts)  # and nothing is reported twice
    with session() as s:
        gn = s.get(Post, gone.id)
    assert gn.takedown == "removed" and gn.status == "removed" and "no longer on YouTube" in gn.error
    assert len(alerts) == 2

    # paused: autopilot neither analyzes their new videos nor posts their clips
    autopilot.tick()
    with session() as s:
        assert s.get(Source, new_src.id).status == "new"
        cl = s.get(Clip, clips[2].id)
        cl.auto = True
        s.add(cl); s.commit()
    assert autopilot.after_render(clips[2].id) == 0

    with TestClient(app) as client:
        page = client.get("/").text
        assert "🛡 Page safety" in page and "Resume" in page and "1 post(s) held" in page
        r = client.post(f"/creators/{c.id}/resume", follow_redirects=False)
        assert "Released+1" in r.headers["location"]
    with session() as s:
        q, cr = s.get(Post, queued.id), s.get(Creator, c.id)
        jobs = s.exec(select(Job).where(Job.kind == "publish_post", Job.ref_id == queued.id, Job.status == "pending")).all()
    assert q.status == "queued" and cr.active and cr.paused_reason == "" and len(jobs) == 1


def test_api_errors_are_not_takedowns(monkeypatch, alerts):
    n, c, src, new_src, acc, clips, ok, claimed, gone, queued = _setup()
    _fake_youtube(monkeypatch, [], ok=False)
    for _ in range(3):
        stats.refresh_youtube([ok, claimed, gone])
    with session() as s:
        assert all(s.get(Post, p.id).takedown == "" for p in (ok, claimed, gone))
    assert alerts == []


def test_block_cancels_held_posts(monkeypatch, alerts):
    n, c, src, new_src, acc, clips, ok, claimed, gone, queued = _setup()
    guard.report(claimed, "claimed", "test")
    with TestClient(app) as client:
        client.post(f"/creators/{c.id}/block")
    with session() as s:
        cr, q = s.get(Creator, c.id), s.get(Post, queued.id)
    assert cr.rights == "blocked" and not cr.active and q.status == "cancelled"
    # held posts can also be moved by hand in the calendar
    with session() as s:
        q = s.get(Post, queued.id)
        q.status = "held"
        s.add(q); s.commit()
    with TestClient(app) as client:
        client.post(f"/posts/{queued.id}/reschedule", data={"action": "now"})
    with session() as s:
        assert s.get(Post, queued.id).status == "queued"


def test_instagram_post_gone(monkeypatch, alerts):
    from clipmachine.publish import meta

    n, c, src, new_src, acc, clips, ok, claimed, gone, queued = _setup()
    with session() as s:
        ig = Account(niche_id=n.id, platform="instagram", handle="@ig", publisher="meta_instagram", access_token="t")
        s.add(ig); s.commit(); s.refresh(ig)
        p = Post(clip_id=clips[0].id, account_id=ig.id, status="posted", external_id="17900000000", posted_at=utcnow())
        s.add(p); s.commit(); s.refresh(p)

    def gone_graph(method, path, token, **params):
        raise MetaError("Meta API: Object with ID '17900000000' does not exist", 100, 33)

    monkeypatch.setattr(meta, "graph", gone_graph)
    assert stats.refresh_instagram(p, ig) is False
    with session() as s:
        row = s.get(Post, p.id)
    assert row.takedown == "removed" and row.status == "removed"

    def expired(method, path, token, **params):
        raise MetaError("Meta API: login expired", 190)

    with session() as s:
        p2 = Post(clip_id=clips[1].id, account_id=ig.id, status="posted", external_id="17900000001", posted_at=utcnow())
        s.add(p2); s.commit(); s.refresh(p2)
    monkeypatch.setattr(meta, "graph", expired)
    stats.refresh_instagram(p2, ig)
    with session() as s:
        assert s.get(Post, p2.id).takedown == ""  # an expired login is not a takedown
