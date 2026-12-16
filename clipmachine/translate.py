"""Translated versions of a clip for pages in other languages (Spanish, Portuguese...).

The voice stays original; subtitles, on-screen hooks, title and caption are translated by Claude once per clip and
language (cached in the Translation table), then the clip is re-rendered with the translated captions.
"""
from __future__ import annotations

import hashlib
import json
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
    out, i = [], 0
    for k, (a, b, _) in enumerate(spans):
        n = len(words) - i if k == len(spans) - 1 else round(len(words) * (b - a) / total)
        out.append((a, b, " ".join(words[i:i + n])))
        i += n
    return out


def lang_path(clip_id: int, lang: str, variant: int = 0) -> Path:
    return settings.renders_dir / (f"clip_{clip_id}_{lang}.mp4" if variant == 0 else f"clip_{clip_id}_{lang}_v{variant}.mp4")


def _key(clip: Clip, spans: list, hooks: list[str]) -> str:
    raw = json.dumps([round(clip.start, 2), round(clip.end, 2), [s[2] for s in spans], hooks, clip.title,
                      clip.caption_text, clip.context_note], ensure_ascii=False)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _clip_words(clip: Clip) -> list[Word]:
    from .pipeline import work_dir
    from .transcript import load_words

    path = work_dir(clip.source_id) / "words.json"
    if not path.exists():
        return []
    return [w for w in load_words(path) if w.end > clip.start and w.start < clip.end]


def get(clip_id: int, lang: str, call=None) -> dict:
    """{"lines": [(start, end, text)] on the source timeline, "hooks", "title", "caption", "context_note", "emphasis"}.
    Cached; Claude is called only when this clip (or its texts) changed."""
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
        return json.loads(row.data_json)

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
    out_hooks = [" ".join(str(h).split()) for h in data.get("hooks", []) if str(h).strip()]
    if not out_hooks:
        out_hooks = list(hooks)
    while len(out_hooks) < len(hooks):  # fewer came back: reuse the translated main hook
        out_hooks.append(out_hooks[0])
    result = {
        "lines": [list(x) for x in fit([str(x) for x in data.get("lines", [])], spans)] if spans else [],
        "hooks": out_hooks[:len(hooks)],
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
    for old in settings.renders_dir.glob(f"clip_{clip_id}_{lang}*.*"):  # renders of an older translation
        old.unlink(missing_ok=True)
    return result


def languages_for(clip: Clip) -> list[str]:
    """Languages of the active pages in this clip's niche that need a translated version."""
    from .db import Account, Source

    with session() as s:
        src = s.get(Source, clip.source_id)
        accs = s.exec(select(Account).where(Account.active == True, Account.niche_id == src.niche_id)).all()  # noqa: E712
    return sorted({a.language for a in accs if needs_translation(a.language)})


def existing(clip_id: int) -> dict[str, Path]:
    return {lang: p for lang in LANGUAGES if (p := lang_path(clip_id, lang)).exists()}


def estimate(seconds: float) -> float:
    from . import costs

    return costs.cost_of(int((seconds or 60) * costs.TOKENS_PER_VIDEO_SECOND * 2 + 2_000), 2_500)


__all__ = ["LANGUAGES", "chunks", "estimate", "existing", "fit", "get", "lang_path", "languages_for", "name",
           "needs_translation"]
