"""The router, the provider-aware cost meter, and how they are wired into the worker and the app."""

import json
import re
from datetime import timedelta

import httpx
import pytest

from pia.acquire import runner
from pia.config import ConfigError
from pia.intel.assess import assess_pending
from pia.intel.usage import Meter, ModelConfig, spent_today, usage_summary
from pia.llm.errors import LLMBadOutput, LLMMisconfigured, LLMUnavailable
from pia.llm.registry import Registry
from pia.llm.router import ModelRouter
from pia.models import RawItem
from pia.worker import Services, build_services, run_cycle
from tests.platform_helpers import NOW, add_item, add_source, make_db
from tests.test_platform_misc import OneItemAdapter

ENV = {"GROQ_API_KEY": "gsk_test", "OPENAI_API_KEY": "sk-test"}

TWO_PROVIDERS = """
[providers]
jev = false
[tasks]
assess = "groq:openai/gpt-oss-20b"
brief = "ollama:gpt-oss:20b"
extract = "ollama:gpt-oss:20b"
source_eval = "ollama:gpt-oss:20b"
[models."groq:openai/gpt-oss-20b"]
input = 0.075
output = 0.30
[providers.ollama]
base_url = "http://localhost:11434/v1"
"""


GROQ_TASKS = """[tasks]
assess = "groq:m"
brief = "groq:m"
extract = "groq:m"
source_eval = "groq:m"
"""


def config_from(tmp_path, text):
    path = tmp_path / "models.toml"
    path.write_text(text, encoding="utf-8")
    return ModelConfig.load(path)


def answer_for(request: httpx.Request) -> dict:
    body = json.loads(request.content)
    user = body["messages"][1]["content"]
    if "<items>" in user:
        listed = json.loads(user.split("<items>\n")[1].split("\n</items>")[0])
        return {"results": [{"index": e["index"], "domain": "ai", "kind": "article", "significance": 5, "topics": [], "entities": [], "summary": "S."} for e in listed]}
    return {"summary": "It shows a result.", "why_it_matters": "It matters.", "key_points": ["A."], "sections": []}


def make_services(config, handler, environ=ENV):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    router = ModelRouter(config.registry, http, environ=environ, sleep=lambda s: None)
    services = Services(http=http, config=config, router=router)
    services.llm = Meter(router, config, clock=lambda: NOW)
    return services


def seeded_conn(monkeypatch):
    conn = make_db()
    add_source(conn, "AI Lab", domains=("ai",), trust=0.9)
    item = RawItem(source="x", external_id="1", url="https://lab.example/agents", title="A landmark result on AI agents",
                   content="A long description of the result. " * 10, published_at=NOW)
    monkeypatch.setattr(runner, "build_adapter", lambda row: OneItemAdapter([item]))
    return conn


# ---------- two providers in one cycle ----------


def test_a_cycle_routes_two_tasks_to_two_providers_and_records_each_by_name(monkeypatch, tmp_path):
    hosts = []

    def handler(request):
        if request.url.host == "lab.example":
            return httpx.Response(404)
        hosts.append((request.url.host, request.headers.get("authorization")))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer_for(request))}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 40}})

    conn = seeded_conn(monkeypatch)
    services = make_services(config_from(tmp_path, TWO_PROVIDERS), handler)
    stats = run_cycle(conn, services, NOW)
    assert "errors" not in stats and stats["assess"]["assessed"] == 1 and stats["briefs"] == 1
    assert hosts[0] == ("api.groq.com", "Bearer gsk_test") and hosts[1] == ("localhost", None)  # the local one gets no key
    rows = {row["task"]: (row["provider"], row["model"], row["cost_usd"]) for row in conn.execute("SELECT * FROM llm_usage")}
    assert rows["assess"][:2] == ("groq", "openai/gpt-oss-20b") and rows["assess"][2] > 0
    assert rows["brief"] == ("ollama", "gpt-oss:20b", 0.0)  # a local model costs nothing
    judged = conn.execute("SELECT provider, model FROM judgements WHERE task = 'assess'").fetchone()
    assert tuple(judged) == ("groq", "openai/gpt-oss-20b")


# ---------- unpriced models ----------


UNPRICED = """
[tasks]
assess = "openai:gpt-5-mini"
brief = "openai:gpt-5-mini"
extract = "openai:gpt-5-mini"
source_eval = "openai:gpt-5-mini"
[budget]
daily_usd = 1.0
"""


def openai_handler(request):
    if request.url.host == "lab.example":
        return httpx.Response(404)
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer_for(request))}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 1000, "completion_tokens": 500}})


