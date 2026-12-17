"""Who can we clip: Creative Commons detection, what creators say, one-click confirm, blocked creators."""
import dataclasses
import json

from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import autopilot, permissions, pipeline
from clipmachine.config import settings
from clipmachine.db import Creator, Job, Niche, Source, Suggestion, session
from clipmachine.web.app import app


def test_read_signal_yes_no_and_campaign_links():
    rs = permissions.read_signal
    assert rs([("bio", "Streaming daily! Feel free to clip my streams and post them :)")]).verdict == "yes"
    assert rs([("bio", "Clippers welcome, tag me")]).verdict == "yes"
    s = rs([("bio", "Get paid to clip me: https://whop.com/kai-clipping-program/ join now")])
    assert s.verdict == "yes" and s.campaign_url == "https://whop.com/kai-clipping-program/"
    assert rs([("bio", "NO REUPLOADS. All content belongs to me.")]).verdict == "no"
    assert rs([("bio", "Clips are not allowed without permission")]).verdict == "no"
    # "no" wins over "yes" anywhere
    assert rs([("desc 1", "clipping program soon"), ("desc 2", "please don't repost my videos")]).verdict == "no"
    # ordinary text says nothing
    for text in ("Watch my best clips here!", "Don't forget to subscribe", "paperclip tutorials", "My clip channel: @kai"):
        assert rs([("bio", text)]).verdict == "none", text
    q = rs([("bio", "x" * 200 + " feel free to clip " + "y" * 200)]).quote
    assert q.startswith("…") and q.endswith("…") and "feel free to clip" in q and len(q) < 200


def _niche():
    with session() as s:
        n = Niche(name="Perm")
        s.add(n); s.commit(); s.refresh(n)
        c = Creator(niche_id=n.id, name="Kai", channel_ref="UCkai", rights="unverified")
        s.add(c); s.commit(); s.refresh(c)
        cc = Source(niche_id=n.id, creator_id=c.id, url="https://www.youtube.com/watch?v=CCCCCCCCCCC", kind="upload",
                    platform="youtube", viewers=500)
        std = Source(niche_id=n.id, creator_id=c.id, url="https://www.youtube.com/watch?v=SSSSSSSSSSS", kind="upload",
                     platform="youtube", viewers=900)
        s.add(cc); s.add(std); s.commit(); s.refresh(cc); s.refresh(std)
    return n, c, cc, std


def test_creative_commons_videos_become_clippable(monkeypatch):
    n, c, cc, std = _niche()
    monkeypatch.setattr(permissions, "youtube_licenses",
                        lambda ids, api_key=None: {i: ("creativeCommon" if i.startswith("C") else "youtube") for i in ids})
    assert permissions.mark_creative_commons(n.id) == 1
    assert permissions.mark_creative_commons(n.id) == 0  # already checked: no repeat calls
    with session() as s:
        cc, std, c = s.get(Source, cc.id), s.get(Source, std.id), s.get(Creator, c.id)
    assert cc.meta["rights"] == "cc_by" and std.meta["license"] == "youtube"
    assert pipeline.source_rights(cc, c) == "cc_by" and pipeline.source_rights(std, c) == "unverified"
    assert "(CC BY)" in pipeline.credit_line(cc, c, "cc_by") and cc.url in pipeline.credit_line(cc, c, "cc_by")
    # autopilot analyzes the CC video even though the creator is unverified (and skips the other one)
    with session() as s:
        row = s.get(Niche, n.id)
        row.autopilot, row.auto_daily_analyses = True, 5
        s.add(row); s.commit()
    autopilot.tick()
    with session() as s:
        assert s.get(Source, cc.id).status == "queued" and s.get(Source, std.id).status == "new"
    # a blocked creator is never clipped, Creative Commons or not
    with session() as s:
        row = s.get(Creator, c.id)
        row.rights = "blocked"
        s.add(row); s.commit()
        c = s.get(Creator, c.id)
    assert pipeline.source_rights(cc, c) == "blocked"
    with TestClient(app) as client:
        assert "🆓 CC BY" not in client.get(f"/niches/{n.id}").text


def test_creator_check_shows_quote_and_one_click_confirm(monkeypatch):
    n, c, cc, std = _niche()
    monkeypatch.setattr(permissions, "settings", dataclasses.replace(settings, youtube_api_key="test-key"))
    monkeypatch.setattr(permissions, "_youtube_texts", lambda ch, key: [
        ("channel description", "Business podcast. Clipping program: https://contentrewards.com/c/kai-pod — get paid to clip!"),
    ])
    monkeypatch.setattr(permissions, "youtube_licenses", lambda ids, api_key=None: {})
    sig = permissions.check_creator(c.id)
    assert sig.verdict == "yes" and sig.campaign_url.startswith("https://contentrewards.com/c/kai-pod")
    with session() as s:
        row = s.get(Creator, c.id)
    assert row.permission_hint == "yes" and row.campaign_url == sig.campaign_url and row.permission_checked_at
    with TestClient(app) as client:
        page = client.get(f"/niches/{n.id}").text
        assert "🟢 says yes" in page and "get paid to clip" in page and "It's a campaign" in page
        client.post(f"/creators/{c.id}", data={"rights": "campaign", "campaign_url": sig.campaign_url})
        assert client.post(f"/creators/{c.id}", data={"rights": "whatever"}).status_code == 400
    with session() as s:
        assert s.get(Creator, c.id).rights == "campaign"


