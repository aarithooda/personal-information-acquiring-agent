"""Structured output: a ladder of modes, and an answer that is ALWAYS validated locally.

Providers differ in how much of a JSON schema they enforce (`ProviderSpec.structured`):

    strict   json_schema with strict: true; the provider constrains decoding, then we validate
    schema   json_schema, best effort by the provider, then we validate
    json     response_format json_object; the schema is appended to the system prompt; we validate
    prompt   no response_format; the schema is in the system prompt; the reply may have prose around the JSON

Whatever the mode, the reply is parsed and checked against the schema here. If it fails, ONE repair retry sends the
same request plus the previous answer and a short note naming the problem; a second failure is `LLMBadOutput`,
which callers already handle (they split the batch). The retry's tokens are added to the call's usage, so the cost
meter sees both.

The validator covers exactly the subset of JSON Schema PIA's schemas use (and that every provider's structured
output supports): type, properties, required, items, enum, additionalProperties. `unsupported_keywords` lists
anything else, and a test runs it over every schema in `src/pia` so a new schema cannot silently rely on a keyword
the validator would ignore.
"""

import json
from collections.abc import Callable
from typing import Any

from pia.llm.errors import LLMBadOutput

SUPPORTED_KEYWORDS = frozenset({"type", "properties", "required", "items", "enum", "additionalProperties"})

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def unsupported_keywords(schema: Any, path: str = "$") -> list[str]:
    """Every place a schema uses a keyword the validator does not implement. Empty means the schema is covered."""
    problems: list[str] = []
    if not isinstance(schema, dict):
        return [f"{path}: a schema must be an object"]
    for key, value in schema.items():
        if key not in SUPPORTED_KEYWORDS:
            problems.append(f"{path}: unsupported keyword '{key}'")
        elif key == "properties":
            for name, sub in value.items():
                problems += unsupported_keywords(sub, f"{path}.{name}")
        elif key == "items":
            problems += unsupported_keywords(value, f"{path}[]")
        elif key == "additionalProperties" and not isinstance(value, bool):
            problems += unsupported_keywords(value, f"{path}.*")
    return problems


def validate(schema: dict, value: Any, path: str = "$") -> str | None:
    """None if `value` fits `schema`, else a short message naming the first problem and where it is."""
    expected = schema.get("type")
    if expected is not None:
        names = expected if isinstance(expected, list) else [expected]
        if not any(_TYPES[name](value) for name in names):
            return f"{path} must be of type {' or '.join(names)}"
    if "enum" in schema and value not in schema["enum"]:
        options = ", ".join(json.dumps(option) for option in schema["enum"][:12])
        return f"{path} must be one of {options}"
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                return f"{path}.{name} is missing"
        for name, item in value.items():
            if name in properties:
                problem = validate(properties[name], item, f"{path}.{name}")
                if problem:
                    return problem
            elif schema.get("additionalProperties") is False:
                return f"{path}.{name} is not allowed"
            elif isinstance(schema.get("additionalProperties"), dict):
                problem = validate(schema["additionalProperties"], item, f"{path}.{name}")
                if problem:
                    return problem
    elif isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            problem = validate(schema["items"], item, f"{path}[{index}]")
            if problem:
                return problem
    return None


def parse_reply(text: str, *, lenient: bool) -> dict:
    """Parse the reply as a JSON object. `lenient` (prompt mode) also accepts prose around the JSON, or a code
    fence, by taking everything from the first `{` to the last `}`."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        data = None
        if lenient and "{" in text and "}" in text:
            try:
                data = json.loads(text[text.index("{"): text.rindex("}") + 1])
            except json.JSONDecodeError:
                pass
        if data is None:
            raise LLMBadOutput(f"model returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise LLMBadOutput("model returned JSON that is not an object")
    return data


def repair_messages(previous: str, problem: str) -> list[dict]:
    return [
        {"role": "assistant", "content": previous},
        {"role": "user", "content": f"That answer could not be used: {problem}. Reply again with only the corrected JSON object."},
    ]


def complete_structured(send: Callable[..., Any], *, mode: str, schema: dict, **request) -> tuple[dict, dict | None]:
    """Run one request through `send` (an adapter's `send`), validate, and repair once if needed.
    Returns (the validated object, summed token usage or None)."""
    totals: dict | None = None

    def attempt(extra_user: list[dict] | None) -> tuple[dict | None, str, str]:
        nonlocal totals
        reply = send(schema=schema, extra_user=extra_user, **request)
        if reply.usage:
            totals = {key: (totals or {}).get(key, 0) + reply.usage[key] for key in ("input_tokens", "output_tokens")}
        try:
            data = parse_reply(reply.text, lenient=(mode == "prompt"))
        except LLMBadOutput as exc:
            return None, str(exc).removeprefix("model returned "), reply.text
        problem = validate(schema, data)
        return (data, "", reply.text) if problem is None else (None, problem, reply.text)

    data, problem, text = attempt(None)
    if data is None:
        data, problem, _ = attempt(repair_messages(text, problem))
        if data is None:
            raise LLMBadOutput(f"model answer failed the schema after one repair: {problem}")
    return data, totals
