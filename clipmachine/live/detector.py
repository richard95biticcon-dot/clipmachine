"""Real-time "something just happened" detectors for live streams."""
from __future__ import annotations

import re
import statistics
from collections import deque
from dataclasses import dataclass
from typing import Optional

HYPE = {
    "kekw", "lul", "lol", "lmao", "lmfao", "omegalul", "icant", "pog", "pogchamp", "poggers", "pogu", "w", "l",
    "wtf", "holy", "nah", "noway", "sheesh", "monkas", "omg", "bruh", "dead", "ayo", "💀", "😂", "🤣", "😭", "🔥",
}
_TOKEN = re.compile(r"[\w']+|[^\w\s]", re.UNICODE)


def is_hype(text: str) -> bool:
    t = text.lower()
    if "clip" in t or "no way" in t or t.count("?") >= 3:
        return True
    return any(tok in HYPE for tok in _TOKEN.findall(t))


def is_clip_call(text: str) -> bool:
    return "clip" in text.lower()


@dataclass
class Trigger:
    at: float  # unix time of the moment (a few seconds before chat reacted)
    kind: str
    score: float
    detail: str


class ChatSpikeDetector:
    """Fires when chat speed jumps well above its recent normal, or chat starts asking for a clip."""

    def __init__(self, window: float = 10.0, history: float = 300.0, ratio: float = 2.5, min_msgs: int = 12,
                 cooldown: float = 90.0, warmup: float = 60.0, clip_calls: int = 4, reaction_delay: float = 5.0):
        self.window, self.history, self.ratio, self.min_msgs = window, history, ratio, min_msgs
        self.cooldown, self.warmup, self.clip_calls, self.reaction_delay = cooldown, warmup, clip_calls, reaction_delay
        self.events: deque[tuple[float, bool, bool]] = deque()
        self.started: Optional[float] = None
        self.last_trigger = float("-inf")

    def add(self, ts: float, text: str) -> None:
        if self.started is None:
            self.started = ts
        self.events.append((ts, is_hype(text), is_clip_call(text)))

    def stats(self, now: float) -> tuple[int, float]:
        """(messages in the current window, normal messages per window)."""
        recent = sum(1 for e in self.events if e[0] >= now - self.window)
        older = [e for e in self.events if e[0] < now - self.window]
        if not older or self.started is None:
            return recent, 0.0
        span = max(self.window, min(self.history, now - self.started) - self.window)
        return recent, len(older) / span * self.window

    def check(self, now: float) -> Optional[Trigger]:
        while self.events and self.events[0][0] < now - self.history:
            self.events.popleft()
        if self.started is None or now - self.started < self.warmup or now - self.last_trigger < self.cooldown:
            return None
        recent = [e for e in self.events if e[0] >= now - self.window]
        n, baseline = self.stats(now)
        clip_calls = sum(1 for e in recent if e[2])
        ratio = n / max(baseline, 1.0)
        if not ((n >= self.min_msgs and ratio >= self.ratio) or clip_calls >= self.clip_calls):
            return None
        self.last_trigger = now
        hype = sum(1 for e in recent if e[1]) / n if n else 0.0
        burst_start = min(e[0] for e in recent)
        detail = f"chat {n} msgs/{self.window:.0f}s ({ratio:.1f}x normal, {hype:.0%} hype)"
        if clip_calls:
            detail += f", {clip_calls}x 'clip'"
        return Trigger(at=burst_start - self.reaction_delay, kind="chat_spike", score=round(ratio * (1 + hype), 2), detail=detail)


class LoudnessDetector:
    """Fires when a segment is much louder than the stream's recent median (yelling, screaming, hype)."""

    def __init__(self, jump_db: float = 9.0, history: int = 90, min_history: int = 15, cooldown: float = 90.0):
        self.jump_db, self.min_history, self.cooldown = jump_db, min_history, cooldown
        self.levels: deque[float] = deque(maxlen=history)
        self.last_trigger = float("-inf")

    def add(self, seg_start: float, seg_end: float, level_db: float) -> Optional[Trigger]:
        trig = None
        if len(self.levels) >= self.min_history and seg_start - self.last_trigger >= self.cooldown:
            base = statistics.median(self.levels)
            if level_db - base >= self.jump_db:
                self.last_trigger = seg_start
                trig = Trigger(at=(seg_start + seg_end) / 2, kind="loudness", score=round(level_db - base, 1),
                               detail=f"audio +{level_db - base:.0f} dB over normal")
        self.levels.append(level_db)
        return trig
