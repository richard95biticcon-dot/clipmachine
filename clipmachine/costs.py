"""What things cost. Only Claude calls cost money; YouTube/Twitch APIs, rendering and posting are free.

Estimates are shown before you click; actual cost is recorded from each response's token usage.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlmodel import func, select

from .config import settings

# $ per million tokens (input, output). Thinking tokens bill as output.
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8.0, 40.0),
}

# Rough shape of one clip-picking call, measured from the prompt format in highlights.py:
TOKENS_PER_VIDEO_SECOND = 4.4  # timestamped transcript of normal speech
PROMPT_OVERHEAD_TOKENS = 1_500  # instructions + niche playbook + campaign rules
OUTPUT_TOKENS_PER_WINDOW = 3_000  # thinking + the JSON list of clips
OUTPUT_TOKENS_LIVE = 1_500
WINDOW_SECONDS = 45 * 60


class BudgetExceeded(PermissionError):
    """Raised before a paid call when today's spend has hit CM_CLAUDE_DAILY_CAP_USD (never retried)."""


def price(model: str | None = None) -> tuple[float, float]:
    return PRICES.get(model or settings.claude_model, PRICES["claude-opus-5-5"])


def cost_of(input_tokens: int, output_tokens: int, model: str | None = None) -> float:
    pin, pout = price(model)
    return input_tokens / 1e6 * pin + output_tokens / 1e6 * pout


def estimate_analyze(duration_seconds: float) -> float:
    """Dollar estimate to analyze a video of this length (unknown length: one hour)."""
    d = duration_seconds if duration_seconds and duration_seconds > 0 else 3600
    windows = max(1, -(-int(d) // WINDOW_SECONDS))
    tokens_in = d * TOKENS_PER_VIDEO_SECOND + windows * PROMPT_OVERHEAD_TOKENS
    return cost_of(int(tokens_in), windows * OUTPUT_TOKENS_PER_WINDOW)


def estimate_carousel(duration_seconds: float) -> float:
    """One planning call over the whole transcript; rendering the slides is free (your computer)."""
    d = duration_seconds if duration_seconds and duration_seconds > 0 else 3600
    return cost_of(int(d * TOKENS_PER_VIDEO_SECOND + 2_000), 4_000)


def estimate_rehook(clip_seconds: float = 60) -> float:
    """Fresh hooks for one clip: its short transcript in, a few lines out."""
    return cost_of(int(clip_seconds * TOKENS_PER_VIDEO_SECOND + 1_500), 1_500)


def estimate_live_moment() -> float:
    return cost_of(int(90 * TOKENS_PER_VIDEO_SECOND + PROMPT_OVERHEAD_TOKENS), OUTPUT_TOKENS_LIVE)


def usd(value: float) -> str:
    if value <= 0:
        return "free"
    if value < 0.01:
        return "<$0.01"
    return f"${value:,.2f}"


# --- recording and totals -----------------------------------------------------------


def record(purpose: str, ref_id: int, usage: dict[str, Any], model: str | None = None) -> float:
    from .db import ApiUsage, session

    tin = int(usage.get("input_tokens", 0))
    tout = int(usage.get("output_tokens", 0))
    if not (tin or tout):
        return 0.0
    cost = cost_of(tin, tout, model)
    with session() as s:
        s.add(ApiUsage(purpose=purpose, ref_id=ref_id, model=model or settings.claude_model,
                       input_tokens=tin, output_tokens=tout, cost_usd=round(cost, 6)))
        s.commit()
    return cost


def _sum(*where) -> float:
    from .db import ApiUsage, session

    with session() as s:
        return float(s.exec(select(func.coalesce(func.sum(ApiUsage.cost_usd), 0.0)).where(*where)).one())


def _day_start() -> datetime:
    now = datetime.now().astimezone()  # your local midnight
    return now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def spent_today(purpose: str | None = None) -> float:
    from .db import ApiUsage

    where = [ApiUsage.at >= _day_start()]
    if purpose:
        where.append(ApiUsage.purpose == purpose)
    return _sum(*where)


def spent_month() -> float:
    from .db import ApiUsage

    start = datetime.now().astimezone().replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return _sum(ApiUsage.at >= start)


def spent_total() -> float:
    return _sum()


def spent_on_source(source_id: int) -> float:
    from .db import ApiUsage

    return _sum(ApiUsage.ref_id == source_id)


def check_budget() -> None:
    cap = settings.claude_daily_cap_usd
    if cap and spent_today() >= cap:
        raise BudgetExceeded(
            f"Daily AI cap reached ({usd(cap)} spent today). It resets at midnight; raise CM_CLAUDE_DAILY_CAP_USD in .env to allow more."
        )


def summary() -> dict[str, Any]:
    total = spent_total()
    budget = settings.claude_budget_usd
    left = max(0.0, budget - total) if budget else None
    per_hour = estimate_analyze(3600)
    return {
        "today": spent_today(), "month": spent_month(), "total": total, "budget": budget, "left": left,
        "cap": settings.claude_daily_cap_usd, "per_hour": per_hour, "per_live": estimate_live_moment(),
        "hours_left": (left / per_hour) if left is not None and per_hour else None,
    }


__all__ = ["BudgetExceeded", "check_budget", "cost_of", "estimate_analyze", "estimate_carousel", "estimate_live_moment", "estimate_rehook", "record",
           "spent_on_source", "spent_today", "summary", "usd"]
