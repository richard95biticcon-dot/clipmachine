"""TikTok publishing with your own TikTok developer app (Content Posting API).

Two modes (CM_TIKTOK_MODE):
- inbox (default): the clip is uploaded to the TikTok account's inbox as a draft. TikTok notifies you; tap the
  notification, then Post (public). Works without TikTok's audit. TikTok allows at most 5 pending drafts per account per
  24 hours, so post them as they come in.
- direct: posted straight to the profile. Until TikTok audits your app, TikTok forces these posts to be private
  (SELF_ONLY) and only to private accounts. After the audit, set CM_TIKTOK_PRIVACY=PUBLIC_TO_EVERYONE.

Sign-in is TikTok Login Kit for Desktop (PKCE, http://localhost redirect). Tokens live in data/tokens (never served):
access tokens last a day and are refreshed automatically; the refresh token lasts a year.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any

import requests

from ..config import settings
from ..db import Account, Clip, Post
from . import PublishResult

log = logging.getLogger(__name__)
AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com/v2"
MB = 1024 * 1024
CHUNK = 32 * MB  # 5-64 MB per chunk, the last one may be bigger (up to 128 MB)


class TikTokError(RuntimeError):
    def __init__(self, msg: str, code: str = ""):
        super().__init__(msg)
        self.code = code


FRIENDLY = {
    "spam_risk_too_many_pending_share": "TikTok allows 5 unposted drafts per 24 h: open TikTok, post (or delete) the "
                                        "drafts in your inbox, then Retry.",
    "spam_risk_too_many_posts": "TikTok's daily posting limit for this account is reached: it will go out tomorrow.",
    "spam_risk_user_banned_from_posting": "TikTok has banned this account from posting.",
    "unaudited_client_can_only_post_to_private_accounts": "Your TikTok app isn't audited yet, so direct posts only work "
                                                          "on a private account. Use inbox mode (CM_TIKTOK_MODE=inbox) "
                                                          "or make the account private.",
    "privacy_level_option_mismatch": "This account can't post with the chosen privacy (CM_TIKTOK_PRIVACY).",
    "scope_not_authorized": "The TikTok login is missing a permission: on the Connections page, reconnect TikTok and "
                            "allow everything it asks for.",
    "access_token_invalid": "The TikTok login expired: reconnect TikTok on the Connections page.",
    "rate_limit_exceeded": "TikTok rate limit (6 uploads a minute): it will retry.",
}


def configured() -> bool:
    return bool(settings.tiktok_client_key and settings.tiktok_client_secret)


def mode() -> str:
    return "direct" if settings.tiktok_mode.lower() == "direct" else "inbox"


def redirect_uri() -> str:
    return settings.base_url.rstrip("/") + "/oauth/tiktok/callback"


def scopes() -> str:
    s = ["user.info.basic", "user.info.profile", "video.list", "video.upload"]
    if mode() == "direct":
        s.append("video.publish")
    return ",".join(s)


def _check(r: requests.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        data = {}
    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    code = err.get("code", "") if err else ("" if r.ok else str(data.get("error") or r.status_code))
    if r.ok and code in ("", "ok"):
        return data
    msg = FRIENDLY.get(code) or err.get("message") or data.get("error_description") or r.text[:300]
    raise TikTokError(f"TikTok: {msg} ({code or r.status_code})", code)


# --- Login ---------------------------------------------------------------------------------------

_pending: dict[str, tuple[str, int, float]] = {}  # state -> (code_verifier, niche_id, created)


def login_url(niche_id: int) -> str:
    if not configured():
        raise TikTokError("Add your TikTok app's Client key and Client secret in Settings first.")
    verifier = secrets.token_urlsafe(48)[:64]
    state = secrets.token_urlsafe(16)
    _pending[state] = (verifier, niche_id, time.time())
    for k in [k for k, v in _pending.items() if time.time() - v[2] > 3600]:
        _pending.pop(k, None)
    challenge = hashlib.sha256(verifier.encode()).hexdigest()  # TikTok desktop PKCE: hex SHA-256
    from urllib.parse import urlencode

    return AUTH_URL + "?" + urlencode({
        "client_key": settings.tiktok_client_key, "scope": scopes(), "response_type": "code",
        "redirect_uri": redirect_uri(), "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })


def _token_request(**data: str) -> dict:
    data.update(client_key=settings.tiktok_client_key, client_secret=settings.tiktok_client_secret)
    r = requests.post(f"{API}/oauth/token/", data=data, timeout=30,
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    tok = _check(r)
    if "access_token" not in tok:
        raise TikTokError(f"TikTok login failed: {tok.get('error_description') or tok}")
    tok["expires_at"] = time.time() + int(tok.get("expires_in", 86400))
    tok["refresh_expires_at"] = time.time() + int(tok.get("refresh_expires_in", 31536000))
    return tok


def finish_login(code: str, state: str) -> tuple[Account, bool]:
    """Exchange the code, read the profile, create/update the Account. Returns (account, created)."""
    from sqlmodel import select

    from ..db import session

    if state not in _pending:
        raise TikTokError("This TikTok sign-in link expired: click Connect TikTok again.")
    verifier, niche_id, _ = _pending.pop(state)
    tok = _token_request(code=code, grant_type="authorization_code", redirect_uri=redirect_uri(), code_verifier=verifier)
    info = user_info(tok["access_token"])
    open_id = tok.get("open_id") or info.get("open_id", "")
    username = info.get("username") or ""
    handle = f"@{username}" if username else (info.get("display_name") or "TikTok")
    path = settings.tokens_dir / f"tiktok_{open_id or secrets.token_hex(4)}.json"
    settings.tokens_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tok), encoding="utf-8")
    with session() as s:
        a = s.exec(select(Account).where(Account.platform == "tiktok", Account.external_id == open_id)).first() if open_id else None
        created = a is None
        if a is None:
            a = Account(niche_id=niche_id, platform="tiktok", handle=handle, daily_cap=3)
        a.publisher, a.token_file, a.external_id, a.active = "tiktok_api", str(path), open_id, True
        a.handle, a.avatar = handle, info.get("avatar_url", "") or a.avatar
        s.add(a)
        s.commit()
        s.refresh(a)
    return a, created


def _load(account: Account) -> dict:
    if not account.token_file or not Path(account.token_file).exists():
        raise TikTokError(f"TikTok {account.handle} isn't connected: click Connect TikTok on the Connections page.")
    return json.loads(Path(account.token_file).read_text(encoding="utf-8"))


def access_token(account: Account) -> str:
    """A valid access token, refreshed when it is (nearly) expired."""
    tok = _load(account)
    if tok.get("expires_at", 0) - time.time() > 300:
        return tok["access_token"]
    if tok.get("refresh_expires_at", 0) < time.time():
        raise TikTokError(f"The TikTok login for {account.handle} expired (after a year): reconnect it on the Connections page.")
    new = _token_request(grant_type="refresh_token", refresh_token=tok["refresh_token"])
    Path(account.token_file).write_text(json.dumps({**tok, **new}), encoding="utf-8")
    return new["access_token"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}


def user_info(token: str) -> dict:
    r = requests.get(f"{API}/user/info/", headers=_auth(token), timeout=30,
                     params={"fields": "open_id,avatar_url,display_name,username"})
    return _check(r).get("data", {}).get("user", {})


def creator_info(token: str) -> dict:
    r = requests.post(f"{API}/post/publish/creator_info/query/", headers=_auth(token), timeout=30)
    return _check(r).get("data", {})


# --- Upload ---------------------------------------------------------------------------------------


def chunk_plan(size: int) -> tuple[int, int]:
    """(chunk_size, total_chunk_count) by TikTok's rules: <= 64 MB goes in one piece; bigger files in CHUNK pieces,
    the remainder joining the last one."""
    if size <= 64 * MB:
        return size, 1
    return CHUNK, size // CHUNK


def upload_file(upload_url: str, path: Path) -> None:
    size = path.stat().st_size
    chunk_size, count = chunk_plan(size)
    with path.open("rb") as f:
        for i in range(count):
            first = i * chunk_size
            last = size - 1 if i == count - 1 else first + chunk_size - 1
            f.seek(first)
            body = f.read(last - first + 1)
            for attempt in range(3):
                r = requests.put(upload_url, data=body, timeout=600, headers={
                    "Content-Type": "video/mp4", "Content-Length": str(len(body)),
                    "Content-Range": f"bytes {first}-{last}/{size}"})
                if r.status_code in (200, 201, 206):
                    break
                if r.status_code < 500 or attempt == 2:
                    raise TikTokError(f"TikTok upload failed (HTTP {r.status_code}): {r.text[:200]}")
                time.sleep(3 * (attempt + 1))


def init_upload(token: str, path: Path, post_info: dict | None = None) -> tuple[str, str]:
    size = path.stat().st_size
    chunk_size, count = chunk_plan(size)
    body: dict[str, Any] = {"source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk_size,
                                            "total_chunk_count": count}}
    if post_info is None:
        url = f"{API}/post/publish/inbox/video/init/"
    else:
        url = f"{API}/post/publish/video/init/"
        body["post_info"] = post_info
    data = _check(requests.post(url, headers=_auth(token), json=body, timeout=60)).get("data", {})
    return data["publish_id"], data["upload_url"]


def fetch_status(token: str, publish_id: str) -> dict:
    r = requests.post(f"{API}/post/publish/status/fetch/", headers=_auth(token), json={"publish_id": publish_id}, timeout=30)
    return _check(r).get("data", {})


def wait_status(token: str, publish_id: str, want: tuple[str, ...], timeout: float = 180, every: float = 5) -> dict:
    """Poll until TikTok reaches one of `want` (or FAILED). Returns the last status (may still be processing)."""
    end = time.time() + timeout
    st: dict = {}
    while True:
        st = fetch_status(token, publish_id)
        if st.get("status") == "FAILED":
            raise TikTokError(f"TikTok rejected the video: {st.get('fail_reason', 'unknown reason')}",
                              st.get("fail_reason", ""))
        if st.get("status") in want or time.time() > end:
            return st
        time.sleep(every)


def post_url(account: Account, post_id: str) -> str:
    user = account.handle.lstrip("@") if account.handle.startswith("@") else ""
    return f"https://www.tiktok.com/@{user}/video/{post_id}" if user else f"https://www.tiktok.com/video/{post_id}"


def caption(title: str, description: str, tags: list[str]) -> str:
    text = "\n\n".join(x for x in (title, description, " ".join(f"#{t}" for t in tags if t)) if x)
    return text[:2200]


class TikTokPublisher:
    name = "tiktok_api"

    def publish(self, clip: Clip, account: Account, post: Post, title: str, description: str, tags: list[str]) -> PublishResult:
        token = access_token(account)
        path = Path(clip.render_path)
        if mode() == "direct":
            info = creator_info(token)
            max_s = info.get("max_video_post_duration_sec")
            if max_s and clip.duration > max_s + 0.5:
                raise TikTokError(f"This account can post at most {max_s} s; the clip is {clip.duration:.0f} s.")
            privacy = settings.tiktok_privacy
            options = info.get("privacy_level_options") or []
            if options and privacy not in options:
                raise TikTokError(f"TikTok won't accept privacy {privacy} for {account.handle} (allowed: {', '.join(options)}). "
                                  "Until your app passes TikTok's audit, direct posts can only be SELF_ONLY on a private "
                                  "account: use inbox mode instead.", "privacy_level_option_mismatch")
            publish_id, upload_url = init_upload(token, path, {
                "title": caption(title, description, tags), "privacy_level": privacy,
                "disable_duet": False, "disable_comment": False, "disable_stitch": False,
                "video_cover_timestamp_ms": 1000})
            upload_file(upload_url, path)
            st = wait_status(token, publish_id, ("PUBLISH_COMPLETE",))
            ids = st.get("publicaly_available_post_id") or []
            url = post_url(account, str(ids[0])) if ids else ""
            return PublishResult("posted", url, note="processing at TikTok" if not ids else "", external_id=publish_id)
        publish_id, upload_url = init_upload(token, path)
        upload_file(upload_url, path)
        wait_status(token, publish_id, ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"))
        return PublishResult("inbox", "", note="In your TikTok inbox: open TikTok, tap the notification, paste the "
                                                "caption and Post.", external_id=publish_id)


# --- Results ------------------------------------------------------------------------------------


def refresh(post: Post, account: Account) -> bool:
    """Inbox drafts: notice when you posted them (and get the link). Posted videos: views + likes (video.list)."""
    from ..db import session, utcnow

    token = access_token(account)
    changed = False
    if post.status == "inbox" or not post.external_url:
        st = fetch_status(token, post.external_id)
        ids = st.get("publicaly_available_post_id") or []
        with session() as s:
            row = s.get(Post, post.id)
            if st.get("status") == "PUBLISH_COMPLETE" or ids:
                row.status = "posted"
                row.posted_at = row.posted_at or utcnow()
                changed = True
            if ids:
                row.external_url = post_url(account, str(ids[0]))
                row.error = ""
            s.add(row)
            s.commit()
            post = row
    video_id = post.external_url.rstrip("/").rsplit("/", 1)[-1] if "/video/" in (post.external_url or "") else ""
    if not video_id:
        return changed
    r = requests.post(f"{API}/video/query/", headers=_auth(token), timeout=30,
                      params={"fields": "id,view_count,like_count"}, json={"filters": {"video_ids": [video_id]}})
    try:
        videos = _check(r).get("data", {}).get("videos", [])
    except TikTokError as e:
        log.info("TikTok views unavailable for post %s: %s", post.id, e)
        return changed
    if videos:
        from ..stats import _store

        _store(post, int(videos[0].get("view_count", 0) or 0), int(videos[0].get("like_count", 0) or 0))
        return True
    return changed
