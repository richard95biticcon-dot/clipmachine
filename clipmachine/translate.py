"""Translated versions of a clip for pages in other languages (Spanish, Portuguese...).

The voice stays original; subtitles, on-screen hooks, title and caption are translated by Claude once per clip and
language (cached in the Translation table), then the clip is re-rendered with the translated captions.
"""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any

from sqlmodel import select

from .config import settings
from .db import Clip, Translation, session, utcnow
from .transcript import Word

LANGUAGES = {
    "es": "Spanish", "pt": "Portuguese (Brazil)", "fr": "French", "de": "German", "it": "Italian",
    "nl": "Dutch", "pl": "Polish", "tr": "Turkish", "id": "Indonesian", "ro": "Romanian",
}

PROMPT = """You localize short vertical clips (Shorts, Reels, TikTok) for a {language}-speaking audience.
The speaker's voice stays in the original language; your subtitles carry the meaning.

- Write how a native speaker would say it on social media, not word-for-word. Keep it short and punchy.
- Subtitle lines: return exactly as many lines as you get, in the same order, each one translating its line
  (they are timed to the speech). Keep each under ~45 characters where possible.
- Keep names, brands, numbers and currencies; never add facts, jokes or claims that aren't there.
- Hooks: the on-screen text in the first seconds, <= 8 words each, same order as given.
- Emphasis: 2-4 words from YOUR subtitle lines to color (numbers, names, the punchline word).
"""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "lines": {"type": "array", "items": {"type": "string"}},
        "hooks": {"type": "array", "items": {"type": "string"}},
        "title": {"type": "string"},
        "caption": {"type": "string"},
        "context_note": {"type": "string"},
        "emphasis": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["lines", "hooks", "title", "caption", "context_note", "emphasis"],
    "additionalProperties": False,
}


def name(lang: str) -> str:
    return LANGUAGES.get(lang, lang)


def needs_translation(lang: str) -> bool:
    return bool(lang) and lang.split("-")[0] != (settings.language or "en").split("-")[0]


def chunks(words: list[Word], max_words: int = 10, max_gap: float = 0.5) -> list[tuple[float, float, str]]:
    """Subtitle lines to translate: sentence pieces that never span a pause (so jump cuts can't split them)."""
    out, cur = [], []
    for w in words:
        if cur and (len(cur) >= max_words or w.start - cur[-1].end > max_gap or cur[-1].text[-1:] in ".?!"):
            out.append((cur[0].start, cur[-1].end, " ".join(x.text for x in cur)))
            cur = []
        cur.append(w)
    if cur:
        out.append((cur[0].start, cur[-1].end, " ".join(x.text for x in cur)))
    return out


def fit(lines: list[str], spans: list[tuple[float, float, str]]) -> list[tuple[float, float, str]]:
    """Pair translated lines with their timings. If the count came back different, spread the words by time."""
    if len(lines) == len(spans):
        return [(a, b, t.strip()) for (a, b, _), t in zip(spans, lines)]
    words = " ".join(lines).split()
    total = sum(b - a for a, b, _ in spans) or 1.0
    out, i, elapsed = [], 0, 0.0
    for a, b, _ in spans:  # cumulative boundaries: rounding never piles up at the end
        elapsed += b - a
        j = round(len(words) * elapsed / total)
        out.append((a, b, " ".join(words[i:j])))
        i = j
    return out


def lang_path(clip_id: int, lang: str, key: str, variant: int = 0) -> Path:
    """The translation's fingerprint is in the name: a changed translation can never reuse an old video."""
    base = f"clip_{clip_id}_{lang}_{key[:8]}"
    return settings.renders_dir / (f"{base}.mp4" if variant == 0 else f"{base}_v{variant}.mp4")


_locks: dict[tuple[int, str], threading.Lock] = {}
_locks_guard = threading.Lock()


def lock(clip_id: int, lang: str) -> threading.Lock:
    """One translation + render at a time per clip and language (publish jobs run in parallel)."""
    with _locks_guard:
        return _locks.setdefault((clip_id, lang), threading.Lock())


def _remove_old(clip_id: int, lang: str, key: str) -> None:
    for old in settings.renders_dir.glob(f"clip_{clip_id}_{lang}_*.*"):
        if not old.name.startswith(f"clip_{clip_id}_{lang}_{key[:8]}"):
            try:
                old.unlink()
            except OSError:
                pass  # in use (uploading): never reused anyway, cleanup gets it later


def _key(clip: Clip, spans: list, hooks: list[str]) -> str:
    raw = json.dumps([round(clip.start, 2), round(clip.end, 2), [s[2] for s in spans], hooks, clip.title,
                      clip.caption_text, clip.context_note], ensure_ascii=False)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _clip_words(clip: Clip) -> list[Word]:
    """The clip's words: from the video's transcript, else the ones transcribed when the clip was rendered."""
    from .pipeline import work_dir
    from .transcript import load_words

    for path in (work_dir(clip.source_id) / "words.json", work_dir(clip.source_id) / f"clip{clip.id}_words.json"):
        if path.exists():
            words = [w for w in load_words(path) if w.end > clip.start and w.start < clip.end]
            if words:
                return words
    return []


