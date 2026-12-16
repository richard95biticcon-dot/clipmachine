"""Results tracking (views, earnings) and disk cleanup."""
import dataclasses
import os
import time
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import housekeeping, pipeline, stats
from clipmachine.db import Account, Clip, Creator, Niche, Post, Source, session, utcnow
from clipmachine.web.app import app


class R:
    def __init__(self, data, ok=True):
        self._d, self.ok, self.text = data, ok, ""

    def json(self):
        return self._d


def _post(rights="campaign", cpm=2.0, url="https://www.youtube.com/shorts/abcdefghijk", publisher="youtube_api", ext=""):
    with session() as s:
        n = Niche(name="Res")
        s.add(n); s.commit(); s.refresh(n)
        c = Creator(niche_id=n.id, name="Kai", channel_ref="kai", rights=rights, cpm_usd=cpm)
        s.add(c); s.commit(); s.refresh(c)
        src = Source(niche_id=n.id, creator_id=c.id, url="x")
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=0, end=10, title="Big moment")
        s.add(clip); s.commit(); s.refresh(clip)
        a = Account(niche_id=n.id, platform="youtube" if publisher == "youtube_api" else "instagram", handle="@me",
                    publisher=publisher, token_file="t" if publisher == "youtube_api" else "", access_token="TOK",
                    external_id="IGU")
        s.add(a); s.commit(); s.refresh(a)
        p = Post(clip_id=clip.id, account_id=a.id, status="posted", external_url=url, external_id=ext, posted_at=utcnow())
        s.add(p); s.commit(); s.refresh(p)
    return p, a


def test_youtube_views_and_earnings(monkeypatch):
    p, _ = _post(cpm=2.0)
    monkeypatch.setattr(stats, "settings", dataclasses.replace(stats.settings, youtube_api_key="K"))
    monkeypatch.setattr(stats.requests, "get", lambda url, params=None, timeout=None: R(
        {"items": [{"id": "abcdefghijk", "statistics": {"viewCount": "250000", "likeCount": "9000"}}]}))
    assert stats.refresh_youtube([p]) == 1
    with session() as s:
        row = s.get(Post, p.id)
    assert row.views == 250_000 and row.likes == 9000 and row.stats_at is not None
    assert abs(stats.earnings(row, {}) - 500.0) < 1e-9  # 250k views x $2 / 1000


def test_no_earnings_without_campaign():
    p, _ = _post(rights="permission", cpm=3.0)
    with session() as s:
        row = s.get(Post, p.id)
        row.views = 100_000
        s.add(row); s.commit()
    assert stats.earnings(row, {}) == 0.0


def test_instagram_views(monkeypatch):
    from clipmachine.publish import meta

    p, a = _post(publisher="meta_instagram", url="https://www.instagram.com/p/X/", ext="MEDIA9")

    def fake_graph(method, path, token, **params):
        if path == "MEDIA9/insights":
            assert params["metric"] == "views"
            return {"data": [{"name": "views", "values": [{"value": 4321}]}]}
        return {"like_count": 77}

    monkeypatch.setattr(meta, "graph", fake_graph)
    assert stats.refresh_instagram(p, a)
    with session() as s:
        row = s.get(Post, p.id)
    assert row.views == 4321 and row.likes == 77


def test_dashboard_and_posts_show_results():
    p, _ = _post(cpm=1.5)
    with session() as s:
        row = s.get(Post, p.id)
        row.views = 40_000
        s.add(row); s.commit()
    with TestClient(app) as client:
        dash = client.get("/").text
        assert "Results (last 30 days)" in dash and "Storage" in dash and "Clean up now" in dash
        posts = client.get("/posts").text
        assert "$60.00" in posts and "40K" in posts


def test_cleanup_removes_old_work_files_only(sample_video):
    from clipmachine.config import settings

    with session() as s:
        n = Niche(name="Clean")
        s.add(n); s.commit(); s.refresh(n)
        src = Source(niche_id=n.id, url=str(sample_video))
        s.add(src); s.commit(); s.refresh(src)
        posted_clip = Clip(source_id=src.id, start=0, end=5, status="rendered")
        waiting_clip = Clip(source_id=src.id, start=5, end=10, status="rendered")
        s.add(posted_clip); s.add(waiting_clip); s.commit(); s.refresh(posted_clip); s.refresh(waiting_clip)
    wd = pipeline.work_dir(src.id)
    old = time.time() - 30 * 86400
    files = {}
    for name in ("clip5_section.mp4", "audio.m4a", "words.json"):
        f = wd / name
        f.write_bytes(b"0" * 1000)
        os.utime(f, (old, old))
        files[name] = f
    r_posted = settings.renders_dir / f"clip_{posted_clip.id}.mp4"
    r_waiting = settings.renders_dir / f"clip_{waiting_clip.id}.mp4"
    for f, clip in ((r_posted, posted_clip), (r_waiting, waiting_clip)):
        f.write_bytes(b"0" * 1000)
        os.utime(f, (old, old))
        with session() as s:
            c = s.get(Clip, clip.id)
            c.render_path = str(f)
            s.add(c); s.commit()
    with session() as s:
        a = Account(niche_id=n.id, platform="tiktok", handle="@x")
        s.add(a); s.commit(); s.refresh(a)
        s.add(Post(clip_id=posted_clip.id, account_id=a.id, status="posted", posted_at=utcnow())); s.commit()
    freed = housekeeping.cleanup(days=7)
    assert freed >= 3000
    assert not files["clip5_section.mp4"].exists() and not files["audio.m4a"].exists()
    assert files["words.json"].exists()  # transcripts are kept
    assert not r_posted.exists() and r_waiting.exists()  # unposted renders are kept
    assert housekeeping.human(1536) == "1.5 KB"


__all__ = ["Path", "select"]


def test_getting_started_checklist(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with TestClient(app) as client:
        page = client.get("/").text
    assert "Getting started" in page and "Add your Claude API key" in page and "next" in page
