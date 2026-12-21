"""Read and write .env from the Settings page (keeps comments and order; secrets are never sent back to the browser)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .config import ROOT, parse_dotenv

ENV_PATH = ROOT / ".env"


@dataclass
class Field:
    key: str
    label: str
    help: str = ""
    secret: bool = False
    choices: tuple[str, ...] = ()
    kind: str = "text"  # text | number


SECTIONS: list[tuple[str, list[Field]]] = [
    ("Claude (the AI that picks clips)", [
        Field("ANTHROPIC_API_KEY", "Claude API key", "platform.claude.com → API Keys (starts with sk-ant-)", secret=True),
        Field("CM_CLAUDE_MODEL", "Model", "Opus is the best picker; Sonnet costs half; Haiku is far cheaper but weaker",
              choices=("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")),
        Field("CM_CLAUDE_EFFORT", "Thinking effort", "medium is the sweet spot for clip picking", choices=("low", "medium", "high")),
        Field("CM_CLAUDE_BUDGET_USD", "Credits loaded ($)", "shows what's left on the dashboard", kind="number"),
        Field("CM_CLAUDE_DAILY_CAP_USD", "Daily AI cap ($)", "AI work pauses for the day after this", kind="number"),
    ]),
    ("Finding videos", [
        Field("YOUTUBE_API_KEY", "YouTube Data API key", "live status, viewer counts, channel search", secret=True),
        Field("TWITCH_CLIENT_ID", "Twitch Client ID", "dev.twitch.tv → your app"),
        Field("TWITCH_CLIENT_SECRET", "Twitch Client Secret", "", secret=True),
        Field("CM_LANGUAGE", "Language", "suggestions skip videos in other languages (en, es, pt, ...)"),
        Field("CM_REGION", "Region", "US, GB, CA, ..."),
        Field("CM_DISCOVERY_MINUTES", "Check watchlist every (minutes)", "", kind="number"),
    ]),
    ("Publishing", [
        Field("GOOGLE_CLIENT_ID", "Google OAuth Client ID", "for YouTube uploads"),
        Field("GOOGLE_CLIENT_SECRET", "Google OAuth Client secret", "", secret=True),
        Field("META_APP_ID", "Meta App ID", "for Instagram + Facebook posting"),
        Field("META_APP_SECRET", "Meta App secret", "", secret=True),
        Field("META_LOGIN_CONFIG_ID", "Meta Login for Business config ID", "only if your Meta app uses configurations"),
        Field("TIKTOK_CLIENT_KEY", "TikTok Client key", "developers.tiktok.com → your app"),
        Field("TIKTOK_CLIENT_SECRET", "TikTok Client secret", "", secret=True),
        Field("CM_TIKTOK_MODE", "TikTok posting", "inbox: drafts you post with one tap (works now) · direct: straight to the profile (private until TikTok audits your app)",
              choices=("inbox", "direct")),
        Field("CM_TIKTOK_PRIVACY", "TikTok direct-post privacy", "after the audit: PUBLIC_TO_EVERYONE",
              choices=("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY")),
        Field("CM_POST_WINDOW", "Posting hours", "scheduled posts land between these hours, e.g. 9-23"),
        Field("CM_STAGGER_HOURS", "Hours between pages", "the same clip goes out on different pages at least this far apart (default 2)"),
    ]),
    ("Use from your phone", [
        Field("CM_PHONE_ACCESS", "Phone access on home Wi-Fi", "restart after changing; Windows may ask to allow network access: click Allow",
              choices=("", "on")),
        Field("CM_APP_PASSWORD", "App password", "asked when you open the app on your phone", secret=True),
    ]),
    ("Notifications (phone)", [
        Field("CM_DISCORD_WEBHOOK", "Discord webhook URL", "Server settings → Integrations → Webhooks → New → Copy URL", secret=True),
        Field("CM_TELEGRAM_BOT_TOKEN", "Telegram bot token", "@BotFather → /newbot", secret=True),
        Field("CM_TELEGRAM_CHAT_ID", "Telegram chat id", "message your bot, then open api.telegram.org/bot<token>/getUpdates"),
    ]),
    ("Processing", [
        Field("CM_WHISPER_MODEL", "Speech-to-text model", "base = fast, small = better, medium = best but slow on CPU",
              choices=("base", "small", "medium")),
        Field("CM_WORKERS", "Parallel jobs", "2 is right for most PCs; 3-4 on a strong one", kind="number"),
        Field("CM_FAST_MODE_MINUTES", "Fast mode for videos longer than (minutes)",
              "long videos without captions: transcribe only the hottest parts (0 = always full)", kind="number"),
        Field("CM_LIVE_MAX_STREAMS", "Live streams recorded at once", "", kind="number"),
        Field("CM_MIN_CLIP_SECONDS", "Shortest clip (s)", "", kind="number"),
        Field("CM_MAX_CLIP_SECONDS", "Longest clip (s)", "Facebook Reels max 90", kind="number"),
        Field("CM_CANDIDATES_PER_SOURCE", "Clip ideas per video", "", kind="number"),
        Field("CM_KEEP_DAYS", "Delete work files after (days)", "downloads, audio and old renders; posted links are kept", kind="number"),
        Field("CM_WATCH_FOLDER", "Watch folder (your own videos)", r"e.g. C:\Users\you\Videos\Clip Machine: new videos are analyzed automatically"),
        Field("CM_WATCH_NICHE", "Watch folder niche", "niche name or number (default: your first niche)"),
        Field("CM_YTDLP_COOKIES_FROM_BROWSER", "YouTube sign-in from browser",
              "only if YouTube says 'confirm you're not a bot'", choices=("", "firefox", "edge", "chrome")),
    ]),
]
ALL_FIELDS = {f.key: f for _, fields in SECTIONS for f in fields}
_SAFE = re.compile(r"^[^\s#'\"]*$")


def current(path: Path = ENV_PATH) -> dict[str, str]:
    return parse_dotenv(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def masked(value: str) -> str:
    return ("••••" + value[-4:]) if len(value) > 8 else ("••••" if value else "")


def _quote(value: str) -> str:
    if _SAFE.match(value):
        return value
    if '"' in value and "'" not in value:
        return "'" + value + "'"
    return '"' + value.replace('"', "'") + '"'


def save(updates: dict[str, str | None], path: Path = ENV_PATH) -> list[str]:
    """Set (str) or remove (None) keys in .env, keeping every other line. Returns the keys changed."""
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    old = current(path)
    changed = [k for k, v in updates.items() if (v or "") != old.get(k, "")]
    pending = dict(updates)
    out: list[str] = []
    for line in lines:
        m = re.match(r"^\s*#?\s*([A-Z][A-Z0-9_]*)\s*=", line)
        if m and m.group(1) in pending:
            key = m.group(1)
            commented = line.lstrip().startswith("#")
            value = pending.pop(key)
            if value is None or value == "":
                out.append(line if commented else f"{key}=")
            else:
                out.append(f"{key}={_quote(value)}")
            continue
        out.append(line)
    extra = [(k, v) for k, v in pending.items() if v]
    if extra:
        out += ["", "# Added from the Settings page"] + [f"{k}={_quote(v)}" for k, v in extra]
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return changed
