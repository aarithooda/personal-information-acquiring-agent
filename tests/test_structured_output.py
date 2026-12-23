"""The structured-output ladder: request shape per mode, the local validator, the repair retry, and the audit that
keeps every schema in src/pia inside the validated subset."""

import importlib
import json
import pkgutil

import httpx
import pytest

import pia
from pia.intel import assess
from pia.llm.errors import LLMBadOutput
from pia.llm.openai_compat import OpenAICompatAdapter, build_body
from pia.llm.registry import PRESETS, ProviderSpec
from pia.llm.structured import complete_structured, parse_reply, unsupported_keywords, validate

SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "enum": ["yes", "no"]},
        "score": {"type": "integer"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "when": {"type": ["string", "null"]},
    },
    "required": ["answer", "score", "tags", "when"],
    "additionalProperties": False,
}
GOOD = {"answer": "yes", "score": 3, "tags": ["a"], "when": None}


def spec_with(mode, **extra):
    return ProviderSpec("t", base_url="https://t.example/v1", structured=mode, **extra)


def body_for(mode, **extra):
    return build_body(spec_with(mode, **extra), model="m", system="SYS", user="USER", schema_name="n", schema=SCHEMA, max_tokens=50, reasoning_effort=None)


# ---------- request shape per mode ----------


def test_strict_sends_a_strict_json_schema():
    assert body_for("strict")["response_format"] == {"type": "json_schema", "json_schema": {"name": "n", "strict": True, "schema": SCHEMA}}
    assert body_for("strict")["messages"][0]["content"] == "SYS"


def test_schema_mode_sends_a_non_strict_json_schema():
    assert body_for("schema")["response_format"] == {"type": "json_schema", "json_schema": {"name": "n", "schema": SCHEMA}}
    assert body_for("schema")["messages"][0]["content"] == "SYS"


def test_json_mode_asks_for_a_json_object_and_puts_the_schema_in_the_system_prompt():
    body = body_for("json")
    assert body["response_format"] == {"type": "json_object"}
    system = body["messages"][0]["content"]
    assert system.startswith("SYS") and json.dumps(SCHEMA) in system and "JSON" in system  # DeepSeek needs the word JSON in the prompt


def test_prompt_mode_sends_no_response_format_at_all():
    body = body_for("prompt")
    assert "response_format" not in body and json.dumps(SCHEMA) in body["messages"][0]["content"]


# ---------- the validator ----------


@pytest.mark.parametrize("value, problem", [
    (GOOD, None),
    ({**GOOD, "when": "2026-12-05"}, None),
    ({"answer": "yes", "score": 3, "tags": []}, "$.when is missing"),
    ({**GOOD, "answer": "maybe"}, "$.answer must be one of"),
    ({**GOOD, "score": "3"}, "$.score must be of type integer"),
    ({**GOOD, "score": True}, "$.score must be of type integer"),  # a boolean is not an integer
    ({**GOOD, "tags": ["a", 2]}, "$.tags[1] must be of type string"),
    ({**GOOD, "extra": 1}, "$.extra is not allowed"),
    ([GOOD], "must be of type object"),
])
def test_validator(value, problem):
    result = validate(SCHEMA, value)
    assert (result is None) if problem is None else (result is not None and problem in result)


def test_validator_names_the_path_of_a_nested_problem():
    nested = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {"significance": {"type": "integer", "enum": [1, 2, 3]}}, "required": ["significance"]}}}, "required": ["items"]}
    message = validate(nested, {"items": [{"significance": 1}, {"significance": 1}, {"significance": 1}, {"significance": 9}]})
    assert message.startswith("$.items[3].significance must be one of")


# ---------- parsing ----------


def test_prose_around_json_is_parsed_only_in_prompt_mode():
    text = 'Sure! Here is the answer:\n```json\n{"answer": "yes"}\n```\nHope that helps.'
    assert parse_reply(text, lenient=True) == {"answer": "yes"}
    with pytest.raises(LLMBadOutput):
        parse_reply(text, lenient=False)


@pytest.mark.parametrize("text", ["", "no braces", "{broken", "[1]"])
def test_unparseable_replies_are_bad_output(text):
    with pytest.raises(LLMBadOutput):
        parse_reply(text, lenient=True)


# ---------- the repair retry ----------


