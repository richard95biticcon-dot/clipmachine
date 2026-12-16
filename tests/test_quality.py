"""Smart auto-crop, fast mode for long videos, transcript windows, and the Settings page writer."""
from pathlib import Path

from clipmachine import pipeline
from clipmachine.facecrop import decide
from clipmachine.highlights import _windows
from clipmachine.signals import Peak
from clipmachine.transcript import Word

FRAMES = [Path(f"f{i}.jpg") for i in range(12)]


def _detector(boxes_per_frame):
    it = iter(boxes_per_frame)

    def det(_frame):
        return next(it), (640, 360)
    return det


def test_auto_crop_centers_on_steady_face():
    # face centered at x=480 of 640 (75% across) in 10 of 12 frames
    det = _detector([[(460, 100, 40, 40, 6.0)]] * 10 + [[]] * 2)
    d = decide(Path("x.mp4"), 0, 10, detector=det, frames=FRAMES)
    assert d.layout == "crop" and 0.7 < d.crop_x <= 1.0 and "10/12" in d.reason


def test_auto_crop_prefers_confident_face_over_big_false_positive():
    det = _detector([[(100, 100, 40, 40, 6.0), (500, 60, 90, 90, 3.1)]] * 12)
    d = decide(Path("x.mp4"), 0, 10, detector=det, frames=FRAMES)
    assert d.layout == "crop" and d.crop_x < 0.25  # followed the left (confident) face


def test_auto_crop_falls_back_to_blur():
    assert decide(Path("x.mp4"), 0, 10, detector=_detector([[]] * 12), frames=FRAMES).layout == "blur"
    two_shot = [[(60, 100, 40, 40, 6.0)]] * 6 + [[(540, 100, 40, 40, 6.0)]] * 6
    d = decide(Path("x.mp4"), 0, 10, detector=_detector(two_shot), frames=FRAMES)
    assert d.layout == "blur" and "far apart" in d.reason


def test_auto_layout_renders_without_faces(sample_video, tmp_path):
    from clipmachine.render import RenderSpec, render

    spec = RenderSpec(sample_video, tmp_path / "o.mp4", 1, 4, [Word(1.2, 1.6, "hi")], hook="h", layout="auto")
    render(spec)
    assert spec.layout == "blur" and (tmp_path / "o.mp4").exists()  # test pattern has no face


def test_hot_regions_prioritise_and_merge():
    hints = [Peak(1000, 1010, 0.4, "loud"), Peak(5000, 5030, 1.0, "viewer clip"), Peak(1050, 1060, 0.9, "loud")]
    regions = pipeline.hot_regions(hints, duration=4 * 3600, budget=40 * 60)
    assert regions == [(910.0, 1105.0), (4910.0, 5075.0)]  # the two loud moments merged into one region
    small = pipeline.hot_regions(hints, duration=4 * 3600, budget=60)
    assert small == [(4910.0, 5075.0)]  # budget reached after the strongest hint
    assert len(pipeline.hot_regions([], duration=3600)) == 8  # nothing stood out -> even samples


def test_windows_pack_sparse_transcripts():
    # three 3-minute transcribed regions spread over 4 hours -> one call, not three
    words = []
    for base in (600, 6000, 12000):
        words += [Word(base + i, base + i + 0.5, "w") for i in range(0, 180, 2)]
    wins = _windows(words)
    assert len(wins) == 1 and wins[0][0] <= 600 and wins[0][1] >= 12178
    # a continuous 100-minute transcript still gets overlapping 45-minute windows
    cont = [Word(i, i + 0.5, "w") for i in range(0, 6000, 2)]
    assert len(_windows(cont)) == 3


def test_fast_mode_transcribes_only_hot_parts(monkeypatch, tmp_path):
    from clipmachine.db import Niche, Source, session
    from clipmachine.ingest import MediaInfo

    with session() as s:
        n = Niche(name="Fast")
        s.add(n); s.commit(); s.refresh(n)
        src = Source(niche_id=n.id, url="https://www.twitch.tv/videos/123", platform="twitch", duration=4 * 3600)
        s.add(src); s.commit(); s.refresh(src)
    info = MediaInfo(url=src.url, title="6h stream", channel="Kai", duration=4 * 3600, thumbnail="", is_live=False,
                     platform="twitch", heatmap=[], chapters=[], caption_tracks=[], raw={})
    calls = []
    monkeypatch.setattr(pipeline, "fetch_info", lambda url: info)
    monkeypatch.setattr(pipeline, "platform_transcript", lambda i: [])
    monkeypatch.setattr(pipeline, "download_audio", lambda url, wd: tmp_path / "audio.m4a")
    monkeypatch.setattr(pipeline, "audio_energy", lambda p: [])
    monkeypatch.setattr(pipeline, "energy_peaks", lambda rms, top=10: [Peak(3000, 3010, 1.0, "loud"), Peak(9000, 9010, 0.8, "loud")])
    monkeypatch.setattr(pipeline, "transcribe_regions", lambda audio, regions, wd: calls.append(regions) or [Word(2950, 2951, "hey")])
    monkeypatch.setattr(pipeline, "whisper_transcribe", lambda *a, **k: (_ for _ in ()).throw(AssertionError("full transcription")))
    prep = pipeline.prepare_source(src)
    assert calls == [[(2910.0, 3055.0), (8910.0, 9055.0)]] and prep.words[0].text == "hey"
    with session() as s:
        assert s.get(Source, src.id).meta["fast_mode"] == [[2910.0, 3055.0], [8910.0, 9055.0]]


