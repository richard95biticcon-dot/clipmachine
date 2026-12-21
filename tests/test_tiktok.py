"""TikTok: sign-in (desktop PKCE), inbox drafts, direct posts, chunked upload, status + views, token refresh.

A fake TikTok API built from the Content Posting API docs stands in for open.tiktokapis.com.
"""
import dataclasses
import hashlib
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import notify, pipeline, stats
from clipmachine.db import Account, Clip, Niche, Post, Source, session
from clipmachine.publish import check, tiktok
from clipmachine.web.app import app

MB = 1024 * 1024


class Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.ok = data, status, 200 <= status < 300
        self.text = json.dumps(data)
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._data


def ok(data):
    return Resp({"data": data, "error": {"code": "ok", "message": "", "log_id": "x"}})


def err(code, status=403):
    return Resp({"data": {}, "error": {"code": code, "message": code, "log_id": "x"}}, status)


class FakeTikTok:
    def __init__(self):
        self.tokens = {}
        self.uploads = {}  # upload_url -> {"size", "received", "publish_id"}
        self.status = {}  # publish_id -> list of statuses to return in order
        self.calls = []
        self.init_error = None
        self.options = ["PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY"]
        self.n = 0

    def post(self, url, data=None, json=None, headers=None, timeout=None, params=None):
        self._only_tiktok(url)
        path = urlparse(url).path
        self.calls.append(("POST", path, data or json))
        if path == "/v2/oauth/token/":
            assert headers["Content-Type"] == "application/x-www-form-urlencoded"
            if data["grant_type"] == "authorization_code":
                assert data["code"] == "good-code" and data["code_verifier"] and data["redirect_uri"].endswith("/oauth/tiktok/callback")
            elif data["grant_type"] == "refresh_token":
                assert data["refresh_token"] == "rft"
            self.n += 1
            tok = f"act.{self.n}"
            self.tokens[tok] = True
            return Resp({"access_token": tok, "expires_in": 86400, "open_id": "openid-1", "refresh_token": "rft",
                         "refresh_expires_in": 31536000, "scope": "user.info.basic,video.upload", "token_type": "Bearer"})
        self._auth(headers)
        if path in ("/v2/post/publish/inbox/video/init/", "/v2/post/publish/video/init/"):
            if self.init_error:
                return err(self.init_error)
            si = json["source_info"]
            assert si["source"] == "FILE_UPLOAD"
            assert si["total_chunk_count"] == max(1, si["video_size"] // si["chunk_size"])
            assert si["total_chunk_count"] == 1 or 5 * MB <= si["chunk_size"] <= 64 * MB
            direct = path == "/v2/post/publish/video/init/"
            if direct:
                assert json["post_info"]["privacy_level"] in self.options
            pid = f"v_{'pub' if direct else 'inbox'}_file~v2.{len(self.uploads) + 1}"
            up = f"https://open-upload.tiktokapis.com/video/?upload_id={len(self.uploads) + 1}"
            self.uploads[up] = {"size": si["video_size"], "chunk": si["chunk_size"], "received": 0, "publish_id": pid,
                                "post_info": json.get("post_info")}
            self.status.setdefault(pid, ["PROCESSING_UPLOAD", "PUBLISH_COMPLETE" if direct else "SEND_TO_USER_INBOX"])
            return ok({"publish_id": pid, "upload_url": up})
        if path == "/v2/post/publish/status/fetch/":
            seq = self.status[json["publish_id"]]
            st = seq.pop(0) if len(seq) > 1 else seq[0]
            data = {"status": st}
            if isinstance(st, dict):
                data = st
            return ok(data)
        if path == "/v2/post/publish/creator_info/query/":
            return ok({"creator_username": "bizclips", "privacy_level_options": self.options, "max_video_post_duration_sec": 600})
        if path == "/v2/video/query/":
            assert params["fields"] == "id,view_count,like_count"
            return ok({"videos": [{"id": json["filters"]["video_ids"][0], "view_count": 12345, "like_count": 678}]})
        raise AssertionError(path)

    def get(self, url, headers=None, timeout=None, params=None):
        self._only_tiktok(url)
        path = urlparse(url).path
        self._auth(headers)
        if path == "/v2/user/info/":
            return ok({"user": {"open_id": "openid-1", "display_name": "Biz Clips", "username": "bizclips",
                                "avatar_url": "https://p16.tiktokcdn.com/a.jpg"}})
        raise AssertionError(path)

    def put(self, url, data=None, headers=None, timeout=None):
        up = self.uploads[url]
        first, rest = headers["Content-Range"].removeprefix("bytes ").split("-")
        last, total = rest.split("/")
        assert int(first) == up["received"], "chunks must arrive in order"
        assert int(total) == up["size"] and int(headers["Content-Length"]) == len(data) == int(last) - int(first) + 1
        up["received"] = int(last) + 1
        return Resp({}, 201 if up["received"] == up["size"] else 206)

    @staticmethod
    def _only_tiktok(url):
        import requests

        if "tiktokapis.com" not in url:  # other platforms are "offline" in these tests
            raise requests.ConnectionError(f"offline in tests: {url}")

    def _auth(self, headers):
        tok = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        assert tok in self.tokens, "unknown or missing access token"


@pytest.fixture
def fake(monkeypatch):
    f = FakeTikTok()
    monkeypatch.setattr(tiktok.requests, "post", f.post)
    monkeypatch.setattr(tiktok.requests, "get", f.get)
    monkeypatch.setattr(tiktok.requests, "put", f.put)
    monkeypatch.setattr(tiktok.time, "sleep", lambda s: None)
    monkeypatch.setattr(tiktok, "settings", dataclasses.replace(tiktok.settings, tiktok_client_key="ck", tiktok_client_secret="cs",
                                                                 tiktok_mode="inbox"))
    return f


def _connect(fake):
    with session() as s:
        n = Niche(name="TT")
        s.add(n); s.commit(); s.refresh(n)
    with TestClient(app) as client:
        r = client.get(f"/connections/tiktok?niche_id={n.id}", follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert q["client_key"] == ["ck"] and q["code_challenge_method"] == ["S256"]
        assert "video.upload" in q["scope"][0]
        assert ("video.publish" in q["scope"][0]) == (tiktok.mode() == "direct")  # direct scope only when needed
        assert q["redirect_uri"][0].startswith("http://localhost") and q["redirect_uri"][0].endswith("/oauth/tiktok/callback")
        verifier = tiktok._pending[q["state"][0]][0]
        assert q["code_challenge"] == [hashlib.sha256(verifier.encode()).hexdigest()]  # TikTok desktop: hex SHA-256
        r = client.get(f"/oauth/tiktok/callback?code=good-code&state={q['state'][0]}", follow_redirects=False)
        assert "connected=@bizclips" in r.headers["location"]
        assert "expired" in client.get(f"/oauth/tiktok/callback?code=good-code&state={q['state'][0]}",
                                       follow_redirects=False).headers["location"]  # a state works once
    with session() as s:
        a = s.exec(select(Account).where(Account.publisher == "tiktok_api")).one()
    return n, a


def _clip(n, sample_video):
    with session() as s:
        src = Source(niche_id=n.id, url=str(sample_video), meta_json='{"rights": "own"}')
        s.add(src); s.commit(); s.refresh(src)
        c = Clip(source_id=src.id, start=1, end=6, title="He lost it all", caption_text="Wild story", hashtags="money",
                 status="rendered", render_path=str(sample_video))
        s.add(c); s.commit(); s.refresh(c)
    return c


def test_connect_draft_post_then_live_with_views(fake, sample_video, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda text, wait=False: sent.append(text))
    n, a = _connect(fake)
    assert a.handle == "@bizclips" and a.external_id == "openid-1" and a.token_file and a.avatar
    assert check.test_account(a) == (True, "TikTok OK: @bizclips. Clips arrive in your TikTok inbox as drafts: tap the notification and Post.")
    clip = _clip(n, sample_video)
    with session() as s:
        p = Post(clip_id=clip.id, account_id=a.id)
        s.add(p); s.commit(); s.refresh(p)
    assert pipeline.publish_post(p.id) == "inbox"
    with session() as s:
        p = s.get(Post, p.id)
    assert p.status == "inbox" and p.external_id.startswith("v_inbox_file") and "He lost it all" in p.caption and "#money" in p.caption
    assert "paste this caption" in sent[-1] and "He lost it all" in sent[-1]
    assert pipeline.publish_post(p.id) == "inbox"  # never uploaded twice
    with TestClient(app) as client:
        page = client.get("/posts").text
        assert "In your TikTok inbox" in page and "Copy caption" in page
    # you post the draft in the TikTok app; the next view refresh notices, links it and reads views
    fake.status[p.external_id] = [{"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [7300000000000000001]}]
    stats.refresh_all()
    with session() as s:
        p = s.get(Post, p.id)
    assert p.status == "posted" and p.external_url == "https://www.tiktok.com/@bizclips/video/7300000000000000001"
    assert p.views == 12345 and p.likes == 678


def test_tokens_refresh_and_friendly_errors(fake, sample_video):
    n, a = _connect(fake)
    tok = json.loads(open(a.token_file).read())
    tok["expires_at"] = time.time() - 10
    open(a.token_file, "w").write(json.dumps(tok))
    first = tok["access_token"]
    assert tiktok.access_token(a) != first  # refreshed with the refresh token
    assert json.loads(open(a.token_file).read())["expires_at"] > time.time()
    clip = _clip(n, sample_video)
    fake.init_error = "spam_risk_too_many_pending_share"
    with session() as s:
        p = Post(clip_id=clip.id, account_id=a.id)
        s.add(p); s.commit(); s.refresh(p)
    with pytest.raises(Exception, match="5 unposted drafts"):
        pipeline.publish_post(p.id)


def test_direct_mode_privacy_and_post(fake, sample_video, monkeypatch):
    monkeypatch.setattr(tiktok, "settings", dataclasses.replace(tiktok.settings, tiktok_mode="direct",
                                                                 tiktok_privacy="PUBLIC_TO_EVERYONE"))
    n, a = _connect(fake)
    clip = _clip(n, sample_video)
    fake.options = ["FOLLOWER_OF_CREATOR", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY"]  # a private account
    ok_, msg = check.test_account(a)
    assert ok_ and "can't post publicly" in msg
    with session() as s:
        p = Post(clip_id=clip.id, account_id=a.id)
        s.add(p); s.commit(); s.refresh(p)
    with pytest.raises(Exception, match="use inbox mode"):  # refused before anything is uploaded
        pipeline.publish_post(p.id)
    fake.options = ["PUBLIC_TO_EVERYONE", "SELF_ONLY"]
    with session() as s:
        p2 = Post(clip_id=clip.id, account_id=a.id)
        s.add(p2); s.commit(); s.refresh(p2)
    pid_next = f"v_pub_file~v2.{len(fake.uploads) + 1}"
    fake.status[pid_next] = ["PROCESSING_UPLOAD", {"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [7300000000000000002]}]
    assert pipeline.publish_post(p2.id) == "posted"
    with session() as s:
        p2 = s.get(Post, p2.id)
    assert p2.external_url.endswith("/video/7300000000000000002")
    sent = next(u for u in fake.uploads.values() if u["publish_id"] == pid_next)["post_info"]
    assert sent["privacy_level"] == "PUBLIC_TO_EVERYONE" and "He lost it all" in sent["title"]


def test_chunked_upload_of_big_files(fake, tmp_path):
    assert tiktok.chunk_plan(4 * MB) == (4 * MB, 1)
    assert tiktok.chunk_plan(60 * MB) == (60 * MB, 1)
    assert tiktok.chunk_plan(100 * MB) == (32 * MB, 3)  # last chunk carries the remainder (36 MB < 128 MB)
    big = tmp_path / "big.mp4"
    with big.open("wb") as f:
        f.truncate(100 * MB + 123)
    fake.tokens["act.t"] = True
    pid, url = tiktok.init_upload("act.t", big)
    tiktok.upload_file(url, big)
    assert fake.uploads[url]["received"] == 100 * MB + 123
