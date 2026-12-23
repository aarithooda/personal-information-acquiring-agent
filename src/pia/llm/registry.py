"""The provider registry: which model providers exist, what each can do, and how a task's model name resolves.

A task's model is written `provider:model`, split on the FIRST colon only, because model names themselves contain
colons and slashes (`ollama:gpt-oss:20b`, `openrouter:openai/gpt-oss-120b`). A bare name (`openai/gpt-oss-20b`)
has no provider prefix and resolves to the default provider (`[providers] default`, else Groq), which keeps every
configuration written before providers existed working, and keeps the Curiosity branch's task defaults valid.

Built-in presets supply sensible defaults for the known providers, so a user's `config/models.toml` only needs
what differs. Everything a preset says can be overridden in `[providers.<name>]`, and per model in
`[models."provider:model"]`. Nothing here touches the network or reads a key: it is plain data and validation.
"""

from dataclasses import dataclass, field, fields, replace
from typing import Any

from pia.config import ConfigError

STRUCTURED_MODES = ("strict", "schema", "json", "prompt")
ADAPTER_TYPES = ("openai", "anthropic", "fake")
MAX_TOKENS_PARAMS = ("max_completion_tokens", "max_tokens")
RESERVED_NAMES = frozenset({"jev"})  # Jev is not a chat model: it keeps its own boolean switch under [providers]
DEFAULT_PROVIDER = "groq"
PRICE_ONLY_PROVIDERS = frozenset({"typesafe"})  # `[models."typesafe:jev"]` prices Jev; it is not a chat provider


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    type: str = "openai"  # adapter: "openai" (any OpenAI-compatible endpoint) | "anthropic" | "fake"
    base_url: str = ""
    key_env: str | None = None  # the NAME of the environment variable (or .env line), never the key itself
    key_prefix: str = ""  # what this provider's keys start with, if it has a recognisable shape (the doctor warns on a mismatch)
    structured: str = "strict"
    tools: bool = True  # recorded for later; PIA does not use tool calling today
    reasoning_effort: bool = True  # send reasoning_effort when a caller asks for it; otherwise it is dropped
    temperature: bool = True  # send temperature 0; some reasoning models reject it
    max_tokens_param: str = "max_completion_tokens"
    max_request_tokens: int = 0  # input estimate + max_tokens must fit; 0 = no local check
    rpm: int = 0  # requests per minute; 0 = no local limit
    tpm: int = 0  # tokens per minute
    tpd: int = 0  # tokens per day
    schema_error_markers: tuple[str, ...] = ()  # 400 bodies that mean "the answer broke the schema"
    extra_body: dict = field(default_factory=dict)  # merged into every request
    local: bool = False  # no key, calls cost nothing, data stays on this machine
    verified: bool = False  # the maintainer has checked this provider (presets only; informational)
    note: str = ""  # shown by the doctor, e.g. the Ollama context-window warning


# Capability fields a `[providers.<name>]` table or a `[models."provider:model"]` table may set.
_PROVIDER_KEYS = {f.name for f in fields(ProviderSpec)} - {"name"}
_MODEL_CAPABILITY_KEYS = {"structured", "reasoning_effort", "temperature", "max_tokens_param", "max_request_tokens", "extra_body", "tools"}
_PRICE_KEYS = {"input", "output"}


