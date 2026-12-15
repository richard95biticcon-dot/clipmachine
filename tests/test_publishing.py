"""Connections, the publish dialog flow, Meta (Instagram/Facebook) publishing, scheduling and autopilot."""
import dataclasses
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import select

from clipmachine import autopilot, pipeline
from clipmachine.db import Account, Clip, Creator, Job, Niche, Post, Source, session, utcnow
from clipmachine.publish import meta, ready
from clipmachine.schedule import next_slot
from clipmachine.web.app import app


class FakeResp:
    def __init__(self, data, ok=True):
        self._d, self.ok, self.text = data, ok, json.dumps(data)

    def json(self):
        return self._d


class FakeGraph:
    """Records every call and answers like the Graph API does."""

    def __init__(self, fail_photo=False):
        self.calls, self.fail_photo, self.n = [], fail_photo, 0

    def _id(self, prefix):
        self.n += 1
        return f"{prefix}{self.n}"

    def get(self, url, params=None, timeout=None):
        self.calls.append(("GET", url, dict(params or {})))
        if url.endswith("oauth/access_token"):
            return FakeResp({"access_token": "LONG" if params.get("grant_type") == "fb_exchange_token" else "SHORT"})
        if url.endswith("me/accounts"):
            return FakeResp({"data": [{"id": "PAGE1", "name": "IRL Chaos", "access_token": "PTOKEN",
                                       "picture": {"data": {"url": "https://x/p.jpg"}},
                                       "instagram_business_account": {"id": "IG1", "username": "irlchaos"}}]})
        fields = (params or {}).get("fields", "")
        if "status_code" in fields:
            return FakeResp({"status_code": "FINISHED"})
        if fields == "images":
            return FakeResp({"images": [{"width": 720, "source": "https://cdn/small.jpg"}, {"width": 1080, "source": "https://cdn/big.jpg"}]})
        if fields == "permalink":
            return FakeResp({"permalink": "https://www.instagram.com/p/ABC/"})
        return FakeResp({})

    def post(self, url, data=None, files=None, timeout=None, headers=None):
        payload = data if isinstance(data, dict) else {"<bytes>": True}
        self.calls.append(("POST", url, dict(payload), dict(headers or {})))
        if "rupload.facebook.com" in url:
            assert headers["Authorization"].startswith("OAuth ") and headers["offset"] == "0" and int(headers["file_size"]) > 0
            return FakeResp({"success": True})
        if url.endswith("/photos"):
            return FakeResp({"error": {"message": "nope"}}, ok=False) if self.fail_photo else FakeResp({"id": "PHOTO1"})
        if url.endswith("/media_publish"):
            return FakeResp({"id": "MEDIA1"})
        if url.endswith("/media"):
            cid = self._id("C")
            return FakeResp({"id": cid, "uri": f"https://rupload.facebook.com/ig-api-upload/v27.0/{cid}"}
                            if payload.get("upload_type") == "resumable" else {"id": cid})
        if url.endswith("/video_reels"):
            if payload.get("upload_phase") == "start":
                return FakeResp({"video_id": "VID1", "upload_url": "https://rupload.facebook.com/video-upload/v27.0/VID1"})
            return FakeResp({"success": True})
        return FakeResp({})


@pytest.fixture
def graph(monkeypatch):
    g = FakeGraph()
    monkeypatch.setattr(meta.requests, "get", g.get)
    monkeypatch.setattr(meta.requests, "post", g.post)
    monkeypatch.setattr(meta, "settings", dataclasses.replace(meta.settings, meta_app_id="APP", meta_app_secret="SECRET"))
    return g


def _ig_account(niche_id):
    with session() as s:
        a = Account(niche_id=niche_id, platform="instagram", handle="@irlchaos", publisher="meta_instagram",
                    external_id="IG1", access_token="PTOKEN", page_id="PAGE1", daily_cap=5)
        s.add(a); s.commit(); s.refresh(a)
        return a


def _niche(name="Pub niche", **kw):
    with session() as s:
        n = Niche(name=name, **kw)
        s.add(n); s.commit(); s.refresh(n)
        return n


