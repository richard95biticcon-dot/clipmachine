"""Cost estimates, spend tracking, the daily cap, and niche channel suggestions."""
import dataclasses

import pytest
from sqlmodel import select

from clipmachine import costs, pipeline
from clipmachine.db import ApiUsage, Clip, Creator, Job, Niche, Source, Suggestion, session
from clipmachine.highlights import PickRequest, _ClipOut, _Response, pick_clips
from clipmachine.transcript import Word, save_words


def test_estimates_are_sane():
    hour = costs.estimate_analyze(3600)
    assert 0.10 < hour < 0.40  # Opus 5.5 rates, ~1 hour of speech
    assert costs.estimate_analyze(3 * 3600) > 2 * hour
    assert costs.estimate_analyze(0) == hour  # unknown length -> priced as one hour
    assert 0.01 < costs.estimate_live_moment() < 0.10
    assert costs.cost_of(1_000_000, 0) == 4.0 and costs.cost_of(0, 1_000_000) == 20.0
    assert costs.usd(0) == "free" and costs.usd(0.004) == "<$0.01" and costs.usd(1.5) == "$1.50"


def test_usage_is_summed_from_every_window():
    words = [Word(i * 0.5, i * 0.5 + 0.4, "w") for i in range(12000)]  # 100 minutes -> 3 windows

    def fake_call(client, system, user):
        r = _Response(clips=[_ClipOut(start="00:10", end="00:40", title="t", hook="h", context_note="c", caption="",
                                      hashtags=[], score=50, reason="r")])
        r._usage = {"input_tokens": 1000, "output_tokens": 200}
        return r

    req = PickRequest(words=words, source_title="x", min_seconds=10, max_seconds=60)
    pick_clips(req, client=object(), call=fake_call)
    assert req.usage == {"input_tokens": 3000, "output_tokens": 600}


def _clear_usage():
    with session() as s:
        for row in s.exec(select(ApiUsage)).all():
            s.delete(row)
        s.commit()


def test_record_and_daily_cap(monkeypatch):
    _clear_usage()
    assert costs.record("analyze", 1, {"input_tokens": 0, "output_tokens": 0}) == 0
    c = costs.record("analyze", 77, {"input_tokens": 100_000, "output_tokens": 10_000})
    assert abs(c - 0.6) < 1e-9
    assert abs(costs.spent_today() - 0.6) < 1e-6 and abs(costs.spent_on_source(77) - 0.6) < 1e-6
    monkeypatch.setattr(costs, "settings", dataclasses.replace(costs.settings, claude_daily_cap_usd=0.5,
                                                                claude_budget_usd=200))
    with pytest.raises(costs.BudgetExceeded):
        costs.check_budget()
    s = costs.summary()
    assert s["budget"] == 200 and abs(s["left"] - 199.4) < 1e-6 and s["hours_left"] > 500
    _clear_usage()


def test_over_cap_blocks_vod_but_keeps_live_moments(monkeypatch, sample_video):
    monkeypatch.setattr(costs, "settings", dataclasses.replace(costs.settings, claude_daily_cap_usd=0.01))
    _clear_usage()
    costs.record("analyze", 1, {"input_tokens": 10_000, "output_tokens": 0})  # $0.04 > cap
    with session() as s:
        n = Niche(name="cap")
        s.add(n); s.commit(); s.refresh(n)
        vod = Source(niche_id=n.id, url=str(sample_video))
        cap = Source(niche_id=n.id, url=str(sample_video), kind="capture",
                     meta_json='{"trigger_offset": 20, "detail": "manual", "auto_render": true}')
        s.add(vod); s.add(cap); s.commit(); s.refresh(vod); s.refresh(cap)
    words = [Word(10 + i * 0.5, 10.4 + i * 0.5, "w") for i in range(40)]
    save_words(words, pipeline.work_dir(vod.id) / "words.json")
    save_words(words, pipeline.work_dir(cap.id) / "words.json")
    called = []
    with pytest.raises(costs.BudgetExceeded):
        pipeline.analyze_source(vod.id, picker=lambda req: called.append(1) or [])
    assert pipeline.analyze_source(cap.id, picker=lambda req: called.append(1) or []) == 1
    assert called == []  # no paid call was made for either
    with session() as s:
        clip = s.exec(select(Clip).where(Clip.source_id == cap.id)).one()
    assert clip.origin == "live" and "raw cut" in clip.reason
    _clear_usage()


YT = {
    "search_channel": {"items": [{"id": {"channelId": "UCaaa"}, "snippet": {"channelId": "UCaaa", "title": "Pod A"}}]},
    "search_video": {"items": [{"id": {"videoId": "vid00000001"}, "snippet": {"channelId": "UCbbb", "title": "Ep 1"}}]},
    "videos": {"items": [{"id": "vid00000001", "snippet": {"title": "Ep 1: $10M story", "channelTitle": "Pod B",
                                                          "channelId": "UCbbb", "liveBroadcastContent": "none",
                                                          "thumbnails": {"medium": {"url": "https://i/1.jpg"}}},
                          "statistics": {"viewCount": "2500000"}, "contentDetails": {"duration": "PT1H30M"}}]},
    "channels": {"items": [
        {"id": "UCaaa", "snippet": {"title": "Pod A", "thumbnails": {"default": {"url": "https://i/a.jpg"}}},
         "statistics": {"subscriberCount": "1200000", "viewCount": "9", "videoCount": "300"}},
        {"id": "UCbbb", "snippet": {"title": "Pod B", "thumbnails": {}},
         "statistics": {"subscriberCount": "800000", "viewCount": "9", "videoCount": "120"}}]},
}


