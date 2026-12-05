import hashlib
import json
import sqlite3

import httpx
import pytest
from fakes import T0, FakeSource, make_item

from pia.db import MIGRATIONS, connect
from pia.doctor import run_checks
from pia.http import SourceError
from pia.pipeline import run_briefing

KEY = "gsk_test_1234567890abcdef"
CONFIG = """
[[source]]
type = "hn"
min_points = 100

[[source]]
type = "rss"
name = "blog"
url = "https://x.test/feed"
"""


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / ".env").write_text(f"GROQ_API_KEY={KEY}\n")
    config = root / "sources.toml"
    config.write_text(CONFIG)
    db = root / "data" / "pia.db"
    return root, config, db


def check(setup, **overrides):
    root, config, db = setup
    args = dict(db_path=db, config_path=config, root=root, environ={}, online=False)
    args.update(overrides)
    return {c.name: c for c in run_checks(**args)}


def digest(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_db(db, briefed=True):
    conn = connect(db)
    run_briefing(conn, None, [FakeSource("a", [make_item("a", 1, T0)] if briefed else [])], now=T0)
    conn.close()


def write_models(setup, model, *, prices=False, extra=""):
    """A config/models.toml in the test project's root sending every task to `model`."""
    root = setup[0]
    (root / "config").mkdir(exist_ok=True)
    price = f'[models."{model}"]\ninput = 0.1\noutput = 0.2\n' if prices else ""
    tasks = "\n".join(f'{task} = "{model}"' for task in ("assess", "brief", "extract", "source_eval"))
    (root / "config" / "models.toml").write_text(f"[tasks]\n{tasks}\n{price}{extra}", encoding="utf-8")


def test_a_healthy_setup_passes_every_offline_check(setup):
    make_db(setup[2])
    checks = check(setup)
    assert {c.status for c in checks.values()} == {"ok"}
    assert "built-in defaults" in checks["Models config"].detail and "models.example.toml" in checks["Models config"].detail
    assert f"schema v{len(MIGRATIONS)}" in checks["Database"].detail
    assert "2 sources" in checks["Sources config"].detail


def test_the_api_key_value_never_appears_in_any_output(setup):
    make_db(setup[2])
    for c in check(setup).values():
        assert KEY not in c.name + c.detail
        assert "gsk_test" not in c.detail


def test_the_key_check_says_where_the_key_was_found(setup):
    root = setup[0]
    (root / ".env").rename(root / ".env.txt")
    detail = check(setup)["Model provider: groq"].detail
    assert ".env.txt" in detail and "GROQ_API_KEY found" in detail


def test_a_missing_key_fails_with_instructions(setup):
    (setup[0] / ".env").unlink()
    result = check(setup)["Model provider: groq"]
    assert result.status == "fail" and "GROQ_API_KEY" in result.detail and ".env" in result.detail


def test_the_gsk_shape_warning_applies_to_groq_only(setup):
    (setup[0] / ".env").write_text("GROQ_API_KEY=not-a-groq-shape\n")
    assert check(setup)["Model provider: groq"].status == "warn"
    write_models(setup, 'openai:gpt-5-mini', prices=True)
    (setup[0] / ".env").write_text("OPENAI_API_KEY=whatever-shape\n")
    assert check(setup)["Model provider: openai"].status == "ok"


def test_a_broken_sources_config_fails_but_other_checks_still_run(setup):
    setup[1].write_text('[[source]]\ntype = "twitter"\n')
    checks = check(setup)
    assert checks["Sources config"].status == "fail" and "twitter" in checks["Sources config"].detail
    assert "Model provider: groq" in checks and "Database" in checks


def test_a_missing_database_is_fine_and_is_not_created(setup):
    db = setup[2]
    result = check(setup)["Database"]
    assert result.status == "ok" and "not created yet" in result.detail
    assert not db.exists() and not db.parent.exists()


def test_an_old_schema_warns_that_it_will_upgrade_and_is_not_touched(setup):
    db = setup[2]
    db.parent.mkdir()
    old = sqlite3.connect(db)
    old.executescript(f"BEGIN;\n{MIGRATIONS[0]}\nPRAGMA user_version = 1;\nCOMMIT;")
    old.close()
    before = digest(db)
    result = check(setup)["Database"]
    assert result.status == "warn" and "upgraded" in result.detail
    assert digest(db) == before


def test_a_database_from_a_newer_version_is_a_failure(setup):
    db = setup[2]
    db.parent.mkdir()
    newer = sqlite3.connect(db)
    newer.execute("PRAGMA user_version = 99")
    newer.close()
    result = check(setup)["Database"]
    assert result.status == "fail" and "newer" in result.detail


def test_a_corrupt_database_file_is_reported_not_a_crash(setup):
    db = setup[2]
    db.parent.mkdir()
    db.write_bytes(b"this is definitely not a sqlite database" * 50)
    result = check(setup)["Database"]
    assert result.status == "fail" and "cannot be read" in result.detail


def test_offline_checks_never_modify_the_database(setup):
    make_db(setup[2])
    before = digest(setup[2])
    check(setup)
    assert digest(setup[2]) == before


# ---------- --online: real network calls in production, fakes here ----------


def completion(content='{"ok": true}'):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 20, "completion_tokens": 4}})


