"""Carousel: fit heuristic, slide images, plan -> render -> export, and the editor pages."""
import zipfile
from pathlib import Path

import pytest
from PIL import Image
from sqlmodel import select

from clipmachine import pipeline
from clipmachine.carousel import carousel_signals, compose_slide, export_carousel, plan_and_render
from clipmachine.db import ApiUsage, Carousel, CarouselSlide, Creator, Job, Niche, Source, session
from clipmachine.render import probe
from clipmachine.transcript import Word, save_words


def test_carousel_signals():
    score, why = carousel_signals("7 Money Rules Nobody Tells You | The Diary Podcast", [{}] * 6, 3600)
    assert score >= 5 and "list-style title" in why and "6 chapters" in why
    assert carousel_signals("funny cat compilation", [], 120)[0] < 3


def test_compose_slides_are_4x5(tmp_path):
    frame = tmp_path / "f.jpg"
    Image.new("RGB", (1920, 1080), (90, 120, 160)).save(frame)
    for kind in ("cover", "quote", "cta"):
        out = compose_slide(kind, frame, "A headline with an emoji 💰 in it", "Some quote text " * 8, 2, 6,
                            "@page", "Pod", "#FFD400", tmp_path / f"{kind}.jpg")
        assert Image.open(out).size == (1080, 1350)
    # no frame at all still produces a slide
    assert Image.open(compose_slide("quote", None, "h", "b", 1, 1, "", "", "#00ff00", tmp_path / "x.jpg")).size == (1080, 1350)


PLAN = {
    "score": 82, "reason": "clear list of rules", "angle": "3 rules from the test stream",
    "cover_headline": "He broke every rule on stream", "cover_time": "00:02",
    "slides": [
        {"type": "quote", "start": "00:05", "end": "00:08", "headline": "Rule 1", "text": "no way he actually did that"},
        {"type": "clip", "start": "00:10", "end": "00:20", "headline": "Watch this", "text": "the moment"},
        {"type": "clip", "start": "00:21", "end": "00:22", "headline": "Too short", "text": "becomes a quote"},
    ],
    "cta": "Follow for daily rules", "credit": "Test Show", "caption": "Which rule hits hardest?", "hashtags": ["#rules", "clips"],
}


def _setup(sample_video, rights="campaign"):
    with session() as s:
        n = Niche(name="Carousel niche", default_hashtags="niche")
        s.add(n); s.commit(); s.refresh(n)
        c = Creator(niche_id=n.id, name="Test Show", channel_ref="UCx", rights=rights)
        s.add(c); s.commit(); s.refresh(c)
        src = Source(niche_id=n.id, creator_id=c.id, url=str(sample_video), title="Test stream", duration=40)
        s.add(src); s.commit(); s.refresh(src)
        car = Carousel(niche_id=n.id, source_id=src.id, handle="@mypage")
        s.add(car); s.commit(); s.refresh(car)
    words = [Word(1 + i * 0.5, 1.4 + i * 0.5, w) for i, w in enumerate(("no way he actually did that live on stream " * 8).split())]
    save_words(words, pipeline.work_dir(src.id) / "words.json")
    return src, car


def test_plan_render_export(sample_video):
    src, car = _setup(sample_video)
    calls = []

    def fake_call(system, user):
        calls.append(user)
        return PLAN, {"input_tokens": 20_000, "output_tokens": 3_000}

    assert "5 slides planned, 5 rendered" == plan_and_render(car.id, call=fake_call)
    assert "<transcript>" in calls[0]
    with session() as s:
        c = s.get(Carousel, car.id)
        slides = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == car.id).order_by(CarouselSlide.position)).all()
        usage = s.exec(select(ApiUsage).where(ApiUsage.purpose == "carousel", ApiUsage.ref_id == src.id)).one()
    assert [x.kind for x in slides] == ["cover", "quote", "clip", "quote", "cta"]  # a <3 s clip becomes a quote slide
    assert c.status == "ready" and c.score == 82 and c.hashtags == "rules clips niche"
    assert abs(usage.cost_usd - (0.08 + 0.06)) < 1e-6
    for x in slides:
        assert x.status == "rendered", x.error
        if x.kind == "clip":
            v = next(st for st in probe(Path(x.render_path))["streams"] if st["codec_type"] == "video")
            assert (v["width"], v["height"]) == (1080, 1350)
        else:
            assert Image.open(x.render_path).size == (1080, 1350)

    zpath = export_carousel(car.id)
    names = sorted(zipfile.ZipFile(zpath).namelist())
    assert names == ["01_cover.jpg", "02_quote.jpg", "03_clip.mp4", "04_quote.jpg", "05_cta.jpg", "caption.txt"]
    caption = zipfile.ZipFile(zpath).read("caption.txt").decode()
    assert "Which rule hits hardest?" in caption and "Credit: Test Show" in caption and "#rules" in caption


def test_export_needs_rights(sample_video):
    src, car = _setup(sample_video, rights="unverified")
    plan_and_render(car.id, call=lambda system, user: (PLAN, {}))
    with pytest.raises(PermissionError):
        export_carousel(car.id)


def test_carousel_pages_and_editing(sample_video):
    from fastapi.testclient import TestClient

    from clipmachine.web.app import app

    src, car = _setup(sample_video)
    plan_and_render(car.id, call=lambda system, user: (PLAN, {}))
    with TestClient(app) as client:
        page = client.get(f"/carousels/{car.id}").text
        assert "Screenshot + quote" in page and "/media/renders/carousels/" in page and "Export for Instagram" in page
        assert "Make carousel" in client.get(f"/sources/{src.id}").text
        assert "Carousels" in client.get("/carousels").text
        with session() as s:
            slides = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == car.id).order_by(CarouselSlide.position)).all()
        second = slides[1]
        client.post(f"/slides/{second.id}", data={"action": "down"})
        client.post(f"/slides/{second.id}", data={"headline": "New headline", "body": "new words", "start": "00:06"})
        client.post(f"/carousels/{car.id}/slides", data={"kind": "quote", "start": "00:12", "headline": "Added"})
        r = client.post(f"/carousels/{car.id}", data={"action": "export"}, follow_redirects=False)
        assert r.status_code == 303
        r = client.post(f"/sources/{src.id}/carousel", follow_redirects=False)
        new_id = int(r.headers["location"].rsplit("/", 1)[1])
    with session() as s:
        slides = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == car.id).order_by(CarouselSlide.position)).all()
        job = s.exec(select(Job).where(Job.kind == "plan_carousel", Job.ref_id == new_id)).one()
        c = s.get(Carousel, car.id)
    assert [x.kind for x in slides][-1] == "cta" and len(slides) == 6  # added slide goes before the CTA
    moved = next(x for x in slides if x.id == second.id)
    assert moved.position == 3 and moved.headline == "New headline" and moved.status == "pending"
    assert "aren't rendered yet" in c.error  # export refused until the edits are re-rendered
    assert job.status == "pending"


def test_account_setup_page_and_unconnected_youtube():
    from fastapi.testclient import TestClient

    from clipmachine.web.app import app

    with TestClient(app) as client:
        page = client.get("/setup/accounts").text
    for title in ("YouTube channel", "Facebook Page", "Instagram professional account", "TikTok account"):
        assert title in page
    assert "STOP and hand over to me" in page and "{handle}" in page  # template filled in the browser