class _Resp:
    def __init__(self, data):
        self.data, self.ok, self.text = data, True, ""

    def json(self):
        return self.data


def _fake_get(url, params=None, timeout=None):
    if url.endswith("/search"):
        return _Resp(YT["search_channel"] if params["type"] == "channel" else YT["search_video"])
    return _Resp(YT["videos"] if url.endswith("/videos") else YT["channels"])


def _fake_twitch_get(self, path, params):
    if path == "search/categories":
        return [{"id": "509658", "name": "Just Chatting"}, {"id": "1", "name": "Chess"}]
    if path == "streams":
        return [{"user_login": "kai", "user_name": "Kai", "title": "IRL Tokyo", "viewer_count": 18432,
                 "thumbnail_url": "https://t/{width}x{height}.jpg"}]
    return []


def test_suggestions_search_and_actions(monkeypatch):
    from fastapi.testclient import TestClient

    from clipmachine.discovery import suggest
    from clipmachine.discovery.twitch import TwitchClient
    from clipmachine.web.app import app

    monkeypatch.setattr(suggest.requests, "get", _fake_get)
    monkeypatch.setattr(TwitchClient, "get", _fake_twitch_get)
    monkeypatch.setattr(suggest, "settings", dataclasses.replace(
        suggest.settings, youtube_api_key="k", twitch_client_id="i", twitch_client_secret="s"))
    with session() as s:
        n = Niche(name="Pods", keywords="just chatting")
        s.add(n); s.commit(); s.refresh(n)
    report = suggest.suggest_for_niche(n.id)
    assert report["errors"] == [] and report["found"] == 4
    with session() as s:
        rows = {(x.platform, x.kind): x for x in s.exec(select(Suggestion).where(Suggestion.niche_id == n.id)).all()}
    assert rows[("twitch", "live")].viewers == 18432 and rows[("twitch", "live")].thumbnail == "https://t/320x180.jpg"
    assert rows[("youtube", "video")].views == 2_500_000 and rows[("youtube", "video")].duration == 5400

    with TestClient(app) as client:
        page = client.get(f"/niches/{n.id}").text
        assert "Top channels" in page and "Pod A" in page and "1.2M subs" in page and "Live now" in page
        assert "Top videos this month" in page and "2.5M views" in page and "free" in page
        with session() as s:
            chan = s.exec(select(Suggestion).where(Suggestion.niche_id == n.id, Suggestion.kind == "channel",
                                                   Suggestion.channel_ref == "UCaaa")).one()
            assert chan.subscribers == 1_200_000
        client.post(f"/suggestions/{chan.id}/add")
        vid = rows[("youtube", "video")]
        r = client.post(f"/suggestions/{vid.id}/analyze", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/sources/")
    with session() as s:
        cr = s.exec(select(Creator).where(Creator.niche_id == n.id, Creator.channel_ref == "UCaaa")).one()
        src = s.exec(select(Source).where(Source.niche_id == n.id, Source.url.contains("vid00000001"))).one()
        job = s.exec(select(Job).where(Job.kind == "analyze_source", Job.ref_id == src.id)).one()
        hidden = s.get(Suggestion, chan.id)
    assert cr.rights == "unverified" and src.duration == 5400 and job.status == "pending" and hidden.status == "added"


def test_suggestions_skip_other_languages(monkeypatch):
    from clipmachine.discovery import suggest

    monkeypatch.setattr(suggest, "settings", dataclasses.replace(suggest.settings, youtube_api_key="k", language="en"))
    data = {
        "search_channel": {"items": []},
        "search_video": {"items": [{"id": {"videoId": "hindi000001"}, "snippet": {"channelId": "UChi"}},
                                   {"id": {"videoId": "english0001"}, "snippet": {"channelId": "UCen"}}]},
        "videos": {"items": [
            {"id": "hindi000001", "snippet": {"title": "Ghar tour", "channelId": "UChi", "defaultAudioLanguage": "hi"},
             "statistics": {"viewCount": "9000000"}, "contentDetails": {"duration": "PT23M"}},
            {"id": "english0001", "snippet": {"title": "How I made $1M", "channelId": "UCen", "defaultAudioLanguage": "en-US"},
             "statistics": {"viewCount": "100000"}, "contentDetails": {"duration": "PT50M"}}]},
        "channels": {"items": [{"id": "UCen", "snippet": {"title": "Biz Pod"}, "statistics": {"subscriberCount": "5000"}}]},
    }

    def fake_get(path, params):
        if path == "search":
            return data["search_channel"] if params["type"] == "channel" else data["search_video"]
        if path == "channels":
            assert params["id"] == "UCen"  # the Hindi video's channel isn't looked up at all
        return data[path]

    monkeypatch.setattr(suggest, "_yt_get", fake_get)
    with session() as s:
        n = Niche(name="Lang test")
        s.add(n); s.commit(); s.refresh(n)
    suggest.youtube_search(n.id, "entrepreneur interview")
    with session() as s:
        refs = {x.ref for x in s.exec(select(Suggestion).where(Suggestion.niche_id == n.id)).all()}
    assert refs == {"https://www.youtube.com/watch?v=english0001", "UCen"}
