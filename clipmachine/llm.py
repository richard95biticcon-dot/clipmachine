"""One place for structured Claude calls: model, thinking, effort, refusal fallback, JSON output, token usage."""
from __future__ import annotations

import json
from typing import Any, Optional

import anthropic

from .config import settings
from .errors import LLMError

# Models that accept the server-side refusal fallback parameter.
FALLBACK_MODELS = ("claude-opus-5", "claude-fable-5", "claude-sonnet-5-5", "claude-mythos-5")


def structured_call(system: str, user: str, schema: dict[str, Any], client: Optional[anthropic.Anthropic] = None,
                    max_tokens: int = 16000) -> tuple[dict[str, Any], dict[str, int]]:
    """Returns (parsed JSON matching `schema`, {"input_tokens", "output_tokens"} actually billed)."""
    client = client or anthropic.Anthropic()
    kwargs: dict[str, Any] = dict(
        model=settings.claude_model,
        max_tokens=max_tokens,
        system=system,
        thinking={"type": "adaptive"},
        output_config={"effort": settings.claude_effort, "format": {"type": "json_schema", "schema": schema}},
        messages=[{"role": "user", "content": user}],
    )
    if settings.claude_model.startswith(FALLBACK_MODELS):
        kwargs.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    resp = client.beta.messages.create(**kwargs)
    u = resp.usage
    usage = {
        "input_tokens": (u.input_tokens or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0)
        + (getattr(u, "cache_read_input_tokens", 0) or 0),
        "output_tokens": u.output_tokens or 0,
    }
    if resp.stop_reason == "refusal":
        cat = getattr(resp.stop_details, "category", None) if resp.stop_details else None
        raise LLMError(f"Model declined this request (category: {cat})", usage)
    if resp.stop_reason == "max_tokens":
        raise LLMError("The model ran out of output tokens; try a shorter video or fewer slides", usage)
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        return json.loads(text), usage
    except json.JSONDecodeError as e:
        raise LLMError(f"Model returned invalid JSON: {e}", usage) from e
