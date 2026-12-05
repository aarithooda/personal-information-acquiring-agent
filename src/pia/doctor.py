"""`pia doctor`: answers "why isn't it working?" without changing anything.

Offline checks (default) read files and the database in read-only mode, and check every model provider the
configured tasks use: that the settings parse, that its key is found (the variable name and where, never the key),
and that remote models have prices. `online=True` also makes small network calls: it tries each source over the last
day (storing nothing), and sends each model provider ONE tiny real request through the same path PIA uses (router,
adapter, structured-output ladder, validation). That is a billed call for a remote provider, typically a small
fraction of a cent; local providers are free, and are first asked to list their models.
"""

import importlib.util
import os
import sqlite3
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import httpx

from pia.config import PROJECT_ROOT, ConfigError, find_jev_api_key, find_key
from pia.db import MIGRATIONS
from pia.history import DatabaseMissing, connect_readonly
from pia.http import SourceError, request_with_retry
from pia.jev.client import JevClient
from pia.jev.design import CURRENT_DESIGN
from pia.intel.usage import ModelConfig
from pia.llm.client import LLMBadOutput, LLMError, LLMMisconfigured, LLMUnavailable
from pia.llm.registry import ProviderSpec
from pia.llm.router import ModelRouter
from pia.profile import ProfileError, approx_tokens, load_profile
from pia.sources.base import Source
from pia.sources.registry import load_sources


@dataclass
class Check:
    name: str
    status: Literal["ok", "warn", "fail"]
    detail: str


def _check_python() -> Check:
    version = ".".join(map(str, sys.version_info[:3]))
    if sys.version_info < (3, 11):
        return Check("Python", "fail", f"{version}; PIA needs 3.11 or newer")
    return Check("Python", "ok", version)


def _check_models_config(path: Path) -> tuple[Check, ModelConfig | None]:
    try:
        config = ModelConfig.load(path)
    except ConfigError as exc:
        return Check("Models config", "fail", str(exc)), None
    tasks = ", ".join(f"{task} -> {config.resolve(model)}" for task, model in config.tasks.items())
    if not config.from_file:
        return Check("Models config", "ok", f"no {path.name}: using the built-in defaults ({tasks}). "
                                             "To choose another provider, copy config/models.example.toml to config/models.toml and uncomment one block"), config
    return Check("Models config", "ok", tasks), config


def _limits(spec: ProviderSpec) -> str:
    parts = [f"{label} {value}" for label, value in (("max request tokens", spec.max_request_tokens), ("rpm", spec.rpm), ("tpm", spec.tpm), ("tpd", spec.tpd)) if value]
    return "limits: " + (", ".join(parts) if parts else "none set")


def _check_provider(name: str, config: ModelConfig, root: Path, environ: Mapping[str, str]) -> tuple[Check, bool]:
    """The offline check for one provider a task uses. Returns (check, usable)."""
    spec = config.registry.providers[name]
    label = f"Model provider: {name}"
    detail = f"{spec.type} adapter, {spec.structured} structured output; {_limits(spec)}"
    if spec.type == "anthropic" and importlib.util.find_spec("anthropic") is None:
        return Check(label, "fail", "the Anthropic SDK is not installed: run `pip install -e .[anthropic]`"), False
    if spec.local or not spec.key_env:
        note = f" Note: {spec.note}" if spec.note else ""
        return Check(label, "ok", f"local, no key needed; the server must be running ({detail}).{note}"), True
    try:
        key, origin = find_key(spec.key_env, root, environ)
    except ConfigError:
        return Check(label, "fail", f"{spec.key_env} not found: put a line '{spec.key_env}=your_key' in .env, or set the environment variable"), False
    shape = ""
    if spec.key_prefix and not key.startswith(spec.key_prefix):
        shape = f"; does not start with '{spec.key_prefix}', double-check it"
    return Check(label, "warn" if shape else "ok", f"{spec.key_env} found in {origin} ({len(key)} characters{shape}); {detail}"), True


def _check_prices(config: ModelConfig) -> Check:
    unpriced = config.unpriced_models()
    if not unpriced:
        return Check("Model prices", "ok", "every remote model has a price, or is local")
    return Check("Model prices", "warn", " ".join(config.warnings()) + (
        ' [budget] unpriced = "stop" will refuse these models.' if config.unpriced_policy == "stop" else ' Add [models."provider:model"] input and output prices to config/models.toml.'))


