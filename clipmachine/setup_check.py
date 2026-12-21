"""'Test my keys': verify every credential and tool on this machine, with a plain-English fix for each problem."""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass

import requests

from .config import settings


@dataclass
class Check:
    name: str
    status: str  # ok | warn | fail
    message: str


def check_claude() -> Check:
    name = "Claude API key"
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return Check(name, "fail", "Missing: put ANTHROPIC_API_KEY=sk-ant-... in .env, then restart.")
    import anthropic

    try:
        anthropic.Anthropic(max_retries=0, timeout=20).models.retrieve(settings.claude_model)  # free call
        return Check(name, "ok", f"Works. Model {settings.claude_model} is available to this key.")
    except anthropic.AuthenticationError:
        return Check(name, "fail", "Key rejected. Copy it again from platform.claude.com → API Keys (starts with sk-ant-).")
    except anthropic.PermissionDeniedError:
        return Check(name, "fail", "Key has no access. Check billing / credits at platform.claude.com.")
    except anthropic.NotFoundError:
        return Check(name, "fail", f"Model {settings.claude_model} not available to this key. Set CM_CLAUDE_MODEL in .env.")
    except anthropic.APIConnectionError:
        return Check(name, "fail", "Could not reach api.anthropic.com. Check your internet / firewall.")
    except Exception as e:
        return Check(name, "fail", f"{type(e).__name__}: {e}")


def check_youtube_key() -> Check:
    name = "YouTube Data API key"
    if not settings.youtube_api_key:
        return Check(name, "warn", "Not set (optional): live status and viewer counts need YOUTUBE_API_KEY in .env.")
    try:
        r = requests.get("https://www.googleapis.com/youtube/v3/videos",
                         params={"part": "id", "id": "jNQXAC9IVRw", "key": settings.youtube_api_key}, timeout=20)
    except requests.RequestException as e:
        return Check(name, "fail", f"Could not reach Google: {e}")
    if r.ok:
        return Check(name, "ok", "Works.")
    msg = r.json().get("error", {}).get("message", r.text[:200]) if r.headers.get("content-type", "").startswith("application/json") else r.text[:200]
    if "has not been used" in msg or "is disabled" in msg:
        return Check(name, "fail", "Key is fine but the API is switched off: open console.cloud.google.com/apis/library/youtube.googleapis.com, pick the clipmachine project, click Enable, wait 2 minutes.")
    if "not valid" in msg.lower():
        return Check(name, "fail", "Key not valid: copy it again from Google Cloud → APIs & Services → Credentials → Show key.")
    return Check(name, "fail", msg)


def check_twitch() -> Check:
    name = "Twitch app credentials"
    if not (settings.twitch_client_id and settings.twitch_client_secret):
        return Check(name, "warn", "Not set (optional): Twitch VODs and viewer-made clips need TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in .env.")
    try:
        r = requests.post("https://id.twitch.tv/oauth2/token", timeout=20, params={
            "client_id": settings.twitch_client_id, "client_secret": settings.twitch_client_secret,
            "grant_type": "client_credentials"})
    except requests.RequestException as e:
        return Check(name, "fail", f"Could not reach Twitch: {e}")
    if r.ok:
        return Check(name, "ok", "Works.")
    return Check(name, "fail", "Twitch rejected the ID/secret. On dev.twitch.tv → your app → Manage, check the Client ID; "
                               "if unsure, click New Secret and paste the new one into .env.")


def check_google_oauth() -> Check:
    from .publish.youtube import client_config, find_client_file

    name = "Google login for YouTube uploads"
    try:
        cfg = client_config()
    except (ValueError, OSError) as e:
        return Check(name, "fail", f"client_secret file unreadable: {e}")
    if cfg is None:
        return Check(name, "warn", "Not set (optional): put GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env for one-click YouTube uploads.")
    redirect = settings.base_url.rstrip("/") + "/oauth/google/callback"
    src = ".env" if settings.google_client_id else f"file {find_client_file().name}"
    return Check(name, "ok", f"Found (from {src}). Next: add a YouTube account with publisher 'YouTube Data API' and click "
                             f"Connect. The redirect URI in Google must be exactly {redirect}")


