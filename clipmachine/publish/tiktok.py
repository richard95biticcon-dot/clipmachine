"""TikTok publishing with your own TikTok developer app (Content Posting API).

Two modes (CM_TIKTOK_MODE):
- inbox (default): the clip is uploaded to the TikTok account's inbox as a draft. TikTok notifies you; tap the
  notification, then Post (public). Works without TikTok's audit. TikTok allows at most 5 pending drafts per account per
  24 hours; the app waits instead of going over.
- direct: posted straight to the profile. Until TikTok audits your app, TikTok forces these posts to be private
  (SELF_ONLY) and only to private accounts. After the audit, set CM_TIKTOK_PRIVACY=PUBLIC_TO_EVERYONE.

Safety rules (an upload is never repeated by accident):
- the publish_id is saved the moment TikTok accepts the upload; a Retry first asks TikTok what happened to it
- once the file is fully uploaded, a slow or flaky status check never fails the post: the next view refresh finishes it
- "not now" answers before anything is uploaded (rate limit, daily caps, server errors) put the post back in the queue

Sign-in is TikTok Login Kit for Desktop (PKCE, http://localhost redirect). Tokens live in data/tokens (never served):
access tokens last a day and are refreshed automatically; the refresh token lasts a year.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import requests

from ..config import settings
from ..db import Account, Clip, Post
from ..errors import TryLater
from . import PublishResult

log = logging.getLogger(__name__)
AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com/v2"
MB = 1024 * 1024
SINGLE_MAX = 64_000_000  # up to this size the file goes in one piece (decimal MB, the safe reading of "64 MB")
CHUNK = 32 * MB  # 5-64 MB per chunk; the last one carries the remainder (< 128 MB)
PENDING_DRAFTS = 5  # TikTok: at most 5 pending inbox shares per account in any 24 hours
BASE_SCOPES = ["user.info.basic", "video.upload"]
EXTRA_SCOPES = ["user.info.profile", "video.list"]  # nicer handle + view counts; skipped if your app lacks them


class TikTokError(RuntimeError):
    def __init__(self, msg: str, code: str = "", http: int = 0):
        super().__init__(msg)
        self.code, self.http = code, http


class TikTokRejected(TikTokError):
    """TikTok processed the video and said FAILED: nothing was posted."""


FRIENDLY = {
    "spam_risk_too_many_pending_share": "TikTok allows 5 unposted drafts per 24 h: post (or delete) the drafts in your "
                                        "TikTok inbox. This one waits until tomorrow.",
    "spam_risk_too_many_posts": "TikTok's daily posting limit for this account is reached: this one waits until tomorrow.",
    "spam_risk_user_banned_from_posting": "TikTok has banned this account from posting.",
    "unaudited_client_can_only_post_to_private_accounts": "Your TikTok app isn't audited yet, so direct posts only work "
                                                          "on a private account. Use inbox mode (CM_TIKTOK_MODE=inbox) "
                                                          "or make the account private.",
    "privacy_level_option_mismatch": "This account can't post with the chosen privacy (CM_TIKTOK_PRIVACY).",
    "scope_not_authorized": "The TikTok login is missing a permission: on the Connections page, reconnect TikTok and "
                            "allow everything it asks for.",
    "access_token_invalid": "The TikTok login expired: reconnect TikTok on the Connections page.",
    "invalid_grant": "The TikTok login expired or was revoked: reconnect TikTok on the Connections page.",
    "rate_limit_exceeded": "TikTok rate limit (6 uploads a minute per account): trying again in 2 minutes.",
    "reached_active_user_cap": "Your TikTok app reached its daily user limit: trying again tomorrow.",
}
LATER_TOMORROW = {"spam_risk_too_many_pending_share", "spam_risk_too_many_posts", "reached_active_user_cap"}


def configured() -> bool:
    return bool(settings.tiktok_client_key and settings.tiktok_client_secret)


def mode() -> str:
    return "direct" if settings.tiktok_mode.lower() == "direct" else "inbox"


def redirect_uri() -> str:
    return settings.base_url.rstrip("/") + "/oauth/tiktok/callback"


def scopes(extras: bool = True) -> str:
    s = BASE_SCOPES + (["video.publish"] if mode() == "direct" else []) + (EXTRA_SCOPES if extras else [])
    return ",".join(s)


def _check(r: requests.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        data = {}
    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    code = err.get("code", "") if err else (str(data.get("error") or "") or ("" if r.ok else str(r.status_code)))
    if r.ok and code in ("", "ok"):
        return data
    msg = FRIENDLY.get(code) or err.get("message") or data.get("error_description") or r.text[:300]
    raise TikTokError(f"TikTok: {msg} ({code or r.status_code})", code, r.status_code)


def _not_now(e: Exception) -> TryLater | None:
    """Errors before anything was uploaded that mean "try again later", as a TryLater (else None)."""
    if isinstance(e, requests.RequestException):
        return TryLater(f"Couldn't reach TikTok ({type(e).__name__}): trying again in 5 minutes.", 300)
    if isinstance(e, TikTokError):
        if e.code in LATER_TOMORROW:
            return TryLater(str(e), None)
        if e.code == "rate_limit_exceeded" or e.http == 429:
            return TryLater(str(e), 120)
        if e.http >= 500:
            return TryLater(f"{e} TikTok server error: trying again in 5 minutes.", 300)
    return None


# --- Login ---------------------------------------------------------------------------------------

_pending: dict[str, tuple[str, int, float, bool]] = {}  # state -> (code_verifier, niche_id, created, extras)


def login_url(niche_id: int, extras: bool = True) -> str:
    if not configured():
        raise TikTokError("Add your TikTok app's Client key and Client secret in Settings first.")
    verifier = secrets.token_urlsafe(48)[:64]
    state = secrets.token_urlsafe(16)
    for k in [k for k, v in _pending.items() if time.time() - v[2] > 3600]:
        _pending.pop(k, None)
    _pending[state] = (verifier, niche_id, time.time(), extras)
    challenge = hashlib.sha256(verifier.encode()).hexdigest()  # TikTok desktop PKCE: hex SHA-256
    from urllib.parse import urlencode

    return AUTH_URL + "?" + urlencode({
        "client_key": settings.tiktok_client_key, "scope": scopes(extras), "response_type": "code",
        "redirect_uri": redirect_uri(), "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })


def retry_login_without_extras(state: str) -> str | None:
    """TikTok refused the optional permissions (your app doesn't have them): sign in again with the required ones."""
    entry = _pending.pop(state, None)
    if not entry or not entry[3]:
        return None
    return login_url(entry[1], extras=False)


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


def granted(tok: dict) -> set[str]:
    return {s.strip() for s in str(tok.get("scope", "")).split(",") if s.strip()}


def finish_login(code: str, state: str) -> tuple[Account, bool]:
    """Exchange the code, read the profile, create/update the Account. Returns (account, created)."""
    from sqlmodel import select

    from ..db import session

    if state not in _pending:
        raise TikTokError("This TikTok sign-in link expired: click Connect TikTok again.")
    verifier, niche_id, _, _extras = _pending.pop(state)
    tok = _token_request(code=code, grant_type="authorization_code", redirect_uri=redirect_uri(), code_verifier=verifier)
    have = granted(tok)
    if have and "video.upload" not in have:
        raise TikTokError("TikTok didn't grant uploads (video.upload): connect again and leave every permission ticked.")
    info = user_info(tok["access_token"], with_username="user.info.profile" in have or not have)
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


def account_scopes(account: Account) -> set[str]:
    return granted(_load(account))


def access_token(account: Account) -> str:
    """A valid access token, refreshed when it is (nearly) expired."""
    tok = _load(account)
    if tok.get("expires_at", 0) - time.time() > 300:
        return tok["access_token"]
    if tok.get("refresh_expires_at", 0) < time.time():
        raise TikTokError(f"The TikTok login for {account.handle} expired (after a year): reconnect it on the Connections page.")
    try:
        new = _token_request(grant_type="refresh_token", refresh_token=tok["refresh_token"])
    except TikTokError as e:
        if e.http and e.http < 500 and e.code not in ("rate_limit_exceeded",):
            raise TikTokError(f"The TikTok login for {account.handle} expired or was revoked: reconnect it on the "
                              f"Connections page. ({e})", "invalid_grant", e.http) from e
        raise
    Path(account.token_file).write_text(json.dumps({**tok, **new}), encoding="utf-8")
    return new["access_token"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}


def user_info(token: str, with_username: bool = True) -> dict:
    fields = "open_id,avatar_url,display_name" + (",username" if with_username else "")
    r = requests.get(f"{API}/user/info/", headers=_auth(token), timeout=30, params={"fields": fields})
    return _check(r).get("data", {}).get("user", {})


def creator_info(token: str) -> dict:
    r = requests.post(f"{API}/post/publish/creator_info/query/", headers=_auth(token), timeout=30)
    return _check(r).get("data", {})


# --- Upload ---------------------------------------------------------------------------------------


def chunk_plan(size: int) -> tuple[int, int]:
    """(chunk_size, total_chunk_count) by TikTok's rules: up to 64 MB in one piece; bigger files in CHUNK pieces,
    the remainder joining the last one."""
    if size <= SINGLE_MAX:
        return size, 1
    return CHUNK, size // CHUNK


def _uploaded_until(r: requests.Response) -> int:
    """Last byte TikTok has, from its Content-Range answer ("bytes 0-N/TOTAL"), or -1."""
    rng = r.headers.get("Content-Range", "") if r.headers else ""
    try:
        return int(rng.split("-", 1)[1].split("/", 1)[0])
    except (IndexError, ValueError):
        return -1


def upload_file(upload_url: str, path: Path) -> None:
    size = path.stat().st_size
    chunk_size, count = chunk_plan(size)
    with path.open("rb") as f:
        for i in range(count):
            first = i * chunk_size
            last = size - 1 if i == count - 1 else first + chunk_size - 1
            f.seek(first)
            body = f.read(last - first + 1)
            for attempt in range(4):
                try:
                    r = requests.put(upload_url, data=body, timeout=600, headers={
                        "Content-Type": "video/mp4", "Content-Length": str(len(body)),
                        "Content-Range": f"bytes {first}-{last}/{size}"})
                except requests.RequestException as e:
                    if attempt == 3:
                        raise TikTokError(f"TikTok upload kept failing: {e}") from e
                    time.sleep(3 * (attempt + 1))
                    continue
                final = i == count - 1
                if r.status_code == 201 or (r.status_code in (200, 206) and not final):
                    break
                if r.status_code == 416 and _uploaded_until(r) >= last:
                    break  # TikTok already had this chunk (an earlier try got through)
                if r.status_code < 500 or attempt == 3:
                    raise TikTokError(f"TikTok upload failed (HTTP {r.status_code}): {r.text[:200]}", http=r.status_code)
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
    """Poll until TikTok reaches one of `want`. FAILED raises TikTokRejected. Network trouble or slowness never
    raises: the last known status comes back (the file is already uploaded; the next refresh finishes the job)."""
    st: dict = {}
    for attempt in range(max(1, int(timeout / every))):
        try:
            st = fetch_status(token, publish_id)
        except (TikTokError, requests.RequestException) as e:
            log.info("TikTok status check for %s failed (will re-check later): %s", publish_id, e)
        if st.get("status") == "FAILED":
            raise TikTokRejected(f"TikTok rejected the video: {st.get('fail_reason', 'unknown reason')}",
                                 st.get("fail_reason", ""))
        if st.get("status") in want:
            return st
        time.sleep(every)
    return st


def post_url(account: Account, post_id: str) -> str:
    user = account.handle.lstrip("@") if account.handle.startswith("@") else ""
    return f"https://www.tiktok.com/@{user}/video/{post_id}" if user else ""


def caption(title: str, description: str, tags: list[str], limit: int = 2200) -> str:
    """TikTok counts the caption limit in UTF-16 units (an emoji counts 2)."""
    text = "\n\n".join(x for x in (title, description, " ".join(f"#{t}" for t in tags if t)) if x)
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text
    out, used = [], 0
    for ch in text:
        n = len(ch.encode("utf-16-le")) // 2
        if used + n > limit:
            break
        out.append(ch)
        used += n
    return "".join(out)


def _save_publish_id(post: Post, publish_id: str) -> None:
    from ..db import session

    with session() as s:
        row = s.get(Post, post.id)
        if row:
            row.external_id = publish_id
            s.add(row)
            s.commit()
    post.external_id = publish_id


def _result(account: Account, st: dict, publish_id: str, direct: bool) -> PublishResult:
    ids = st.get("publicaly_available_post_id") or []
    url = post_url(account, str(ids[0])) if ids else ""
    if direct:
        return PublishResult("posted", url, note="" if ids else "processing at TikTok: the link appears after the next "
                                                                 "view refresh", external_id=publish_id)
    if st.get("status") == "PUBLISH_COMPLETE":
        return PublishResult("posted", url, external_id=publish_id)
    return PublishResult("inbox", "", note="In your TikTok inbox: open TikTok, tap the notification, paste the caption "
                                           "and Post.", external_id=publish_id)


def pending_drafts(account: Account) -> int:
    """Drafts waiting in this account's TikTok inbox from the last 24 h (re-checked with TikTok first)."""
    from sqlmodel import select

    from ..db import session, utcnow

    since = utcnow() - timedelta(hours=24)
    with session() as s:
        waiting = s.exec(select(Post).where(Post.account_id == account.id, Post.status == "inbox",
                                            Post.posted_at >= since)).all()
    if len(waiting) >= PENDING_DRAFTS:
        try:
            token = access_token(account)
            for p in waiting:
                _update_from_status(token, account, p)
        except (TikTokError, requests.RequestException) as e:
            log.info("couldn't re-check TikTok drafts: %s", e)
        with session() as s:
            waiting = s.exec(select(Post).where(Post.account_id == account.id, Post.status == "inbox",
                                                Post.posted_at >= since)).all()
    return len(waiting)


class TikTokPublisher:
    name = "tiktok_api"

    def publish(self, clip: Clip, account: Account, post: Post, title: str, description: str, tags: list[str]) -> PublishResult:
        direct = mode() == "direct"
        try:
            token = access_token(account)
            if post.external_id:  # a Retry: first ask TikTok what happened to the earlier upload
                st = fetch_status(token, post.external_id)
                if st.get("status") != "FAILED":
                    return _result(account, st, post.external_id, direct)
            if not direct and pending_drafts(account) >= PENDING_DRAFTS:
                raise TryLater(f"{PENDING_DRAFTS} TikTok drafts are waiting in {account.handle}'s inbox (TikTok's "
                               "limit): post them in the TikTok app. This one waits until tomorrow.", None)
            path = Path(clip.render_path)
            post_info = None
            if direct:
                info = creator_info(token)
                max_s = info.get("max_video_post_duration_sec")
                if max_s and clip.duration > max_s + 0.5:
                    raise TikTokError(f"This account can post at most {max_s} s; the clip is {clip.duration:.0f} s.")
                privacy = settings.tiktok_privacy
                options = info.get("privacy_level_options") or []
                if options and privacy not in options:
                    raise TikTokError(f"TikTok won't accept privacy {privacy} for {account.handle} (allowed: "
                                      f"{', '.join(options)}). Until your app passes TikTok's audit, direct posts can only "
                                      "be SELF_ONLY on a private account: use inbox mode instead.",
                                      "privacy_level_option_mismatch")
                post_info = {"title": caption(title, description, tags), "privacy_level": privacy,
                             "disable_duet": bool(info.get("duet_disabled")),
                             "disable_comment": bool(info.get("comment_disabled")),
                             "disable_stitch": bool(info.get("stitch_disabled")),
                             "video_cover_timestamp_ms": 1000,
                             "brand_content_toggle": False, "brand_organic_toggle": False}
            publish_id, upload_url = init_upload(token, path, post_info)
        except TryLater:
            raise
        except Exception as e:  # noqa: BLE001 - nothing uploaded yet: "not now" answers go back in the queue
            later = _not_now(e)
            if later:
                raise later from e
            raise
        _save_publish_id(post, publish_id)  # from here on, a Retry checks this upload instead of making another
        upload_file(upload_url, path)
        st = wait_status(token, publish_id, ("PUBLISH_COMPLETE",) if direct else ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"))
        return _result(account, st, publish_id, direct)


# --- Results ------------------------------------------------------------------------------------

STATUS_CHECKS_PER_REFRESH = 20  # TikTok allows 30 status checks a minute per account
LINK_WAIT = timedelta(days=3)  # posted but never public (friends-only, private): stop looking for a link


def _update_from_status(token: str, account: Account, post: Post) -> bool:
    from .. import notify
    from ..db import session, utcnow

    st = fetch_status(token, post.external_id)
    ids = st.get("publicaly_available_post_id") or []
    with session() as s:
        row = s.get(Post, post.id)
        if st.get("status") == "FAILED":
            row.status, row.error = "failed", f"TikTok rejected the video: {st.get('fail_reason', 'unknown reason')}"
            s.add(row)
            s.commit()
            notify.send(f"❌ TikTok rejected a clip on {account.handle}: {st.get('fail_reason', 'unknown reason')}")
            return True
        changed = False
        if st.get("status") == "PUBLISH_COMPLETE" or ids:
            if row.status == "inbox":
                row.status, changed = "posted", True
            row.posted_at = row.posted_at or utcnow()
        if ids and not row.external_url:
            row.external_url = post_url(account, str(ids[0])) or f"tiktok:{ids[0]}"
            row.error, changed = "", True
        s.add(row)
        s.commit()
    return changed


def _needs_status(p: Post) -> bool:
    from ..db import utcnow

    if p.status == "inbox":
        return True
    if p.status == "posted" and not p.external_url and p.posted_at:
        at = p.posted_at if p.posted_at.tzinfo else p.posted_at.replace(tzinfo=utcnow().tzinfo)
        return utcnow() - at < LINK_WAIT
    return False


def _video_id(p: Post) -> str:
    url = p.external_url or ""
    if url.startswith("tiktok:"):
        return url[7:]
    return url.rstrip("/").rsplit("/", 1)[-1] if "/video/" in url else ""


def refresh_account(account: Account, posts: list[Post]) -> int:
    """Drafts you posted get linked; failures TikTok reports later are shown; views + likes (video.list) in batches."""
    from ..db import session

    token = access_token(account)
    changed, checks = 0, 0
    for p in posts:
        if p.external_id and _needs_status(p) and checks < STATUS_CHECKS_PER_REFRESH:
            checks += 1
            try:
                changed += int(_update_from_status(token, account, p))
            except (TikTokError, requests.RequestException) as e:
                log.info("TikTok status check failed for post %s: %s", p.id, e)
    if "video.list" not in account_scopes(account):
        return changed
    with session() as s:
        fresh = [s.get(Post, p.id) for p in posts]
    by_vid = {_video_id(p): p for p in fresh if p and _video_id(p)}
    ids = list(by_vid)
    from ..stats import _store

    for i in range(0, len(ids), 20):
        r = requests.post(f"{API}/video/query/", headers=_auth(token), timeout=30,
                          params={"fields": "id,view_count,like_count,share_url"}, json={"filters": {"video_ids": ids[i:i + 20]}})
        try:
            videos = _check(r).get("data", {}).get("videos", [])
        except TikTokError as e:
            log.info("TikTok views unavailable: %s", e)
            break
        for v in videos:
            p = by_vid.get(str(v.get("id")))
            if not p:
                continue
            _store(p, int(v.get("view_count", 0) or 0), int(v.get("like_count", 0) or 0))
            if v.get("share_url") and not (p.external_url or "").startswith("https://"):
                with session() as s:
                    row = s.get(Post, p.id)
                    row.external_url = v["share_url"]
                    s.add(row)
                    s.commit()
            changed += 1
    return changed