def _check_sources(config_path: Path) -> tuple[Check, list[Source] | None]:
    try:
        sources = load_sources(config_path)
    except FileNotFoundError:
        return Check("Sources config", "fail", f"{config_path} does not exist"), None
    except Exception as exc:  # noqa: BLE001 - bad TOML, unknown type, bad parameters...
        return Check("Sources config", "fail", str(exc)), None
    return Check("Sources config", "ok", f"{len(sources)} sources: {', '.join(s.name for s in sources)}"), sources


def _check_database(path: Path) -> Check:
    try:
        conn = connect_readonly(path)
    except DatabaseMissing:
        return Check("Database", "ok", f"not created yet ({path}); it is created the first time you run `pia`")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        last = None
        if version >= 1:
            last = conn.execute("SELECT MAX(covers_until) FROM briefings").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        return Check("Database", "fail", f"cannot be read ({exc}); {path}")
    finally:
        conn.close()

    latest = len(MIGRATIONS)
    if integrity != "ok":
        return Check("Database", "fail", f"integrity check failed: {integrity}")
    if version > latest:
        return Check("Database", "fail", f"schema v{version} was created by a newer version of PIA (this one knows v{latest})")
    if version < latest:
        return Check("Database", "warn", f"schema v{version}; it will be upgraded to v{latest} automatically the next time you run `pia`")
    return Check("Database", "ok", f"schema v{version}, last checked {last[:16].replace('T', ' ') + ' UTC' if last else 'never'}")


PING_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False}


def _hint(exc: LLMError) -> str:
    text = str(exc)
    if isinstance(exc, LLMMisconfigured):
        if "does not know this model" in text:
            return "model name not found at this provider: check the name in config/models.toml"
        if "refused the credentials" in text or "No API key" in text:
            return "the key was rejected or is missing: check it and its permissions"
        return 'the provider rejected the request: if structured output is the problem, set structured = "json" for this model'
    if isinstance(exc, LLMBadOutput):
        return 'the provider answered, but not in the expected shape: try structured = "json" for this model, or a stronger model'
    if isinstance(exc, LLMUnavailable):
        return "could not get an answer: network, rate limit or a server error; try again shortly"
    return "unexpected failure"


def _list_local_models(spec: ProviderSpec, model: str, client: httpx.Client) -> Check:
    """Free: ask a local server which models it has, and check the configured one is there."""
    label = f"Model server: {spec.name}"
    try:
        response = request_with_retry(client, "GET", f"{spec.base_url.rstrip('/')}/models", retries=0, max_wait=1)
        have = [entry.get("id", "") for entry in response.json().get("data", [])]
    except (SourceError, ValueError, AttributeError) as exc:
        return Check(label, "fail", f"cannot reach {spec.base_url}: is {spec.name} running? ({exc})")
    if model not in have and f"{model}:latest" not in have:
        shown = ", ".join(have[:8]) or "none"
        return Check(label, "fail", f"model '{model}' is not available here (it has: {shown}); pull or load it first")
    return Check(label, "ok", f"running, and '{model}' is available")


def _check_provider_online(name: str, model_ref: str, config: ModelConfig, client: httpx.Client, root: Path, environ: Mapping[str, str]) -> list[Check]:
    spec = config.registry.providers[name]
    checks: list[Check] = []
    if spec.local and spec.type == "openai":
        listed = _list_local_models(spec, config.resolve(model_ref).model, client)
        checks.append(listed)
        if listed.status == "fail":
            return checks
    router = ModelRouter(config.registry, client, environ=environ, root=root)
    started = time.perf_counter()
    try:
        router.complete_json(model=model_ref, system="Reply with JSON.", user='Reply with {"ok": true}.', schema_name="doctor_ping",
                             schema=PING_SCHEMA, max_tokens=256, reasoning_effort="low")
    except LLMError as exc:
        checks.append(Check(f"Model API: {name}", "fail", f"{_hint(exc)} ({exc})"))
        return checks
    millis = int((time.perf_counter() - started) * 1000)
    usage = router.last_usage
    tokens = f", {usage['input_tokens']} in / {usage['output_tokens']} out" if usage else ""
    checks.append(Check(f"Model API: {name}", "ok", f"{model_ref} answered in {millis} ms{tokens}"))
    return checks


