"""Instagram + Facebook one-click publishing through Meta's Graph API (your own Meta app, your own pages).

Login: Facebook Login (classic scopes, or a Facebook Login for Business configuration via META_LOGIN_CONFIG_ID).
One login finds every Facebook Page you manage and the Instagram professional account linked to each.
Page access tokens derived from a long-lived user token don't expire, so you connect once.

Publishing (Graph API v27.0, see developers.facebook.com/documentation/instagram-platform/content-publishing):
- Instagram Reel: container (media_type=REELS, upload_type=resumable) -> upload file to rupload.facebook.com
  -> wait for status_code FINISHED -> media_publish. Optional trial reel (shown to non-followers first).
- Instagram carousel: one child container per slide (videos uploaded the same way; images need a public URL,
  so they're hosted as *unpublished* photos on your linked Facebook Page) -> CAROUSEL container -> media_publish.
- Facebook Reel: /{page}/video_reels start -> upload to rupload -> finish with video_state=PUBLISHED.
Limits: Instagram 100 API posts / 24 h (carousel = 1), Facebook Reels 30 / 24 h, Reels 3-90 s on Facebook.
"""
from __future__ import annotations

import json
import logging
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import requests

from ..config import settings
from ..db import Account, Carousel, Clip, Post
from . import PublishResult

log = logging.getLogger(__name__)

SCOPES = ["pages_show_list", "pages_read_engagement", "pages_manage_posts", "instagram_basic",
          "instagram_content_publish", "instagram_manage_insights", "business_management"]
POLL_EVERY, POLL_TIMEOUT = 5.0, 15 * 60

_pending_states: dict[str, int] = {}  # oauth state -> niche id
found_pages: dict[str, list[dict]] = {}  # oauth state -> pages found after login


class MetaError(RuntimeError):
    def __init__(self, msg: str, code: int | None = None, subcode: int | None = None):
        super().__init__(msg)
        self.code, self.subcode = code, subcode

    @property
    def not_found(self) -> bool:
        """The object (e.g. a post) doesn't exist any more."""
        return self.code == 100 and self.subcode == 33


def graph_url(path: str) -> str:
    return f"https://graph.facebook.com/{settings.meta_api_version}/{path.lstrip('/')}"


