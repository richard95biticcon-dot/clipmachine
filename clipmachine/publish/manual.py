from __future__ import annotations

import re
import shutil
from pathlib import Path

from ..config import settings
from ..db import Account, Clip, Post
from . import PublishResult


def _slug(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", value).strip("-").lower() or "account"


class ManualPublisher:
    name = "manual"

    def publish(self, clip: Clip, account: Account, post: Post, title: str, description: str, tags: list[str]) -> PublishResult:
        folder = settings.exports_dir / f"{account.platform}_{_slug(account.handle)}"
        folder.mkdir(parents=True, exist_ok=True)
        video = folder / f"post{post.id}_clip{clip.id}.mp4"
        shutil.copyfile(Path(clip.render_path), video)
        caption = description.strip()
        hashtags = " ".join(f"#{t}" for t in tags)
        (folder / f"post{post.id}_clip{clip.id}.txt").write_text(f"{title}\n\n{caption}\n\n{hashtags}\n", encoding="utf-8")
        return PublishResult(status="exported", note=str(video))
