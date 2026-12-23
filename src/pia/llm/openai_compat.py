"""An adapter for any OpenAI-compatible chat-completions API.

One class covers Groq, OpenAI, Gemini, Mistral, DeepSeek, OpenRouter, Together, Ollama and LM Studio: the request
body is built from the provider's declared capabilities (`ProviderSpec`), so differences between them are
configuration, not code. An LLM call is just an authenticated HTTP POST, so this reuses our retry layer instead of
pulling in a vendor SDK.

`send` makes ONE request and returns the model's raw text; the router (pia.llm.router) validates it against the
schema, repairs it once if needed, and records usage. `complete_json` is the older all-in-one surface used by
`GroqClient`: it parses the reply and does nothing else.
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from pia.http import SourceError, request_with_retry
from pia.llm.errors import LLMBadOutput, LLMMisconfigured, LLMUnavailable
from pia.llm.limits import RateLimiter, preflight
from pia.llm.registry import PRESETS, ProviderSpec

BASE_URL = PRESETS["groq"].base_url

SCHEMA_IN_PROMPT = "Reply with a single JSON object that matches this JSON Schema, and nothing else:\n"


@dataclass
class RawReply:
    text: str
    usage: dict | None  # {"input_tokens": int, "output_tokens": int}, or None when the provider reported none
    finish_reason: str | None = None


def with_schema_in_prompt(system: str, schema: dict) -> str:
    """For the `json` and `prompt` modes: the provider does not enforce a schema, so the system prompt states it."""
    return f"{system}\n\n{SCHEMA_IN_PROMPT}{json.dumps(schema)}"


def build_body(spec: ProviderSpec, *, model: str, system: str, user: str, schema_name: str, schema: dict,
               max_tokens: int, reasoning_effort: str | None, extra_user: list[dict] | None = None) -> dict:
    """The JSON body for one chat-completions request. `extra_user` appends messages (the repair retry)."""
    mode = spec.structured
    if mode in ("json", "prompt"):
        system = with_schema_in_prompt(system, schema)
    body: dict = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}, *(extra_user or [])],
    }
    if mode == "strict":
        # Strict mode = constrained decoding: the model can only emit tokens that fit the schema, which is much
        # stronger than asking nicely for JSON in the prompt.
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": schema_name, "strict": True, "schema": schema}}
    elif mode == "schema":
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": schema_name, "schema": schema}}
    elif mode == "json":
        body["response_format"] = {"type": "json_object"}
    body[spec.max_tokens_param] = max_tokens
    if spec.temperature:
        body["temperature"] = 0  # classification should be as repeatable as possible
    if reasoning_effort and spec.reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    body.update(spec.extra_body)
    return body


def parse_usage(payload: object) -> dict | None:
    """Token counts for the cost meter. OpenAI names them prompt/completion; some servers use input/output.
    Absent or odd usage is simply not recorded."""
    try:
        usage = payload.get("usage") or {}  # type: ignore[union-attr]
        first = usage.get("prompt_tokens", usage.get("input_tokens"))
        second = usage.get("completion_tokens", usage.get("output_tokens"))
        if first is None and second is None:
            return None
        return {"input_tokens": int(first or 0), "output_tokens": int(second or 0)}
    except (ValueError, TypeError, AttributeError):
        return None


class OpenAICompatAdapter:
    def __init__(
        self,
        spec: ProviderSpec,
        api_key: str | None,
        http: httpx.Client,
        *,
        sleep: Callable[[float], None] = time.sleep,
        limiter: RateLimiter | None = None,
    ):
        self.spec = spec
        self._api_key = api_key
        self._http = http
        self._url = f"{spec.base_url.rstrip('/')}/chat/completions"
        self._sleep = sleep
        self.limiter = limiter or RateLimiter(rpm=spec.rpm, tpm=spec.tpm, tpd=spec.tpd, name=spec.name, sleep=sleep)
        self.last_usage: dict | None = None  # token counts of the most recent successful call

    # ---- one request ----

    def send(self, spec: ProviderSpec | None = None, *, model: str, system: str, user: str, schema_name: str, schema: dict,
             max_tokens: int = 4000, reasoning_effort: str | None = None, extra_user: list[dict] | None = None) -> RawReply:
        """One HTTP request. `spec` carries per-model capability overrides; it defaults to the provider's own."""
        spec = spec or self.spec
        body = build_body(spec, model=model, system=system, user=user, schema_name=schema_name, schema=schema,
                          max_tokens=max_tokens, reasoning_effort=reasoning_effort, extra_user=extra_user)
        extra_text = "".join(m["content"] for m in extra_user or [])
        estimate = preflight(provider=spec.name, max_request_tokens=spec.max_request_tokens, system=body["messages"][0]["content"],
                             user=user + extra_text, max_tokens=max_tokens)
        ticket = self.limiter.acquire(estimate + max_tokens) if self.limiter.active else None
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        used: int | None = 0
        try:
            response = request_with_retry(self._http, "POST", self._url, json=body, headers=headers, retries=4, max_wait=60, give_up_after=120,
                                          sleep=self._sleep)
        except SourceError as exc:
            raise self._map_error(exc, spec) from exc
        else:
            reply = self._read(response)
            self.last_usage = reply.usage
            used = reply.usage and reply.usage["input_tokens"] + reply.usage["output_tokens"]
            return reply
        finally:
            if ticket is not None:
                self.limiter.record(ticket, used)

    def _map_error(self, exc: SourceError, spec: ProviderSpec) -> Exception:
        """HTTP failures into the three LLM error types (see pia.llm.errors). Messages carry the URL and status
        only, never headers or the response body, so a key cannot leak."""
        status, body = exc.status, exc.body or ""
        who = spec.name
        if status is None or status == 429 or status >= 500 or status in (408, 425):
            return LLMUnavailable(f"{who} request failed: {exc}")
        if status == 413:
            return LLMBadOutput(f"{who} says the request is too large: {exc}")
        if status == 400 and any(marker in body for marker in spec.schema_error_markers):
            return LLMBadOutput(f"{who} says the answer did not fit the schema: {exc}")
        if status in (401, 403):
            return LLMMisconfigured(f"{who} refused the credentials (check the API key and its permissions): {exc}")
        if status == 404:
            return LLMMisconfigured(f"{who} does not know this model or endpoint (check the model name): {exc}")
        return LLMMisconfigured(f"{who} rejected the request (check model settings): {exc}")

    @staticmethod
    def _read(response: httpx.Response) -> RawReply:
        try:
            payload = response.json()
            choice = payload["choices"][0]
            content = choice["message"]["content"]
            finish_reason = choice.get("finish_reason")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise LLMBadOutput(f"unexpected response shape: {exc!r}") from exc
        if finish_reason == "length":
            raise LLMBadOutput("model output was cut off (hit the token limit)")
        if not content or not content.strip():
            raise LLMBadOutput("model returned empty content")
        return RawReply(text=content, usage=parse_usage(payload), finish_reason=finish_reason)

    # ---- the older all-in-one surface ----

    def complete_json(self, *, model: str, system: str, user: str, schema_name: str, schema: dict, max_tokens: int = 4000,
                      reasoning_effort: str | None = None) -> dict:
        reply = self.send(model=model, system=system, user=user, schema_name=schema_name, schema=schema,
                          max_tokens=max_tokens, reasoning_effort=reasoning_effort)
        return parse_object(reply.text)


def parse_object(text: str) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMBadOutput(f"model returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise LLMBadOutput("model returned JSON that is not an object")
    return data


class GroqClient(OpenAICompatAdapter):
    """The original Groq client, kept as a thin alias so `benchmarks/`, `benchmark_v2/` and the Curiosity branch keep
    importing it. It sends exactly the request it always did (the Groq preset, strict mode) and does no local
    validation or repair, so benchmark runs behave as recorded."""

    def __init__(self, api_key: str, http: httpx.Client, *, base_url: str = BASE_URL, sleep: Callable[[float], None] = time.sleep):
        spec = ProviderSpec(**{**PRESETS["groq"].__dict__, "base_url": base_url})
        super().__init__(spec, api_key, http, sleep=sleep)
