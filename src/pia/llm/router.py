"""The model router: the one `LLM` the rest of the app talks to.

Callers pass `model="provider:model"` (or a bare name, which means the default provider). The router splits the
name, picks that provider's adapter, runs the structured-output ladder with local validation and the repair retry,
and keeps one rate limiter per provider. Keys are looked up lazily (environment first, then `.env`) the first time a
provider is used, so configuring five providers costs nothing until a task actually uses one.

Routers are cheap. The worker owns one; each web request makes its own with `clone()`, which shares the rate
limiters (they are per provider and in-process) but not `last_usage`, so threads never read each other's counts.
"""

import os
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import httpx

from pia.config import PROJECT_ROOT, ConfigError, find_key
from pia.llm.errors import LLMMisconfigured
from pia.llm.limits import RateLimiter
from pia.llm.openai_compat import OpenAICompatAdapter
from pia.llm.registry import ProviderSpec, Registry
from pia.llm.structured import complete_structured


class ModelRouter:
    def __init__(
        self,
        registry: Registry,
        http: httpx.Client,
        *,
        limiters: dict[str, RateLimiter] | None = None,
        root: Path = PROJECT_ROOT,
        environ: Mapping[str, str] = os.environ,
        sleep: Callable[[float], None] = time.sleep,
        adapters: dict | None = None,
    ):
        self.registry = registry
        self._http = http
        self.limiters = limiters if limiters is not None else {}
        self._root, self._environ, self._sleep = root, environ, sleep
        self._adapters: dict = dict(adapters or {})  # provider name -> adapter; tests may pre-seed
        self.last_usage: dict | None = None

    def clone(self) -> "ModelRouter":
        return ModelRouter(self.registry, self._http, limiters=self.limiters, root=self._root, environ=self._environ, sleep=self._sleep)

    # ---- keys ----

    def key_status(self, provider: str) -> tuple[bool, str]:
        """(usable, what to tell the user). Local and fake providers need no key. Never returns the key."""
        spec = self.registry.providers[provider]
        if spec.local or not spec.key_env:
            return True, "no key needed" if spec.local else "no key configured"
        try:
            _, where = find_key(spec.key_env, self._root, self._environ)
        except ConfigError:
            return False, f"{spec.key_env} not found"
        return True, f"{spec.key_env} found in {where}"

    def _key_for(self, spec: ProviderSpec) -> str | None:
        if spec.local or not spec.key_env:
            return None
        try:
            return find_key(spec.key_env, self._root, self._environ)[0]
        except ConfigError as exc:
            raise LLMMisconfigured(f"No API key for {spec.name}: {spec.key_env} is not set (see config/models.example.toml)") from exc

    # ---- adapters ----

    def _adapter(self, spec: ProviderSpec):
        adapter = self._adapters.get(spec.name)
        if adapter is None:
            adapter = self._adapters[spec.name] = self._build(spec)
        return adapter

    def _limiter(self, spec: ProviderSpec) -> RateLimiter:
        if spec.name not in self.limiters:
            self.limiters[spec.name] = RateLimiter(rpm=spec.rpm, tpm=spec.tpm, tpd=spec.tpd, name=spec.name, sleep=self._sleep)
        return self.limiters[spec.name]

    def _build(self, spec: ProviderSpec):
        if spec.type == "openai":
            return OpenAICompatAdapter(spec, self._key_for(spec), self._http, sleep=self._sleep, limiter=self._limiter(spec))
        if spec.type == "fake":
            from pia.llm.fake import FakeAdapter

            return FakeAdapter(spec)
        if spec.type == "anthropic":
            from pia.llm.anthropic_adapter import AnthropicAdapter  # the SDK itself is imported later still, on first use

            return AnthropicAdapter(spec, self._key_for(spec), limiter=self._limiter(spec), sleep=self._sleep)
        raise LLMMisconfigured(f"The '{spec.type}' adapter for provider {spec.name} is not available")

    # ---- the LLM contract ----

    def complete_json(self, *, model: str, system: str, user: str, schema_name: str, schema: dict, max_tokens: int = 4000,
                      reasoning_effort: str | None = None) -> dict:
        self.last_usage = None
        try:
            ref = self.registry.resolve(model)
        except ConfigError as exc:
            raise LLMMisconfigured(str(exc)) from exc
        spec = self.registry.spec_for(ref)
        adapter = self._adapter(self.registry.providers[ref.provider])
        data, usage = complete_structured(
            adapter.send, mode=spec.structured, schema=schema, spec=spec, model=ref.model, system=system, user=user,
            schema_name=schema_name, max_tokens=max_tokens, reasoning_effort=reasoning_effort,
        )
        self.last_usage = usage
        return data