def test_an_unpriced_remote_model_is_flagged_never_shown_as_free(monkeypatch, tmp_path):
    config = config_from(tmp_path, UNPRICED)
    assert config.unpriced_models() == ["openai:gpt-5-mini"]
    assert "No price for openai:gpt-5-mini" in config.warnings()[0] and "daily cap" in config.warnings()[0]
    conn = seeded_conn(monkeypatch)
    run_cycle(conn, make_services(config, openai_handler), NOW)
    summary = usage_summary(conn, NOW, 1, config=config)
    assert summary["total_usd"] == 0 and summary["unpriced"]["calls"] == 2 and summary["unpriced"]["tokens"] == 3000
    assert summary["unpriced_today"]["calls"] == 2 and summary["unpriced"]["models"] == ["openai:gpt-5-mini"]
    assert all(row["priced"] is False for row in summary["by_task"])
    # adding the price later prices those calls in the summary, with no migration
    priced = config_from(tmp_path, UNPRICED + '[models."openai:gpt-5-mini"]\ninput = 0.25\noutput = 2.0\n')
    assert usage_summary(conn, NOW, 1, config=priced)["unpriced"]["calls"] == 0


def test_a_local_model_is_shown_as_local_not_unpriced(monkeypatch, tmp_path):
    config = config_from(tmp_path, TWO_PROVIDERS)
    assert config.unpriced_models() == [] and config.is_priced("ollama", "gpt-oss:20b")
    conn = seeded_conn(monkeypatch)
    run_cycle(conn, make_services(config, lambda r: httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer_for(r))}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 5, "completion_tokens": 5}}) if r.url.host != "lab.example" else httpx.Response(404)), NOW)
    summary = usage_summary(conn, NOW, 1, config=config)
    assert summary["unpriced"]["calls"] == 0 and {row["local"] for row in summary["by_task"] if row["provider"] == "ollama"} == {True}


def test_with_unpriced_stop_the_worker_skips_unpriced_models_without_calling_them(monkeypatch, tmp_path):
    config = config_from(tmp_path, UNPRICED.replace("[budget]", '[budget]\nunpriced = "stop"'))
    assert config.blocked("assess")
    calls = []
    conn = seeded_conn(monkeypatch)
    services = make_services(config, lambda r: (calls.append(r), httpx.Response(404))[1])
    stats = run_cycle(conn, services, NOW)
    assert stats["unpriced_skipped"][:2] == ["assess", "extract"] and "assess" not in stats and "briefs" not in stats
    assert [c for c in calls if c.url.host != "lab.example"] == []


def test_the_meter_itself_refuses_an_unpriced_model_under_stop(tmp_path):
    config = config_from(tmp_path, UNPRICED.replace("[budget]", '[budget]\nunpriced = "stop"'))
    meter = Meter(ModelRouter(config.registry, httpx.Client(transport=httpx.MockTransport(lambda r: pytest.fail("no call")))), config)
    with pytest.raises(LLMMisconfigured, match="no price"):
        meter.complete_json(model="openai:gpt-5-mini", system="s", user="u", schema_name="n", schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False})


# ---------- the legacy fallback and config errors ----------


def test_with_no_models_file_and_a_groq_key_behaviour_is_what_it_always_was(tmp_path):
    services = build_services({"GROQ_API_KEY": "gsk_x"}, models_path=tmp_path / "missing.toml")
    try:
        assert services.models_available and services.llm is not None and services.notes == []
        assert services.config.model_for("assess") == "openai/gpt-oss-20b" and services.config.provider("openai/gpt-oss-20b") == "groq"
        assert services.config.unpriced_models() == []  # the built-in Groq prices come with the built-in tasks
        assert services.groq_key is not None  # compatibility property, truthy when models exist
    finally:
        services.close()


def test_with_no_models_file_and_no_key_it_runs_deterministically_and_says_how_to_choose(tmp_path, monkeypatch):
    monkeypatch.setattr("pia.config.ENV_FILES", ())  # a developer's real .env must not decide this test
    services = build_services({}, models_path=tmp_path / "missing.toml")
    try:
        assert not services.models_available and services.llm is None and services.groq_key is None
        assert "No model is configured" in services.notes[0] and "models.example.toml" in services.notes[0]
    finally:
        services.close()


def test_a_bad_models_file_means_no_models_and_a_note_that_says_why(tmp_path):
    path = tmp_path / "models.toml"
    path.write_text('[tasks]\nassess = "nosuch:m"\nbrief = "groq:x"\nextract = "groq:x"\nsource_eval = "groq:x"\n', encoding="utf-8")
    services = build_services({"GROQ_API_KEY": "gsk_x"}, models_path=path)
    try:
        assert not services.models_available and "nosuch" in services.notes[0] and "unusable" in services.notes[0]
    finally:
        services.close()


def test_a_missing_key_for_one_provider_is_noted_but_the_others_still_work(tmp_path):
    path = tmp_path / "models.toml"
    path.write_text(TWO_PROVIDERS.replace('brief = "ollama:gpt-oss:20b"', 'brief = "openai:gpt-5"'), encoding="utf-8")
    services = build_services({"GROQ_API_KEY": "gsk_x"}, models_path=path)
    try:
        assert services.models_available
        assert any("OPENAI_API_KEY not found" in note and "openai" in note for note in services.notes)
    finally:
        services.close()