def test_settings_store_roundtrip(tmp_path):
    from clipmachine import settings_store as st

    env = tmp_path / ".env"
    env.write_text("# Claude\nANTHROPIC_API_KEY=sk-ant-old1234\nYOUTUBE_API_KEY=            # comment\n# CM_YTDLP_COOKIES_FROM_BROWSER=firefox\n")
    changed = st.save({"ANTHROPIC_API_KEY": "sk-ant-new5678", "YOUTUBE_API_KEY": "AIza has space",
                       "CM_YTDLP_COOKIES_FROM_BROWSER": "edge", "CM_KEEP_DAYS": "14", "TWITCH_CLIENT_SECRET": None}, env)
    vals = st.current(env)
    assert vals["ANTHROPIC_API_KEY"] == "sk-ant-new5678" and vals["YOUTUBE_API_KEY"] == "AIza has space"
    assert vals["CM_YTDLP_COOKIES_FROM_BROWSER"] == "edge" and vals["CM_KEEP_DAYS"] == "14"
    assert env.read_text().startswith("# Claude\n")  # comments kept
    assert set(changed) == {"ANTHROPIC_API_KEY", "YOUTUBE_API_KEY", "CM_YTDLP_COOKIES_FROM_BROWSER", "CM_KEEP_DAYS"}
    assert st.masked("sk-ant-new5678") == "••••5678"


def test_settings_page(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from clipmachine import settings_store as st
    from clipmachine.web.app import app

    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=sk-ant-secret9999\n")
    monkeypatch.setattr(st, "ENV_PATH", env)
    monkeypatch.setattr(st.save, "__defaults__", (env,))
    monkeypatch.setattr(st.current, "__defaults__", (env,))
    with TestClient(app) as client:
        page = client.get("/settings").text
        assert "sk-ant-secret9999" not in page and "••••9999" in page  # secrets never sent back
        r = client.post("/settings", data={"ANTHROPIC_API_KEY": "", "CM_WHISPER_MODEL": "base", "CM_REGION": "GB"},
                        follow_redirects=False)
        assert "saved=" in r.headers["location"]
    vals = st.current(env)
    assert vals["ANTHROPIC_API_KEY"] == "sk-ant-secret9999"  # blank secret = keep
    assert vals["CM_WHISPER_MODEL"] == "base" and vals["CM_REGION"] == "GB"


def test_tighten_pauses(sample_video, tmp_path):
    from clipmachine.render import RenderSpec, probe, remap_words, render, speech_segments

    words = [Word(1.0, 1.4, "first"), Word(1.5, 1.9, "part"), Word(5.0, 5.4, "after"), Word(5.5, 5.9, "gap")]
    segs = speech_segments([Word(w.start - 0.5, w.end - 0.5, w.text) for w in words], 7.0)
    assert len(segs) == 2 and segs[0][0] == 0.0
    moved = remap_words([Word(w.start - 0.5, w.end - 0.5, w.text) for w in words], segs)
    assert [w.text for w in moved] == ["first", "part", "after", "gap"] and moved[2].start < 2.0  # captions follow the cut
    spec = RenderSpec(sample_video, tmp_path / "t.mp4", 0.5, 7.5, words, hook="h", layout="blur", tighten=True)
    render(spec)
    assert float(probe(tmp_path / "t.mp4")["format"]["duration"]) < 4.5 and "tightened" in spec.note


def test_learning_loop_feeds_winners_to_picker(sample_video):
    from clipmachine.db import Account, Clip, Niche, Post, Source, session
    from clipmachine.highlights import PickRequest, _build_user_prompt
    from clipmachine.transcript import save_words

    with session() as s:
        n = Niche(name="Learn", style_prompt="x")
        s.add(n); s.commit(); s.refresh(n)
        src = Source(niche_id=n.id, url=str(sample_video), meta_json='{"rights": "own"}')
        s.add(src); s.commit(); s.refresh(src)
        a = Account(niche_id=n.id, platform="tiktok", handle="@x")
        s.add(a); s.commit(); s.refresh(a)
        hit = Clip(source_id=src.id, start=0, end=20, title="He quit live", hook="HE QUIT")
        flop = Clip(source_id=src.id, start=30, end=40, title="Boring part", hook="meh")
        s.add(hit); s.add(flop); s.commit(); s.refresh(hit); s.refresh(flop)
        s.add(Post(clip_id=hit.id, account_id=a.id, status="posted", views=120_000))
        s.add(Post(clip_id=flop.id, account_id=a.id, status="posted", views=300))
        s.commit()
    w = pipeline.niche_winners(n.id)
    assert w.index("He quit live") < w.index("Boring part") and "120,000 views" in w
    req = PickRequest(words=[Word(0, 1, "hi")], source_title="t", winners=w)
    assert "best-performing clips" in _build_user_prompt(req, 0, 10, 3)
    seen = {}
    save_words([Word(1 + i * 0.5, 1.4 + i * 0.5, "w") for i in range(40)], pipeline.work_dir(src.id) / "words.json")
    pipeline.analyze_source(src.id, picker=lambda r: seen.setdefault("w", r.winners) and [])
    assert "He quit live" in seen["w"]