def test_check_job_runs_weekly_and_on_demand(monkeypatch):
    n, c, cc, std = _niche()
    calls = []
    monkeypatch.setattr(permissions, "settings", dataclasses.replace(settings, youtube_api_key="test-key"))
    monkeypatch.setattr(permissions, "_youtube_texts", lambda ch, key: calls.append(ch) or [("bio", "No reuploads!")])
    monkeypatch.setattr(permissions, "youtube_licenses", lambda ids, api_key=None: {})
    assert permissions.check_niche(n.id)["no"] == 1
    assert permissions.check_niche(n.id)["no"] == 1 and len(calls) == 1  # checked this week: not again
    with TestClient(app) as client:
        client.post(f"/niches/{n.id}/check-permissions")
        assert "checking…" in client.get(f"/niches/{n.id}").text
        with session() as s:
            job = s.exec(select(Job).where(Job.kind == "check_permissions", Job.ref_id == n.id)).one()
        from clipmachine.worker import _run

        assert "1 say no" in _run(job) and len(calls) == 2  # the button always re-checks
        page = client.get(f"/niches/{n.id}").text
        assert "🔴 says no" in page and "Block (never clip)" in page


def test_suggestions_carry_license_and_permission():
    n, c, cc, std = _niche()
    with session() as s:
        v = Suggestion(niche_id=n.id, platform="youtube", kind="video", ref="https://www.youtube.com/watch?v=FFFFFFFFFFF",
                       channel="Free Talks", channel_ref="UCfree", license="creativeCommon", duration=1800)
        ch = Suggestion(niche_id=n.id, platform="youtube", kind="channel", ref="UCyes", channel="Yes Pod",
                        channel_ref="UCyes", permission="yes", permission_quote="feel free to clip https://whop.com/yes-pod")
        s.add(v); s.add(ch); s.commit(); s.refresh(v); s.refresh(ch)
    with TestClient(app) as client:
        page = client.get(f"/niches/{n.id}").text
        assert "🆓 free to clip" in page and "🟢 says clipping is OK" in page and "Free-to-clip videos" in page
        client.post(f"/suggestions/{ch.id}/add")
        client.post(f"/suggestions/{v.id}/analyze")
    with session() as s:
        added = s.exec(select(Creator).where(Creator.channel_ref == "UCyes")).one()
        src = s.exec(select(Source).where(Source.url == v.ref)).one()
    assert added.permission_hint == "yes" and json.loads(added.permission_evidence)["campaign_url"] == "https://whop.com/yes-pod"
    assert src.meta["rights"] == "cc_by" and pipeline.source_rights(src, None) == "cc_by"


def test_free_to_clip_search_asks_for_creative_commons(monkeypatch):
    from clipmachine.discovery import suggest

    monkeypatch.setattr(suggest, "settings", dataclasses.replace(suggest.settings, youtube_api_key="k", language="en"))
    seen = []

    def fake_get(path, params):
        seen.append((path, dict(params)))
        if path == "search":
            assert params["type"] == "video"  # no channel search (saves quota)
            return {"items": [{"id": {"videoId": "ccvideo0001"}}, {"id": {"videoId": "ccshort0001"}}]}
        if path == "videos":
            assert "status" in params["part"]
            return {"items": [
                {"id": "ccvideo0001", "snippet": {"title": "Founder talk", "channelId": "UCcc", "channelTitle": "Open Talks"},
                 "statistics": {"viewCount": "50000"}, "contentDetails": {"duration": "PT45M"},
                 "status": {"license": "creativeCommon"}},
                {"id": "ccshort0001", "snippet": {"title": "Short", "channelId": "UCcc"},
                 "statistics": {"viewCount": "9"}, "contentDetails": {"duration": "PT40S"},
                 "status": {"license": "creativeCommon"}}]}
        raise AssertionError(path)

    monkeypatch.setattr(suggest, "_yt_get", fake_get)
    with session() as s:
        n = Niche(name="CC search")
        s.add(n); s.commit(); s.refresh(n)
    assert suggest.youtube_search(n.id, "startup founder", cc=True) == 1  # the Short is skipped
    assert seen[0][1]["videoLicense"] == "creativeCommon"
    with session() as s:
        x = s.exec(select(Suggestion).where(Suggestion.niche_id == n.id)).one()
    assert x.license == "creativeCommon" and x.kind == "video"
