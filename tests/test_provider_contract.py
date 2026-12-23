"""The fake provider, `PIA_FAKE_MODELS`, and one contract suite run against EVERY provider preset and adapter type.

Each provider is driven through the real `ModelRouter` (name resolution, ladder, validation, repair, limiter, error
mapping) with a canned transport behind it: `httpx.MockTransport` for the OpenAI-compatible presets, a stub client for
Anthropic, the fake adapter itself for `fake`. The same assertions hold for all of them."""

import json
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from pia.cli import app
from pia.llm.anthropic_adapter import AnthropicAdapter
from pia.llm.errors import LLMBadOutput, LLMMisconfigured, LLMUnavailable
from pia.llm.fake import DEMO_TEXT, FakeAdapter, minimal_value
from pia.llm.registry import PRESETS, Registry
from pia.llm.router import ModelRouter
from pia.llm.structured import validate
from pia.worker import build_services
from tests.platform_helpers import NOW, add_item, add_source, make_db

KEY = "sk-CONTRACT-SECRET"
SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}, "n": {"type": "integer"}}, "required": ["answer", "n"], "additionalProperties": False}
GOOD = {"answer": "ok", "n": 1}
RUNNER = CliRunner()


class Provider:
    """One provider under test, with a way to script what the 'server' answers (status, JSON body or exception)."""

    def __init__(self, name: str):
        self.name, self.spec = name, PRESETS[name]
        self.steps: list = []
        self.requests: list = []  # what reached the wire (or the stub client)
        http = httpx.Client(transport=httpx.MockTransport(self._http))
        env = {self.spec.key_env: KEY} if self.spec.key_env else {}
        adapters = {}
        if self.spec.type == "anthropic":
            self.stub = SimpleNamespace(messages=SimpleNamespace(create=self._sdk))
            adapters[name] = AnthropicAdapter(self.spec, KEY, client=self.stub)
        elif self.spec.type == "fake":
            self.fake = FakeAdapter(self.spec)
            adapters[name] = self.fake
        self.router = ModelRouter(Registry(), http, environ=env, sleep=lambda s: None, adapters=adapters)

    # --- the two transports ---

    def _http(self, request):
        self.requests.append(request)
        return self._next_http()

    def _next_http(self):
        status, body = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(status, Exception):
            raise status
        if status == 200:
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(body) if isinstance(body, dict) else body}, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 7, "completion_tokens": 3}})
        return httpx.Response(status, json={"error": body})

    def _sdk(self, **kwargs):
        self.requests.append(kwargs)
        status, body = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if status == 200:
            text = json.dumps(body) if isinstance(body, dict) else body
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn", usage=SimpleNamespace(input_tokens=7, output_tokens=3))
        error = Exception(f"HTTP {status} {KEY}")
        error.status_code = status
        raise error

    # --- scripting ---

    def answer(self, *steps):
        """Script the server: each step is (status, body); a fake provider answers by itself and is scripted directly."""
        if self.spec.type == "fake":
            self.fake.script = [self._fake_step(status, body) for status, body in steps]
        else:
            self.steps = list(steps)
        return self

    @staticmethod
    def _fake_step(status, body):
        errors = {401: LLMMisconfigured("bad key"), 404: LLMMisconfigured("no model"), 400: LLMMisconfigured("rejected"),
                  413: LLMBadOutput("too large"), 429: LLMUnavailable("slow down"), 500: LLMUnavailable("down")}
        return body if status == 200 else errors[status]

    def call(self, **overrides):
        args = dict(model=f"{self.name}:some/model", system="SYS", user="USER", schema_name="answer", schema=SCHEMA, max_tokens=64)
        args.update(overrides)
        return self.router.complete_json(**args)


ALL = sorted(PRESETS)


@pytest.mark.parametrize("name", ALL)
def test_every_provider_returns_a_validated_object_and_reports_usage(name):
    provider = Provider(name).answer((200, GOOD))
    assert provider.call() == GOOD
    assert provider.router.last_usage is not None and set(provider.router.last_usage) == {"input_tokens", "output_tokens"}


@pytest.mark.parametrize("name", ALL)
def test_every_provider_repairs_a_schema_violation_once_and_then_gives_up(name):
    provider = Provider(name).answer((200, {"answer": 5, "n": 1}), (200, GOOD))
    assert provider.call() == GOOD
    assert provider.router.last_usage["input_tokens"] >= 2  # both attempts are counted
    provider = Provider(name).answer((200, {"answer": 5, "n": 1}))
    with pytest.raises(LLMBadOutput):
        provider.call()


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("status, expected", [(401, LLMMisconfigured), (404, LLMMisconfigured), (400, LLMMisconfigured), (413, LLMBadOutput), (500, LLMUnavailable)])
def test_every_provider_maps_failures_to_the_documented_error_type(name, status, expected):
    provider = Provider(name).answer((status, "boom"))
    with pytest.raises(expected) as excinfo:
        provider.call()
    assert type(excinfo.value) is expected
    assert KEY not in str(excinfo.value)


