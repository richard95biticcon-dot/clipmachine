"""Live clipping: chat parsing, detectors, job priority, and a full simulated live run."""
import time
from datetime import timedelta

from sqlmodel import select

from clipmachine import pipeline
from clipmachine.db import Clip, Creator, Job, LiveEvent, Niche, Source, enqueue, session, utcnow
from clipmachine.live.chat import parse_privmsg
from clipmachine.live.detector import ChatSpikeDetector, LoudnessDetector, is_hype
from clipmachine.live.manager import LiveManager, live_url
from clipmachine.live.recorder import Recorder
from clipmachine.render import probe


def test_parse_privmsg():
    assert parse_privmsg(":bob!bob@bob.tmi.twitch.tv PRIVMSG #kai :KEKW no way") == ("bob", "KEKW no way")
    tagged = "@badge-info=;color=#FF0000;display-name=Bob :bob!bob@bob.tmi.twitch.tv PRIVMSG #kai :CLIP IT"
    assert parse_privmsg(tagged) == ("bob", "CLIP IT")
    assert parse_privmsg("PING :tmi.twitch.tv") is None
    assert parse_privmsg(":tmi.twitch.tv 001 justinfan123 :Welcome") is None


def test_hype_words():
    assert is_hype("KEKW") and is_hype("no way???") and is_hype("clip that") and is_hype("💀💀")
    assert not is_hype("hello chat how is everyone")


def test_chat_spike_detector():
    d = ChatSpikeDetector(cooldown=60)
    t0 = 1000.0
    for i in range(60):  # 2 minutes of calm chat: 1 msg / 2s
        d.add(t0 + i * 2, "hello")
        assert d.check(t0 + i * 2) is None
    burst = t0 + 125
    for i in range(30):  # 30 messages in 5s
        d.add(burst + i / 6, "KEKW" if i % 2 else "NO WAY")
    trig = d.check(burst + 5)
    assert trig is not None and trig.kind == "chat_spike"
    assert trig.at < burst and "hype" in trig.detail
    for i in range(30):  # another burst inside the cooldown is ignored
        d.add(burst + 20 + i / 6, "LUL")
    assert d.check(burst + 25) is None


def test_chat_clip_calls_trigger():
    d = ChatSpikeDetector(clip_calls=4)
    for i in range(40):
        d.add(2000 + i * 2, "hi")
    for i in range(5):
        d.add(2080 + i, "clip it")
    trig = d.check(2085)
    assert trig and "'clip'" in trig.detail


def test_loudness_detector():
    d = LoudnessDetector(jump_db=9, min_history=10, cooldown=30)
    for i in range(12):
        assert d.add(i * 4, i * 4 + 4, -30.0) is None
    trig = d.add(48, 52, -18.0)
    assert trig and trig.kind == "loudness" and trig.at == 50
    assert d.add(52, 56, -15.0) is None  # cooldown


def test_live_urls():
    c = Creator(niche_id=1, name="x", platform="twitch", channel_ref="KaiReal")
    assert live_url(c) == "https://www.twitch.tv/kaireal"
    c.platform, c.channel_ref = "kick", "kai"
    assert live_url(c) == "https://kick.com/kai"
    c.platform, c.channel_ref = "youtube", "UCabc"
    assert live_url(c) == "https://www.youtube.com/channel/UCabc/live"
    c.channel_ref = "@kai"
    assert live_url(c) == "https://www.youtube.com/@kai/live"


def test_priority_jobs_jump_the_queue():
    from clipmachine.worker import claim_next

    with session() as s:
        for j in s.exec(select(Job).where(Job.status == "pending")).all():
            j.status = "done"
            s.add(j)
        s.commit()
    normal = enqueue("discover", 991)
    live = enqueue("render_clip", 992, priority=10)
    assert claim_next(min_priority=10).id == live.id
    assert claim_next(min_priority=10) is None  # fast lane ignores normal jobs
    assert claim_next().id == normal.id


def _producer(seconds: int) -> list[str]:
    return ["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=30:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=300:duration={seconds}", "-c:v", "libx264", "-preset", "ultrafast",
            "-g", "30", "-c:a", "aac", "-f", "mpegts", "pipe:1"]