PRESETS: dict[str, ProviderSpec] = {
    # Limits are left unset on purpose: a local limiter must never be tighter than the account's real limits, which
    # depend on the plan. The example config lists the free-tier numbers for those who want them enforced.
    "groq": ProviderSpec("groq", base_url="https://api.groq.com/openai/v1", key_env="GROQ_API_KEY", key_prefix="gsk_", structured="strict",
                         schema_error_markers=("json_validate_failed",), verified=True),
    "openai": ProviderSpec("openai", base_url="https://api.openai.com/v1", key_env="OPENAI_API_KEY", structured="strict",
                           temperature=False, verified=True,
                           note="Reasoning models reject a non-default temperature, so none is sent."),
    "anthropic": ProviderSpec("anthropic", type="anthropic", key_env="ANTHROPIC_API_KEY", structured="strict",
                              temperature=False, verified=True,
                              note="Uses the official SDK: install the extra with `pip install -e .[anthropic]`."),
    "gemini": ProviderSpec("gemini", base_url="https://generativelanguage.googleapis.com/v1beta/openai", key_env="GEMINI_API_KEY",
                           structured="schema"),
    "mistral": ProviderSpec("mistral", base_url="https://api.mistral.ai/v1", key_env="MISTRAL_API_KEY", structured="schema",
                            reasoning_effort=False, max_tokens_param="max_tokens"),
    "deepseek": ProviderSpec("deepseek", base_url="https://api.deepseek.com/v1", key_env="DEEPSEEK_API_KEY", structured="json",
                             reasoning_effort=False, max_tokens_param="max_tokens"),
    "openrouter": ProviderSpec("openrouter", base_url="https://openrouter.ai/api/v1", key_env="OPENROUTER_API_KEY", structured="schema",
                               note="Schema support depends on the routed model; `extra_body` can require providers that honour it."),
    "together": ProviderSpec("together", base_url="https://api.together.xyz/v1", key_env="TOGETHER_API_KEY", structured="schema",
                             max_tokens_param="max_tokens", note="Per-model support for structured output varies."),
    "ollama": ProviderSpec("ollama", base_url="http://localhost:11434/v1", structured="schema", local=True, max_tokens_param="max_tokens",
                           max_request_tokens=6000, verified=True,
                           note="Ollama's default context window is small and long prompts are cut silently: raise num_ctx (see the README)."),
    "lmstudio": ProviderSpec("lmstudio", base_url="http://localhost:1234/v1", structured="schema", local=True, max_tokens_param="max_tokens"),
    "fake": ProviderSpec("fake", type="fake", structured="strict", local=True, note="Test double: answers locally, makes no network call."),
}


LABELS = {"groq": "Groq", "openai": "OpenAI", "anthropic": "Anthropic", "gemini": "Gemini", "mistral": "Mistral", "deepseek": "DeepSeek",
          "openrouter": "OpenRouter", "together": "Together", "ollama": "Ollama", "lmstudio": "LM Studio", "fake": "Test model"}


def provider_label(spec: ProviderSpec) -> str:
    """How a provider is named on screen, e.g. "Anthropic" or "Ollama (local)"."""
    return LABELS.get(spec.name, spec.name) + (" (local)" if spec.local and spec.type != "fake" else "")


@dataclass(frozen=True)
class ModelRef:
    provider: str
    model: str

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"


def parse_model_ref(ref: str) -> tuple[str | None, str]:
    """Split a task's model value. Returns (provider or None for a bare name, model). Only the first colon counts."""
    if not isinstance(ref, str) or not ref.strip():
        raise ConfigError("a model name is empty")
    ref = ref.strip()
    if ":" not in ref:
        return None, ref
    provider, _, model = ref.partition(":")
    if not provider or not model:
        raise ConfigError(f"model '{ref}' must look like provider:model")
    return provider, model


def _check_type(where: str, key: str, value: Any, expected: type | tuple) -> None:
    ok = isinstance(value, expected) and not (expected is int and isinstance(value, bool))
    if not ok:
        raise ConfigError(f"{where}: '{key}' has the wrong type (got {type(value).__name__})")


def _apply(spec: ProviderSpec, table: dict, allowed: set[str], where: str) -> ProviderSpec:
    """Return `spec` with the table's capability values applied, validated as it goes."""
    changes: dict[str, Any] = {}
    for key, value in table.items():
        if key not in allowed:
            raise ConfigError(f"{where}: unknown setting '{key}'")
        if key in ("type", "base_url", "structured", "max_tokens_param", "note", "key_prefix"):
            _check_type(where, key, value, str)
        elif key == "key_env":
            _check_type(where, key, value, str)
        elif key in ("tools", "reasoning_effort", "temperature", "local", "verified"):
            _check_type(where, key, value, bool)
        elif key in ("max_request_tokens", "rpm", "tpm", "tpd"):
            _check_type(where, key, value, int)
            if value < 0:
                raise ConfigError(f"{where}: '{key}' cannot be negative")
        elif key == "extra_body":
            _check_type(where, key, value, dict)
        elif key == "schema_error_markers":
            if not isinstance(value, list) or not all(isinstance(m, str) for m in value):
                raise ConfigError(f"{where}: 'schema_error_markers' must be a list of strings")
            value = tuple(value)
        changes[key] = value
    result = replace(spec, **changes)
    if result.type not in ADAPTER_TYPES:
        raise ConfigError(f"{where}: unknown adapter type '{result.type}' (use one of {', '.join(ADAPTER_TYPES)})")
    if result.structured not in STRUCTURED_MODES:
        raise ConfigError(f"{where}: unknown structured mode '{result.structured}' (use one of {', '.join(STRUCTURED_MODES)})")
    if result.max_tokens_param not in MAX_TOKENS_PARAMS:
        raise ConfigError(f"{where}: max_tokens_param must be one of {', '.join(MAX_TOKENS_PARAMS)}")
    if result.type == "openai" and not result.base_url:
        raise ConfigError(f"{where}: an OpenAI-compatible provider needs a base_url")
    return result


