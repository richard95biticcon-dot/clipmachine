"""Clip selection with Claude.

The transcript (with timestamps) + niche playbook + campaign rules + signal peaks go in;
a ranked list of self-contained clips with hooks, titles and context notes comes out.
Long streams are split into overlapping windows that are scored in parallel.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import anthropic
from pydantic import BaseModel, PrivateAttr, ValidationError

from .config import settings
from .signals import Peak, heat_at
from .transcript import Word, fmt_ts, parse_ts, slice_words, to_timed_text

log = logging.getLogger(__name__)

WINDOW_SECONDS = 45 * 60
OVERLAP_SECONDS = 2 * 60

SYSTEM_PROMPT = """You are the head editor of a short-form clip channel (TikTok, Instagram Reels, YouTube Shorts).
You read timestamped transcripts of long videos and live streams and pick the moments that will
hold a scrolling viewer, then package them.

A great clip:
- opens on a hook: the first 1-2 seconds already contain tension, a bold claim, a question, or action
- stands alone: a stranger understands it without the rest of the video
- has a payoff: a punchline, reveal, reaction, answer or strong conclusion before it ends
- has energy: emotion, conflict, surprise, humor, or a concrete, useful insight

Rules:
- Start on the first word of a sentence and end right after the payoff. Never end mid-sentence.
- Use timestamps exactly in the transcript's format (mm:ss or h:mm:ss). Pick precise starts inside lines when needed.
- Respect the duration limits you are given.
- Don't pick moments that are only funny with visuals you can't see, unless the transcript makes the reaction clear.
- Platforms reward originality, not plain re-uploads. For every clip write a `context_note`: one short line of
  genuine context or commentary (who, what's at stake, why it matters) that we add on top of the clip.
- Never invent quotes. The hook and title must be faithful to what is actually said.
- Give 2 alternative hooks that take a different angle (stakes / curiosity / outcome) for A/B tests across pages,
  and 2-4 key words (numbers, names, the punchline word) to color in the captions.
- Score honestly, 0-100. Most moments in a stream are not clip-worthy; return fewer clips rather than weak ones.
"""

CLIP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start": {"type": "string", "description": "Clip start timestamp, transcript format"},
                    "end": {"type": "string", "description": "Clip end timestamp, transcript format"},
                    "title": {"type": "string", "description": "Post title, <= 70 chars, no clickbait lies"},
                    "hook": {"type": "string", "description": "On-screen hook text, <= 8 words"},
                    "context_note": {"type": "string", "description": "One line of added context/commentary"},
                    "caption": {"type": "string", "description": "Post caption, 1-2 sentences"},
                    "hashtags": {"type": "array", "items": {"type": "string"}},
                    "score": {"type": "integer", "description": "Virality score 0-100"},
                    "reason": {"type": "string", "description": "Why this works, one sentence"},
                    "alt_hooks": {"type": "array", "items": {"type": "string"},
                                  "description": "2 different alternative hooks (max 8 words) for A/B testing"},
                    "emphasis": {"type": "array", "items": {"type": "string"},
                                 "description": "2-4 single key words from the transcript to highlight in captions"},
                },
                "required": ["start", "end", "title", "hook", "context_note", "caption", "hashtags", "score", "reason",
                             "alt_hooks", "emphasis"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["clips"],
    "additionalProperties": False,
}


class _ClipOut(BaseModel):
    start: str
    end: str
    title: str
    hook: str
    context_note: str
    caption: str
    hashtags: list[str]
    score: int
    reason: str
    alt_hooks: list[str] = []
    emphasis: list[str] = []


class _Response(BaseModel):
    clips: list[_ClipOut]
    _usage: dict = PrivateAttr(default_factory=dict)  # tokens actually billed for this call


@dataclass
class Candidate:
    start: float
    end: float
    title: str
    hook: str
    context_note: str
    caption: str
    hashtags: list[str]
    score: float
    reason: str
    transcript: str = ""
    signals: list[str] = field(default_factory=list)
    alt_hooks: list[str] = field(default_factory=list)
    emphasis: list[str] = field(default_factory=list)


@dataclass
class PickRequest:
    words: list[Word]
    source_title: str
    creator: str = ""
    niche_name: str = ""
    niche_style: str = ""
    campaign_rules: str = ""
    peaks: list[Peak] = field(default_factory=list)
    heatmap: list[dict] = field(default_factory=list)
    max_clips: int = 8
    min_seconds: int = 15
    max_seconds: int = 90
    winners: str = ""  # our best-performing past clips in this niche (learning loop)
    usage: dict = field(default_factory=dict)  # filled by pick_clips: total billed tokens


def _call_claude(client: anthropic.Anthropic, system: str, user: str) -> _Response:
    from .llm import structured_call

    from .errors import LLMError

    data, usage = structured_call(system, user, CLIP_SCHEMA, client=client)
    try:
        out = _Response.model_validate(data)
    except ValidationError as e:
        raise LLMError(f"Clip picker returned invalid JSON: {e}", usage) from e
    out._usage = usage
    return out


GAP_SECONDS = 10 * 60  # a silence this long means "not transcribed" (fast mode), not a pause


def _windows(words: list[Word]) -> list[tuple[float, float]]:
    """Time ranges sent to the model, each holding at most ~47 min of *transcript*.

    Continuous transcripts are cut into overlapping 45-minute windows. Sparse ones (fast mode: only the
    hottest parts of a long VOD were transcribed) are packed together, so 40 minutes of scattered moments
    cost one call, not one call per moment.
    """
    if not words:
        return []
    limit = WINDOW_SECONDS + OVERLAP_SECONDS
    chunks: list[tuple[float, float]] = []
    start, prev = 0.0 if words[0].start < GAP_SECONDS else words[0].start, words[0].end
    for w in words[1:]:
        if w.start - prev > GAP_SECONDS:
            chunks.append((start, prev))
            start = w.start
        prev = w.end
    chunks.append((start, prev))
    pieces: list[tuple[float, float]] = []
    for a, b in chunks:
        if b - a <= limit:
            pieces.append((a, b))
            continue
        t = a
        while t < b:
            pieces.append((t, min(b, t + limit)))
            t += WINDOW_SECONDS
    out: list[tuple[float, float]] = []
    content = 0.0
    for a, b in pieces:
        if out and len(chunks) > 1 and content + (b - a) <= limit and a > out[-1][1]:
            out[-1] = (out[-1][0], b)
            content += b - a
        else:
            out.append((a, b))
            content = b - a
    return out


def _build_user_prompt(req: PickRequest, w0: float, w1: float, n: int) -> str:
    seg_words = slice_words(req.words, w0, w1)
    peaks = [p for p in req.peaks if p.end > w0 and p.start < w1]
    parts = [
        f"Niche: {req.niche_name or 'general'}",
        f"Source: {req.source_title}" + (f" (creator: {req.creator})" if req.creator else ""),
    ]
    if req.niche_style:
        parts.append(f"What performs in this niche:\n{req.niche_style}")
    if req.campaign_rules:
        parts.append(f"Campaign rules the clips must follow:\n{req.campaign_rules}")
    if req.winners:
        parts.append("Our best-performing clips in this niche so far (learn the pattern, don't copy them):\n" + req.winners)
    if peaks:
        parts.append(
            "Audience/audio signals in this part (strong hints, not orders):\n"
            + "\n".join(f"- {p.label()}" for p in peaks)
        )
    parts.append(
        f"Pick up to {n} clips between {req.min_seconds}s and {req.max_seconds}s long "
        f"from this section ({fmt_ts(w0)} to {fmt_ts(w1)})."
    )
    parts.append("<transcript>\n" + to_timed_text(seg_words) + "\n</transcript>")
    return "\n\n".join(parts)


def _snap(words: list[Word], start: float, end: float) -> tuple[float, float]:
    """Snap to word boundaries so we never cut a word in half."""
    if not words:
        return start, end
    starts = [w for w in words if w.start >= start - 1.0]
    s = starts[0].start if starts else start
    ends = [w for w in words if w.end <= end + 1.0]
    e = ends[-1].end if ends else end
    return max(0.0, s - 0.1), e + 0.25


def _iou(a: Candidate, b: Candidate) -> float:
    inter = max(0.0, min(a.end, b.end) - max(a.start, b.start))
    union = max(a.end, b.end) - min(a.start, b.start)
    return inter / union if union else 0.0


def pick_clips(
    req: PickRequest,
    client: Optional[anthropic.Anthropic] = None,
    call: Callable[[anthropic.Anthropic, str, str], _Response] = _call_claude,
) -> list[Candidate]:
    if not req.words:
        raise RuntimeError("No transcript available for this source")
    client = client or anthropic.Anthropic()
    windows = _windows(req.words)
    per_window = max(2, min(req.max_clips, round(req.max_clips * 1.5 / len(windows)) + 1))

    def run_full(win: tuple[float, float]) -> _Response:
        return call(client, SYSTEM_PROMPT, _build_user_prompt(req, *win, per_window))

    def add_usage(u: dict) -> None:
        for k, v in (u or {}).items():
            req.usage[k] = req.usage.get(k, 0) + v

    responses, errors = [], []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for fut in [pool.submit(run_full, w) for w in windows]:
            try:
                r = fut.result()
                add_usage(getattr(r, "_usage", {}))
                responses.append(r)
            except Exception as e:  # keep the windows that worked; their cost still counts
                add_usage(getattr(e, "usage", {}))
                errors.append(e)
    if errors and not responses:
        raise errors[0]
    if errors:
        log.warning("%d of %d transcript windows failed (%s); keeping the rest", len(errors), len(windows), errors[0])
    results = [r.clips for r in responses]

    cands: list[Candidate] = []
    for out in (c for batch in results for c in batch):
        try:
            s, e = parse_ts(out.start), parse_ts(out.end)
        except ValueError:
            continue
        if e <= s:
            continue
        s, e = _snap(req.words, s, e)
        dur = e - s
        if dur < req.min_seconds * 0.8 or dur > req.max_seconds * 1.15:
            continue
        heat = heat_at(req.heatmap, s, e)
        sig = [p.label() for p in req.peaks if p.end > s and p.start < e]
        score = float(out.score) + 15.0 * heat + (5.0 if sig else 0.0)
        cands.append(
            Candidate(
                start=s,
                end=e,
                title=out.title.strip(),
                hook=out.hook.strip(),
                context_note=out.context_note.strip(),
                caption=out.caption.strip(),
                hashtags=[h.lstrip("#").strip() for h in out.hashtags if h.strip()],
                score=round(min(score, 100.0), 1),
                reason=out.reason.strip(),
                transcript=" ".join(w.text for w in slice_words(req.words, s, e)),
                signals=sig,
                alt_hooks=[h.strip() for h in out.alt_hooks if h.strip() and h.strip() != out.hook.strip()][:2],
                emphasis=[w.strip() for w in out.emphasis if w.strip()][:4],
            )
        )

    # Dedupe overlapping picks (window overlap or near-duplicates), keep the best.
    cands.sort(key=lambda c: c.score, reverse=True)
    kept: list[Candidate] = []
    for c in cands:
        if all(_iou(c, k) < 0.4 for k in kept):
            kept.append(c)
    return kept[: req.max_clips]


# --- re-hook: fresh hook ideas for one clip (cheap: one short transcript) ---------------

REHOOK_PROMPT = """You write the on-screen hook text for short vertical clips (Shorts, Reels, TikTok).
The hook is shown during the first seconds and decides whether a scrolling viewer stays.

Write hooks that:
- are <= 8 words, plain words, no hashtags, at most one emoji
- each take a different angle: stakes ("He bet everything on..."), curiosity gap ("Nobody expected what he said next"),
  outcome/number first ("$2M gone in 6 months"), or a direct question to the viewer
- stay faithful to what is actually said in the clip: never invent quotes, numbers or events
- differ clearly from the hooks we already tried
"""

REHOOK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "hooks": {"type": "array", "items": {"type": "string"}, "description": "3 new hooks, best first"},
        "emphasis": {"type": "array", "items": {"type": "string"},
                     "description": "2-4 words from the transcript to color in the captions"},
    },
    "required": ["hooks", "emphasis"],
    "additionalProperties": False,
}


def rehook_prompt(title: str, transcript: str, tried: list[str], niche: str = "", winners: str = "") -> str:
    parts = [f"Niche: {niche}" if niche else "", f"Clip title: {title}", f"Clip transcript:\n{transcript[:6000]}",
             "Hooks we already tried (write different ones):\n" + "\n".join(f"- {h}" for h in tried if h)]
    if winners:
        parts.append("Our best-performing clips in this niche (learn the pattern, don't copy):\n" + winners)
    return "\n\n".join(p for p in parts if p)


def rehook(title: str, transcript: str, tried: list[str], niche: str = "", winners: str = "",
           call=None) -> tuple[list[str], list[str], dict]:
    """Returns (new hooks, emphasis words, billed usage)."""
    from .llm import structured_call

    call = call or (lambda s, u, sch: structured_call(s, u, sch, max_tokens=4000))
    data, usage = call(REHOOK_PROMPT, rehook_prompt(title, transcript, tried, niche, winners), REHOOK_SCHEMA)
    seen = {h.strip().lower() for h in tried if h}
    hooks = []
    for h in data.get("hooks", []):
        h = " ".join(str(h).split())[:80]
        if h and h.lower() not in seen:
            seen.add(h.lower())
            hooks.append(h)
    return hooks[:3], [str(w).strip() for w in data.get("emphasis", []) if str(w).strip()][:4], usage