def test_meta_login_finds_pages_and_instagram(graph):
    url = meta.login_url(7)
    assert "dialog/oauth" in url and "instagram_content_publish" in url and "redirect_uri=" in url
    state = url.split("state=")[1].split("&")[0]
    state2, niche_id = meta.finish_login("CODE", state)
    found = meta.found_pages[state2]
    assert niche_id == 7 and [f["platform"] for f in found] == ["facebook", "instagram"]
    assert found[1]["handle"] == "@irlchaos" and found[1]["page_id"] == "PAGE1" and found[1]["token"] == "PTOKEN"
    exchange = [c for c in graph.calls if c[1].endswith("oauth/access_token")]
    assert exchange[1][2]["grant_type"] == "fb_exchange_token"  # long-lived token -> non-expiring page tokens


def test_instagram_reel_publish_sequence(graph, tmp_path):
    n = _niche()
    a = _ig_account(n.id)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"0" * 1000)
    media_id, link = meta.publish_ig_reel(a, video, "caption #x", trial=True, sleep=lambda s: None)
    assert link == "https://www.instagram.com/p/ABC/"
    create = next(c for c in graph.calls if c[1].endswith("/IG1/media"))
    assert create[2]["media_type"] == "REELS" and create[2]["upload_type"] == "resumable"
    assert json.loads(create[2]["trial_params"])["graduation_strategy"] == "SS_PERFORMANCE"
    order = [c[1].rsplit("/", 1)[-1] for c in graph.calls if c[0] == "POST"]
    assert order[0] == "media" and order[1].startswith("C") and order[2] == "media_publish"  # create -> upload -> publish


def test_instagram_carousel_hosts_images_and_falls_back(graph, tmp_path, monkeypatch):
    n = _niche()
    a = _ig_account(n.id)
    img = tmp_path / "01.jpg"
    Image.new("RGB", (1080, 1350), (10, 20, 30)).save(img)
    vid = tmp_path / "02.mp4"
    vid.write_bytes(b"0" * 500)
    meta.publish_ig_carousel(a, [img, vid], "cap", sleep=lambda s: None)
    media_posts = [c for c in graph.calls if c[0] == "POST" and c[1].endswith("/IG1/media")]
    assert media_posts[0][2]["image_url"] == "https://cdn/big.jpg"  # hosted on the Page, largest size
    assert media_posts[1][2]["media_type"] == "VIDEO" and media_posts[1][2]["is_carousel_item"] == "true"
    assert media_posts[2][2]["media_type"] == "CAROUSEL" and media_posts[2][2]["children"].count(",") == 1
    # hosting fails -> the still becomes a 5 s video slide instead of failing the post
    g2 = FakeGraph(fail_photo=True)
    monkeypatch.setattr(meta.requests, "get", g2.get)
    monkeypatch.setattr(meta.requests, "post", g2.post)
    meta.publish_ig_carousel(a, [img, vid], "cap", sleep=lambda s: None)
    first_child = [c for c in g2.calls if c[0] == "POST" and c[1].endswith("/IG1/media")][0]
    assert first_child[2]["media_type"] == "VIDEO"


def test_facebook_reel_publish(graph, tmp_path):
    a = Account(niche_id=1, platform="facebook", handle="IRL Chaos", publisher="meta_facebook", external_id="PAGE1",
                access_token="PTOKEN")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"0" * 100)
    vid, link = meta.publish_fb_reel(a, video, "desc")
    phases = [c[2].get("upload_phase") for c in graph.calls if c[1].endswith("/video_reels")]
    assert phases == ["start", "finish"] and link.endswith("/reel/VID1")
    finish = [c for c in graph.calls if c[1].endswith("/video_reels")][-1]
    assert finish[2]["video_state"] == "PUBLISHED"


