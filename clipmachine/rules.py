"""Campaign rules: read the creator's rules text, then check and fix posts so they qualify for payment.

Campaigns (Content Rewards, Whop...) only pay for posts that follow their rules. From the free-form rules text we pick
out what can be checked automatically (free, no AI):
- length limits ("min 15s", "15-60 seconds", "under 1 minute")
- tags to include ("tag @kai", "#kaiclips") -> added to the caption automatically
- platforms ("TikTok only", "only on YouTube Shorts and Instagram")
Everything else stays as text for you (and is given to the AI when it picks clips).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

PLATFORM_WORDS = {
    "tiktok": "tiktok", "tik tok": "tiktok", "instagram": "instagram", "reels": "instagram", "ig": "instagram",
    "youtube": "youtube", "shorts": "youtube", "yt": "youtube", "facebook": "facebook", "fb": "facebook",
    "x": "x", "twitter": "x",
}
_UNIT = r"(s|sec|secs|seconds?|m|min|mins|minutes?)\b"
_PLAT = r"(tik\s?tok|instagram|reels|ig|youtube|shorts|yt|facebook|fb|twitter)"


def _seconds(n: str, unit: str) -> int:
    return int(float(n) * (60 if unit.lower().startswith("m") else 1))


@dataclass
class Rules:
    min_seconds: Optional[int] = None
    max_seconds: Optional[int] = None
    mentions: list[str] = field(default_factory=list)  # without @
    hashtags: list[str] = field(default_factory=list)  # without #
    platforms: list[str] = field(default_factory=list)  # empty = any
    text: str = ""

    @property
    def empty(self) -> bool:
        return not (self.min_seconds or self.max_seconds or self.mentions or self.hashtags or self.platforms)

    def summary(self) -> str:
        parts = []
        if self.min_seconds and self.max_seconds:
            parts.append(f"{self.min_seconds}–{self.max_seconds} s")
        elif self.min_seconds:
            parts.append(f"at least {self.min_seconds} s")
        elif self.max_seconds:
            parts.append(f"at most {self.max_seconds} s")
        tags = [f"@{m}" for m in self.mentions] + [f"#{h}" for h in self.hashtags]
        if tags:
            parts.append("adds " + " ".join(tags))
        if self.platforms:
            parts.append("only " + ", ".join(self.platforms))
        return " · ".join(parts)


def parse(text: str) -> Rules:
    t = (text or "").replace("–", "-").replace("—", "-")
    low = t.lower()
    r = Rules(text=text or "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:" + _UNIT + r")?\s*(?:-|to)\s*(\d+(?:\.\d+)?)\s*" + _UNIT, low)
    if m:
        unit = m.group(4)
        r.min_seconds, r.max_seconds = _seconds(m.group(1), m.group(2) or unit), _seconds(m.group(3), unit)
    m = re.search(r"(?:min(?:imum)?|at least|longer than|over|more than)\s*(?:length|duration|of|:|\s)*\s*(\d+(?:\.\d+)?)\s*" + _UNIT, low) \
        or re.search(r"(\d+(?:\.\d+)?)\s*" + _UNIT + r"\s*(?:min(?:imum)?|or (?:longer|more))\b", low)
    if m:
        r.min_seconds = _seconds(m.group(1), m.group(2))
    m = re.search(r"(?:max(?:imum)?|at most|under|no longer than|shorter than|less than|up to)\s*(?:length|duration|of|:|\s)*\s*(\d+(?:\.\d+)?)\s*" + _UNIT, low) \
        or re.search(r"(\d+(?:\.\d+)?)\s*" + _UNIT + r"\s*(?:max(?:imum)?|or (?:shorter|less))\b", low)
    if m:
        r.max_seconds = _seconds(m.group(1), m.group(2))
    if r.min_seconds and r.max_seconds and r.min_seconds > r.max_seconds:
        r.min_seconds, r.max_seconds = r.max_seconds, r.min_seconds
    r.mentions = list(dict.fromkeys(re.findall(r"(?<![\w.@])@([A-Za-z0-9_](?:[A-Za-z0-9_.]{0,28}[A-Za-z0-9_])?)", t)))
    r.hashtags = list(dict.fromkeys(re.findall(r"(?<![\w#&])#([A-Za-z0-9_]{2,40})", t)))
    for sentence in re.split(r"[.\n;!]", low):
        if "only" not in sentence:
            continue
        m = re.search(_PLAT + r"(?:[\s,/&]+(?:and\s+|or\s+)?" + _PLAT + r")*\s+only\b", sentence) \
            or re.search(r"\bonly\s+(?:on\s+|post\s+(?:on|to)\s+|for\s+)?" + _PLAT + r"(?:[\s,/&]+(?:and\s+|or\s+)?" + _PLAT + r")*", sentence)
        if m:
            words = re.findall(_PLAT, m.group(0))
            r.platforms = list(dict.fromkeys(PLATFORM_WORDS[re.sub(r"\s", " ", w)] for w in words))
            break
    return r


def problems(rules: Rules, duration: float, platform: str = "") -> list[str]:
    """What would stop this post from counting for the campaign."""
    out = []
    if rules.min_seconds and duration < rules.min_seconds - 0.5:
        out.append(f"the campaign wants clips of at least {rules.min_seconds} s; this one is {duration:.0f} s")
    if rules.max_seconds and duration > rules.max_seconds + 0.5:
        out.append(f"the campaign allows at most {rules.max_seconds} s; this one is {duration:.0f} s")
    if platform and rules.platforms and platform not in rules.platforms:
        out.append(f"the campaign only pays for {', '.join(rules.platforms)} posts, not {platform}")
    return out


def add_required_tags(rules: Rules, description: str, tags: list[str]) -> tuple[str, list[str]]:
    """Make sure every required @mention and #hashtag is in the post (added once, never duplicated)."""
    low = description.lower()
    missing_mentions = [f"@{m}" for m in rules.mentions if f"@{m.lower()}" not in low]
    if missing_mentions:
        description = (description + "\n\n" if description else "") + " ".join(missing_mentions)
    have = {t.lower().lstrip("#") for t in tags} | {h.lower() for h in re.findall(r"#(\w+)", low)}
    tags = tags + [h for h in rules.hashtags if h.lower() not in have]
    return description, tags


def limits_for(rules: Rules, min_default: int, max_default: int) -> tuple[int, int]:
    """Clip length limits for the AI picker: the campaign's, kept within the app's own bounds."""
    lo = max(min_default, rules.min_seconds or 0)
    hi = min(max_default, rules.max_seconds or max_default)
    if lo >= hi:  # the campaign asks for longer clips than usual: its window is what counts
        lo = rules.min_seconds or min_default
        hi = rules.max_seconds or int(lo * 1.5)
    return lo, hi
