"""Model routing and the cost meter.

`ModelConfig` says which model does which task and what it costs (config/models.toml). `Meter` wraps any `LLM`
so every call is timed and its token usage recorded; records are buffered in memory and written with `flush`,
because the wrapped client may be used from a thread that does not own the database connection.

A task's model is written `provider:model` (a bare name means the default provider, Groq unless configured
otherwise; with no config/models.toml at all, the built-in defaults are Groq's, the legacy fallback). Prices are looked up by `provider:model`, then by the bare model name (the older `[prices]` table).
A REMOTE model with no price is flagged, never shown as free: its calls still record their tokens, and the usage
summary counts them as "without a price". Local providers cost nothing and are shown as local.
"""

import sqlite3
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from pia.config import PROJECT_ROOT, ConfigError
from pia.llm.errors import LLM, LLMError, LLMMisconfigured
from pia.llm.registry import ModelRef, Registry
from pia.store.db import iso, utcnow

MODELS_FILE = PROJECT_ROOT / "config" / "models.toml"

# Used when there is no config/models.toml: the legacy fallback. With GROQ_API_KEY set, PIA behaves as it always has.
DEFAULT_TASKS = {"assess": "openai/gpt-oss-20b", "brief": "openai/gpt-oss-120b", "extract": "openai/gpt-oss-120b", "source_eval": "openai/gpt-oss-120b"}
CORE_TASKS = tuple(DEFAULT_TASKS)
V1_TASKS = {"v1_triage": "assess", "v1_editor": "brief"}  # the v1 `pia` command follows these tasks unless a file names its own
# Estimates in USD per million tokens (Groq's published prices for the two models above; Jev from the measured run in
# docs/design.md). Used only with no config/models.toml, so the legacy fallback counts spend as it always did.
DEFAULT_PRICES = {
    "openai/gpt-oss-20b": {"provider": "groq", "input": 0.075, "output": 0.30},
    "openai/gpt-oss-120b": {"provider": "groq", "input": 0.15, "output": 0.60},
    "jev": {"provider": "typesafe", "input": 0.042, "output": 0.0},
}
DEFAULT_PROVIDERS = {"jev": False}  # Jev is integrated but dormant unless this is switched on
DEFAULT_BUDGET = {"assess_items_per_cycle": 120, "briefs_per_cycle": 12, "fit_items_per_cycle": 30, "daily_usd": 1.0, "unpriced": "warn"}
UNPRICED_POLICIES = ("warn", "stop")
JEV_PRICE_KEY = "typesafe:jev"