def _check_source_online(source: Source, client: httpx.Client, now: datetime) -> Check:
    name = f"Source: {source.name}"
    try:
        items = source.fetch(client, now - timedelta(days=1), now)
    except SourceError as exc:
        return Check(name, "fail", str(exc))
    except Exception as exc:  # noqa: BLE001
        return Check(name, "fail", f"unexpected error: {exc!r}")
    return Check(name, "ok", f"reachable ({len(items)} item{'s' if len(items) != 1 else ''} in the last day; not stored)")


PROFILE_TOKEN_ADVISORY = 6000  # input tokens in ONE Jev request; beyond this it costs more and may blur the decision (docs: 32k tokens of state plus the longest question is the hard limit)


def _check_jev_key(found: tuple[str, str] | None) -> Check:
    if found is None:
        return Check("Jev API key", "warn", "not configured (TYPESAFE_API_KEY); Jev triage is off and the LLM triage is used")
    key, origin = found
    return Check("Jev API key", "ok", f"found in {origin} ({len(key)} characters)")


def _check_profile(path: Path | None) -> Check:
    if path is None or not Path(path).is_file():
        return Check("Interest profile", "warn", f"none at {path}; Jev triage needs one (copy config/interests.example.toml)")
    try:
        profile = load_profile(path)
    except ProfileError as exc:
        return Check("Interest profile", "fail", str(exc))
    try:
        per_request = CURRENT_DESIGN.plan(profile.jev_state()).token_estimates()  # what the current Jev design would send per item
    except ProfileError as exc:
        return Check("Interest profile", "fail", str(exc))
    largest = max(per_request.values())
    editor_tokens = approx_tokens(profile.llm_text())
    detail = (
        f"hash {profile.hash}; {len(per_request)} Jev requests per item (about {sum(per_request.values())} input tokens in all, "
        f"{largest} in the largest), {editor_tokens} tokens to the editor"
    )
    if largest > PROFILE_TOKEN_ADVISORY:
        return Check("Interest profile", "warn", f"{detail}. That is large: a shorter profile is cheaper and can decide better")
    return Check("Interest profile", "ok", detail)


def _check_jev_online(client: httpx.Client, key: str) -> Check:
    try:
        models = JevClient(key, client).list_models()  # sends no item data
    except LLMError as exc:
        hint = "the key was rejected; check it at console.typesafe.ai" if "401" in str(exc) or "403" in str(exc) else "could not reach Jev"
        return Check("Jev API", "fail", f"{hint} ({exc})")
    return Check("Jev API", "ok", f"reachable and the key is accepted (models: {', '.join(models)})")


def run_checks(
    *,
    db_path: Path,
    config_path: Path,
    root: Path = PROJECT_ROOT,
    environ: Mapping[str, str] = os.environ,
    online: bool = False,
    client: httpx.Client | None = None,
    sources: list[Source] | None = None,
    now: datetime | None = None,
    profile_path: Path | None = None,
    models_path: Path | None = None,
) -> list[Check]:
    checks = [_check_python()]
    models_check, models = _check_models_config(models_path or root / "config" / "models.toml")
    checks.append(models_check)
    usable: dict[str, bool] = {}
    if models is not None:
        for name in models.task_providers():
            provider_check, ok = _check_provider(name, models, root, environ)
            checks.append(provider_check)
            usable[name] = ok
        checks.append(_check_prices(models))
    sources_check, loaded = _check_sources(config_path)
    checks += [sources_check, _check_database(db_path)]

    # Jev checks appear only when Jev is in use (a key or a profile exists), so other setups see nothing new.
    try:
        jev_found: tuple[str, str] | None = find_jev_api_key(root, environ)
    except ConfigError:
        jev_found = None
    if jev_found or (profile_path is not None and Path(profile_path).is_file()):
        checks += [_check_jev_key(jev_found), _check_profile(profile_path)]

    if online and client is not None:
        now = now or datetime.now(timezone.utc)
        if models is not None:
            for name in models.task_providers():
                if not usable.get(name):
                    checks.append(Check(f"Model API: {name}", "fail", "skipped: not configured (see above)"))
                    continue
                model_ref = next(model for model in models.tasks.values() if models.resolve(model).provider == name)
                checks += _check_provider_online(name, model_ref, models, client, root, environ)
        if jev_found:
            checks.append(_check_jev_online(client, jev_found[0]))
        for source in sources if sources is not None else (loaded or []):
            checks.append(_check_source_online(source, client, now))
    return checks