def get(clip_id: int, lang: str, call=None) -> dict:
    """{"lines": [(start, end, text)] on the source timeline, "hooks", "title", "caption", "context_note", "emphasis",
    "key"}. Cached; Claude is called only when this clip (or its texts) changed."""
    with lock(clip_id, lang):
        return _get(clip_id, lang, call)


def _get(clip_id: int, lang: str, call=None) -> dict:
    from . import costs
    from .errors import LLMError
    from .pipeline import clip_hooks

    with session() as s:
        clip = s.get(Clip, clip_id)
        if clip is None:
            raise ValueError(f"clip {clip_id} not found")
    spans = chunks(_clip_words(clip))
    hooks = clip_hooks(clip)
    key = _key(clip, spans, hooks)
    with session() as s:
        row = s.exec(select(Translation).where(Translation.clip_id == clip_id, Translation.lang == lang)).first()
    if row and row.key == key:
        return dict(json.loads(row.data_json), key=key)

    costs.check_budget()
    payload = {"language": name(lang), "title": clip.title, "hooks": hooks, "caption": clip.caption_text,
               "context_note": clip.context_note, "subtitle_lines": [s[2] for s in spans]}
    if call is None:
        from .llm import structured_call

        def call(system, user, schema):
            return structured_call(system, user, schema, max_tokens=8000)
    try:
        data, usage = call(PROMPT.format(language=name(lang)), json.dumps(payload, ensure_ascii=False, indent=1), SCHEMA)
    except LLMError as e:
        costs.record("translate", clip.source_id, e.usage)
        raise
    costs.record("translate", clip.source_id, usage)
    lines = [str(x) for x in data.get("lines", [])]
    if spans and not any(x.strip() for x in lines):
        raise LLMError("The translation came back without subtitles; try again", {})
    raw = [" ".join(str(h).split()) for h in data.get("hooks", [])]
    fallback = next((h for h in raw if h), "")
    out_hooks = []
    for i, h in enumerate(hooks):  # same positions as the original hooks (variant numbers depend on it)
        t = raw[i] if i < len(raw) else ""
        out_hooks.append(t if t else ("" if not h.strip() else (fallback or h)))
    result = {
        "lines": [list(x) for x in fit(lines, spans)] if spans else [],
        "hooks": out_hooks,
        "title": str(data.get("title", "")).strip() or clip.title,
        "caption": str(data.get("caption", "")).strip(),
        "context_note": str(data.get("context_note", "")).strip(),
        "emphasis": [str(w).strip() for w in data.get("emphasis", []) if str(w).strip()][:4],
    }
    with session() as s:
        row = s.exec(select(Translation).where(Translation.clip_id == clip_id, Translation.lang == lang)).first() or \
            Translation(clip_id=clip_id, lang=lang)
        row.key, row.data_json, row.created_at = key, json.dumps(result, ensure_ascii=False), utcnow()
        s.add(row)
        s.commit()
    _remove_old(clip_id, lang, key)
    return dict(result, key=key)


def ensure_render(clip_id: int, lang: str, variant: int = 0) -> tuple[dict, Path]:
    """The translation and its rendered video (made if missing), safe to call from parallel jobs."""
    from .pipeline import render_clip

    with lock(clip_id, lang):
        tr = _get(clip_id, lang)
        path = lang_path(clip_id, lang, tr["key"], variant)
        if not path.exists():
            render_clip(clip_id, variant, lang=lang, translation=tr)
    return tr, path


def languages_for(clip: Clip) -> list[str]:
    """Languages of the active pages in this clip's niche that need a translated version."""
    from .db import Account, Source

    with session() as s:
        src = s.get(Source, clip.source_id)
        accs = s.exec(select(Account).where(Account.active == True, Account.niche_id == src.niche_id)).all()  # noqa: E712
    return sorted({a.language for a in accs if needs_translation(a.language)})


def existing(clip_id: int) -> dict[str, Path]:
    """Translated videos already made for this clip (current translations only)."""
    with session() as s:
        rows = s.exec(select(Translation).where(Translation.clip_id == clip_id)).all()
    return {r.lang: p for r in rows if (p := lang_path(clip_id, r.lang, r.key)).exists()}


def estimate(seconds: float) -> float:
    from . import costs

    return costs.cost_of(int((seconds or 60) * costs.TOKENS_PER_VIDEO_SECOND * 2 + 2_000), 2_500)


__all__ = ["LANGUAGES", "chunks", "ensure_render", "estimate", "existing", "fit", "get", "lang_path", "languages_for",
           "lock", "name", "needs_translation"]