def test_next_slot_spreads_within_cap(monkeypatch):
    monkeypatch.setenv("CM_POST_WINDOW", "9-23")
    n = _niche()
    with session() as s:
        a = Account(niche_id=n.id, platform="tiktok", handle="@t", daily_cap=2)
        s.add(a); s.commit(); s.refresh(a)
    base = datetime.now().astimezone().replace(hour=6, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    s1 = next_slot(a.id, 2, after=base)
    with session() as s:
        s.add(Post(clip_id=999001, account_id=a.id, scheduled_at=s1, status="queued")); s.commit()
    s2 = next_slot(a.id, 2, after=base)
    with session() as s:
        s.add(Post(clip_id=999002, account_id=a.id, scheduled_at=s2, status="queued")); s.commit()
    s3 = next_slot(a.id, 2, after=base)
    l1, l2, l3 = (x.astimezone() for x in (s1, s2, s3))
    assert (l1.hour, l1.minute) == (12, 30) and (l2.hour, l2.minute) == (19, 30)  # 14 h window / 2 = 7 h apart
    assert l3.date() == l1.date() + timedelta(days=1)  # cap of 2 reached -> next day


def _rendered_clip(sample_video, rights="campaign", niche=None):
    n = niche or _niche()
    with session() as s:
        c = Creator(niche_id=n.id, name="Kai", channel_ref="kai", rights=rights)
        s.add(c); s.commit(); s.refresh(c)
        src = Source(niche_id=n.id, creator_id=c.id, url=str(sample_video), title="VOD")
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=1, end=9, title="T", status="rendered", render_path=str(sample_video))
        s.add(clip); s.commit(); s.refresh(clip)
    return n, src, clip


def test_publish_dialog_flow(sample_video):
    n, src, clip = _rendered_clip(sample_video)
    other = _niche("Other niche")
    ig = _ig_account(other.id)  # pages from any niche can be picked
    with session() as s:
        yt = Account(niche_id=n.id, platform="youtube", handle="Not connected", publisher="youtube_api")
        tt = Account(niche_id=n.id, platform="tiktok", handle="@tt", publisher="manual")
        s.add(yt); s.add(tt); s.commit(); s.refresh(yt); s.refresh(tt)
    assert not ready(yt) and ready(tt) and ready(ig)
    with TestClient(app) as client:
        page = client.get("/queue").text
        assert f"dlg-{clip.id}" in page and "@irlchaos" in page and "connect first" in page and "posts directly" in page
        r = client.post(f"/clips/{clip.id}/publish", data={"when": ""}, follow_redirects=False)
        assert "err=Pick" in r.headers["location"]
        when = (datetime.now().astimezone() + timedelta(hours=3)).replace(microsecond=0).isoformat()
        r = client.post(f"/clips/{clip.id}/publish", data={"account_id": [str(ig.id), str(tt.id)], "when": when, "trial": "on"},
                        follow_redirects=False)
        assert "ok=2" in r.headers["location"]
        assert "Connections" in client.get("/connections").text
    with session() as s:
        posts = s.exec(select(Post).where(Post.clip_id == clip.id)).all()
        jobs = s.exec(select(Job).where(Job.kind == "publish_post", Job.ref_id.in_([p.id for p in posts]))).all()
    assert len(posts) == 2 and {p.trial for p in posts} == {True, False}  # trial only on Instagram
    assert all(abs((j.run_after.replace(tzinfo=timezone.utc) if j.run_after.tzinfo is None else j.run_after)
                   - datetime.fromisoformat(when)) < timedelta(seconds=1) for j in jobs)


def test_unconnected_account_fails_once_with_clear_message(sample_video):
    n, src, clip = _rendered_clip(sample_video)
    with session() as s:
        yt = Account(niche_id=n.id, platform="youtube", handle="Chan", publisher="youtube_api")
        s.add(yt); s.commit(); s.refresh(yt)
        p = Post(clip_id=clip.id, account_id=yt.id)
        s.add(p); s.commit(); s.refresh(p)
    with pytest.raises(PermissionError, match="isn't connected"):
        pipeline.publish_post(p.id)