def test_simulated_live_stream_end_to_end(sample_video, tmp_path):
    with session() as s:
        n = Niche(name="Live niche", style_prompt="reactions")
        s.add(n); s.commit(); s.refresh(n)
        c = Creator(niche_id=n.id, name="Kai", platform="twitch", channel_ref="kai", rights="campaign",
                    live_clip=True, default_layout="blur")
        s.add(c); s.commit(); s.refresh(c)

    def probe_live(creator):
        return {"url": f"https://www.twitch.tv/{creator.channel_ref}", "title": "IRL day 3", "viewers": 1234,
                "thumbnail": "", "channel": creator.name} if creator.id == c.id else None

    mgr = LiveManager(check_every=999, segment_time=2, probe=probe_live, chat_enabled=False,
                      recorder_factory=lambda url, d: Recorder(url, d, segment_time=2, producer_cmd=_producer(40)))
    try:
        mgr.refresh_live()
        assert len(mgr.sessions) == 1
        sid = next(iter(mgr.sessions))
        with session() as s:
            assert s.get(Source, sid).kind == "live"
        time.sleep(12)
        with session() as s:  # what the "Clip last 8s" button does
            s.add(LiveEvent(source_id=sid, kind="manual", at=utcnow() - timedelta(seconds=1), pre_roll=8, post_roll=1,
                            detail="manual: last 8s"))
            s.commit()
        deadline = time.time() + 20
        ev = None
        while time.time() < deadline:
            mgr.tick()
            with session() as s:
                ev = s.exec(select(LiveEvent).where(LiveEvent.source_id == sid)).first()
            if ev.status != "requested":
                break
            time.sleep(1)
        assert ev.status == "captured", ev.error
        status = (mgr.status_path).read_text()
        assert '"creator": "Kai"' in status
    finally:
        for k in list(mgr.sessions):
            mgr.end_session(k, "test over")
    with session() as s:
        assert s.get(Source, sid).kind == "offline"
        cap = s.get(Source, ev.capture_source_id)
        job = s.exec(select(Job).where(Job.kind == "analyze_source", Job.ref_id == cap.id)).one()
    assert cap.kind == "capture" and job.priority == 10
    assert 7 <= float(probe(pipeline.local_path(cap.url))["format"]["duration"]) <= 14

    # No transcript engine installed here -> the moment is kept as a raw clip and auto-rendered.
    assert pipeline.analyze_source(cap.id) == 1
    with session() as s:
        clip = s.exec(select(Clip).where(Clip.source_id == cap.id)).one()
        render_job = s.exec(select(Job).where(Job.kind == "render_clip", Job.ref_id == clip.id)).one()
    assert clip.status == "approved" and clip.origin == "live" and render_job.priority == 10
    out = pipeline.render_clip(clip.id)
    v = next(st for st in probe(out)["streams"] if st["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)


def test_capture_with_transcript_uses_picker(sample_video):
    from clipmachine.highlights import Candidate
    from clipmachine.transcript import Word, save_words

    with session() as s:
        n = Niche(name="Live niche 2", style_prompt="reactions", default_hashtags="irl")
        s.add(n); s.commit(); s.refresh(n)
        cap = Source(niche_id=n.id, url=str(sample_video), kind="capture", title="LIVE 12:00 · test",
                     meta_json='{"trigger_offset": 20, "detail": "chat 40 msgs/10s", "auto_render": true, "rights": "own"}')
        s.add(cap); s.commit(); s.refresh(cap)
    save_words([Word(15 + i * 0.5, 15.4 + i * 0.5, "word") for i in range(20)], pipeline.work_dir(cap.id) / "words.json")
    seen = {}

    def picker(req):
        seen["req"] = req
        return [Candidate(start=16, end=26, title="He lost it", hook="NO WAY", context_note="ctx", caption="cap",
                          hashtags=["clips"], score=90, reason="spike")]

    assert pipeline.analyze_source(cap.id, picker=picker) == 1
    assert seen["req"].max_clips == 1 and "live trigger" in seen["req"].peaks[0].kind
    with session() as s:
        clip = s.exec(select(Clip).where(Clip.source_id == cap.id)).one()
    assert clip.title == "He lost it" and clip.status == "approved" and clip.hashtags == "clips irl"


def test_live_pages(sample_video):
    from fastapi.testclient import TestClient

    from clipmachine.web.app import app

    with TestClient(app) as client:
        assert client.get("/live").status_code == 200
        data = client.get("/api/live").json()
        assert "status" in data and "clips" in data
        with session() as s:
            src = s.exec(select(Source).where(Source.kind == "offline")).first()
        r = client.post(f"/live/{src.id}/clip", data={"seconds": "60"}, follow_redirects=False)
        assert r.status_code == 303
        with session() as s:
            ev = s.exec(select(LiveEvent).where(LiveEvent.source_id == src.id, LiveEvent.kind == "manual")
                        .order_by(LiveEvent.id.desc())).first()
        assert ev.pre_roll == 60 and ev.status == "requested"
