"""The Anthropic adapter, against an injected stub client (the SDK is not needed to run these).

A second group at the bottom checks the mapping against the real SDK's exception classes and is skipped when the
`anthropic` extra is not installed (CI has one job that installs it)."""

import importlib.util
from types import SimpleNamespace

import httpx
import pytest

from pia.llm.anthropic_adapter import AnthropicAdapter, map_sdk_error
from pia.llm.errors import LLMBadOutput, LLMMisconfigured, LLMUnavailable
from pia.llm.registry import PRESETS, ProviderSpec, Registry
from pia.llm.router import ModelRouter
from pia.llm.structured import complete_structured

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}
SPEC = PRESETS["anthropic"]
SDK_INSTALLED = importlib.util.find_spec("anthropic") is not None


def reply(text='{"answer": "ok"}', stop="end_turn", usage=(12, 7)):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1]))


class StubClient:
    """Stands in for `anthropic.Anthropic`: `messages.create` returns or raises each scripted step in turn."""

    def __init__(self, *steps):
        self.steps, self.requests = list(steps), []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, BaseException):
            raise step
        return step


class StatusError(Exception):
    """Shaped like the SDK's APIStatusError: it carries the HTTP status."""

    def __init__(self, status, message="boom sk-ant-SECRET"):
        super().__init__(message)
        self.status_code = status


def adapter(*steps, spec=SPEC):
    stub = StubClient(*steps)
    return AnthropicAdapter(spec, "sk-ant-SECRET", client=stub), stub


def call(a, **kw):
    args = dict(model="claude-x", system="SYS", user="USER", schema_name="n", schema=SCHEMA)
    args.update(kw)
    return a.complete_json(**args)


def test_request_shape_system_is_top_level_and_the_schema_goes_in_output_config():
    a, stub = adapter(reply())
    assert call(a, reasoning_effort="low", max_tokens=321) == {"answer": "ok"}
    request = stub.requests[0]
    assert request["system"] == "SYS" and request["max_tokens"] == 321 and request["model"] == "claude-x"
    assert request["messages"] == [{"role": "user", "content": "USER"}]
    assert request["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}, "effort": "low"}
    assert "temperature" not in request and "response_format" not in request and "output_format" not in request


def test_no_effort_is_sent_unless_asked_for_and_allowed():
    a, stub = adapter(reply())
    call(a)
    assert "effort" not in stub.requests[0]["output_config"]
    off = ProviderSpec(**{**SPEC.__dict__, "reasoning_effort": False})
    a, stub = adapter(reply(), spec=off)
    call(a, reasoning_effort="high")
    assert "effort" not in stub.requests[0]["output_config"]
    a, stub = adapter(reply())
    call(a, reasoning_effort="extreme")  # not a level Anthropic knows: dropped rather than rejected
    assert "effort" not in stub.requests[0]["output_config"]


def test_json_and_prompt_modes_put_the_schema_in_the_system_prompt_instead():
    for mode in ("json", "prompt"):
        spec = ProviderSpec(**{**SPEC.__dict__, "structured": mode})
        a, stub = adapter(reply(), spec=spec)
        call(a)
        request = stub.requests[0]
        assert "output_config" not in request and "JSON Schema" in request["system"] and request["system"].startswith("SYS")


def test_a_sampling_parameter_is_sent_only_when_the_provider_settings_say_so():
    spec = ProviderSpec(**{**SPEC.__dict__, "temperature": True})
    a, stub = adapter(reply(), spec=spec)
    call(a)
    assert stub.requests[0]["temperature"] == 0


def test_usage_comes_from_input_and_output_tokens():
    a, _ = adapter(reply(usage=(30, 9)))
    call(a)
    assert a.last_usage == {"input_tokens": 30, "output_tokens": 9}


@pytest.mark.parametrize("status, expected", [
    (401, LLMMisconfigured), (403, LLMMisconfigured), (404, LLMMisconfigured), (400, LLMMisconfigured), (422, LLMMisconfigured),
    (413, LLMBadOutput),
    (429, LLMUnavailable), (500, LLMUnavailable), (503, LLMUnavailable), (529, LLMUnavailable),
])
def test_every_http_status_maps_as_in_the_error_table(status, expected):
    a, _ = adapter(StatusError(status))
    with pytest.raises(expected) as excinfo:
        call(a)
    assert type(excinfo.value) is expected and "sk-ant-SECRET" not in str(excinfo.value)


def test_connection_failures_and_timeouts_are_unavailable():
    class APIConnectionError(Exception):  # no status: the request never got an answer
        pass

    a, _ = adapter(APIConnectionError("no route"))
    with pytest.raises(LLMUnavailable) as excinfo:
        call(a)
    assert type(excinfo.value) is LLMUnavailable


@pytest.mark.parametrize("stop, fragment", [("max_tokens", "cut off"), ("refusal", "declined")])
def test_cut_off_and_refused_answers_are_bad_output(stop, fragment):
    a, _ = adapter(reply(stop=stop))
    with pytest.raises(LLMBadOutput, match=fragment):
        call(a)


@pytest.mark.parametrize("response", [
    SimpleNamespace(content=[], stop_reason="end_turn", usage=None),
    SimpleNamespace(content=[SimpleNamespace(type="text", text="  ")], stop_reason="end_turn", usage=None),
    SimpleNamespace(content=None, stop_reason="end_turn", usage=None),
])
def test_empty_or_oddly_shaped_answers_are_bad_output(response):
    a, _ = adapter(response)
    with pytest.raises(LLMBadOutput):
        call(a)


def test_non_text_blocks_are_ignored_and_missing_usage_is_not_recorded():
    response = SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="hmm"), SimpleNamespace(type="text", text='{"answer": "ok"}')],
                               stop_reason="end_turn")
    a, _ = adapter(response)
    assert call(a) == {"answer": "ok"} and a.last_usage is None