def groq_client(status=200, body=None):
    """A model server: chat completions answer with `status`; GET /models lists what a local server would have."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "gpt-oss:20b"}]})
        if status != 200:
            return httpx.Response(status, json=body or {"error": "nope"})
        return completion()

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def test_online_makes_one_tiny_call_per_provider_through_the_real_path_and_checks_each_source(setup):
    make_db(setup[2])
    before = digest(setup[2])
    client, seen = groq_client()
    sources = [FakeSource("good", [make_item("good", 1, T0)]), FakeSource("down", error=SourceError("HTTP 503"))]
    checks = check(setup, online=True, client=client, sources=sources, now=T0)

    assert checks["Model API: groq"].status == "ok" and "answered in" in checks["Model API: groq"].detail
    assert len(seen) == 1 and seen[0].url.path.endswith("/chat/completions") and seen[0].headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(seen[0].content)
    assert body["response_format"]["json_schema"]["schema"]["required"] == ["ok"] and body["messages"][0]["content"] == "Reply with JSON."
    assert checks["Source: good"].status == "ok" and "1 item" in checks["Source: good"].detail
    assert checks["Source: down"].status == "fail" and "503" in checks["Source: down"].detail
    assert digest(setup[2]) == before
    assert all(KEY not in c.name + c.detail for c in checks.values())


def test_a_rejected_key_is_diagnosed(setup):
    client, _ = groq_client(status=401)
    result = check(setup, online=True, client=client, sources=[], now=T0)["Model API: groq"]
    assert result.status == "fail" and "rejected" in result.detail and KEY not in result.detail


def test_an_unknown_model_is_diagnosed_as_a_wrong_name(setup):
    client, _ = groq_client(status=404)
    result = check(setup, online=True, client=client, sources=[], now=T0)["Model API: groq"]
    assert result.status == "fail" and "model name not found at this provider" in result.detail


def test_a_provider_that_rejects_the_structured_mode_is_told_which_lower_mode_to_set(setup):
    client, _ = groq_client(status=400, body={"error": {"message": "response_format json_schema is not supported with this model"}})
    result = check(setup, online=True, client=client, sources=[], now=T0)["Model API: groq"]
    assert result.status == "fail" and 'structured = "json"' in result.detail and KEY not in result.detail


def test_an_outage_is_reported_as_unavailable_not_as_a_configuration_error(setup):
    client, _ = groq_client(status=503)
    result = check(setup, online=True, client=client, sources=[], now=T0)["Model API: groq"]
    assert result.status == "fail" and "try again shortly" in result.detail


def test_without_a_key_the_online_call_is_skipped_not_crashed(setup):
    (setup[0] / ".env").unlink()
    client, seen = groq_client()
    result = check(setup, online=True, client=client, sources=[], now=T0)["Model API: groq"]
    assert result.status == "fail" and "skipped" in result.detail and seen == []


def test_offline_mode_makes_no_network_calls(setup):
    client, seen = groq_client()
    check(setup, online=False, client=client, sources=[FakeSource("s")])
    assert seen == []


# ---------- other providers, local servers, prices ----------


def test_an_unpriced_remote_model_is_a_warning_and_a_local_one_is_not(setup):
    write_models(setup, "openai:gpt-5-mini")
    (setup[0] / ".env").write_text("OPENAI_API_KEY=sk-test\n")
    checks = check(setup)
    assert checks["Model prices"].status == "warn" and "No price for openai:gpt-5-mini" in checks["Model prices"].detail
    write_models(setup, "ollama:gpt-oss:20b")
    assert check(setup)["Model prices"].status == "ok"
    write_models(setup, "openai:gpt-5-mini", prices=True)
    assert check(setup)["Model prices"].status == "ok"


def test_each_provider_in_use_is_checked_and_a_missing_key_names_the_variable_not_a_value(setup):
    write_models(setup, "groq:openai/gpt-oss-20b", prices=True, extra='[tasks]\n')  # an invalid duplicate table must be reported, not crash
    assert check(setup)["Models config"].status == "fail"
    root = setup[0]
    (root / "config" / "models.toml").write_text(
        '[tasks]\nassess = "groq:a"\nbrief = "openai:b"\nextract = "openai:b"\nsource_eval = "openai:b"\n', encoding="utf-8")
    checks = check(setup)
    assert checks["Model provider: groq"].status == "ok" and checks["Model provider: openai"].status == "fail"
    assert "OPENAI_API_KEY not found" in checks["Model provider: openai"].detail


def test_a_local_provider_needs_no_key_and_the_ollama_warning_is_shown(setup):
    write_models(setup, "ollama:gpt-oss:20b")
    (setup[0] / ".env").unlink()
    result = check(setup)["Model provider: ollama"]
    assert result.status == "ok" and "no key needed" in result.detail and "context window" in result.detail


def test_online_a_local_server_that_is_down_is_reported_with_the_url(setup):
    write_models(setup, "ollama:gpt-oss:20b")

    def down(request):
        raise httpx.ConnectError("refused")

    client = httpx.Client(transport=httpx.MockTransport(down))
    checks = check(setup, online=True, client=client, sources=[], now=T0)
    assert checks["Model server: ollama"].status == "fail" and "localhost:11434" in checks["Model server: ollama"].detail and "running" in checks["Model server: ollama"].detail
    assert "Model API: ollama" not in checks  # no point sending a request to a server that is not there


def test_online_a_local_model_that_is_not_pulled_is_reported_with_what_the_server_has(setup):
    write_models(setup, "ollama:llama3:8b")
    client, _ = groq_client()
    result = check(setup, online=True, client=client, sources=[], now=T0)["Model server: ollama"]
    assert result.status == "fail" and "llama3:8b" in result.detail and "gpt-oss:20b" in result.detail


def test_online_a_local_model_that_is_there_is_listed_then_called(setup):
    write_models(setup, "ollama:gpt-oss:20b")
    client, seen = groq_client()
    checks = check(setup, online=True, client=client, sources=[], now=T0)
    assert checks["Model server: ollama"].status == "ok" and checks["Model API: ollama"].status == "ok"
    assert [r.method for r in seen] == ["GET", "POST"] and "authorization" not in seen[1].headers


def test_the_anthropic_provider_without_its_sdk_fails_with_the_install_command(setup):
    import importlib.util

    if importlib.util.find_spec("anthropic") is not None:
        pytest.skip("the SDK is installed")
    write_models(setup, "anthropic:claude-haiku-5-5")
    (setup[0] / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-x\n")
    result = check(setup)["Model provider: anthropic"]
    assert result.status == "fail" and "pip install -e .[anthropic]" in result.detail


def test_effective_limits_are_shown_and_no_secret_appears_anywhere(setup):
    write_models(setup, "groq:openai/gpt-oss-20b", prices=True, extra='[providers.groq]\nrpm = 30\ntpm = 8000\n')
    checks = check(setup)
    assert "rpm 30" in checks["Model provider: groq"].detail and "tpm 8000" in checks["Model provider: groq"].detail
    assert all(KEY not in c.name + c.detail for c in checks.values())


# ---------- Jev and the interest profile (checks appear only when Jev is configured) ----------

JEV_KEY = "jev_secret_key_abcdef123"
PROFILE = """
[core_interest_areas]
[[core_interest_areas.area]]
name = "AI agents"
priority = "very_high"
specific_subtopics = ["tool use"]
[priority_hierarchy]
tier_1 = ["AI engineering"]
tier_2 = ["Research"]
"""


def with_jev(setup, *, key=True, profile=True, profile_text=PROFILE):
    root, config, db = setup
    if key:
        (root / ".env").write_text(f"GROQ_API_KEY={KEY}\nTYPESAFE_API_KEY={JEV_KEY}\n")
    path = root / "interests.toml"
    if profile:
        path.write_text(profile_text, encoding="utf-8")
    return path


def test_nothing_about_jev_appears_for_a_setup_that_does_not_use_it(setup):
    checks = check(setup)
    assert not [name for name in checks if "Jev" in name or "profile" in name.lower()]


def test_a_configured_jev_setup_reports_the_key_and_the_profile_without_leaking_the_key(setup):
    profile_path = with_jev(setup)
    checks = check(setup, profile_path=profile_path)
    assert checks["Jev API key"].status == "ok" and ".env" in checks["Jev API key"].detail
    profile_check = checks["Interest profile"]
    assert profile_check.status == "ok" and "hash" in profile_check.detail and "tokens" in profile_check.detail
    assert "requests per item" in profile_check.detail and "largest" in profile_check.detail  # the cost model of the current design
    assert all(JEV_KEY not in c.name + c.detail for c in checks.values())


def test_a_key_without_a_profile_warns_that_jev_triage_is_off(setup):
    profile_path = with_jev(setup, profile=False)
    checks = check(setup, profile_path=profile_path)
    assert checks["Interest profile"].status == "warn" and "interests.example.toml" in checks["Interest profile"].detail


def test_a_profile_without_a_key_warns_that_jev_triage_is_off(setup):
    profile_path = with_jev(setup, key=False)
    checks = check(setup, profile_path=profile_path)
    assert checks["Jev API key"].status == "warn" and "TYPESAFE_API_KEY" in checks["Jev API key"].detail
    assert checks["Interest profile"].status == "ok"


def test_an_invalid_profile_is_a_failure(setup):
    profile_path = with_jev(setup, profile_text="not = = toml")
    assert check(setup, profile_path=profile_path)["Interest profile"].status == "fail"


def test_a_very_large_profile_gets_an_advisory_warning(setup):
    big = PROFILE + "\n[technical_interests]\nvery_high = [" + ", ".join(f'"{"word " * 40}{i}"' for i in range(140)) + "]\n"  # a section Jev is actually sent
    profile_path = with_jev(setup, profile_text=big)
    result = check(setup, profile_path=profile_path)["Interest profile"]
    assert result.status == "warn" and "large" in result.detail


def jev_and_groq_client(jev_status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        if "typesafe" in str(request.url):
            body = {"models": [{"name": "jev-latest"}, {"name": "jev-preview"}]}
            return httpx.Response(jev_status, json=body if jev_status == 200 else {})
        return completion()

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_online_checks_jev_by_listing_models_which_sends_no_item_data(setup):
    profile_path = with_jev(setup)
    checks = check(setup, profile_path=profile_path, online=True, client=jev_and_groq_client(), sources=[], now=T0)
    assert checks["Jev API"].status == "ok" and "jev-latest" in checks["Jev API"].detail


def test_online_reports_a_rejected_jev_key(setup):
    profile_path = with_jev(setup)
    result = check(setup, profile_path=profile_path, online=True, client=jev_and_groq_client(401), sources=[], now=T0)["Jev API"]
    assert result.status == "fail" and "rejected" in result.detail and JEV_KEY not in result.detail


def test_a_profile_the_current_jev_design_cannot_use_is_a_failure_with_the_reason(setup):
    profile_path = with_jev(setup, profile_text='[low_value_information]\nusually_low_value = ["x"]\n')
    result = check(setup, profile_path=profile_path)["Interest profile"]
    assert result.status == "fail" and "priority tiers" in result.detail


def test_sections_that_jev_is_never_sent_do_not_count_toward_the_size_advisory(setup):
    prose = PROFILE + "\n[relevance_guidance]\nstrong_relevance_if = [" + ", ".join(f'"{"word " * 40}{i}"' for i in range(140)) + "]\n"
    assert check(setup, profile_path=with_jev(setup, profile_text=prose))["Interest profile"].status == "ok"
