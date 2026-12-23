"""The OpenAI-compatible adapter: the request each provider preset builds, and every row of the error table."""

import json

import httpx
import pytest

from pia.llm.errors import LLMBadOutput, LLMMisconfigured, LLMUnavailable
from pia.llm.limits import RateLimiter
from pia.llm.openai_compat import OpenAICompatAdapter, build_body
from pia.llm.registry import PRESETS, ProviderSpec

KEY = "sk-TESTKEY-123"
SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}
OPENAI_PRESETS = [name for name, spec in PRESETS.items() if spec.type == "openai"]


def completion(content, finish_reason="stop", usage=None) -> httpx.Response:
    body = {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]}
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def adapter_for(spec, handler, **kwargs):
    seen: list[httpx.Request] = []

    def recording(request):
        seen.append(request)
        return handler(request)

    http = httpx.Client(transport=httpx.MockTransport(recording))
    return OpenAICompatAdapter(spec, KEY, http, sleep=lambda s: None, **kwargs), seen


def call(adapter, **overrides):
    args = dict(model="m", system="be brief", user="hi", schema_name="answer", schema=SCHEMA)
    args.update(overrides)
    return adapter.complete_json(**args)


@pytest.mark.parametrize("name", OPENAI_PRESETS)
def test_every_openai_compatible_preset_builds_a_request_from_its_capabilities(name):
    spec = PRESETS[name]
    adapter, seen = adapter_for(spec, lambda r: completion('{"answer": "ok"}'))
    assert call(adapter, reasoning_effort="low", max_tokens=77) == {"answer": "ok"}
    request = seen[0]
    body = json.loads(request.content)
    assert str(request.url) == spec.base_url.rstrip("/") + "/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert body[spec.max_tokens_param] == 77
    assert ("temperature" in body) is spec.temperature
    assert ("reasoning_effort" in body) is spec.reasoning_effort
    assert body["messages"][1] == {"role": "user", "content": "hi"}


