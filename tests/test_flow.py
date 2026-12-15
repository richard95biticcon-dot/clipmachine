"""End-to-end on a local file: analyze (fake picker) -> approve -> render -> publish (manual export)."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import pipeline
from clipmachine.db import Account, Clip, Creator, Niche, Source, session
from clipmachine.highlights import Candidate
from clipmachine.render import probe
from clipmachine.transcript import Word, save_words


def fake_picker(req):
    assert req.niche_style and req.words
    return [Candidate(start=5.0, end=14.0, title="Big moment", hook="He said WHAT", context_note="Context line",
                      caption="Caption here", hashtags=["clips"], score=88, reason="strong hook")]


def _setup(rights: str):
    with session() as s:
        n = Niche(name="Test niche", style_prompt="be punchy", default_hashtags="niche")
        s.add(n); s.commit(); s.refresh(n)
        c = Creator(niche_id=n.id, name="Streamer", platform="youtube", channel_ref="UCx", rights=rights)
        a = Account(niche_id=n.id, platform="tiktok", handle="@ourpage", publisher="manual", daily_cap=5)
        s.add(c); s.add(a); s.commit(); s.refresh(c); s.refresh(a)
        return n, c, a


def test_full_flow_local_file(sample_video: Path):
    n, c, a = _setup("campaign")
    with session() as s:
        src = Source(niche_id=n.id, creator_id=c.id, url=str(sample_video), platform="other")
        s.add(src); s.commit(); s.refresh(src)
    words = [Word(5 + i * 0.6, 5 + i * 0.6 + 0.5, t) for i, t in enumerate("no way he actually did that live on stream".split())]
    save_words(words, pipeline.work_dir(src.id) / "words.json")

    assert pipeline.analyze_source(src.id, picker=fake_picker) == 1
    with session() as s:
        clip = s.exec(select(Clip).where(Clip.source_id == src.id)).one()
        src2 = s.get(Source, src.id)
    assert src2.status == "ready" and src2.duration > 39
    assert clip.hashtags == "clips niche" and clip.context_note == "Context line"

    out = pipeline.render_clip(clip.id)
    info = probe(out)
    v = next(st for st in info["streams"] if st["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)
    assert abs(float(info["format"]["duration"]) - 9.0) < 0.3

    from clipmachine.db import Post
    with session() as s:
        p = Post(clip_id=clip.id, account_id=a.id)
        s.add(p); s.commit(); s.refresh(p)
    assert pipeline.publish_post(p.id) == "exported"
    pkg = next(Path(pipeline.settings.exports_dir).glob(f"tiktok_ourpage/post{p.id}_clip{clip.id}.txt"))
    text = pkg.read_text()
    assert "Big moment" in text and "Context line" in text and "🎥 Streamer" in text and "#clips #niche" in text


def test_publish_blocked_without_rights(sample_video: Path):
    n, c, a = _setup("unverified")
    with session() as s:
        src = Source(niche_id=n.id, creator_id=c.id, url=str(sample_video))
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=1, end=5, status="rendered", render_path=str(sample_video))
        s.add(clip); s.commit(); s.refresh(clip)
        from clipmachine.db import Post
        p = Post(clip_id=clip.id, account_id=a.id)
        s.add(p); s.commit(); s.refresh(p)
    with pytest.raises(PermissionError):
        pipeline.publish_post(p.id)


def test_web_pages_render(sample_video: Path):
    from clipmachine.web.app import app

    with TestClient(app) as client:
        r = client.post("/niches", data={"preset": "streamers"}, follow_redirects=False)
        assert r.status_code == 303
        niche_url = r.headers["location"]
        nid = int(niche_url.rsplit("/", 1)[1])
        assert client.post(f"/niches/{nid}/creators", data={"name": "Kai", "platform": "twitch", "channel_ref": "https://twitch.tv/kai", "rights": "campaign", "cpm_usd": "1.5"}).status_code == 200
        assert client.post(f"/niches/{nid}/accounts", data={"platform": "youtube", "handle": "@kaiclips", "publisher": "youtube_api"}).status_code == 200
        r = client.post(f"/niches/{nid}/sources", data={"url": str(sample_video), "analyze": "off"}, follow_redirects=False)
        src_url = r.headers["location"]
        sid = int(src_url.rsplit("/", 1)[1])
        assert client.post(f"/sources/{sid}/clips", data={"start": "00:02", "end": "00:12", "title": "manual"}).status_code == 200
        for url in ("/", niche_url, src_url, "/queue", "/posts", "/jobs", "/api/status"):
            resp = client.get(url)
            assert resp.status_code == 200, url
        page = client.get(niche_url).text
        assert "Streamers - IRL" in page and "Kai" in page and "@kaiclips" in page and "not connected" in page
        with session() as s:
            creator = s.exec(select(Creator).where(Creator.name == "Kai")).one()
        assert creator.channel_ref == "kai"
        assert "manual" in client.get(src_url).text


def test_setup_check_page_without_keys(monkeypatch):
    from fastapi.testclient import TestClient

    from clipmachine.web.app import app

    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    with TestClient(app) as client:
        page = client.get("/setup/check").text
    assert "Claude API key" in page and "Missing: put ANTHROPIC_API_KEY" in page
    assert "Twitch app credentials" in page and "ffmpeg" in page
    assert "Test my keys" in client.get("/").text
