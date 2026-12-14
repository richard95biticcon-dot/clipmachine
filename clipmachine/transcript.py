"""Word-level transcripts: parsing platform captions and local Whisper fallback."""
from __future__ import annotations

import html
import json
import logging
import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger(__name__)


@dataclass
class Word:
    start: float
    end: float
    text: str


def save_words(words: list[Word], path: Path) -> None:
    path.write_text(json.dumps([asdict(w) for w in words]))


def load_words(path: Path) -> list[Word]:
    if not path.exists():
        return []
    return [Word(**w) for w in json.loads(path.read_text())]


def parse_json3(data: dict[str, Any]) -> list[Word]:
    """Parse YouTube's json3 caption format into timed words.

    Each event has tStartMs/dDurationMs and segs[{utf8, tOffsetMs}]. Auto captions carry
    per-word offsets; manual captions usually carry one seg per line (we split evenly).
    """
    words: list[Word] = []
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs:
            continue
        t0 = ev.get("tStartMs", 0) / 1000.0
        dur = ev.get("dDurationMs", 0) / 1000.0
        ev_end = t0 + dur
        pieces: list[tuple[float, str]] = []
        for seg in segs:
            text = html.unescape(seg.get("utf8", "")).replace("\n", " ")
            if not text.strip():
                continue
            pieces.append((t0 + seg.get("tOffsetMs", 0) / 1000.0, text))
        if not pieces:
            continue
        if len(pieces) == 1 and len(pieces[0][1].split()) > 1:
            # One seg containing a whole line: distribute words evenly over the event.
            toks = pieces[0][1].split()
            step = (dur or 0.3 * len(toks)) / len(toks)
            for i, tok in enumerate(toks):
                words.append(Word(t0 + i * step, t0 + (i + 1) * step, tok))
            continue
        for i, (ts, text) in enumerate(pieces):
            end = pieces[i + 1][0] if i + 1 < len(pieces) else (ev_end if ev_end > ts else ts + 0.4)
            for tok in text.split():
                words.append(Word(ts, max(end, ts + 0.05), tok))
    # Clean: drop sound tags like [Music], merge exact duplicates from rolling captions.
    cleaned: list[Word] = []
    for w in words:
        if re.fullmatch(r"\[.*\]", w.text):
            continue
        if cleaned and cleaned[-1].text == w.text and abs(cleaned[-1].start - w.start) < 0.01:
            continue
        cleaned.append(w)
    # Make sure ends never overlap the next word's start.
    for a, b in zip(cleaned, cleaned[1:]):
        if a.end > b.start:
            a.end = max(a.start + 0.05, b.start)
    return cleaned


_whisper_models: dict = {}
_whisper_lock = threading.Lock()


def whisper_transcribe(audio: Path, model_size: str = "small", device: str = "auto") -> list[Word]:
    """Local transcription with faster-whisper (optional dependency). The model is loaded once."""
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError as e:  # pragma: no cover - optional
        raise RuntimeError(
            "No platform captions for this video and faster-whisper is not installed. "
            "Run: pip install faster-whisper"
        ) from e
    with _whisper_lock:
        key = (model_size, device)
        if key not in _whisper_models:
            _whisper_models[key] = WhisperModel(model_size, device=device, compute_type="auto")
        model = _whisper_models[key]
    segments, _info = model.transcribe(str(audio), word_timestamps=True, vad_filter=True)
    words: list[Word] = []
    for seg in segments:
        for w in seg.words or []:
            text = w.word.strip()
            if text:
                words.append(Word(float(w.start), float(w.end), text))
    return words


def slice_words(words: Iterable[Word], start: float, end: float) -> list[Word]:
    return [w for w in words if w.end > start and w.start < end]


def to_timed_text(words: list[Word], every: float = 5.0) -> str:
    """Render words as lines prefixed with [mm:ss] roughly every `every` seconds.

    Compact enough to send a multi-hour stream to the model in one go.
    """
    lines: list[str] = []
    cur: list[str] = []
    line_start = None
    for w in words:
        if line_start is None:
            line_start = w.start
        cur.append(w.text)
        if w.end - line_start >= every:
            lines.append(f"[{fmt_ts(line_start)}] {' '.join(cur)}")
            cur, line_start = [], None
    if cur and line_start is not None:
        lines.append(f"[{fmt_ts(line_start)}] {' '.join(cur)}")
    return "\n".join(lines)


def fmt_ts(t: float) -> str:
    t = max(0, int(round(t)))
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def parse_ts(value: str) -> float:
    """'1:02:03' / '02:03' / '123.5' -> seconds."""
    value = value.strip()
    if ":" not in value:
        return float(value)
    total = 0.0
    for part in value.split(":"):
        total = total * 60 + float(part)
    return total
