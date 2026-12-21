"""TikTok: sign-in (desktop PKCE), inbox drafts, direct posts, chunked upload, status + views, token refresh.

A fake TikTok API built from the Content Posting API docs stands in for open.tiktokapis.com.
"""
import dataclasses
import hashlib
from datetime import datetime, timedelta, timezone
import json
import time
from urllib.parse import parse_qs, unquote, urlparse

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
        self.open_id = f"openid-{id(self)}"  # a fresh TikTok account per test
        self.scope = "user.info.basic,user.info.profile,video.list,video.upload,video.publish"
        self.app_scopes = set(self.scope.split(","))  # what the developer app was approved for
        self.status_errors = []  # HTTP codes to return from status/fetch before answering normally
        self.put_plan = []  # per PUT: "ok" | "conn" (network error) | 503 | "lost-reply" (received, but answer lost)
        self.video_query_sizes = []

    def post(self, url, data=None, json=None, headers=None, timeout=None, params=None):
        self._only_tiktok(url)
        path = urlparse(url).path
        self.calls.append(("POST", path, data or json))
        if path == "/v2/oauth/token/":
            assert headers["Content-Type"] == "application/x-www-form-urlencoded"
            if data["grant_type"] == "authorization_code":
                assert data["code"] == "good-code" and data["code_verifier"] and data["redirect_uri"].endswith("/oauth/tiktok/callback")
            elif data["grant_type"] == "refresh_token":
                assert data["refresh_token"] in ("rft", "revoked")
            assert data["client_key"] == "ck" and data["client_secret"] == "cs"
            if data["grant_type"] == "refresh_token" and data["refresh_token"] == "revoked":
                return Resp({"error": "invalid_grant", "error_description": "Refresh token is invalid or expired."}, 400)
            self.n += 1
            tok = f"act.{id(self)}.{self.n}"
            self.tokens[tok] = True
            return Resp({"access_token": tok, "expires_in": 86400, "open_id": self.open_id, "refresh_token": "rft",
                         "refresh_expires_in": 31536000, "scope": self.scope, "token_type": "Bearer"})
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
                pi = json["post_info"]
                assert pi["privacy_level"] in self.options and pi["brand_content_toggle"] is False
                assert len(pi["title"].encode("utf-16-le")) // 2 <= 2200
            assert headers["Content-Type"].startswith("application/json")
            pid = f"v_{'pub' if direct else 'inbox'}_file~v2.{len(self.uploads) + 1}"
            up = f"https://open-upload.tiktokapis.com/video/?upload_id={len(self.uploads) + 1}"
            self.uploads[up] = {"size": si["video_size"], "chunk": si["chunk_size"], "received": 0, "publish_id": pid,
                                "post_info": json.get("post_info")}
            self.status.setdefault(pid, ["PROCESSING_UPLOAD", "PUBLISH_COMPLETE" if direct else "SEND_TO_USER_INBOX"])
            return ok({"publish_id": pid, "upload_url": up})
        if path == "/v2/post/publish/status/fetch/":
            if self.status_errors:
                code = self.status_errors.pop(0)
                return err("internal_error" if code >= 500 else "rate_limit_exceeded", code)
            seq = self.status[json["publish_id"]]
            st = seq.pop(0) if len(seq) > 1 else seq[0]
            data = {"status": st}
            if isinstance(st, dict):
                data = st
            return ok(data)
        if path == "/v2/post/publish/creator_info/query/":
            return ok({"creator_username": "bizclips", "privacy_level_options": self.options, "max_video_post_duration_sec": 600})
        if path == "/v2/video/query/":
            if "video.list" not in self.scope:
                return err("scope_not_authorized", 401)
            assert set(params["fields"].split(",")) >= {"id", "view_count", "like_count"}
            ids = json["filters"]["video_ids"]
            assert len(ids) <= 20
            self.video_query_sizes.append(len(ids))
            return ok({"videos": [{"id": int(i), "view_count": 12345, "like_count": 678,
                                   "share_url": f"https://www.tiktok.com/@bizclips/video/{i}"} for i in ids]})
        raise AssertionError(path)

    def get(self, url, headers=None, timeout=None, params=None):
        self._only_tiktok(url)
        path = urlparse(url).path
        self._auth(headers)
        if path == "/v2/user/info/":
            if "username" in params["fields"] and "user.info.profile" not in self.scope:
                return err("scope_not_authorized", 401)
            user = {"open_id": self.open_id, "display_name": "Biz Clips", "avatar_url": "https://p16.tiktokcdn.com/a.jpg"}
            if "username" in params["fields"]:
                user["username"] = "bizclips"
            return ok({"user": user})
        raise AssertionError(path)

    def put(self, url, data=None, headers=None, timeout=None):
        import requests

        plan = self.put_plan.pop(0) if self.put_plan else "ok"
        if plan == "conn":
            raise requests.ConnectionError("connection reset")
        if plan == 503:
            return Resp({}, 503)
        up = self.uploads[url]
        first_b = int(headers["Content-Range"].removeprefix("bytes ").split("-")[0])
        if first_b < up["received"]:  # a chunk TikTok already has
            r = Resp({}, 416)
            r.headers = {"Content-Range": f"bytes 0-{up['received'] - 1}/{up['size']}"}
            return r
        if plan == "lost-reply":
            self._put_store(up, headers, data)
            raise requests.ConnectionError("reply lost")
        return self._put_store(up, headers, data)

    def _put_store(self, up, headers, data):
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
        assert "connected=@bizclips" in unquote(r.headers["location"])
        assert "expired" in client.get(f"/oauth/tiktok/callback?code=good-code&state={q['state'][0]}",
                                       follow_redirects=False).headers["location"]  # a state works once
    with session() as s:
        a = s.exec(select(Account).where(Account.publisher == "tiktok_api", Account.external_id == fake.open_id)).one()
        a.daily_cap = 10
        s.add(a); s.commit(); s.refresh(a)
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
    assert a.handle == "@bizclips" and a.external_id == fake.open_id and a.token_file and a.avatar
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
    assert pipeline.publish_post(p.id) == "deferred"  # TikTok said "not now": waits for tomorrow, doesn't fail
    with session() as s:
        p = s.get(Post, p.id)
    assert p.status == "queued" and "5 unposted drafts" in p.error and p.scheduled_at.date() > datetime.now(timezone.utc).date() - timedelta(days=1)