@pytest.mark.parametrize("text, message", [
    ('[tasks]\nassess = "groq:m"\n', "no model for"),
    (GROQ_TASKS + '[budget]\nunpriced = "maybe"\n', "unpriced must be"),
    ('[budget]\ndaily_usd = 1\n', "uncomment one provider block"),
    ("[tasks\nbroken", "not valid TOML"),
    ('[providers.groq]\nstructured = "magic"\n', "[providers.groq]"),
])
def test_unusable_models_files_are_config_errors(tmp_path, text, message):
    with pytest.raises(ConfigError, match=re.escape(message)):
        config_from(tmp_path, text)


def test_the_owners_current_models_file_still_loads_untouched():
    from pia.config import PROJECT_ROOT

    path = PROJECT_ROOT / "config" / "models.toml"
    if not path.is_file():
        pytest.skip("no local config/models.toml")
    config = ModelConfig.load(path)
    assert config.resolve(config.model_for("assess")).provider == "groq" and config.unpriced_models() == []
    assert config.cost("openai/gpt-oss-20b", 1_000_000, 0) == pytest.approx(0.075)


def test_jev_pricing_works_from_either_the_old_or_the_canonical_table(tmp_path):
    old = config_from(tmp_path, GROQ_TASKS + '[prices.jev]\nprovider = "typesafe"\ninput = 0.042\noutput = 0.0\n')
    new = config_from(tmp_path, GROQ_TASKS + '[models."typesafe:jev"]\ninput = 0.042\noutput = 0.0\n')
    for config in (old, new):
        assert config.cost("jev-1.13.0", 1_000_000, 5) == pytest.approx(0.042) and config.provider("jev-1.13.0") == "typesafe"


# ---------- errors in the pipeline ----------


def test_a_misconfigured_model_stops_assessment_at_once_but_an_outage_gets_a_second_try():
    conn = make_db()
    add_source(conn, "Feed")
    for n in range(40):
        add_item(conn, f"Post {n} about neural networks", content="Machine learning notes. " * 10)
    from tests.platform_helpers import ScriptedLLM

    bad = ScriptedLLM(LLMMisconfigured("bad key"))
    report = assess_pending(conn, bad, "m", NOW, batch_size=10)
    assert report.stopped_early and len(bad.calls) == 1
    down = ScriptedLLM(LLMUnavailable("down"))
    report = assess_pending(conn, down, "m", NOW, batch_size=10)
    assert report.stopped_early and len(down.calls) == 2


def test_the_router_turns_a_missing_key_into_a_misconfiguration_without_calling(tmp_path):
    router = ModelRouter(Registry(), httpx.Client(transport=httpx.MockTransport(lambda r: pytest.fail("no call"))), environ={}, root=tmp_path)
    with pytest.raises(LLMMisconfigured, match="GROQ_API_KEY"):
        router.complete_json(model="openai/gpt-oss-20b", system="s", user="u", schema_name="n", schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False})
    with pytest.raises(LLMMisconfigured, match="unknown provider"):
        router.complete_json(model="nosuch:m", system="s", user="u", schema_name="n", schema={})


def test_the_router_validates_answers_and_repairs_once(tmp_path):
    replies = ['{"answer": 1}', '{"answer": "ok"}']
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": replies.pop(0)}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}})

    router = ModelRouter(Registry(), httpx.Client(transport=httpx.MockTransport(handler)), environ=ENV, sleep=lambda s: None)
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}
    assert router.complete_json(model="groq:m", system="s", user="u", schema_name="n", schema=schema) == {"answer": "ok"}
    assert len(seen) == 2 and router.last_usage == {"input_tokens": 20, "output_tokens": 4}
    replies[:] = ['{"answer": 1}', '{"answer": 2}']
    with pytest.raises(LLMBadOutput):
        router.complete_json(model="groq:m", system="s", user="u", schema_name="n", schema=schema)


def test_the_daily_limit_is_shared_by_every_router_a_request_thread_makes(tmp_path):
    config = config_from(tmp_path, GROQ_TASKS + '[providers.groq]\ntpd = 50\n')
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"choices": [{"message": {"content": '{"answer": "ok"}'}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 60, "completion_tokens": 1}})))
    first = ModelRouter(config.registry, http, environ=ENV)
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}
    first.complete_json(model="groq:m", system="s", user="u", schema_name="n", schema=schema)
    second = first.clone()
    with pytest.raises(LLMUnavailable, match="daily token limit"):
        second.complete_json(model="groq:m", system="s", user="u", schema_name="n", schema=schema)


def test_spent_today_ignores_unpriced_calls_so_the_summary_must_flag_them(monkeypatch, tmp_path):
    conn = seeded_conn(monkeypatch)
    config = config_from(tmp_path, UNPRICED)
    run_cycle(conn, make_services(config, openai_handler), NOW + timedelta(minutes=1))
    assert spent_today(conn, NOW) == 0  # the daily cap cannot see them; the System page and the warning say so
