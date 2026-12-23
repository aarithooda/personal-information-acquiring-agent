"""The `LLM` contract and its error types. Everything that calls a model depends only on this module.

The contract: `complete_json` returns a parsed JSON object or raises LLMError. Callers never see raw HTTP problems,
truncated output or non-JSON text.

    LLMError
    +-- LLMUnavailable          not about this input: never held against an item
    |   +-- LLMMisconfigured    bad key, unknown model, unsupported parameter: retrying is pointless
    +-- LLMBadOutput            possibly about this input: callers may split the batch
"""

from typing import Protocol


class LLMError(Exception):
    """The model call failed or returned something unusable. Safe to retry or skip."""


class LLMUnavailable(LLMError):
    """We could not get an answer: network down, rate limited, server error, daily limit reached.
    This says nothing about the input, so it is never held against an item."""


class LLMMisconfigured(LLMUnavailable):
    """The request can never succeed as configured: a bad or missing key, an unknown model, a parameter the
    provider rejects. A subclass of LLMUnavailable so existing handlers still catch it; code that can tell the
    difference (the worker's circuit breaker, the UI) stops at once and says "check model settings"."""


class LLMBadOutput(LLMError):
    """We got an answer we cannot use: cut off, not JSON, wrong shape, empty, or the request was too large.
    This MAY be caused by the input, so callers can split a batch to find the culprit."""


class LLM(Protocol):
    def complete_json(
        self,
        *,
        model: str,
        system: str,
        user: str,
        schema_name: str,
        schema: dict,
        max_tokens: int = 4000,
        reasoning_effort: str | None = None,
    ) -> dict: ...
