"""Phone access, duplicate-clip detection, AI re-hooks, keyboard review."""
import base64

from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import autopilot, pipeline, stats
from clipmachine.db import Account, ApiUsage, Clip, Job, Niche, Post, Source, session
from clipmachine.errors import LLMError
from clipmachine.web.app import app

PHONE = ("192.168.1.50", 50123)


def _auth(pw: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"me:{pw}".encode()).decode()}


def test_phone_needs_the_app_password(monkeypatch):
    monkeypatch.delenv("CM_APP_PASSWORD", raising=False)
    with TestClient(app, client=PHONE) as phone:
        r = phone.get("/")
        assert r.status_code == 403 and "app password" in r.text  # no password set: other devices are refused
        monkeypatch.setenv("CM_APP_PASSWORD", "s3cret pass")
        r = phone.get("/")
        assert r.status_code == 401 and "Basic" in r.headers["www-authenticate"]  # browser shows a login box
        assert phone.get("/", headers=_auth("wrong")).status_code == 401
        assert phone.get("/", headers=_auth("s3cret pass")).status_code == 200
        assert phone.get("/static/app.css", headers=_auth("nope")).status_code == 401  # nothing leaks, not even files
    with TestClient(app) as here:  # the computer itself never needs it
        assert here.get("/").status_code == 200


def test_host_choice_follows_settings(monkeypatch):
    from clipmachine.__main__ import pick_host

    monkeypatch.delenv("CM_PHONE_ACCESS", raising=False)
    monkeypatch.delenv("CM_APP_PASSWORD", raising=False)
    assert pick_host(None) == "127.0.0.1"
    monkeypatch.setenv("CM_PHONE_ACCESS", "on")
    assert pick_host(None) == "127.0.0.1"  # never open to the Wi-Fi without a password
    monkeypatch.setenv("CM_APP_PASSWORD", "pw")
    assert pick_host(None) == "0.0.0.0"
    assert pick_host("127.0.0.1") == "127.0.0.1"  # an explicit --host wins


def _niche_with_clips(*texts, status="suggested"):
    with session() as s:
        n = Niche(name="Dupes")
        s.add(n); s.commit(); s.refresh(n)
        src = Source(niche_id=n.id, url="https://www.youtube.com/watch?v=ddddddddddd")
        s.add(src); s.commit(); s.refresh(src)
        clips = []
        for i, t in enumerate(texts):
            c = Clip(source_id=src.id, start=i * 30, end=i * 30 + 20, title=f"c{i}", hook="h", transcript=t, score=90,
                     status=status)
            s.add(c); s.commit(); s.refresh(c)
            clips.append(c)
    return n, src, clips


STORY = ("so I put every dollar I had into this one deal and the bank called me on a Sunday and said the wire "
         "bounced and that was the moment I knew it was over for the company")


def test_similarity():
    assert pipeline.similarity(STORY, STORY) == 1.0
    reupload = "yeah " + STORY.replace("Sunday", "Monday") + " honestly"
    assert pipeline.similarity(STORY, reupload) > 0.75
    assert pipeline.similarity(STORY, "we talked about protein and sleep and how to train legs twice a week") == 0
    assert pipeline.similarity("", STORY) == 0


def test_duplicates_flagged_and_skipped_by_autopilot():
    n, src, (old,) = _niche_with_clips(STORY, status="rendered")
    with session() as s:
        n = s.get(Niche, n.id)
        n.autopilot, n.auto_min_score = True, 70
        s.add(n)
        src2 = Source(niche_id=n.id, url="https://www.youtube.com/watch?v=eeeeeeeeeee")
        s.add(src2); s.commit(); s.refresh(src2)
        dup = Clip(source_id=src2.id, start=0, end=20, title="again", transcript="look " + STORY, score=95, reason="r")
        fresh = Clip(source_id=src2.id, start=40, end=60, title="new",
                     transcript="the best investors I know read for three hours a day and never check prices", score=90)
        s.add(dup); s.add(fresh); s.commit(); s.refresh(dup); s.refresh(fresh)
    assert pipeline.mark_duplicates(n.id, [dup.id, fresh.id]) == 1
    with session() as s:
        d = s.get(Clip, dup.id)
        assert d.duplicate_of == old.id and "Repeats clip" in d.reason
        assert s.get(Clip, fresh.id).duplicate_of is None
    assert autopilot.after_analysis(src2.id) == 1  # the repeat is left for you to decide
    with session() as s:
        assert s.get(Clip, fresh.id).status == "approved" and s.get(Clip, dup.id).status == "suggested"
    with TestClient(app) as client:
        assert "possible repeat" in client.get(f"/sources/{src2.id}").text


