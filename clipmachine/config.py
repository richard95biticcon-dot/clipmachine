"""Runtime settings, read from environment variables (or a .env file)."""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path


def parse_dotenv(text: str) -> dict[str, str]:
    """KEY=value lines; '# comments' (whole-line or after a space) ignored; quotes optional; empty values skipped."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value[:1] in ("'", '"') and value[:1] in value[1:]:
            value = value[1:value.index(value[0], 1)]
        else:
            value = re.split(r"(?:^|\s)#", value, maxsplit=1)[0].strip()
        if key.strip() and value:
            out[key.strip()] = value
    return out


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader so we don't need python-dotenv. Real environment variables win."""
    if not path.exists():
        return
    for key, value in parse_dotenv(path.read_text(encoding="utf-8-sig")).items():
        os.environ.setdefault(key, value)


ROOT = Path(__file__).resolve().parent.parent
_load_dotenv(ROOT / ".env")


# A bold-capable font that ships with each OS (override with CM_CAPTION_FONT).
_DEFAULT_FONT = "Arial" if sys.platform in ("win32", "darwin") else "DejaVu Sans"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(_env("CM_DATA_DIR", str(ROOT / "data"))))
    base_url: str = field(default_factory=lambda: _env("CM_BASE_URL", "http://localhost:8000"))

    # Claude (clip selection). Credentials come from ANTHROPIC_API_KEY or `ant auth login`.
    claude_model: str = field(default_factory=lambda: _env("CM_CLAUDE_MODEL", "claude-opus-5-5"))
    claude_effort: str = field(default_factory=lambda: _env("CM_CLAUDE_EFFORT", "medium"))
    # Spending: what you loaded on the Claude Console, and a hard daily stop for automatic AI work.
    claude_budget_usd: float = field(default_factory=lambda: float(_env("CM_CLAUDE_BUDGET_USD", "0") or 0))
    claude_daily_cap_usd: float = field(default_factory=lambda: float(_env("CM_CLAUDE_DAILY_CAP_USD", "10") or 0))
    language: str = field(default_factory=lambda: _env("CM_LANGUAGE", "en"))
    region: str = field(default_factory=lambda: _env("CM_REGION", "US"))

    # Discovery
    youtube_api_key: str = field(default_factory=lambda: _env("YOUTUBE_API_KEY"))
    twitch_client_id: str = field(default_factory=lambda: _env("TWITCH_CLIENT_ID"))
    twitch_client_secret: str = field(default_factory=lambda: _env("TWITCH_CLIENT_SECRET"))

    # Publishing
    google_client_secrets: Path = field(
        default_factory=lambda: Path(_env("GOOGLE_CLIENT_SECRETS", str(ROOT / "client_secret.json")))
    )
    # Meta (Instagram + Facebook one-click publishing): your own Meta developer app.
    meta_app_id: str = field(default_factory=lambda: _env("META_APP_ID"))
    meta_app_secret: str = field(default_factory=lambda: _env("META_APP_SECRET"))
    meta_config_id: str = field(default_factory=lambda: _env("META_LOGIN_CONFIG_ID"))  # Facebook Login for Business
    meta_api_version: str = field(default_factory=lambda: _env("META_API_VERSION", "v27.0"))
    # TikTok (Content Posting API): your own TikTok developer app. inbox = drafts you post with one tap (no audit
    # needed); direct = straight to the profile (private until TikTok audits your app).
    tiktok_client_key: str = field(default_factory=lambda: _env("TIKTOK_CLIENT_KEY"))
    tiktok_client_secret: str = field(default_factory=lambda: _env("TIKTOK_CLIENT_SECRET"))
    tiktok_mode: str = field(default_factory=lambda: _env("CM_TIKTOK_MODE", "inbox"))
    tiktok_privacy: str = field(default_factory=lambda: _env("CM_TIKTOK_PRIVACY", "PUBLIC_TO_EVERYONE"))
    # Alternative to the JSON file: paste the OAuth client's ID + secret into .env.
    google_client_id: str = field(default_factory=lambda: _env("GOOGLE_CLIENT_ID"))
    google_client_secret: str = field(default_factory=lambda: _env("GOOGLE_CLIENT_SECRET"))

    # Transcription fallback (only used when the platform has no captions)
    whisper_model: str = field(default_factory=lambda: _env("CM_WHISPER_MODEL", "small"))
    # Windows: "auto" can crash the whole app when CUDA is half-installed (missing cuDNN), so default to CPU there.
    whisper_device: str = field(default_factory=lambda: _env("CM_WHISPER_DEVICE", "cpu" if sys.platform == "win32" else "auto"))

    # Rendering
    caption_font: str = field(default_factory=lambda: _env("CM_CAPTION_FONT", _DEFAULT_FONT))
    max_clip_seconds: int = field(default_factory=lambda: int(_env("CM_MAX_CLIP_SECONDS", "90")))
    min_clip_seconds: int = field(default_factory=lambda: int(_env("CM_MIN_CLIP_SECONDS", "15")))
    candidates_per_source: int = field(default_factory=lambda: int(_env("CM_CANDIDATES_PER_SOURCE", "8")))

    @property
    def db_url(self) -> str:
        return _env("CM_DB_URL", f"sqlite:///{self.data_dir / 'clipmachine.db'}")

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def renders_dir(self) -> Path:
        return self.data_dir / "renders"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def tokens_dir(self) -> Path:
        return self.data_dir / "tokens"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.work_dir, self.renders_dir, self.exports_dir, self.tokens_dir):
            d.mkdir(parents=True, exist_ok=True)


settings = Settings()