@pytest.mark.parametrize("name", ALL)
def test_every_provider_honours_the_max_tokens_and_effort_capabilities(name):
    provider = Provider(name).answer((200, GOOD))
    provider.call(max_tokens=77, reasoning_effort="low")
    spec = provider.spec
    if spec.type == "openai":
        body = json.loads(provider.requests[0].content)
        assert body[spec.max_tokens_param] == 77 and ("reasoning_effort" in body) is spec.reasoning_effort and ("temperature" in body) is spec.temperature
        assert ("authorization" in provider.requests[0].headers) is bool(spec.key_env)
    elif spec.type == "anthropic":
        assert provider.requests[0]["max_tokens"] == 77 and "temperature" not in provider.requests[0]
    else:
        body = provider.fake.requests[0]
        assert body[spec.max_tokens_param] == 77


@pytest.mark.parametrize("name", [n for n in ALL if PRESETS[n].type == "openai"])
def test_openai_compatible_presets_build_the_response_format_their_mode_names(name):
    provider = Provider(name).answer((200, GOOD))
    provider.call()
    body = json.loads(provider.requests[0].content)
    mode = provider.spec.structured
    assert {"strict": "json_schema", "schema": "json_schema", "json": "json_object", "prompt": None}[mode] == (body.get("response_format") or {}).get("type")
    if mode == "strict":
        assert body["response_format"]["json_schema"]["strict"] is True
    if mode in ("json", "prompt"):
        assert json.dumps(SCHEMA) in body["messages"][0]["content"]


def test_all_ten_providers_and_two_extra_adapters_are_covered_by_this_suite():
    assert len(ALL) == 11 and {PRESETS[n].type for n in ALL} == {"openai", "anthropic", "fake"}


# ---------- the fake provider itself ----------


def test_the_fake_answers_the_smallest_valid_object_for_a_schema():
    schema = {"type": "object", "properties": {"kind": {"type": "string", "enum": ["paper", "news"]}, "text": {"type": "string"}, "summary": {"type": "string"},
                                               "score": {"type": "integer"}, "ok": {"type": "boolean"}, "tags": {"type": "array", "items": {"type": "string"}},
                                               "when": {"type": ["string", "null"]}},
              "required": ["kind", "text", "summary", "score", "ok", "tags", "when"], "additionalProperties": False}
    answer = minimal_value(schema, [])
    assert answer == {"kind": "paper", "text": "", "summary": DEMO_TEXT, "score": 0, "ok": False, "tags": [], "when": None}
    assert validate(schema, answer) is None


def test_the_fake_answers_every_item_a_batched_prompt_lists():
    schema = {"type": "object", "properties": {"results": {"type": "array", "items": {"type": "object", "properties": {"index": {"type": "integer"}, "summary": {"type": "string"}},
                                                                                       "required": ["index", "summary"], "additionalProperties": False}}},
              "required": ["results"], "additionalProperties": False}
    user = 'Assess these.\n<items>\n[{"index": 0, "title": "a"}, {"index": 1, "title": "b"}]\n</items>'
    assert [r["index"] for r in minimal_value(schema, [0, 1])["results"]] == [0, 1]
    adapter = FakeAdapter(PRESETS["fake"])
    reply = adapter.send(model="m", system="s", user=user, schema_name="n", schema=schema)
    assert [r["index"] for r in json.loads(reply.text)["results"]] == [0, 1]
    assert adapter.requests[0]["messages"][1]["content"] == user  # it records what it would have sent


def test_the_fake_follows_a_script_of_answers_and_exceptions():
    adapter = FakeAdapter(PRESETS["fake"], [{"answer": "one"}, LLMUnavailable("down"), {"answer": "three"}])
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}
    send = lambda: adapter.send(model="m", system="s", user="u", schema_name="n", schema=schema)  # noqa: E731
    assert json.loads(send().text) == {"answer": "one"}
    with pytest.raises(LLMUnavailable):
        send()
    assert json.loads(send().text) == {"answer": "three"} and len(adapter.requests) == 3


# ---------- PIA_FAKE_MODELS ----------


def test_fake_models_route_every_task_to_the_fake_with_no_key(tmp_path):
    services = build_services({"PIA_FAKE_MODELS": "1"}, models_path=tmp_path / "missing.toml")
    try:
        assert services.models_available and set(services.config.tasks.values()) == {"fake:demo"}
        assert services.config.unpriced_models() == [] and "PIA_FAKE_MODELS" in services.notes[0]
    finally:
        services.close()


def test_a_cycle_on_a_scratch_database_with_fake_models_fills_summaries_and_touches_no_network(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch.db"
    conn = make_db(scratch)
    add_source(conn, "Feed")
    add_item(conn, "A paper on language models", content="We study large language model agents in depth. " * 12, kind="paper")
    add_item(conn, "Another post about neural networks", content="Machine learning notes. " * 10)
    conn.close()
    import pia.store.db as store_db

    monkeypatch.setattr(store_db, "DEFAULT_DB", tmp_path / "never-opened" / "platform.db")  # the real default must not be touched
    monkeypatch.setenv("PIA_FAKE_MODELS", "1")
    result = RUNNER.invoke(app, ["run-once", "--data", str(scratch), "--no-fetch"])  # the network guard fails any real connection
    assert result.exit_code == 0, result.output
    stats = json.loads(result.output[result.output.index("{"):])
    assert stats["assess"]["assessed"] == 2 and "errors" not in stats
    import sqlite3

    check = sqlite3.connect(scratch)
    assert check.execute("SELECT COUNT(*) FROM items WHERE summary = ?", (DEMO_TEXT,)).fetchone()[0] == 2
    assert {row[0] for row in check.execute("SELECT DISTINCT provider FROM llm_usage")} == {"fake"}
    assert not (tmp_path / "never-opened").exists()
    check.close()
