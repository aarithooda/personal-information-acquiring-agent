import tomllib
from pathlib import Path

import pytest

from pia.config import ConfigError
from pia.http import SourceError
from pia.llm.registry import PRESETS, ModelRef, Registry, parse_model_ref

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("ref, expected", [
    ("ollama:gpt-oss:20b", ("ollama", "gpt-oss:20b")),  # only the first colon splits
    ("openrouter:openai/gpt-oss-120b", ("openrouter", "openai/gpt-oss-120b")),
    ("groq:openai/gpt-oss-20b", ("groq", "openai/gpt-oss-20b")),
    ("openai/gpt-oss-20b", (None, "openai/gpt-oss-20b")),  # a bare name: no provider prefix
    ("  gpt-5-mini ", (None, "gpt-5-mini")),
])
def test_parse_model_ref_splits_on_the_first_colon_only(ref, expected):
    assert parse_model_ref(ref) == expected


@pytest.mark.parametrize("ref", ["", "   ", ":model", "groq:"])
def test_parse_model_ref_rejects_malformed_names(ref):
    with pytest.raises(ConfigError):
        parse_model_ref(ref)


def test_bare_names_resolve_to_groq_unless_a_default_is_set():
    assert Registry().resolve("openai/gpt-oss-20b") == ModelRef("groq", "openai/gpt-oss-20b")
    registry = Registry.from_config({"providers": {"default": "ollama"}})
    assert registry.resolve("gpt-oss-20b") == ModelRef("ollama", "gpt-oss-20b")


def test_prefixed_names_resolve_and_keep_the_model_intact():
    registry = Registry()
    assert registry.resolve("ollama:gpt-oss:20b") == ModelRef("ollama", "gpt-oss:20b")
    assert str(registry.resolve("openrouter:openai/gpt-oss-120b")) == "openrouter:openai/gpt-oss-120b"


def test_an_unknown_provider_is_a_config_error_that_names_it():
    with pytest.raises(ConfigError, match="nosuch"):
        Registry().resolve("nosuch:model")


def test_jev_is_reserved_so_the_boolean_and_a_provider_table_never_clash():
    with pytest.raises(ConfigError, match="reserved"):
        Registry().resolve("jev:jev-1")
    with pytest.raises(ConfigError, match="reserved"):
        Registry.from_config({"providers": {"jev": {"type": "openai", "base_url": "http://x"}}})
    assert Registry.from_config({"providers": {"jev": False}}).default == "groq"  # the boolean is untouched


def test_the_current_models_toml_format_still_loads():
    """The owner's file (providers.jev, tasks with bare names, [prices.*]) must keep working untouched."""
    data = tomllib.loads("""
[providers]
jev = false
[tasks]
assess = "openai/gpt-oss-20b"
[prices."openai/gpt-oss-20b"]
provider = "groq"
input = 0.075
output = 0.30
""")
    registry = Registry.from_config(data)
    assert registry.resolve(data["tasks"]["assess"]).provider == "groq"


def test_presets_cover_the_ten_providers_plus_the_fake():
    assert {"groq", "openai", "anthropic", "gemini", "mistral", "deepseek", "openrouter", "together", "ollama", "lmstudio"} <= set(PRESETS)
    assert PRESETS["anthropic"].type == "anthropic" and PRESETS["groq"].type == "openai"
    assert PRESETS["ollama"].local and PRESETS["ollama"].key_env is None
    assert PRESETS["groq"].key_env == "GROQ_API_KEY" and PRESETS["groq"].schema_error_markers == ("json_validate_failed",)
    assert {n for n, p in PRESETS.items() if p.verified} == {"groq"}  # live use only; tests with fakes do not count


def test_a_providers_table_overrides_only_what_it_names():
    registry = Registry.from_config({"providers": {"groq": {"tpm": 8000, "rpm": 30, "extra_body": {"service_tier": "flex"}}}})
    spec = registry.providers["groq"]
    assert (spec.tpm, spec.rpm, spec.extra_body) == (8000, 30, {"service_tier": "flex"})
    assert spec.base_url == PRESETS["groq"].base_url and spec.key_env == "GROQ_API_KEY"


def test_a_new_openai_compatible_provider_needs_a_base_url():
    registry = Registry.from_config({"providers": {"acme": {"base_url": "https://llm.example/v1", "key_env": "ACME_KEY"}}})
    assert registry.resolve("acme:small").provider == "acme"
    with pytest.raises(ConfigError, match="base_url"):
        Registry.from_config({"providers": {"acme": {"key_env": "ACME_KEY"}}})


@pytest.mark.parametrize("table, message", [
    ({"type": "carrier-pigeon", "base_url": "http://x"}, "adapter type"),
    ({"structured": "magic"}, "structured mode"),
    ({"max_tokens_param": "n"}, "max_tokens_param"),
    ({"rpm": -1}, "negative"),
    ({"rpm": "fast"}, "wrong type"),
    ({"tpm": True}, "wrong type"),
    ({"colour": "red"}, "unknown setting"),
])
def test_bad_provider_settings_are_config_errors_naming_the_table(table, message):
    with pytest.raises(ConfigError, match=message) as excinfo:
        Registry.from_config({"providers": {"groq": table}})
    assert "[providers.groq]" in str(excinfo.value)


def test_a_default_that_is_not_a_provider_is_a_config_error():
    with pytest.raises(ConfigError, match="default"):
        Registry.from_config({"providers": {"default": "nowhere"}})


def test_per_model_tables_override_capabilities_and_carry_prices():
    data = {"models": {"groq:llama-3.3-70b-versatile": {"structured": "schema", "input": 0.59, "output": 0.79},
                       "ollama:gpt-oss:20b": {"max_request_tokens": 12000}}}
    registry = Registry.from_config(data)
    assert registry.spec_for("groq:llama-3.3-70b-versatile").structured == "schema"
    assert registry.spec_for("groq:openai/gpt-oss-20b").structured == "strict"  # other models keep the provider's mode
    assert registry.spec_for("ollama:gpt-oss:20b").max_request_tokens == 12000
    assert registry.price_for("groq:llama-3.3-70b-versatile") == {"input": 0.59, "output": 0.79}
    assert registry.price_for("groq:openai/gpt-oss-20b") is None


@pytest.mark.parametrize("models", [
    {"nopefix": {"input": 1}},  # no provider prefix
    {"nosuch:m": {"input": 1}},  # unknown provider
    {"groq:m": {"input": -1}},
    {"groq:m": {"input": "cheap"}},
    {"groq:m": {"structured": "magic"}},
    {"groq:m": {"colour": 1}},
])
def test_bad_per_model_tables_are_config_errors(models):
    with pytest.raises(ConfigError):
        Registry.from_config({"models": models})


def test_source_error_keeps_the_start_of_a_refusal_body_but_not_in_the_message():
    """Byte-for-byte the change from the Curiosity branch (338f5e1): the body is for matching, never for logs."""
    error = SourceError("https://x: HTTP 400", status=400, body="json_validate_failed ...")
    assert error.body.startswith("json_validate_failed") and "json_validate_failed" not in str(error)
    assert SourceError("m").body == ""