@dataclass
class ModelConfig:
    tasks: dict = field(default_factory=lambda: dict(DEFAULT_TASKS))
    budget: dict = field(default_factory=lambda: dict(DEFAULT_BUDGET))
    prices: dict = field(default_factory=lambda: {k: dict(v) for k, v in DEFAULT_PRICES.items()})  # the older [prices."<model>"] table, still read
    providers: dict = field(default_factory=lambda: dict(DEFAULT_PROVIDERS))
    registry: Registry = field(default_factory=Registry)
    from_file: bool = False  # False: no models.toml, so these are the built-in defaults
    error: str | None = None  # set by `load_safe` when the file was unusable

    @classmethod
    def load(cls, path: Path = MODELS_FILE) -> "ModelConfig":
        """Raises ConfigError (naming the table and setting) when the file is unusable."""
        config = cls()
        if not Path(path).is_file():
            return config
        try:
            with open(path, "rb") as handle:
                data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{Path(path).name} is not valid TOML: {exc}") from exc
        config.from_file = True
        config.prices = {}  # a file brings its own prices; the built-in ones are only for the no-file fallback
        config.registry = Registry.from_config(data)
        # A file with no [tasks] is a copy of the example with nothing chosen yet: no provider is assumed for it.
        config.tasks = dict(data.get("tasks", {}))
        missing = [task for task in CORE_TASKS if task not in config.tasks]
        if missing:
            raise ConfigError(f"[tasks] has no model for: {', '.join(missing)}: uncomment one provider block in config/models.toml "
                              "(see config/models.example.toml)")
        for task, model in config.tasks.items():
            config.registry.resolve(model)  # an unknown provider is a ConfigError naming the model
        config.budget.update(data.get("budget", {}))
        if config.budget["unpriced"] not in UNPRICED_POLICIES:
            raise ConfigError(f"[budget] unpriced must be one of {', '.join(UNPRICED_POLICIES)}")
        config.prices = data.get("prices", {})
        config.providers.update({k: v for k, v in data.get("providers", {}).items() if not isinstance(v, dict)})
        return config

    @classmethod
    def load_safe(cls, path: Path = MODELS_FILE) -> "ModelConfig":
        """Like `load`, but an unusable file gives the built-in defaults with `.error` set, for callers that must
        carry on (the worker runs without models and says why)."""
        try:
            return cls.load(path)
        except ConfigError as exc:
            config = cls()
            config.error = str(exc)
            return config

    def for_fake_models(self) -> "ModelConfig":
        """The same budget with every task routed to the fake provider (PIA_FAKE_MODELS=1): no key, no network."""
        return ModelConfig(tasks={task: "fake:demo" for task in {*self.tasks, *CORE_TASKS}}, budget=dict(self.budget), prices={},
                           providers={"jev": False}, registry=Registry(), from_file=True)

    @property
    def jev_enabled(self) -> bool:
        """Whether the dormant Jev integration may be used at all. Off unless config/models.toml turns it on;
        the presence of a Jev key in the environment is NOT enough. When off, PIA makes no Jev call and ranking
        ignores any Jev judgement stored earlier."""
        return self.providers.get("jev") is True

    def model_for(self, task: str) -> str:
        if task in self.tasks:
            return self.tasks[task]
        if task in V1_TASKS:
            return self.tasks[V1_TASKS[task]]
        raise KeyError(task)

    # ---- names, providers, prices ----

    def resolve(self, model: str) -> ModelRef:
        return self.registry.resolve(model)

    def provider(self, model: str) -> str:
        if model.startswith("jev"):
            return "typesafe"
        return self.registry.resolve(model).provider

    def bare_model(self, model: str) -> str:
        return model if model.startswith("jev") else self.registry.resolve(model).model

    def is_local(self, provider: str) -> bool:
        spec = self.registry.providers.get(provider)
        return bool(spec and spec.local)

    def price_of(self, provider: str, model: str) -> dict | None:
        """`{"input", "output"}` USD per million tokens, from `[models."provider:model"]`, else the older `[prices]`
        table by bare model name (or `[prices.jev]` for Jev), else None."""
        table = self.registry.models.get(f"{provider}:{model}")
        if table is None and model.startswith("jev"):
            table = self.registry.models.get(JEV_PRICE_KEY)
        if table and ("input" in table or "output" in table):
            return table
        return self.prices.get(model) or (self.prices.get("jev") if model.startswith("jev") else None) or None

    def is_priced(self, provider: str, model: str) -> bool:
        """Local models are free by definition. A remote model needs a price to be counted."""
        return self.is_local(provider) or self.price_of(provider, model) is not None

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        price = self.price_of(self.provider(model), self.bare_model(model))
        if not price:
            return 0.0
        return (input_tokens * price.get("input", 0) + output_tokens * price.get("output", 0)) / 1_000_000

    def unpriced_models(self) -> list[str]:
        """The `provider:model` of every task's model that is remote and has no price, in task order."""
        found: list[str] = []
        for model in self.tasks.values():
            ref = self.registry.resolve(model)
            if not self.is_priced(ref.provider, ref.model) and str(ref) not in found:
                found.append(str(ref))
        return found

    def warnings(self) -> list[str]:
        return [f"No price for {name}: spend for it is not counted, and the daily cap does not cover it."
                for name in self.unpriced_models()]

    @property
    def unpriced_policy(self) -> str:
        return self.budget.get("unpriced", "warn")

    def blocked(self, task: str) -> bool:
        """True when `[budget] unpriced = "stop"` and this task's model has no price: the worker must not call it."""
        if self.unpriced_policy != "stop":
            return False
        ref = self.registry.resolve(self.model_for(task))
        return not self.is_priced(ref.provider, ref.model)

    def task_providers(self) -> list[str]:
        """Providers used by any task, in task order, without repeats."""
        seen: list[str] = []
        for model in self.tasks.values():
            provider = self.registry.resolve(model).provider
            if provider not in seen:
                seen.append(provider)
        return seen


@dataclass
class UsageRecord:
    at: datetime
    provider: str
    model: str
    task: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    items: int = 0
    latency_ms: int = 0
    ok: bool = True
    error: str | None = None