def test_a_local_provider_sends_no_authorization_header():
    seen = []

    def handler(request):
        seen.append(request)
        return completion('{"answer": "x"}')

    adapter = OpenAICompatAdapter(PRESETS["ollama"], None, httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    call(adapter)
    assert "authorization" not in seen[0].headers


def test_extra_body_is_merged_and_wins():
    spec = ProviderSpec("x", base_url="https://x.example/v1", extra_body={"provider": {"require_parameters": True}, "temperature": 0.2})
    body = build_body(spec, model="m", system="s", user="u", schema_name="n", schema=SCHEMA, max_tokens=5, reasoning_effort=None)
    assert body["provider"] == {"require_parameters": True} and body["temperature"] == 0.2


@pytest.mark.parametrize("status, body, expected", [
    (401, {"error": "bad key"}, LLMMisconfigured),
    (403, {"error": "no permission"}, LLMMisconfigured),
    (404, {"error": "no such model"}, LLMMisconfigured),
    (400, {"error": "unsupported parameter: reasoning_effort"}, LLMMisconfigured),  # an unrecognised 400 fails for EVERY item
    (422, {"error": "unprocessable"}, LLMMisconfigured),
    (402, {"error": "insufficient balance"}, LLMMisconfigured),
    (413, {"error": "request too large"}, LLMBadOutput),
    (400, {"error": {"code": "json_validate_failed", "message": "Generated JSON does not match the expected schema"}}, LLMBadOutput),
    (429, {"error": "slow down"}, LLMUnavailable),
    (500, {"error": "oops"}, LLMUnavailable),
    (503, {"error": "overloaded"}, LLMUnavailable),
])
def test_http_statuses_map_to_the_right_error_type(status, body, expected):
    adapter, seen = adapter_for(PRESETS["groq"], lambda r: httpx.Response(status, json=body))
    with pytest.raises(expected) as excinfo:
        call(adapter)
    assert type(excinfo.value) is expected
    assert KEY not in str(excinfo.value) and "Bearer" not in str(excinfo.value)
    if status not in (429, 500, 503):
        assert len(seen) == 1  # not worth retrying


def test_misconfigured_is_still_caught_by_existing_unavailable_handlers():
    assert issubclass(LLMMisconfigured, LLMUnavailable)


def test_a_400_is_a_schema_refusal_only_for_providers_that_declare_the_marker():
    body = {"error": "json_validate_failed"}
    groq, _ = adapter_for(PRESETS["groq"], lambda r: httpx.Response(400, json=body))
    other, _ = adapter_for(PRESETS["mistral"], lambda r: httpx.Response(400, json=body))
    with pytest.raises(LLMBadOutput):
        call(groq)
    with pytest.raises(LLMMisconfigured):
        call(other)


def test_network_errors_are_unavailable():
    def boom(request):
        raise httpx.ConnectError("no route to host")

    adapter, _ = adapter_for(PRESETS["groq"], boom)
    with pytest.raises(LLMUnavailable) as excinfo:
        call(adapter)
    assert type(excinfo.value) is LLMUnavailable and KEY not in str(excinfo.value)


def test_rate_limits_are_retried_then_succeed():
    responses = [httpx.Response(429, headers={"Retry-After": "1"}), completion('{"answer": "ok"}')]
    adapter, seen = adapter_for(PRESETS["groq"], lambda r: responses.pop(0))
    assert call(adapter) == {"answer": "ok"}
    assert len(seen) == 2


@pytest.mark.parametrize("response, fragment", [
    (completion('{"answer": "cut', finish_reason="length"), "cut off"),
    (completion(""), "empty"),
    (completion(None), "empty"),
    (completion("not json"), "invalid JSON"),
    (completion("[1, 2]"), "not an object"),
    (httpx.Response(200, json={"unexpected": "shape"}), "shape"),
    (httpx.Response(200, text="<html>gateway</html>"), "shape"),
])
def test_unusable_replies_are_bad_output(response, fragment):
    adapter, _ = adapter_for(PRESETS["groq"], lambda r: response)
    with pytest.raises(LLMBadOutput, match=fragment):
        call(adapter)


@pytest.mark.parametrize("usage, expected", [
    ({"prompt_tokens": 11, "completion_tokens": 7}, {"input_tokens": 11, "output_tokens": 7}),
    ({"input_tokens": 3, "output_tokens": 4}, {"input_tokens": 3, "output_tokens": 4}),
    (None, None),  # missing usage is simply not recorded
    ({}, None),
    ({"prompt_tokens": "many"}, None),
])
def test_usage_is_read_defensively(usage, expected):
    adapter, _ = adapter_for(PRESETS["groq"], lambda r: completion('{"answer": "ok"}', usage=usage))
    call(adapter)
    assert adapter.last_usage == expected


# ---------- request size and rate limits ----------


def test_an_oversized_request_is_refused_before_anything_is_sent():
    spec = ProviderSpec("tiny", base_url="https://x.example/v1", max_request_tokens=1000)
    adapter, seen = adapter_for(spec, lambda r: completion("{}"))
    with pytest.raises(LLMBadOutput, match="too large"):
        call(adapter, user="x" * 3000, max_tokens=500)  # about 1000 input + 500 output > 1000
    assert seen == []
    call(adapter, user="x" * 300, max_tokens=500)  # about 100 + 500 fits
    assert len(seen) == 1


def test_calls_wait_locally_when_the_per_minute_token_limit_would_be_exceeded():
    now, sleeps = [0.0], []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(tpm=1000, name="x", clock=lambda: now[0], sleep=sleep)
    spec = ProviderSpec("x", base_url="https://x.example/v1", tpm=1000)
    adapter, seen = adapter_for(spec, lambda r: completion('{"answer": "ok"}'), limiter=limiter)
    call(adapter, user="x" * 1500, max_tokens=300)  # about 500 + 300 = 800 tokens
    assert sleeps == []
    call(adapter, user="x" * 1500, max_tokens=300)  # another 800 does not fit in the same minute
    assert sleeps and 55 <= sum(sleeps) <= 61 and len(seen) == 2


def test_requests_per_minute_are_limited_too():
    now, sleeps = [0.0], []
    limiter = RateLimiter(rpm=2, clock=lambda: now[0], sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)))
    for _ in range(2):
        limiter.record(limiter.acquire(10), 10)
    assert sleeps == []
    limiter.acquire(10)
    assert 59 <= sum(sleeps) <= 61


def test_the_daily_token_limit_fails_fast_without_calling():
    spec = ProviderSpec("x", base_url="https://x.example/v1", tpd=100)
    adapter, seen = adapter_for(spec, lambda r: completion('{"answer": "ok"}', usage={"prompt_tokens": 90, "completion_tokens": 30}))
    call(adapter, max_tokens=10)
    assert len(seen) == 1
    with pytest.raises(LLMUnavailable, match="daily token limit") as excinfo:
        call(adapter)
    assert type(excinfo.value) is LLMUnavailable and len(seen) == 1


def test_the_daily_limit_resets_on_a_new_day():
    from datetime import date

    today = [date(2026, 12, 5)]
    limiter = RateLimiter(tpd=50, today=lambda: today[0])
    limiter.record(limiter.acquire(10), 60)
    with pytest.raises(LLMUnavailable):
        limiter.acquire(10)
    today[0] = date(2026, 12, 6)
    limiter.acquire(10)
    assert limiter.tokens_today() == 0


def test_no_limits_means_no_limiter_work_at_all():
    adapter, _ = adapter_for(PRESETS["groq"], lambda r: completion('{"answer": "ok"}'))
    assert not adapter.limiter.active
    assert call(adapter, user="x" * 100000, max_tokens=100) == {"answer": "ok"}