def _check_prices(where: str, table: dict, extra: frozenset | set = frozenset()) -> None:
    for key, value in table.items():
        if key not in _PRICE_KEYS | set(extra):
            raise ConfigError(f"{where}: unknown setting '{key}'")
        if key in _PRICE_KEYS and (isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0):
            raise ConfigError(f"{where}: '{key}' must be a non-negative number (USD per million tokens)")


class Registry:
    """The providers PIA knows about, plus per-model overrides and prices. Built from the parsed models.toml."""

    def __init__(self, providers: dict[str, ProviderSpec] | None = None, default: str = DEFAULT_PROVIDER,
                 models: dict[str, dict] | None = None):
        self.providers = dict(providers if providers is not None else PRESETS)
        self.default = default
        self.models = dict(models or {})  # "provider:model" -> {capability or price overrides}
        if default not in self.providers:
            raise ConfigError(f"[providers] default = '{default}' is not a known provider")

    @classmethod
    def from_config(cls, data: dict) -> "Registry":
        """Build from a parsed models.toml. Old files (only `[providers] jev = false`) load as-is."""
        section = data.get("providers", {})
        if not isinstance(section, dict):
            raise ConfigError("[providers] must be a table")
        providers = dict(PRESETS)
        for name, table in section.items():
            if not isinstance(table, dict):
                continue  # jev = false, default = "..." : scalar settings, handled below
            if name in RESERVED_NAMES:
                raise ConfigError(f"[providers.{name}]: '{name}' is reserved (Jev is switched with `{name} = true/false`, not a table)")
            if ":" in name:
                raise ConfigError(f"[providers.{name}]: a provider name cannot contain ':'")
            base = providers.get(name) or ProviderSpec(name, type=str(table.get("type", "openai")))
            providers[name] = _apply(base, table, _PROVIDER_KEYS, f"[providers.{name}]")
        default = section.get("default", DEFAULT_PROVIDER)
        _check_type("[providers]", "default", default, str)
        models = {}
        for ref, table in (data.get("models") or {}).items():
            if not isinstance(table, dict):
                raise ConfigError(f"[models.\"{ref}\"] must be a table")
            provider, _model = parse_model_ref(ref)
            if provider in PRICE_ONLY_PROVIDERS:
                _check_prices(f"[models.\"{ref}\"]", table)
                models[ref] = dict(table)
                continue
            if provider is None or provider not in providers:
                raise ConfigError(f"[models.\"{ref}\"]: the name must be provider:model with a known provider")
            where = f"[models.\"{ref}\"]"
            _apply(providers[provider], {k: v for k, v in table.items() if k in _MODEL_CAPABILITY_KEYS}, _MODEL_CAPABILITY_KEYS, where)
            _check_prices(where, table, extra=_MODEL_CAPABILITY_KEYS)
            models[ref] = dict(table)
        return cls(providers, default, models)

    def resolve(self, ref: str) -> ModelRef:
        """`provider:model` or a bare name -> ModelRef. An unknown provider is a ConfigError."""
        provider, model = parse_model_ref(ref)
        if provider is None:
            return ModelRef(self.default, model)
        if provider in RESERVED_NAMES:
            raise ConfigError(f"model '{ref}': '{provider}' is reserved and is not a chat provider")
        if provider not in self.providers:
            raise ConfigError(f"model '{ref}': unknown provider '{provider}' (known: {', '.join(sorted(self.providers))})")
        return ModelRef(provider, model)

    def spec_for(self, ref: str | ModelRef) -> ProviderSpec:
        """The provider's spec with any `[models."provider:model"]` capability overrides applied."""
        resolved = ref if isinstance(ref, ModelRef) else self.resolve(ref)
        spec = self.providers[resolved.provider]
        override = self.models.get(str(resolved))
        if override:
            spec = _apply(spec, {k: v for k, v in override.items() if k in _MODEL_CAPABILITY_KEYS}, _MODEL_CAPABILITY_KEYS, f"[models.\"{resolved}\"]")
        return spec

    def price_for(self, ref: str | ModelRef) -> dict | None:
        """`{"input": ..., "output": ...}` from `[models."provider:model"]`, or None."""
        resolved = ref if isinstance(ref, ModelRef) else self.resolve(ref)
        table = self.models.get(str(resolved)) or {}
        if "input" in table or "output" in table:
            return {"input": float(table.get("input", 0)), "output": float(table.get("output", 0))}
        return None