def check_meta() -> Check:
    name = "Meta app (Instagram + Facebook posting)"
    if not (settings.meta_app_id and settings.meta_app_secret):
        return Check(name, "warn", "Not set (optional): one-click Instagram/Facebook needs META_APP_ID and META_APP_SECRET in .env "
                                   "(steps on the Connections page).")
    try:
        r = requests.get(f"https://graph.facebook.com/{settings.meta_api_version}/oauth/access_token", timeout=20, params={
            "client_id": settings.meta_app_id, "client_secret": settings.meta_app_secret, "grant_type": "client_credentials"})
    except requests.RequestException as e:
        return Check(name, "fail", f"Could not reach Facebook: {e}")
    if not r.ok:
        return Check(name, "fail", "Meta rejected the App ID / App secret: copy them again from App settings → Basic.")
    from sqlmodel import select

    from .db import Account, session

    with session() as s:
        n = len([a for a in s.exec(select(Account)).all() if a.publisher.startswith("meta_") and a.access_token])
    return Check(name, "ok", f"Works. {n} Instagram/Facebook page(s) connected" + ("." if n else ": open Connections → Connect with Facebook."))


def check_tiktok() -> Check:
    name = "TikTok app (TikTok posting)"
    if not (settings.tiktok_client_key and settings.tiktok_client_secret):
        return Check(name, "warn", "Not set (optional): TikTok uploads need TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET "
                                   "(steps on the Connections page).")
    try:
        r = requests.post("https://open.tiktokapis.com/v2/oauth/token/", timeout=20, data={
            "client_key": settings.tiktok_client_key, "client_secret": settings.tiktok_client_secret,
            "grant_type": "client_credentials"}, headers={"Content-Type": "application/x-www-form-urlencoded"})
    except requests.RequestException as e:
        return Check(name, "fail", f"Could not reach TikTok: {e}")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if "access_token" not in data:
        if data.get("error") in ("invalid_client", "invalid_client_key", "invalid_client_secret") or r.status_code == 401:
            return Check(name, "fail", "TikTok rejected the Client key / secret: copy them again from developers.tiktok.com "
                                       "→ Manage apps → your app (sandbox keys and live keys are different).")
        return Check(name, "warn", "TikTok didn't confirm the keys this way (normal for some apps): click Connect TikTok "
                                   "on the Connections page to be sure.")
    from sqlmodel import select

    from .db import Account, session

    with session() as s:
        n = len(s.exec(select(Account).where(Account.publisher == "tiktok_api")).all())
    return Check(name, "ok", f"Works ({settings.tiktok_mode} mode). {n} TikTok account(s) connected"
                 + ("." if n else ": open Connections → Connect TikTok."))


def check_tools() -> list[Check]:
    out = []
    ff = shutil.which("ffmpeg")
    if not ff:
        out.append(Check("ffmpeg", "fail", "Not found. Windows: winget install Gyan.FFmpeg, then reopen the window."))
    else:
        filters = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True, text=True).stdout
        out.append(Check("ffmpeg", "ok" if " ass " in filters else "fail",
                         "Works, captions supported." if " ass " in filters else "This ffmpeg can't burn captions (no libass). Install the Gyan.FFmpeg build."))
    deno = shutil.which("deno")
    try:
        import yt_dlp_ejs  # noqa: F401

        ejs = True
    except ImportError:
        ejs = False
    import yt_dlp

    ver = yt_dlp.version.__version__
    if deno and ejs:
        out.append(Check("YouTube downloader (yt-dlp + Deno)", "ok", f"Ready (yt-dlp {ver}). Run update.bat now and then: YouTube changes often."))
    else:
        missing = " and ".join(x for x, ok in (("Deno", deno), ("yt-dlp-ejs", ejs)) if not ok)
        out.append(Check("YouTube downloader (yt-dlp + Deno)", "fail",
                         f"Missing {missing}: YouTube videos may fail (errors like 429 or missing formats). Run update.bat, "
                         "or in PowerShell: winget install DenoLand.Deno"))
    try:
        import faster_whisper  # noqa: F401

        out.append(Check("Speech-to-text (faster-whisper)", "ok", "Installed. The first use downloads a ~500 MB model once."))
    except ImportError:
        out.append(Check("Speech-to-text (faster-whisper)", "warn", "Not installed: live clips get no captions/AI trim. Run setup.bat again."))
    return out


def run_all() -> list[Check]:
    return [check_claude(), check_youtube_key(), check_twitch(), check_google_oauth(), check_meta(), check_tiktok(), *check_tools()]
