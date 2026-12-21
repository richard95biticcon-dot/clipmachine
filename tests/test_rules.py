"""Campaign rules: parsed, enforced at publish, required tags added; copies of a clip staggered across pages."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import autopilot, pipeline, rules
from clipmachine.config import settings
from clipmachine.db import Account, Clip, Creator, Niche, Post, Source, session
from clipmachine.errors import NonRetryable
from clipmachine.web.app import app


@pytest.mark.parametrize("text,lo,hi,mentions,tags,platforms", [
    ("Clips must be 15-60 seconds. Tag @kaicenat and use #kaiclips. TikTok only.", 15, 60, ["kaicenat"], ["kaiclips"], ["tiktok"]),
    ("min 15s, max 90s, no music, mention @MrBeast in caption", 15, 90, ["MrBeast"], [], []),
    ("Only post on YouTube Shorts and Instagram Reels. At least 20 seconds long.", 20, None, [], [], ["youtube", "instagram"]),
    ("Videos under 1 minute. Include #ad #sponsored. email me at clips@brand.com", None, 60, [], ["ad", "sponsored"], []),
    ("30 seconds minimum, tiktok/instagram only", 30, None, [], [], ["tiktok", "instagram"]),
    ("Must be 10 to 45 sec. No reuploads of full episodes.", 10, 45, [], [], []),
    ("Keep it short and funny!", None, None, [], [], []),
])
def test_parse(text, lo, hi, mentions, tags, platforms):
    r = rules.parse(text)
    assert (r.min_seconds, r.max_seconds, r.mentions, r.hashtags, r.platforms) == (lo, hi, mentions, tags, platforms)


def test_problems_tags_and_limits():
    r = rules.parse("15-60s, tag @kai, #kaiclips, TikTok only")
    assert rules.problems(r, 30, "tiktok") == []
    assert "at least 15 s" in rules.problems(r, 9, "tiktok")[0]
    assert "only pays for tiktok" in rules.problems(r, 30, "youtube")[0]
    desc, tags = rules.add_required_tags(r, "Wild moment", ["clips", "KAICLIPS"])
    assert desc.endswith("@kai") and tags == ["clips", "KAICLIPS"]  # hashtag already there (any case): not doubled
    desc2, _ = rules.add_required_tags(r, desc, tags)
    assert desc2.count("@kai") == 1
    assert rules.limits_for(r, 3, 90) == (15, 60)
    assert rules.limits_for(rules.parse("at least 120 seconds"), 3, 90) == (120, 180)  # never an impossible window
    lo, hi = rules.limits_for(rules.parse("at least 120 seconds, max 180s"), 3, 90)
    assert (lo, hi) == (120, 180)


def _campaign_clip(sample_video, rules_text, start=1, end=6):
    with session() as s:
        n = Niche(name="Rules")
        s.add(n); s.commit(); s.refresh(n)
        c = Creator(niche_id=n.id, name="Kai", channel_ref="kai", rights="campaign", campaign_rules=rules_text)
        s.add(c); s.commit(); s.refresh(c)
        src = Source(niche_id=n.id, creator_id=c.id, url=str(sample_video))
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=start, end=end, title="T", hook="H", caption_text="Wild", hashtags="clips",
                    status="rendered", render_path=str(sample_video))
        s.add(clip); s.commit(); s.refresh(clip)
        accs = []
        for platform, handle in (("tiktok", "@tt"), ("youtube", "@yt"), ("tiktok", "@tt2"), ("tiktok", "@tt3")):
            a = Account(niche_id=n.id, platform=platform, handle=handle, daily_cap=10)
            s.add(a); s.commit(); s.refresh(a)
            accs.append(a)
    return n, c, clip, accs


def test_publish_enforces_rules_and_adds_tags(sample_video, monkeypatch):
    monkeypatch.setattr(pipeline, "rendered_seconds", lambda clip: 30.0)
    n, c, clip, accs = _campaign_clip(sample_video, "15-60s. Tag @kai and #kaiclips. TikTok only.")
    with session() as s:
        ok = Post(clip_id=clip.id, account_id=accs[0].id)
        wrong_platform = Post(clip_id=clip.id, account_id=accs[1].id)
        s.add(ok); s.add(wrong_platform); s.commit(); s.refresh(ok); s.refresh(wrong_platform)
    assert pipeline.publish_post(ok.id) == "exported"
    txt = next(settings.exports_dir.rglob(f"post{ok.id}_clip{clip.id}.txt")).read_text()
    assert "@kai" in txt and "#kaiclips" in txt and "#clips" in txt
    with pytest.raises(NonRetryable, match="only pays for tiktok"):
        pipeline.publish_post(wrong_platform.id)
    monkeypatch.setattr(pipeline, "rendered_seconds", lambda clip: 75.0)
    with session() as s:
        long = Post(clip_id=clip.id, account_id=accs[2].id)
        s.add(long); s.commit(); s.refresh(long)
    with pytest.raises(NonRetryable, match="at most 60 s; this one is 75 s"):
        pipeline.publish_post(long.id)
    with TestClient(app) as client:
        page = client.get("/queue").text
        assert "📋 Campaign: 15–60 s" in page and "at most 60 s" in page
        niche = client.get(f"/niches/{n.id}").text
        assert "Checked automatically: 15–60 s · adds @kai #kaiclips · only tiktok" in niche


def test_autopilot_skips_unpaid_pages_and_staggers_copies(sample_video, monkeypatch):
    monkeypatch.setattr(pipeline, "rendered_seconds", lambda clip: 30.0)
    monkeypatch.setenv("CM_STAGGER_HOURS", "3")
    n, c, clip, accs = _campaign_clip(sample_video, "TikTok only")
    posts = autopilot.schedule_clip(clip.id, accs)
    with session() as s:
        accounts = {a.id: a for a in s.exec(select(Account)).all()}
    assert sorted(accounts[p.account_id].handle for p in posts) == ["@tt", "@tt2", "@tt3"]  # no YouTube post
    times = sorted(p.scheduled_at for p in posts)
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(g >= timedelta(hours=3) - timedelta(seconds=1) for g in gaps), gaps  # 14 h window / 3 pages > 3 h


def test_stagger_shrinks_for_many_pages(monkeypatch):
    from clipmachine.schedule import stagger_for, window

    monkeypatch.setenv("CM_STAGGER_HOURS", "2")
    start, end = window()
    assert stagger_for(2) == timedelta(hours=2)
    assert stagger_for(20) == timedelta(hours=(end - start) / 20)  # all copies still fit in about a day
