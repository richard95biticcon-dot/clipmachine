"""Caption styles, watermark, punch-in zooms, A/B hooks, watch folder."""
import os
import shutil
import time
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import autopilot, pipeline, stats, watchfolder
from clipmachine.db import Account, Clip, Job, Niche, Post, Source, session
from clipmachine.render import RenderSpec, build_ass, probe, render, sentence_breaks, zoom_filter
from clipmachine.transcript import Word
from clipmachine.web.app import app

WORDS = [Word(0.2, 0.5, "He"), Word(0.5, 0.8, "made"), Word(0.8, 1.2, "$2M."), Word(2.0, 2.4, "Then"),
         Word(2.4, 2.8, "lost"), Word(2.8, 3.3, "everything.")]


def test_caption_styles_and_watermark():
    pop = build_ass(WORDS, 4, "hook", "blur", "Arial", "00E5FF", style="pop", emphasis=("lost",))
    assert pop.count("Dialogue: 0,") == 6 and "\\t(0,90" in pop  # one popping word per event
    kw = build_ass(WORDS, 4, "", "blur", "Arial", "00E5FF", style="keywords", emphasis=("lost",), watermark="@me")
    assert "7FFF00" in kw and "$2M" in kw and "Mark" in kw and "@me" in kw  # numbers + chosen words colored
    clean = build_ass(WORDS, 4, "", "blur", "Arial", "00E5FF", style="clean")
    assert "Then lost everything." in clean  # calm sentence-case lines
    assert sentence_breaks(WORDS) == [1.6]
    assert "between(t,1.600,4.000)" in zoom_filter([1.6], 4.0, (1080, 1920))


def test_styled_render_with_zoom(sample_video, tmp_path):
    spec = RenderSpec(sample_video, tmp_path / "z.mp4", 1, 5, [Word(w.start + 1, w.end + 1, w.text) for w in WORDS],
                      hook="h", layout="blur", zoom=True, caption_style="pop", emphasis=("lost",), watermark="@me")
    render(spec)
    v = next(s for s in probe(tmp_path / "z.mp4")["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)


def _clip_with_alts(sample_video, niche=None):
    with session() as s:
        n = niche or Niche(name="AB")
        if not n.id:
            s.add(n); s.commit(); s.refresh(n)
        src = Source(niche_id=n.id, url=str(sample_video), meta_json='{"rights": "own"}')
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=1, end=6, title="T", hook="Main hook", alt_hooks="Alt one\nAlt two",
                    status="rendered", render_path=str(sample_video))
        s.add(clip); s.commit(); s.refresh(clip)
        accs = []
        for h in ("@a", "@b", "@c", "@d"):
            a = Account(niche_id=n.id, platform="tiktok", handle=h, daily_cap=20)
            s.add(a); s.commit(); s.refresh(a)
            accs.append(a)
    return n, src, clip, accs


def test_ab_hooks_assigned_rendered_and_scored(sample_video):
    n, src, clip, accs = _clip_with_alts(sample_video)
    with TestClient(app) as client:
        assert "A/B test hooks" in client.get("/queue").text
        client.post(f"/clips/{clip.id}/publish", data={"account_id": [str(a.id) for a in accs], "when": "", "ab": "on"})
    with session() as s:
        posts = s.exec(select(Post).where(Post.clip_id == clip.id).order_by(Post.id)).all()
    assert [p.hook_variant for p in posts] == [0, 1, 2, 0]
    # publishing variant 1 renders the clip with "Alt one" first, then exports that file
    pipeline.publish_post(posts[1].id)
    vpath = pipeline.variant_path(clip.id, 1)
    assert vpath.exists() and "Alt one" in vpath.with_suffix(".ass").read_text()
    with session() as s:
        for p, views in zip(posts, (100, 5000, 200, 300)):
            row = s.get(Post, p.id)
            row.status, row.views = "posted", views
            s.add(row)
        s.commit()
    tests = [t for t in stats.hook_tests() if t["clip"].id == clip.id]
    winner = next(r for r in tests[0]["rows"] if r["winner"])
    assert winner["hook"] == "Alt one"
    assert '"Alt one"' in pipeline.niche_winners(n.id)  # the learning loop learns the hook that actually won
    with TestClient(app) as client:
        assert "Hook tests" in client.get("/").text


def test_autopilot_spreads_hooks_across_pages(sample_video):
    n, src, clip, accs = _clip_with_alts(sample_video)
    posts = autopilot.schedule_clip(clip.id, accs[:3])
    assert sorted(p.hook_variant for p in posts) == [0, 1, 2]
    one = autopilot.schedule_clip(clip.id, accs[:2], ab=False)
    assert {p.hook_variant for p in one} == {0}


def test_watch_folder_adds_and_analyzes(sample_video, tmp_path, monkeypatch):
    folder = tmp_path / "drop"
    folder.mkdir()
    done = folder / "episode 12.mp4"
    shutil.copyfile(sample_video, done)
    old = time.time() - 300
    os.utime(done, (old, old))
    fresh = folder / "still copying.mp4"
    fresh.write_bytes(b"0")
    (folder / "notes.txt").write_text("x")
    monkeypatch.setenv("CM_WATCH_FOLDER", str(folder))
    with session() as s:
        n = Niche(name="My podcast")
        s.add(n); s.commit(); s.refresh(n)
    monkeypatch.setenv("CM_WATCH_NICHE", "My podcast")
    ids = watchfolder.scan()
    assert len(ids) == 1
    with session() as s:
        src = s.get(Source, ids[0])
        job = s.exec(select(Job).where(Job.kind == "analyze_source", Job.ref_id == src.id)).one()
    assert src.niche_id == n.id and src.meta["rights"] == "own" and src.title == "episode 12" and job
    assert watchfolder.scan() == []  # no duplicates


def test_niche_style_settings_saved():
    with session() as s:
        n = Niche(name="Style")
        s.add(n); s.commit(); s.refresh(n)
    with TestClient(app) as client:
        page = client.get(f"/niches/{n.id}").text
        assert "Caption style" in page and "Watermark" in page and "Punch-in" in page
        client.post(f"/niches/{n.id}/edit", data={"tighten_present": "1", "punch_in": "on", "caption_style": "pop",
                                                   "watermark": "@style"})
    with session() as s:
        n2 = s.get(Niche, n.id)
    assert n2.punch_in and n2.caption_style == "pop" and n2.watermark == "@style" and not n2.tighten_pauses


__all__ = ["Path"]