def _check(r: requests.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.ok and "error" not in data:
        return data
    err = data.get("error") or data.get("debug_info") or {}
    msg = err.get("error_user_msg") or err.get("message") or r.text[:300]
    if err.get("code") == 190:
        msg = "Meta login expired or was revoked: reconnect on the Connections page. (" + msg + ")"
    raise MetaError(f"Meta API: {msg}", err.get("code"), err.get("error_subcode"))


def graph(method: str, path: str, token: str, **params: Any) -> dict:
    params["access_token"] = token
    if method == "GET":
        return _check(requests.get(graph_url(path), params=params, timeout=60))
    return _check(requests.post(graph_url(path), data=params, timeout=120))


# --- Login --------------------------------------------------------------------------------


def configured() -> bool:
    return bool(settings.meta_app_id and settings.meta_app_secret)


def redirect_uri() -> str:
    return settings.base_url.rstrip("/") + "/oauth/meta/callback"


def login_url(niche_id: int) -> str:
    if not configured():
        raise MetaError("Add META_APP_ID and META_APP_SECRET to .env first (see the Connections page).")
    state = secrets.token_urlsafe(16)
    _pending_states[state] = niche_id
    params = {"client_id": settings.meta_app_id, "redirect_uri": redirect_uri(), "state": state}
    if settings.meta_config_id:
        params.update(config_id=settings.meta_config_id, response_type="code", override_default_response_type="true")
    else:
        params.update(scope=",".join(SCOPES), response_type="code")
    return f"https://www.facebook.com/{settings.meta_api_version}/dialog/oauth?" + requests.compat.urlencode(params)


def finish_login(code: str, state: str) -> tuple[str, int]:
    """Exchange the code, find Pages + linked Instagram accounts. Returns (state, niche_id); results in found_pages."""
    if state not in _pending_states:
        raise MetaError("This login link expired (the app restarted). Click Connect with Facebook again.")
    niche_id = _pending_states.pop(state)
    short = _check(requests.get(graph_url("oauth/access_token"), timeout=30, params={
        "client_id": settings.meta_app_id, "client_secret": settings.meta_app_secret,
        "redirect_uri": redirect_uri(), "code": code}))["access_token"]
    long_lived = _check(requests.get(graph_url("oauth/access_token"), timeout=30, params={
        "grant_type": "fb_exchange_token", "client_id": settings.meta_app_id,
        "client_secret": settings.meta_app_secret, "fb_exchange_token": short})).get("access_token", short)
    pages = graph("GET", "me/accounts", long_lived, limit=100,
                  fields="id,name,access_token,picture{url},instagram_business_account{id,username,profile_picture_url}")
    found: list[dict] = []
    for p in pages.get("data", []):
        found.append({"platform": "facebook", "external_id": p["id"], "handle": p["name"], "token": p["access_token"],
                      "page_id": p["id"], "avatar": (p.get("picture") or {}).get("data", {}).get("url", "")})
        ig = p.get("instagram_business_account")
        if ig:
            found.append({"platform": "instagram", "external_id": ig["id"], "handle": "@" + ig.get("username", ig["id"]),
                          "token": p["access_token"], "page_id": p["id"], "avatar": ig.get("profile_picture_url", "")})
    found_pages[state] = found
    return state, niche_id


# --- Upload helpers ---------------------------------------------------------------------------


def _rupload(url: str, token: str, path: Path) -> None:
    size = path.stat().st_size
    with open(path, "rb") as f:
        r = requests.post(url, data=f, timeout=1800, headers={
            "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size),
            "Content-Type": "application/octet-stream"})
    data = _check(r)
    if data.get("success") is False:
        raise MetaError(f"Upload failed: {data}")


def _ig_upload_url(container: dict) -> str:
    return container.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{settings.meta_api_version}/{container['id']}"


def _wait_container(container_id: str, token: str, sleep: Callable[[float], None] = time.sleep) -> None:
    waited = 0.0
    while True:
        st = graph("GET", container_id, token, fields="status_code,status").get("status_code")
        if st in ("FINISHED", "PUBLISHED"):
            return
        if st in ("ERROR", "EXPIRED"):
            detail = graph("GET", container_id, token, fields="status").get("status", "")
            raise MetaError(f"Instagram couldn't process the media ({st}): {detail}")
        if waited >= POLL_TIMEOUT:
            raise MetaError("Instagram is still processing the video after 15 minutes; try again later.")
        sleep(POLL_EVERY)
        waited += POLL_EVERY


def _publish_container(account: Account, container_id: str) -> tuple[str, str]:
    media = graph("POST", f"{account.external_id}/media_publish", account.access_token, creation_id=container_id)
    media_id = media["id"]
    try:  # the post is already live here: nothing below may fail the job (a retry would post it twice)
        link = graph("GET", media_id, account.access_token, fields="permalink").get("permalink", "")
    except Exception:
        link = ""
    return media_id, link


def _ig_video_container(account: Account, path: Path, sleep, **params) -> str:
    c = graph("POST", f"{account.external_id}/media", account.access_token, upload_type="resumable", **params)
    _rupload(_ig_upload_url(c), account.access_token, path)
    _wait_container(c["id"], account.access_token, sleep)
    return c["id"]


def _host_image_on_page(account: Account, path: Path) -> str:
    """Instagram needs a public URL for images: upload as an unpublished photo on the linked Page, use its CDN URL."""
    if not account.page_id:
        raise MetaError("no linked Facebook Page to host the image")
    with open(path, "rb") as f:
        r = requests.post(graph_url(f"{account.page_id}/photos"), timeout=120,
                          data={"published": "false", "access_token": account.access_token},
                          files={"source": (path.name, f, "image/jpeg")})
    photo = _check(r)
    images = graph("GET", photo["id"], account.access_token, fields="images").get("images", [])
    if not images:
        raise MetaError("Facebook returned no image URL")
    return max(images, key=lambda i: i.get("width", 0))["source"]


def image_to_video(image: Path, seconds: float = 5.0) -> Path:
    """Fallback carousel item: a still image as a short silent video (Instagram accepts 3-60 s video items)."""
    out = image.with_suffix(".still.mp4")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-i", str(image), "-f", "lavfi", "-i",
                    "anullsrc=channel_layout=stereo:sample_rate=48000", "-t", f"{seconds}", "-r", "30",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", "-movflags", "+faststart",
                    str(out)], check=True)
    return out


# --- Publishing -----------------------------------------------------------------------------


