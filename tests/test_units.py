from clipmachine.discovery.twitch import parse_twitch_duration
from clipmachine.discovery.youtube import iso_duration, parse_rss
from clipmachine.highlights import PickRequest, _ClipOut, _Response, pick_clips
from clipmachine.render import build_ass, group_words
from clipmachine.signals import heat_at, heatmap_peaks
from clipmachine.transcript import Word, fmt_ts, parse_json3, parse_ts, to_timed_text


def test_timestamps_roundtrip():
    assert parse_ts("01:05") == 65
    assert parse_ts("1:02:03") == 3723
    assert parse_ts("12.5") == 12.5
    assert fmt_ts(3723) == "1:02:03" and fmt_ts(65) == "01:05"


def test_parse_json3_auto_captions():
    data = {"events": [
        {"tStartMs": 1000, "dDurationMs": 3000, "segs": [{"utf8": "hello"}, {"utf8": " world", "tOffsetMs": 500}, {"utf8": " again", "tOffsetMs": 1200}]},
        {"tStartMs": 4000, "dDurationMs": 10, "segs": [{"utf8": "\n"}]},
        {"tStartMs": 5000, "dDurationMs": 2000, "segs": [{"utf8": "[Music]"}]},
        {"tStartMs": 7000, "dDurationMs": 2000, "segs": [{"utf8": "it&#39;s a whole line"}]},
    ]}
    words = parse_json3(data)
    assert [w.text for w in words] == ["hello", "world", "again", "it's", "a", "whole", "line"]
    assert words[0].start == 1.0 and words[1].start == 1.5 and words[2].end == 4.0
    assert all(a.end <= b.start + 1e-9 for a, b in zip(words, words[1:]))


def test_timed_text_has_markers():
    words = [Word(i * 1.0, i * 1.0 + 0.9, f"w{i}") for i in range(12)]
    text = to_timed_text(words, every=5)
    assert text.splitlines()[0].startswith("[00:00]") and "[00:06]" in text


def test_caption_grouping_and_ass():
    words = [Word(0, 0.3, "This"), Word(0.3, 0.6, "is"), Word(0.6, 0.9, "wild."), Word(2.0, 2.3, "Next")]
    groups = group_words(words)
    assert [len(g) for g in groups] == [3, 1]  # punctuation + gap both split
    ass = build_ass(words, 3.0, "Hook {text}", "blur", "DejaVu Sans", "00E5FF")
    assert "Style: Cap" in ass and "Hook (text)" in ass  # braces escaped
    assert ass.count("Dialogue: 0,") == 4  # one event per word


def test_rss_and_durations():
    xml = """<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/">
      <entry><yt:videoId>abcdefghijk</yt:videoId><yt:channelId>UC1</yt:channelId><title>Ep 1</title>
      <author><name>Pod</name></author><published>2026-12-10T10:00:00+00:00</published>
      <media:group><media:thumbnail url="https://i.ytimg.com/x.jpg"/></media:group></entry></feed>"""
    vids = parse_rss(xml)
    assert vids[0].video_id == "abcdefghijk" and vids[0].thumbnail.endswith("x.jpg")
    assert vids[0].url == "https://www.youtube.com/watch?v=abcdefghijk"
    assert iso_duration("PT1H2M3S") == 3723 and iso_duration("P1DT1S") == 86401
    assert parse_twitch_duration("3h2m10s") == 10930


def test_heatmap_helpers():
    hm = [{"start_time": i * 10.0, "end_time": i * 10.0 + 10, "value": v} for i, v in enumerate([0.1, 0.2, 1.0, 0.3, 0.9])]
    peaks = heatmap_peaks(hm, min_value=0.5)
    assert [p.start for p in peaks] == [20.0]  # 40s peak too close to the 20s one
    assert heat_at(hm, 22, 25) == 1.0


def test_pick_clips_snaps_dedupes_and_scores():
    words = [Word(i * 0.5, i * 0.5 + 0.4, f"w{i}") for i in range(400)]  # 200s of speech
    hm = [{"start_time": 30.0, "end_time": 40.0, "value": 1.0}]
    calls = []

    def fake_call(client, system, user):
        calls.append(user)
        return _Response(clips=[
            _ClipOut(start="00:30", end="00:55", title="A", hook="h", context_note="c", caption="cap", hashtags=["#x"], score=70, reason="r"),
            _ClipOut(start="00:31", end="00:56", title="A dup", hook="h", context_note="c", caption="cap", hashtags=[], score=60, reason="r"),
            _ClipOut(start="02:00", end="02:30", title="B", hook="h", context_note="c", caption="cap", hashtags=[], score=75, reason="r"),
            _ClipOut(start="02:40", end="02:41", title="too short", hook="h", context_note="c", caption="", hashtags=[], score=99, reason="r"),
        ])

    req = PickRequest(words=words, source_title="t", heatmap=hm, min_seconds=10, max_seconds=60)
    out = pick_clips(req, client=object(), call=fake_call)
    assert len(calls) == 1  # short source -> single window
    assert [c.title for c in out] == ["A", "B"]  # dup removed, too-short dropped, heatmap boost puts A first
    assert out[0].hashtags == ["x"]
    assert out[0].score == 85.0
    assert "<transcript>" in calls[0]