def scripted(*contents, mode="strict", usage=(10, 5)):
    """An adapter whose server replies with each content in turn; returns (send callable, requests seen)."""
    seen, replies = [], list(contents)

    def handler(request):
        seen.append(json.loads(request.content))
        body = {"choices": [{"message": {"content": replies.pop(0)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}
        return httpx.Response(200, json=body)

    spec = spec_with(mode)
    adapter = OpenAICompatAdapter(spec, "k", httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    request = dict(spec=spec, model="m", system="SYS", user="USER", schema_name="n", max_tokens=50, reasoning_effort=None)
    return (lambda **kw: adapter.send(**kw)), request, seen


def run(contents, mode="strict"):
    send, request, seen = scripted(*contents, mode=mode)
    return complete_structured(send, mode=mode, schema=SCHEMA, **request), seen


def test_a_valid_answer_needs_one_call():
    (data, usage), seen = run([json.dumps(GOOD)])
    assert data == GOOD and len(seen) == 1 and usage == {"input_tokens": 10, "output_tokens": 5}


def test_invalid_then_valid_costs_exactly_one_repair_and_sums_the_usage():
    bad = json.dumps({**GOOD, "answer": "maybe"})
    (data, usage), seen = run([bad, json.dumps(GOOD)])
    assert data == GOOD and len(seen) == 2
    assert usage == {"input_tokens": 20, "output_tokens": 10}
    repair = seen[1]["messages"][2:]
    assert repair[0] == {"role": "assistant", "content": bad}
    assert repair[1]["role"] == "user" and "$.answer must be one of" in repair[1]["content"]
    assert seen[1]["messages"][:2] == seen[0]["messages"]  # the same request, plus the correction


def test_unparseable_then_valid_is_also_repaired():
    (data, _), seen = run(["not json at all", json.dumps(GOOD)])
    assert data == GOOD and len(seen) == 2


def test_invalid_twice_raises_bad_output_after_exactly_two_calls():
    bad = json.dumps({**GOOD, "score": "x"})
    send, request, seen = scripted(bad, bad)
    with pytest.raises(LLMBadOutput, match=r"after one repair: \$\.score"):
        complete_structured(send, mode="strict", schema=SCHEMA, **request)
    assert len(seen) == 2


def test_prompt_mode_accepts_prose_around_the_json_without_a_repair():
    (data, _), seen = run([f"Here you go: {json.dumps(GOOD)} Thanks!"], mode="prompt")
    assert data == GOOD and len(seen) == 1


# ---------- the schema audit ----------


def all_schemas() -> dict[str, dict]:
    """Every module-level schema dict in src/pia, plus assess.schema() which is built per call."""
    found = {"pia.intel.assess.schema()": assess.schema(["ai", "mathematics"])}
    for info in pkgutil.walk_packages(pia.__path__, "pia."):
        try:
            module = importlib.import_module(info.name)
        except ImportError:  # an optional dependency (e.g. the web extras) is not installed
            continue
        for name, value in vars(module).items():
            if name.isupper() and "SCHEMA" in name and isinstance(value, dict) and value.get("type") == "object":
                found[f"{info.name}.{name}"] = value
    return found


def test_the_audit_finds_the_schemas_it_should():
    names = " ".join(all_schemas())
    for expected in ("OPINION_SCHEMA", "SUGGEST_SCHEMA", "brief.SCHEMA", "opportunities.SCHEMA", "STAGE1_SCHEMA", "STAGE2_SCHEMA", "assess.schema()"):
        assert expected in names


def test_every_schema_in_src_uses_only_keywords_the_validator_implements():
    problems = {name: unsupported_keywords(schema) for name, schema in all_schemas().items()}
    assert {name: p for name, p in problems.items() if p} == {}


def test_the_audit_fails_on_a_planted_min_length():
    planted = {"type": "object", "properties": {"name": {"type": "string", "minLength": 2}}, "required": ["name"], "additionalProperties": False}
    assert unsupported_keywords(planted) == ["$.name: unsupported keyword 'minLength'"]


def strict_problems(schema, path="$") -> list[str]:
    """Strict mode needs additionalProperties false and every property listed in required, at every object."""
    problems = []
    if schema.get("type") == "object":
        if schema.get("additionalProperties") is not False:
            problems.append(f"{path}: additionalProperties must be false")
        if set(schema.get("required", [])) != set(schema.get("properties", {})):
            problems.append(f"{path}: every property must be required")
        for name, sub in schema.get("properties", {}).items():
            problems += strict_problems(sub, f"{path}.{name}")
    if "items" in schema:
        problems += strict_problems(schema["items"], f"{path}[]")
    return problems


def test_every_schema_is_strict_mode_compatible():
    problems = {name: strict_problems(schema) for name, schema in all_schemas().items()}
    assert {name: p for name, p in problems.items() if p} == {}


def test_presets_declare_a_known_mode():
    assert {spec.structured for spec in PRESETS.values()} <= {"strict", "schema", "json", "prompt"}