def publish_ig_reel(account: Account, video: Path, caption: str, trial: bool = False, sleep=time.sleep) -> tuple[str, str]:
    params: dict[str, Any] = {"media_type": "REELS", "caption": caption[:2200], "share_to_feed": "true"}
    if trial:
        params["trial_params"] = json.dumps({"graduation_strategy": "SS_PERFORMANCE"})
    container = _ig_video_container(account, video, sleep, **params)
    return _publish_container(account, container)


def publish_ig_carousel(account: Account, items: list[Path], caption: str, sleep=time.sleep) -> tuple[str, str]:
    if not 2 <= len(items) <= 20:
        raise MetaError("Instagram carousels need 2 to 20 slides")
    children: list[str] = []
    for path in items:
        if path.suffix.lower() == ".mp4":
            children.append(_ig_video_container(account, path, sleep, media_type="VIDEO", is_carousel_item="true"))
            continue
        try:
            url = _host_image_on_page(account, path)
            c = graph("POST", f"{account.external_id}/media", account.access_token, image_url=url, is_carousel_item="true")
            children.append(c["id"])
        except MetaError as e:
            log.warning("image hosting failed (%s); sending %s as a 5 s video slide", e, path.name)
            children.append(_ig_video_container(account, image_to_video(path), sleep, media_type="VIDEO",
                                                is_carousel_item="true"))
    car = graph("POST", f"{account.external_id}/media", account.access_token, media_type="CAROUSEL",
                children=",".join(children), caption=caption[:2200])
    _wait_container(car["id"], account.access_token, sleep)
    return _publish_container(account, car["id"])


def publish_fb_reel(account: Account, video: Path, description: str) -> tuple[str, str]:
    start = graph("POST", f"{account.external_id}/video_reels", account.access_token, upload_phase="start")
    video_id = start["video_id"]
    _rupload(start.get("upload_url") or f"https://rupload.facebook.com/video-upload/{settings.meta_api_version}/{video_id}",
             account.access_token, video)
    graph("POST", f"{account.external_id}/video_reels", account.access_token, upload_phase="finish",
          video_id=video_id, video_state="PUBLISHED", description=description[:2200])
    return video_id, f"https://www.facebook.com/reel/{video_id}"


class MetaInstagramPublisher:
    name = "meta_instagram"

    def publish(self, clip: Clip, account: Account, post: Post, title: str, description: str, tags: list[str]) -> PublishResult:
        _need_token(account)
        caption = _caption(title, description, tags)
        media_id, link = publish_ig_reel(account, Path(clip.render_path), caption, trial=post.trial)
        return PublishResult(status="posted", external_url=link or f"https://www.instagram.com/{account.handle.lstrip('@')}/",
                             external_id=media_id)

    def publish_carousel(self, carousel: Carousel, slides: list[Path], account: Account, caption: str) -> PublishResult:
        _need_token(account)
        media_id, link = publish_ig_carousel(account, slides, caption)
        return PublishResult(status="posted", external_url=link or f"https://www.instagram.com/{account.handle.lstrip('@')}/",
                             external_id=media_id)


class MetaFacebookPublisher:
    name = "meta_facebook"

    def publish(self, clip: Clip, account: Account, post: Post, title: str, description: str, tags: list[str]) -> PublishResult:
        _need_token(account)
        if clip.duration > 90:
            raise PermissionError("Facebook Reels must be 90 seconds or shorter: trim the clip first.")
        video_id, link = publish_fb_reel(account, Path(clip.render_path), _caption(title, description, tags))
        return PublishResult(status="posted", external_url=link, external_id=video_id)


def _need_token(account: Account) -> None:
    if not (account.access_token and account.external_id):
        raise PermissionError("This page isn't connected: Connections → Connect with Facebook.")


def _caption(title: str, description: str, tags: list[str]) -> str:
    parts = [title.strip(), description.strip(), " ".join(f"#{t}" for t in tags[:20])]
    return "\n\n".join(p for p in parts if p)


def connected_ig_accounts(accounts: list[Account]) -> list[Account]:
    return [a for a in accounts if a.publisher == "meta_instagram" and a.access_token]


__all__ = ["MetaError", "MetaFacebookPublisher", "MetaInstagramPublisher", "finish_login", "found_pages", "login_url",
           "publish_fb_reel", "publish_ig_carousel", "publish_ig_reel"]