def test_direct_mode_privacy_and_post(fake, sample_video, monkeypatch):
    monkeypatch.setattr(tiktok, "settings", dataclasses.replace(tiktok.settings, tiktok_mode="direct",
                                                                 tiktok_privacy="PUBLIC_TO_EVERYONE"))
    n, a = _connect(fake)
    clip = _clip(n, sample_video)
    fake.options = ["FOLLOWER_OF_CREATOR", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY"]  # a private account
    ok_, msg = check.test_account(a)
    assert not ok_ and "can't post with privacy PUBLIC_TO_EVERYONE" in msg  # the Test button warns before posting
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


# --- after the review: failures never duplicate, "not now" waits, limits respected --------------------------------------


def _post(clip, a):
    with session() as s:
        p = Post(clip_id=clip.id, account_id=a.id)
        s.add(p); s.commit(); s.refresh(p)
    return p


def test_status_outage_after_upload_never_duplicates(fake, sample_video):
    n, a = _connect(fake)
    clip = _clip(n, sample_video)
    p = _post(clip, a)
    fake.status_errors = [503] * 100  # TikTok's status endpoint is down for the whole wait
    assert pipeline.publish_post(p.id) == "inbox"  # the file got there: not a failure
    with session() as s:
        row = s.get(Post, p.id)
    assert row.external_id.startswith("v_inbox_file") and len(fake.uploads) == 1
    # even if something marked it failed and you click Retry, TikTok is asked first: no second upload
    fake.status_errors = []
    with session() as s:
        row = s.get(Post, p.id)
        row.status = "queued"
        s.add(row); s.commit()
    assert pipeline.publish_post(p.id) == "inbox" and len(fake.uploads) == 1


def test_broken_upload_then_retry_uploads_again(fake, sample_video):
    n, a = _connect(fake)
    clip = _clip(n, sample_video)
    p = _post(clip, a)
    fake.put_plan = ["conn"] * 4
    with pytest.raises(Exception, match="kept failing"):
        pipeline.publish_post(p.id)
    with session() as s:
        row = s.get(Post, p.id)
    pid = row.external_id
    assert pid  # remembered, so a Retry can check it
    fake.status[pid] = [{"status": "FAILED", "fail_reason": "file_format_check_failed"}]
    with session() as s:
        row.status = "queued"
        s.add(row); s.commit()
    assert pipeline.publish_post(p.id) == "inbox" and len(fake.uploads) == 2  # the first never arrived: upload again


def test_not_now_answers_go_back_in_the_queue(fake, sample_video):
    from clipmachine.db import Job

    n, a = _connect(fake)
    clip = _clip(n, sample_video)
    p = _post(clip, a)
    fake.init_error = "rate_limit_exceeded"
    assert pipeline.publish_post(p.id) == "deferred"
    with session() as s:
        row = s.get(Post, p.id)
        jobs = s.exec(select(Job).where(Job.kind == "publish_post", Job.ref_id == p.id, Job.status == "pending")).all()
    soon = row.scheduled_at.replace(tzinfo=timezone.utc) if row.scheduled_at.tzinfo is None else row.scheduled_at
    assert row.status == "queued" and timedelta(seconds=60) < soon - datetime.now(timezone.utc) < timedelta(minutes=5)
    assert len(jobs) == 1 and not fake.uploads


def test_five_waiting_drafts_means_wait(fake, sample_video):
    n, a = _connect(fake)
    clip = _clip(n, sample_video)
    waiting = []
    for i in range(5):
        p = _post(clip, a)
        assert pipeline.publish_post(p.id) == "inbox"
        waiting.append(p)
    before = len(fake.uploads)
    sixth = _post(clip, a)
    assert pipeline.publish_post(sixth.id) == "deferred" and len(fake.uploads) == before  # never asks TikTok to go over
    with session() as s:
        first = s.get(Post, waiting[0].id)
    fake.status[first.external_id] = ["PUBLISH_COMPLETE"]  # you posted one in the TikTok app
    seventh = _post(clip, a)
    assert pipeline.publish_post(seventh.id) == "inbox"
    with session() as s:
        assert s.get(Post, waiting[0].id).status == "posted"


def test_late_failure_is_reported_and_views_are_batched(fake, sample_video, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda text, wait=False: sent.append(text))
    n, a = _connect(fake)
    clip = _clip(n, sample_video)
    p = _post(clip, a)
    pipeline.publish_post(p.id)
    with session() as s:
        pid = s.get(Post, p.id).external_id
    fake.status[pid] = [{"status": "FAILED", "fail_reason": "spam_risk_text"}]
    with session() as s:
        for i in range(25):
            s.add(Post(clip_id=clip.id, account_id=a.id, status="posted", external_id=f"v_pub_file~v2.x{i}",
                       external_url=f"https://www.tiktok.com/@bizclips/video/73{i:017d}", posted_at=datetime.now(timezone.utc)))
        s.commit()
    stats.refresh_all()
    with session() as s:
        row = s.get(Post, p.id)
    assert row.status == "failed" and "spam_risk_text" in row.error and any("rejected" in m for m in sent)
    assert fake.video_query_sizes == [20, 5]  # 20 videos per request


def test_chunks_resume_and_retry(fake, tmp_path):
    big = tmp_path / "big.mp4"
    with big.open("wb") as f:
        f.truncate(100 * MB)
    fake.tokens["act.t"] = True
    pid, url = tiktok.init_upload("act.t", big)
    fake.put_plan = ["ok", "lost-reply", "ok", 503, "conn", "ok"]  # chunk 2 arrives but the answer is lost, etc.
    tiktok.upload_file(url, big)
    assert fake.uploads[url]["received"] == 100 * MB
    assert tiktok.chunk_plan(64_000_000) == (64_000_000, 1)
    assert tiktok.chunk_plan(64_000_001) == (tiktok.CHUNK, 1)  # one chunk of up to 128 MB is the last one


def test_caption_counts_like_tiktok():
    text = tiktok.caption("😀" * 1500, "", [])
    assert len(text.encode("utf-16-le")) // 2 <= 2200 and text == "😀" * 1100


def test_login_without_optional_permissions(fake, monkeypatch):
    with session() as s:
        n = Niche(name="TT2")
        s.add(n); s.commit(); s.refresh(n)
    with TestClient(app) as client:
        r = client.get(f"/connections/tiktok?niche_id={n.id}", follow_redirects=False)
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        # the app wasn't approved for an optional permission: TikTok refuses, we ask again without them
        r = client.get(f"/oauth/tiktok/callback?error=invalid_scope&error_description=scope+not+approved&state={state}",
                       follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert "video.list" not in q["scope"][0] and "user.info.profile" not in q["scope"][0] and "video.upload" in q["scope"][0]
        fake.scope = "user.info.basic,video.upload"
        r = client.get(f"/oauth/tiktok/callback?code=good-code&state={q['state'][0]}", follow_redirects=False)
        assert "connected=Biz Clips" in unquote(r.headers["location"])
    with session() as s:
        a = s.exec(select(Account).where(Account.publisher == "tiktok_api", Account.external_id == fake.open_id)).one()
    ok_, msg = check.test_account(a)
    assert ok_ and "Views can't be tracked" in msg
    fake.scope = "user.info.basic"  # someone unticked uploads
    with TestClient(app) as client:
        r = client.get(f"/connections/tiktok?niche_id={n.id}", follow_redirects=False)
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        r = client.get(f"/oauth/tiktok/callback?code=good-code&state={state}", follow_redirects=False)
        assert "err=" in r.headers["location"] and "video.upload" in unquote(r.headers["location"])


def test_revoked_login_says_reconnect(fake):
    n, a = _connect(fake)
    tok = json.loads(open(a.token_file).read())
    tok.update(expires_at=time.time() - 10, refresh_token="revoked")
    open(a.token_file, "w").write(json.dumps(tok))
    with pytest.raises(tiktok.TikTokError, match="reconnect it on the Connections page"):
        tiktok.access_token(a)
