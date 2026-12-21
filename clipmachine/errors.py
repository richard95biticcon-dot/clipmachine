"""Errors the worker must not retry (retrying would cost money or repeat a side effect)."""


class NonRetryable(Exception):
    """Fail the job once, with this message, instead of retrying it."""


class LLMError(NonRetryable, RuntimeError):
    """A paid Claude call that failed after it was billed: carries the tokens so they still count."""

    def __init__(self, message: str, usage: dict | None = None):
        super().__init__(message)
        self.usage = usage or {}


class TryLater(Exception):
    """Nothing was sent yet and the platform said "not now" (rate limit, daily cap, server hiccup): the post goes
    back in the queue. seconds=None means the next day's first free slot."""

    def __init__(self, message: str, seconds: int | None = 120):
        super().__init__(message)
        self.seconds = seconds
