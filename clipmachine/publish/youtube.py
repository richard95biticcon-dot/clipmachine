"""YouTube upload via the Data API v3 with per-channel OAuth.

Setup (once): Google Cloud project -> enable "YouTube Data API v3" -> OAuth client (Web app)
with redirect URI  {CM_BASE_URL}/oauth/google/callback  -> download JSON to GOOGLE_CLIENT_SECRETS.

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


def auth_url(account_id: int) -> str:
    from google_auth_oauthlib.flow import Flow

    if not settings.google_client_secrets.exists():
        raise RuntimeError(f"Missing Google OAuth client file at {settings.google_client_secrets}")
    flow = Flow.from_client_secrets_file(str(settings.google_client_secrets), scopes=SCOPES, redirect_uri=_redirect_uri())
    url, state = flow.authorization_url(
        access_type="offline", prompt="consent", include_granted_scopes="true", state=f"acct{account_id}"
    )
    if getattr(flow, "code_verifier", None):
        _pending_verifiers[state] = flow.code_verifier
    return url


def finish_auth(state: str, full_callback_url: str) -> tuple[int, Path, str]:
    """Exchange the code, save the token, return (account_id, token_path, channel_title)."""
    from google_auth_oauthlib.flow import Flow
    from googleapiclient.discovery import build

    import os

    if settings.base_url.startswith(("http://localhost", "http://127.0.0.1")):
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"  # plain-http callback is fine on your own machine only
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"  # Google may return scopes in a different order
    flow = Flow.from_client_secrets_file(
        str(settings.google_client_secrets), scopes=SCOPES, redirect_uri=_redirect_uri(), state=state
    )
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
    return account_id, token_path, title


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
            raise RuntimeError("YouTube account not connected: use 'Connect' on the account first")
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
        return PublishResult(status="posted", external_url=f"https://www.youtube.com/shorts/{vid}")