class Meter:
    """An `LLM` that records what it spends. `task` and `items` are set by the caller for each job."""

    def __init__(self, llm: LLM, config: ModelConfig, *, clock=utcnow):
        self._llm = llm
        self.config = config
        self._clock = clock
        self.records: list[UsageRecord] = []
        self.task = "unknown"
        self.items = 0

    def for_task(self, task: str, items: int = 1) -> "Meter":
        self.task, self.items = task, items
        return self

    def complete_json(self, **kwargs) -> dict:
        model = kwargs["model"]
        ref = self.config.resolve(model)
        record = UsageRecord(at=self._clock(), provider=ref.provider, model=ref.model, task=self.task, items=self.items)
        started = time.perf_counter()
        try:
            if self.config.unpriced_policy == "stop" and not self.config.is_priced(ref.provider, ref.model):
                raise LLMMisconfigured(f"{ref} has no price and [budget] unpriced = \"stop\": add a price in config/models.toml or set it to \"warn\"")
            result = self._llm.complete_json(**kwargs)
        except LLMError as exc:
            record.ok, record.error = False, str(exc)[:300]
            raise
        finally:
            record.latency_ms = int((time.perf_counter() - started) * 1000)
            usage = getattr(self._llm, "last_usage", None) if record.ok else None
            if usage:
                record.input_tokens, record.output_tokens = usage["input_tokens"], usage["output_tokens"]
                record.cost_usd = self.config.cost(model, record.input_tokens, record.output_tokens)
            self.records.append(record)
        return result

    def add(self, record: UsageRecord) -> None:
        """For providers that are not an `LLM` (Jev): the caller builds the record."""
        self.records.append(record)

    def flush(self, conn: sqlite3.Connection) -> None:
        if not self.records:
            return
        conn.executemany(
            """INSERT INTO llm_usage (at, provider, model, task, input_tokens, output_tokens, cost_usd, items, latency_ms, ok, error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(iso(r.at), r.provider, r.model, r.task, r.input_tokens, r.output_tokens, r.cost_usd, r.items, r.latency_ms, int(r.ok), r.error) for r in self.records],
        )
        conn.commit()
        self.records = []


def spent_today(conn: sqlite3.Connection, now: datetime) -> float:
    start = iso(now.replace(hour=0, minute=0, second=0, microsecond=0))
    return conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM llm_usage WHERE at >= ?", (start,)).fetchone()[0]


def _unpriced_rows(conn: sqlite3.Connection, config: ModelConfig, since: str) -> dict:
    """Calls since `since` whose provider/model has no price now, worked out at READ time so no schema change is
    needed: a price added later makes old calls priced in the summary (their stored cost stays what it was)."""
    models, calls, tokens = [], 0, 0
    for row in conn.execute(
        "SELECT provider, model, COUNT(*) AS calls, COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens FROM llm_usage WHERE at >= ? GROUP BY provider, model",
        (since,),
    ):
        if not config.is_priced(row["provider"], row["model"]):
            models.append(f"{row['provider']}:{row['model']}")
            calls, tokens = calls + row["calls"], tokens + row["tokens"]
    return {"calls": calls, "tokens": tokens, "models": models}


def usage_summary(conn: sqlite3.Connection, now: datetime, days: int = 30, config: ModelConfig | None = None) -> dict:
    start_of_today = iso(now.replace(hour=0, minute=0, second=0, microsecond=0))
    since = start_of_today if days == 0 else iso(now - timedelta(days=days))
    by_task = [dict(row) for row in conn.execute(
        """SELECT task, provider, model, COUNT(*) AS calls, SUM(items) AS items, SUM(input_tokens) AS input_tokens,
                  SUM(output_tokens) AS output_tokens, ROUND(SUM(cost_usd), 5) AS cost_usd, SUM(1 - ok) AS failures
           FROM llm_usage WHERE at >= ? GROUP BY task, provider, model ORDER BY cost_usd DESC""", (since,))]
    for row in by_task:
        row["local"] = bool(config and config.is_local(row["provider"]))
        row["priced"] = True if config is None else config.is_priced(row["provider"], row["model"])
    by_day = [dict(row) for row in conn.execute(
        "SELECT substr(at, 1, 10) AS day, ROUND(SUM(cost_usd), 5) AS cost_usd, COUNT(*) AS calls FROM llm_usage WHERE at >= ? GROUP BY day ORDER BY day", (since,))]
    summary = {"days": days, "total_usd": round(sum(row["cost_usd"] or 0 for row in by_task), 5), "today_usd": round(spent_today(conn, now), 5),
               "by_task": by_task, "by_day": by_day}
    if config is not None:
        summary["unpriced"] = _unpriced_rows(conn, config, since)
        summary["unpriced_today"] = _unpriced_rows(conn, config, start_of_today)
    return summary