def test_connect_meta_pages_route(graph):
    n = _niche("Conn niche")
    url = meta.login_url(n.id)
    state = url.split("state=")[1].split("&")[0]
    meta.finish_login("CODE", state)
    with TestClient(app) as client:
        page = client.get(f"/connections?meta={state}&niche_id={n.id}").text
        assert "Pages found on your Facebook login" in page and "@irlchaos" in page
        client.post("/connections/meta/add", data={"state": state, "niche_id": str(n.id),
                                                   "pick": ["instagram:IG1", "facebook:PAGE1"]})
    with session() as s:
        accs = s.exec(select(Account).where(Account.external_id.in_(("IG1", "PAGE1")))).all()
    pubs = {a.publisher for a in accs}
    assert pubs == {"meta_instagram", "meta_facebook"} and all(a.access_token == "PTOKEN" for a in accs)


def test_autopilot_end_to_end(sample_video, monkeypatch):
    n = _niche("Auto niche", autopilot=True, auto_publish=True, auto_min_score=70, auto_per_source=2, auto_daily_analyses=1)
    with session() as s:
        good = Creator(niche_id=n.id, name="Kai", channel_ref="kai", rights="campaign")
        bad = Creator(niche_id=n.id, name="Rando", channel_ref="r", rights="unverified")
        s.add(good); s.add(bad); s.commit(); s.refresh(good); s.refresh(bad)
        s1 = Source(niche_id=n.id, creator_id=good.id, url="https://www.youtube.com/watch?v=aaaaaaaaaaa", kind="upload", viewers=10)
        s2 = Source(niche_id=n.id, creator_id=good.id, url="https://www.youtube.com/watch?v=bbbbbbbbbbb", kind="upload", viewers=5)
        s3 = Source(niche_id=n.id, creator_id=bad.id, url="https://www.youtube.com/watch?v=ccccccccccc", kind="upload", viewers=99)
        for x in (s1, s2, s3):
            s.add(x)
        s.commit(); s.refresh(s1); s.refresh(s2); s.refresh(s3)
    autopilot.tick()
    with session() as s:
        queued = {x.id for x in s.exec(select(Source).where(Source.niche_id == n.id, Source.status == "queued")).all()}
    assert queued == {s1.id}  # most-viewed rights-cleared video only; daily limit 1; unverified creator skipped
    autopilot.tick()
    with session() as s:
        assert s.get(Source, s2.id).status == "new"

    # after analysis: approve >= 70, at most 2
    with session() as s:
        for sc in (95, 80, 72, 50):
            s.add(Clip(source_id=s1.id, start=0, end=10, score=sc, title=f"c{sc}"))
        s.commit()
    assert autopilot.after_analysis(s1.id) == 2
    with session() as s:
        approved = s.exec(select(Clip).where(Clip.source_id == s1.id, Clip.status == "approved")).all()
    assert sorted(c.score for c in approved) == [80, 95] and all(c.auto for c in approved)

    # after render: scheduled only to connected direct-posting pages of this niche
    ig = _ig_account(n.id)
    with session() as s:
        s.add(Account(niche_id=n.id, platform="tiktok", handle="@manual", publisher="manual"))
        c = s.get(Clip, approved[0].id)
        c.status, c.render_path = "rendered", str(sample_video)
        s.add(c); s.commit()
    assert autopilot.after_render(approved[0].id) == 1
    with session() as s:
        posts = s.exec(select(Post).where(Post.clip_id == approved[0].id)).all()
    assert len(posts) == 1 and posts[0].account_id == ig.id and posts[0].auto
    assert (posts[0].scheduled_at.replace(tzinfo=timezone.utc) if posts[0].scheduled_at.tzinfo is None else posts[0].scheduled_at) > utcnow()
    assert autopilot.after_render(approved[0].id) == 0  # never double-schedules


def test_niche_page_shows_autopilot(sample_video):
    n, src, clip = _rendered_clip(sample_video)
    with TestClient(app) as client:
        page = client.get(f"/niches/{n.id}").text
        assert "Autopilot (mass clipping)" in page and "Analyze all new" in page
        client.post(f"/niches/{n.id}/autopilot", data={"autopilot": "on", "auto_min_score": "80", "auto_daily_analyses": "5",
                                                       "auto_per_source": "2"})
    with session() as s:
        n2 = s.get(Niche, n.id)
    assert n2.autopilot and n2.auto_min_score == 80 and not n2.auto_publish


__all__ = ["Path"]
