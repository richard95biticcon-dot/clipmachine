"""Runtime settings, read from environment variables (or a .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader so we don't need python-dotenv."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


ROOT = Path(__file__).resolve().parent.parent
_load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(_env("CM_DATA_DIR", str(ROOT / "data"))))
    base_url: str = field(default_factory=lambda: _env("CM_BASE_URL", "http://localhost:8000"))

    # Claude (clip selection). Credentials come from ANTHROPIC_API_KEY or `ant auth login`.
    claude_model: str = field(default_factory=lambda: _env("CM_CLAUDE_MODEL", "claude-opus-5-5"))
    claude_effort: str = field(default_factory=lambda: _env("CM_CLAUDE_EFFORT", "medium"))

    # Discovery
    youtube_api_key: str = field(default_factory=lambda: _env("YOUTUBE_API_KEY"))
    twitch_client_id: str = field(default_factory=lambda: _env("TWITCH_CLIENT_ID"))
    twitch_client_secret: str = field(default_factory=lambda: _env("TWITCH_CLIENT_SECRET"))

    # Publishing
    google_client_secrets: Path = field(
        default_factory=lambda: Path(_env("GOOGLE_CLIENT_SECRETS", str(ROOT / "client_secret.json")))
    )

    # Transcription fallback (only used when the platform has no captions)
    whisper_model: str = field(default_factory=lambda: _env("CM_WHISPER_MODEL", "small"))
    whisper_device: str = field(default_factory=lambda: _env("CM_WHISPER_DEVICE", "auto"))

    # Rendering
    caption_font: str = field(default_factory=lambda: _env("CM_CAPTION_FONT", "DejaVu Sans"))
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
