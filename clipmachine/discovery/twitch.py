"""Twitch discovery via the Helix API (app access token, client-credentials flow).

- live_streams: who on the watchlist is live right now + viewer counts
- top_clips: clips *viewers* made in the last N hours, ranked by views. Each one points to
  an exact VOD offset, so it is a ready-made, crowd-validated clip candidate.
- recent_vods: past broadcasts to analyze in full
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import requests

HELIX = "https://api.twitch.tv/helix"


@dataclass
class TwitchClient:
    client_id: str
    client_secret: str
    _token: str = ""
    _expires: float = 0.0

    def _auth(self) -> dict[str, str]:
        if not self._token or time.time() > self._expires - 60:
            r = requests.post(
                "https://id.twitch.tv/oauth2/token",
                params={"client_id": self.client_id, "client_secret": self.client_secret, "grant_type": "client_credentials"},
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            self._token, self._expires = data["access_token"], time.time() + data.get("expires_in", 3600)
        return {"Client-Id": self.client_id, "Authorization": f"Bearer {self._token}"}

    def get(self, path: str, params: Any) -> list[dict[str, Any]]:
        r = requests.get(f"{HELIX}/{path}", params=params, headers=self._auth(), timeout=20)
        r.raise_for_status()
        return r.json().get("data", [])

    def users(self, logins: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(logins), 100):
            for u in self.get("users", [("login", x.lower()) for x in logins[i:i + 100]]):
                out[u["login"]] = u
        return out

    def live_streams(self, logins: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for i in range(0, len(logins), 100):
            out += self.get("streams", [("user_login", x.lower()) for x in logins[i:i + 100]] + [("first", 100)])
        return out

    def top_clips(self, broadcaster_id: str, hours: int = 24, first: int = 20) -> list[dict[str, Any]]:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        clips = self.get("clips", {"broadcaster_id": broadcaster_id, "started_at": since, "first": first})
        return sorted(clips, key=lambda c: c.get("view_count", 0), reverse=True)

    def recent_vods(self, user_id: str, first: int = 5) -> list[dict[str, Any]]:
        return self.get("videos", {"user_id": user_id, "type": "archive", "first": first})


def parse_twitch_duration(value: str) -> float:
    """'3h2m10s' -> seconds."""
    total, num = 0.0, ""
    for ch in value or "":
        if ch.isdigit():
            num += ch
        elif ch in "hms" and num:
            total += int(num) * {"h": 3600, "m": 60, "s": 1}[ch]
            num = ""
    return total


def ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
