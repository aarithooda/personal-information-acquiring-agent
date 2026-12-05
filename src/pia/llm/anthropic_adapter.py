"""An adapter for Anthropic's Messages API, on the official `anthropic` SDK (an optional extra).

    pip install -e .[anthropic]

The SDK is imported lazily, only when an Anthropic model is first used, so everyone else never loads it. Tests inject a
client object instead, so the default test suite does not need the SDK.

How PIA's request maps onto the API:
  * `system` goes in the top-level `system` field; there is one user message (plus the repair turn, if any);
  * in `strict`/`schema` mode the schema goes in `output_config.format` (constrained decoding); in `json`/`prompt`
    mode it is appended to the system prompt, as for every provider;
  * `reasoning_effort` becomes `output_config.effort`;
  * no `temperature` is sent unless the provider's settings ask for it, because the newest models reject sampling
    parameters;
  * `stop_reason == "max_tokens"` (cut off) and `"refusal"` are `LLMBadOutput`.

Errors are mapped by HTTP status, which every SDK status error carries as `status_code`; an SDK error without one is a
connection problem. That keeps the mapping independent of the SDK's class names (see the table in pia.llm.errors).
"""

import time
from collections.abc import Callable
from typing import Any

from pia.llm.errors import LLMBadOutput, LLMMisconfigured, LLMUnavailable
from pia.llm.limits import RateLimiter, preflight
from pia.llm.openai_compat import RawReply, parse_object, with_schema_in_prompt
from pia.llm.registry import ProviderSpec

INSTALL_HINT = "The Anthropic SDK is not installed: run `pip install -e .[anthropic]`"
EFFORTS = ("low", "medium", "high")


def map_sdk_error(exc: BaseException, provider: str = "anthropic") -> Exception:
    """An SDK exception as one of PIA's LLM errors. Never includes headers or the response body."""
    status = getattr(exc, "status_code", None)
    who = f"{provider} request failed (HTTP {status})" if status else f"{provider} request failed ({type(exc).__name__})"
    if status is None or status in (408, 425, 429) or status >= 500:  # connection errors, timeouts, rate limits, overload
        return LLMUnavailable(who)
    if status == 413:
        return LLMBadOutput(f"{provider} says the request is too large (HTTP 413)")
    if status in (401, 403):
        return LLMMisconfigured(f"{provider} refused the credentials (check the API key and its permissions) (HTTP {status})")
    if status == 404:
        return LLMMisconfigured(f"{provider} does not know this model (check the model name) (HTTP 404)")
    return LLMMisconfigured(f"{provider} rejected the request (check model settings) (HTTP {status})")


class AnthropicAdapter:
    def __init__(
        self,
        spec: ProviderSpec,
        api_key: str | None,
        *,
        client: Any = None,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.spec = spec
        self._api_key = api_key
        self._client = client
        self.limiter = limiter or RateLimiter(rpm=spec.rpm, tpm=spec.tpm, tpd=spec.tpd, name=spec.name, sleep=sleep)
        self.last_usage: dict | None = None

    def _sdk_client(self):
        if self._client is None:
            try:
                import anthropic
            except ImportError as exc:
                raise LLMMisconfigured(INSTALL_HINT) from exc
            # The SDK retries rate limits and server errors itself (with backoff), like request_with_retry does for HTTP.
            self._client = anthropic.Anthropic(api_key=self._api_key, max_retries=4, timeout=60.0)
        return self._client

    def build_request(self, spec: ProviderSpec, *, model: str, system: str, user: str, schema: dict, max_tokens: int,
                      reasoning_effort: str | None, extra_user: list[dict] | None = None) -> dict:
        mode = spec.structured
        if mode in ("json", "prompt"):
            system = with_schema_in_prompt(system, schema)
        request: dict = {"model": model, "max_tokens": max_tokens, "system": system,
                         "messages": [{"role": "user", "content": user}, *(extra_user or [])]}
        output_config: dict = {}
        if mode in ("strict", "schema"):
            output_config["format"] = {"type": "json_schema", "schema": schema}
        if reasoning_effort in EFFORTS and spec.reasoning_effort:
            output_config["effort"] = reasoning_effort
        if output_config:
            request["output_config"] = output_config
        if spec.temperature:
            request["temperature"] = 0
        if spec.extra_body:
            request["extra_body"] = dict(spec.extra_body)
        return request

    def send(self, spec: ProviderSpec | None = None, *, model: str, system: str, user: str, schema_name: str, schema: dict,
             max_tokens: int = 4000, reasoning_effort: str | None = None, extra_user: list[dict] | None = None) -> RawReply:
        spec = spec or self.spec
        request = self.build_request(spec, model=model, system=system, user=user, schema=schema, max_tokens=max_tokens,
                                     reasoning_effort=reasoning_effort, extra_user=extra_user)
        extra_text = "".join(m["content"] for m in extra_user or [])
        estimate = preflight(provider=spec.name, max_request_tokens=spec.max_request_tokens, system=request["system"],
                             user=user + extra_text, max_tokens=max_tokens)
        client = self._sdk_client()
        ticket = self.limiter.acquire(estimate + max_tokens) if self.limiter.active else None
        used: int | None = 0
        try:
            try:
                response = client.messages.create(**request)
            except (LLMBadOutput, LLMUnavailable):
                raise
            except Exception as exc:  # noqa: BLE001 - every SDK failure becomes one of our three error types
                raise map_sdk_error(exc, spec.name) from exc
            reply = self._read(response)
            self.last_usage = reply.usage
            used = reply.usage and reply.usage["input_tokens"] + reply.usage["output_tokens"]
            return reply
        finally:
            if ticket is not None:
                self.limiter.record(ticket, used)

    @staticmethod
    def _read(response: Any) -> RawReply:
        stop = getattr(response, "stop_reason", None)
        if stop == "max_tokens":
            raise LLMBadOutput("model output was cut off (hit the token limit)")
        if stop == "refusal":
            raise LLMBadOutput("the model declined to answer this input")
        try:
            text = "".join(block.text for block in response.content if getattr(block, "type", None) == "text")
        except (AttributeError, TypeError) as exc:
            raise LLMBadOutput(f"unexpected response shape: {exc!r}") from exc
        if not text.strip():
            raise LLMBadOutput("model returned empty content")
        usage = None
        try:
            usage = {"input_tokens": int(response.usage.input_tokens), "output_tokens": int(response.usage.output_tokens)}
        except (AttributeError, TypeError, ValueError):
            pass  # absent or odd usage is simply not recorded
        return RawReply(text=text, usage=usage, finish_reason=stop)

    def complete_json(self, *, model: str, system: str, user: str, schema_name: str, schema: dict, max_tokens: int = 4000,
                      reasoning_effort: str | None = None) -> dict:
        return parse_object(self.send(model=model, system=system, user=user, schema_name=schema_name, schema=schema,
                                      max_tokens=max_tokens, reasoning_effort=reasoning_effort).text)