def test_the_ladder_repairs_once_through_this_adapter_too():
    a, stub = adapter(reply('{"answer": 1}'), reply('{"answer": "ok"}'))
    data, usage = complete_structured(a.send, mode="strict", schema=SCHEMA, spec=SPEC, model="m", system="SYS", user="USER", schema_name="n", max_tokens=50, reasoning_effort=None)
    assert data == {"answer": "ok"} and usage == {"input_tokens": 24, "output_tokens": 14}
    assert [m["role"] for m in stub.requests[1]["messages"]] == ["user", "assistant", "user"]


def test_an_oversized_request_is_refused_before_the_client_is_touched():
    spec = ProviderSpec(**{**SPEC.__dict__, "max_request_tokens": 100})
    a, stub = adapter(reply(), spec=spec)
    with pytest.raises(LLMBadOutput, match="too large"):
        call(a, user="x" * 3000)
    assert stub.requests == []


@pytest.mark.skipif(SDK_INSTALLED, reason="the SDK is installed; this checks the no-SDK message")
def test_without_the_sdk_the_error_says_how_to_install_it_and_nothing_else_breaks():
    a = AnthropicAdapter(SPEC, "sk-ant-x")
    with pytest.raises(LLMMisconfigured, match=r"pip install -e \.\[anthropic\]"):
        call(a)


def test_the_router_builds_this_adapter_for_type_anthropic_and_uses_the_provider_name():
    stub = StubClient(reply())
    router = ModelRouter(Registry(), httpx.Client(), environ={"ANTHROPIC_API_KEY": "sk-ant-x"},
                         adapters={"anthropic": AnthropicAdapter(SPEC, "sk-ant-x", client=stub)})
    assert router.complete_json(model="anthropic:claude-x", system="s", user="u", schema_name="n", schema=SCHEMA) == {"answer": "ok"}
    assert router.last_usage == {"input_tokens": 12, "output_tokens": 7} and stub.requests[0]["model"] == "claude-x"
    assert isinstance(ModelRouter(Registry(), httpx.Client(), environ={"ANTHROPIC_API_KEY": "k"})._build(SPEC), AnthropicAdapter)


def test_a_missing_anthropic_key_is_a_misconfiguration_naming_the_variable(tmp_path):
    router = ModelRouter(Registry(), httpx.Client(), environ={}, root=tmp_path)
    with pytest.raises(LLMMisconfigured, match="ANTHROPIC_API_KEY"):
        router.complete_json(model="anthropic:claude-x", system="s", user="u", schema_name="n", schema=SCHEMA)


# ---------- against the real SDK's classes (skipped without the extra) ----------


@pytest.mark.skipif(not SDK_INSTALLED, reason="the anthropic extra is not installed")
@pytest.mark.parametrize("name, status, expected", [
    ("AuthenticationError", 401, LLMMisconfigured), ("PermissionDeniedError", 403, LLMMisconfigured), ("NotFoundError", 404, LLMMisconfigured),
    ("BadRequestError", 400, LLMMisconfigured), ("UnprocessableEntityError", 422, LLMMisconfigured),
    ("RateLimitError", 429, LLMUnavailable), ("InternalServerError", 500, LLMUnavailable),
])
def test_real_sdk_status_errors_map_as_documented(name, status, expected):
    import anthropic

    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    error = getattr(anthropic, name)("boom", response=httpx.Response(status, request=request), body=None)
    assert type(map_sdk_error(error)) is expected


@pytest.mark.skipif(not SDK_INSTALLED, reason="the anthropic extra is not installed")
def test_real_sdk_connection_and_timeout_errors_are_unavailable():
    import anthropic

    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    assert type(map_sdk_error(anthropic.APIConnectionError(request=request))) is LLMUnavailable
    assert type(map_sdk_error(anthropic.APITimeoutError(request=request))) is LLMUnavailable
