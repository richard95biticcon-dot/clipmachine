"""YouTube upload via the Data API v3 with per-channel OAuth.

Setup (once): Google Cloud project -> enable "YouTube Data API v3" -> OAuth client (Web app)
with redirect URI  {CM_BASE_URL}/oauth/google/callback  -> either put GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
in .env, or drop the downloaded client_secret*.json into the app folder.

Notes
- Uploads from an *unverified* API project are locked to private until Google's API audit passes.
- Default quota is 10,000 units/day per project; each upload costs ~1,600 units.
- Vertical + <= 3 min is classified as a Short automatically.
"""
from __future__ import annotations

import json
from pathlib import Path

from ..config import settings
from ..db import Account, Clip, Post
from . import PublishResult

SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]
_pending_verifiers: dict[str, str] = {}


def _redirect_uri() -> str:
    return settings.base_url.rstrip("/") + "/oauth/google/callback"


def find_client_file() -> Path | None:
    """The configured file, or any client_secret*.json dropped in the app folder (Google's download keeps a long
    name, and Windows' hidden extensions easily turn a rename into client_secret.json.json)."""
    from ..config import ROOT

    if settings.google_client_secrets.exists():
        return settings.google_client_secrets
    found = sorted(ROOT.glob("client_secret*.json*"), key=lambda p: p.stat().st_mtime, reverse=True)
    return found[0] if found else None


def client_config() -> dict | None:
    """OAuth client settings from .env (GOOGLE_CLIENT_ID/SECRET) or from the downloaded JSON file."""
    if settings.google_client_id and settings.google_client_secret:
        return {"web": {
            "client_id": settings.google_client_id, "client_secret": settings.google_client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [_redirect_uri()],
        }}
    path = find_client_file()
    if path is None:
        return None
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return data if ("web" in data or "installed" in data) else None


def _flow(**kwargs):
    from google_auth_oauthlib.flow import Flow

    cfg = client_config()
    if cfg is None:
        raise RuntimeError("Google OAuth client missing: put GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env, "
                           "or drop the downloaded client_secret*.json into the app folder")
    return Flow.from_client_config(cfg, scopes=SCOPES, redirect_uri=_redirect_uri(), **kwargs)


def auth_url(account_id: int) -> str:
    flow = _flow()
    url, state = flow.authorization_url(
        access_type="offline", prompt="consent", include_granted_scopes="true", state=f"acct{account_id}"
    )
    if getattr(flow, "code_verifier", None):
        _pending_verifiers[state] = flow.code_verifier
    return url


def finish_auth(state: str, full_callback_url: str) -> tuple[int, Path, str, str, str]:
    """Exchange the code, save the token, return (account_id, token_path, channel_title, channel_id, avatar)."""
    import os

    from googleapiclient.discovery import build


    if settings.base_url.startswith(("http://localhost", "http://127.0.0.1")):
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # plain-http callback is fine on your own machine only
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"  # Google may return scopes in a different order
    flow = _flow(state=state)
    if state in _pending_verifiers:
        flow.code_verifier = _pending_verifiers.pop(state)
    flow.fetch_token(authorization_response=full_callback_url)
    creds = flow.credentials
    account_id = int(state.removeprefix("acct"))
    token_path = settings.tokens_dir / f"youtube_account{account_id}.json"
    token_path.write_text(creds.to_json())
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    items = yt.channels().list(part="snippet", mine=True).execute().get("items", [])
    title = items[0]["snippet"]["title"] if items else ""
    channel_id = items[0]["id"] if items else ""
    avatar = items[0]["snippet"].get("thumbnails", {}).get("default", {}).get("url", "") if items else ""
    return account_id, token_path, title, channel_id, avatar


def _credentials(token_file: str):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    path = Path(token_file)
    creds = Credentials.from_authorized_user_info(json.loads(path.read_text()), SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        path.write_text(creds.to_json())
    return creds


class YouTubePublisher:
    name = "youtube_api"

    def publish(self, clip: Clip, account: Account, post: Post, title: str, description: str, tags: list[str]) -> PublishResult:
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload

        if not account.token_file or not Path(account.token_file).exists():
            raise PermissionError("This YouTube account isn't connected yet: open the niche → Our accounts → Connect YouTube, then retry.")
        yt = build("youtube", "v3", credentials=_credentials(account.token_file), cache_discovery=False)
        title = title.strip()[:95] or "Clip"
        if "#shorts" not in (title + description).lower():
            description = f"{description}\n\n#Shorts".strip()
        body = {
            "snippet": {
                "title": title,
                "description": (description + "\n\n" + " ".join(f"#{t}" for t in tags)).strip()[:4900],
                "tags": tags[:15],
                "categoryId": "24",  # Entertainment
            },
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
        }
        media = MediaFileUpload(clip.render_path, mimetype="video/mp4", chunksize=-1, resumable=True)
        request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        while response is None:
            _status, response = request.next_chunk()
        vid = response["id"]
        return PublishResult(status="posted", external_url=f"https://www.youtube.com/shorts/{vid}", external_id=vid)