def test_is_local_paths():
    from clipmachine.pipeline import is_local

    for p in ("/home/me/a.mp4", "file:///x.mp4", r"C:\Users\Me\clip.ts", "D:/videos/a.mp4", r"\\nas\share\a.mp4"):
        assert is_local(p), p
    for u in ("https://www.youtube.com/watch?v=abc", "https://www.twitch.tv/videos/1", "kick.com/x"):
        assert not is_local(u), u


def test_dotenv_parsing():
    from clipmachine.config import parse_dotenv

    text = """# comment
ANTHROPIC_API_KEY=sk-ant-abc#123
YOUTUBE_API_KEY=            # Google Cloud -> API key
CM_LIVE_MAX_STREAMS=3        # streams at once
CM_CAPTION_FONT="Arial Black"
QUOTED='a # not a comment'
EMPTY=
"""
    env = parse_dotenv(text)
    assert env == {"ANTHROPIC_API_KEY": "sk-ant-abc#123", "CM_LIVE_MAX_STREAMS": "3",
                   "CM_CAPTION_FONT": "Arial Black", "QUOTED": "a # not a comment"}


def test_google_client_config_sources(tmp_path, monkeypatch):
    import dataclasses
    import json as _json

    from clipmachine import config as cfg
    from clipmachine.publish import youtube as yt

    # 1. .env values win
    monkeypatch.setattr(yt, "settings", dataclasses.replace(cfg.settings, google_client_id="id1", google_client_secret="sec1",
                                                            google_client_secrets=tmp_path / "missing.json"))
    c = yt.client_config()
    assert c["web"]["client_id"] == "id1" and c["web"]["redirect_uris"][0].endswith("/oauth/google/callback")
    # 2. a downloaded file with Google's long name (even with a doubled .json) is found in the app folder
    monkeypatch.setattr(yt, "settings", dataclasses.replace(cfg.settings, google_client_id="", google_client_secret="",
                                                            google_client_secrets=tmp_path / "missing.json"))
    monkeypatch.setattr(cfg, "ROOT", tmp_path)
    assert yt.client_config() is None
    (tmp_path / "client_secret_123-abc.apps.googleusercontent.com.json.json").write_text(
        _json.dumps({"web": {"client_id": "id2", "client_secret": "sec2"}}), encoding="utf-8")
    assert yt.client_config()["web"]["client_id"] == "id2"


def test_caption_track_ranking_skips_translated():
    from clipmachine.ingest import rank_caption_tracks

    info = {
        "subtitles": {},
        "automatic_captions": {
            "en": [{"ext": "json3", "url": "https://yt/timedtext?v=1&tlang=en"}],  # machine-translated: skipped
            "en-orig": [{"ext": "json3", "url": "https://yt/timedtext?v=1&kind=asr"}],
            "de": [{"ext": "json3", "url": "https://yt/timedtext?v=1&tlang=de"}],
        },
    }
    assert [label for label, _ in rank_caption_tracks(info)] == ["automatic_captions:en-orig"]
    info["subtitles"] = {"en-US": [{"ext": "json3", "url": "https://yt/timedtext?v=1&name=manual"}]}
    assert [label for label, _ in rank_caption_tracks(info)][0] == "subtitles:en-US"


def test_platform_transcript_survives_429(monkeypatch):
    import json as _json

    from clipmachine import ingest

    monkeypatch.setattr(ingest.time, "sleep", lambda s: None)
    info = ingest.MediaInfo(url="u", title="t", channel="c", duration=60, thumbnail="", is_live=False, platform="youtube",
                            heatmap=[], chapters=[], raw={}, caption_tracks=[
                                ("subtitles:en", [{"ext": "json3", "url": "A"}]),
                                ("automatic_captions:en-orig", [{"ext": "json3", "url": "B"}])])
    calls = []

    def fetch(url):
        calls.append(url)
        if url == "A":
            raise Exception("HTTP Error 429: Too Many Requests")
        return _json.dumps({"events": [{"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "hello"}]}]})

    words = ingest.platform_transcript(info, fetch=fetch)
    assert [w.text for w in words] == ["hello"] and calls == ["A", "A", "B"]  # one retry on 429, then next track

    def always_429(url):
        raise Exception("HTTP Error 429: Too Many Requests")

    assert ingest.platform_transcript(info, fetch=always_429) == []  # never raises -> audio fallback


def test_friendly_errors():
    from clipmachine.worker import friendly_error

    assert "rate-limiting" in friendly_error("HTTPError: HTTP Error 429: Too Many Requests")
    assert "COOKIES_FROM_BROWSER" in friendly_error("ERROR: Sign in to confirm you're not a bot")
    assert friendly_error("something else") == "something else"