def test_rejected_clips_dont_count_as_made():
    n, src, (old,) = _niche_with_clips(STORY, status="rejected")
    with session() as s:
        c = Clip(source_id=src.id, start=90, end=110, title="x", transcript=STORY)
        s.add(c); s.commit(); s.refresh(c)
    assert pipeline.mark_duplicates(n.id, [c.id]) == 0


def test_rehook_writes_new_ab_hooks_and_bills(tmp_path, monkeypatch):
    n, src, (clip,) = _niche_with_clips(STORY)
    with session() as s:
        c = s.get(Clip, clip.id)
        c.hook, c.alt_hooks = "Main hook", "Old alt"
        s.add(c); s.commit()
    stale = pipeline.variant_path(clip.id, 1)
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"old video")
    seen = {}

    def fake(system, user, schema):
        seen["user"] = user
        return ({"hooks": ["He lost it all on a Sunday", "main HOOK", "  The wire bounced.  ", "Would you take this deal?"],
                 "emphasis": ["Sunday", "bounced"]}, {"input_tokens": 2000, "output_tokens": 800})

    out = pipeline.rehook_clip(clip.id, call=fake)
    assert out.startswith("3 new hooks")
    assert '"Old alt"' not in seen["user"] and "- Old alt" in seen["user"] and STORY[:40] in seen["user"]
    with session() as s:
        c = s.get(Clip, clip.id)
        usage = s.exec(select(ApiUsage).where(ApiUsage.purpose == "rehook", ApiUsage.ref_id == src.id)).all()
    assert c.hook == "Main hook"  # main stays; the new ones become the A/B alternatives
    assert c.alt_hooks.splitlines() == ["He lost it all on a Sunday", "The wire bounced.", "Would you take this deal?"]
    assert c.emphasis == "Sunday, bounced"
    assert len(usage) == 1 and usage[0].cost_usd > 0
    assert not stale.exists()  # old A/B video had the old text

    def refuses(system, user, schema):
        raise LLMError("declined", {"input_tokens": 500, "output_tokens": 10})

    try:
        pipeline.rehook_clip(clip.id, call=refuses)
    except LLMError:
        pass
    with session() as s:
        assert len(s.exec(select(ApiUsage).where(ApiUsage.purpose == "rehook", ApiUsage.ref_id == src.id)).all()) == 2


def test_rehook_button_queues_a_job():
    n, src, (clip,) = _niche_with_clips(STORY)
    with TestClient(app) as client:
        page = client.get(f"/sources/{src.id}").text
        assert "✨ New hooks" in page and "<kbd>J</kbd>" in page
        client.post(f"/clips/{clip.id}/rehook")
        assert "writing new hooks" in client.get(f"/sources/{src.id}").text
    with session() as s:
        jobs = s.exec(select(Job).where(Job.kind == "rehook_clip", Job.ref_id == clip.id)).all()
    assert len(jobs) == 1 and jobs[0].priority == 5


def test_ab_results_survive_hook_edits(sample_video):
    with session() as s:
        n = Niche(name="Edits")
        s.add(n); s.commit(); s.refresh(n)
        src = Source(niche_id=n.id, url=str(sample_video), meta_json='{"rights": "own"}')
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=1, end=6, title="T", hook="Main", alt_hooks="First alt",
                    status="rendered", render_path=str(sample_video))
        s.add(clip); s.commit(); s.refresh(clip)
        accs = []
        for h in ("@x", "@y"):
            a = Account(niche_id=n.id, platform="tiktok", handle=h, daily_cap=20)
            s.add(a); s.commit(); s.refresh(a)
            accs.append(a)
    posts = autopilot.schedule_clip(clip.id, accs)
    for p in posts:
        pipeline.publish_post(p.id)
    with session() as s:
        used = [s.get(Post, p.id).hook_used for p in posts]
        for p, views in zip(posts, (100, 900)):
            row = s.get(Post, p.id)
            row.status, row.views = "posted", views
            s.add(row)
        s.commit()
    assert sorted(used) == ["First alt", "Main"]
    with TestClient(app) as client:  # replace the alternative afterwards
        client.post(f"/clips/{clip.id}", data={"alt_hooks": "Brand new alt", "action": "save"})
    assert not pipeline.variant_path(clip.id, 1).exists()
    t = next(t for t in stats.hook_tests() if t["clip"].id == clip.id)
    assert next(r for r in t["rows"] if r["winner"])["hook"] == "First alt"  # what actually ran, not today's text
    assert '"First alt"' in pipeline.niche_winners(n.id)
