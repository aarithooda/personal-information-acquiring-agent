"""Model routing and the cost meter.

`ModelConfig` says which model does which task and what it costs (config/models.toml). `Meter` wraps any `LLM`
so every call is timed and its token usage recorded; records are buffered in memory and written with `flush`,
because the wrapped client may be used from a thread that does not own the database connection.

Keeping this in one place is what makes providers replaceable: a new provider is one class implementing
`complete_json`, one `[prices]` entry and one line in `[tasks]`.
"""

import sqlite3
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from pia.config import PROJECT_ROOT
from pia.llm.client import LLM, LLMError
from pia.store.db import iso, utcnow

MODELS_FILE = PROJECT_ROOT / "config" / "models.toml"

DEFAULT_TASKS = {"assess": "openai/gpt-oss-20b", "brief": "openai/gpt-oss-120b", "extract": "openai/gpt-oss-120b", "source_eval": "openai/gpt-oss-120b",
                 "discuss": "openai/gpt-oss-120b", "discuss_route": "openai/gpt-oss-20b", "discuss_summary": "openai/gpt-oss-20b",
                 "discuss_verify": "openai/gpt-oss-120b", "discuss_learn": "openai/gpt-oss-120b", "discuss_record": "openai/gpt-oss-120b", "web_search": "openai/gpt-oss-20b", "transcribe": "whisper-large-v3-turbo",
                 "speak": "canopylabs/orpheus-v1-english"}
DEFAULT_PROVIDERS = {"jev": False}  # Groq is the only external model provider unless this is switched on
DEFAULT_BUDGET = {"assess_items_per_cycle": 120, "briefs_per_cycle": 12, "fit_items_per_cycle": 30, "daily_usd": 1.0}
# Discussions limits (config/models.toml [discuss]). The defaults suit Groq's free tier; raise them on a paid tier.
DEFAULT_DISCUSS = {"input_token_budget": 3500, "max_reply_tokens": 900, "recent_messages_tokens": 1200, "anchor_tokens": 1000,
                   "rate_limit_wait_seconds": 20, "reasoning_effort": "low", "temperature": 0.6, "summary_tokens": 450, "summary_input_tokens": 2500,
                   "sources_tokens": 1000, "max_new_sources": 5, "source_timeout_seconds": 8, "retrieval_timeout_seconds": 15,
                   "web_searches_per_day": 10, "web_timeout_seconds": 45, "web_max_candidates": 6, "verify_citations": True, "verify_excerpt_chars": 1200,
                   "voice": "hannah", "speech_chunk_chars": 190, "speech_daily_usd": 0.50, "speech_first_byte_seconds": 4, "groq_voice": True,
                   "idle_minutes_before_learning": 10, "learner_tokens": 250, "learn_input_tokens": 3000, "learn_discussions_per_cycle": 3,
                   "record_input_tokens": 4500, "record_reply_tokens": 2200}
WEB_TASK = "web_search"
TRANSCRIBE_TASK = "transcribe"
TRANSCRIBE_MIN_SECONDS = 10  # Groq bills every transcription request for at least 10 seconds of audio
SPEAK_TASK = "speak"
BUDGET_EXCLUDED_TASKS = (SPEAK_TASK,)  # spoken replies have their own daily cap (`speech_daily_usd`), so they do not count against `daily_usd`


@dataclass
class ModelConfig:
    tasks: dict = field(default_factory=lambda: dict(DEFAULT_TASKS))
    budget: dict = field(default_factory=lambda: dict(DEFAULT_BUDGET))
    prices: dict = field(default_factory=dict)
    providers: dict = field(default_factory=lambda: dict(DEFAULT_PROVIDERS))
    discuss: dict = field(default_factory=lambda: dict(DEFAULT_DISCUSS))

    @classmethod
    def load(cls, path: Path = MODELS_FILE) -> "ModelConfig":
        config = cls()
        if Path(path).is_file():
            with open(path, "rb") as handle:
                data = tomllib.load(handle)
            config.tasks.update(data.get("tasks", {}))
            config.budget.update(data.get("budget", {}))
            config.prices = data.get("prices", {})
            config.providers.update(data.get("providers", {}))
            config.discuss.update(data.get("discuss", {}))
        return config

    @property
    def jev_enabled(self) -> bool:
        """Whether the dormant Jev integration may be used at all. Off unless config/models.toml turns it on;
        the presence of a Jev key in the environment is NOT enough. When off, PIA makes no Jev call and ranking
        ignores any Jev judgement stored earlier."""
        return self.providers.get("jev") is True

    def model_for(self, task: str) -> str:
        return self.tasks[task]

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        price = self.prices.get(model) or (self.prices.get("jev") if model.startswith("jev") else None)
        if not price:
            return 0.0
        return (input_tokens * price.get("input", 0) + output_tokens * price.get("output", 0)) / 1_000_000

    def tool_cost(self, searches: int, opens: int) -> float:
        """The fee for Groq's browser_search tool, which is not in the token usage: per search and per page opened.
        The prices are third-party figures, not confirmed by Groq (config/models.toml says so)."""
        price = self.prices.get("browser_search") or {}
        return searches * float(price.get("per_request", 0)) + opens * float(price.get("per_open", 0))

    def audio_cost(self, model: str, seconds: float) -> float:
        """What transcribing `seconds` of audio costs: Groq bills per audio hour (`per_hour` in [prices]), at least 10 seconds a request."""
        per_hour = float((self.prices.get(model) or {}).get("per_hour", 0))
        return max(float(seconds), TRANSCRIBE_MIN_SECONDS) / 3600 * per_hour

    def speech_cost(self, model: str, characters: int) -> float:
        """What speaking `characters` characters costs: Groq bills text to speech per million characters (`per_million_chars` in [prices])."""
        return max(int(characters), 0) / 1_000_000 * float((self.prices.get(model) or {}).get("per_million_chars", 0))

    def provider(self, model: str) -> str:
        price = self.prices.get(model) or (self.prices.get("jev") if model.startswith("jev") else None)
        return (price or {}).get("provider", "groq")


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
    unit: str = "tokens"  # tokens | seconds | characters | requests
    quantity: float = 0.0


CHARS_PER_TOKEN = 3.6  # the estimate used wherever no tokenizer is available


def estimate_tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN) + 1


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
        record = UsageRecord(at=self._clock(), provider=self.config.provider(model), model=model, task=self.task, items=self.items)
        started = time.perf_counter()
        try:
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

    def stream_chat(self, **kwargs):
        """Meter a streamed reply. Usage comes from the provider when the stream finishes; a reply that is stopped
        or broken half way is still charged, so it is estimated from what was sent and what was received."""
        model = kwargs["model"]
        record = UsageRecord(at=self._clock(), provider=self.config.provider(model), model=model, task=self.task, items=self.items)
        started = time.perf_counter()
        received = 0
        finished = False
        stream = self._llm.stream_chat(**kwargs)
        try:
            for text in stream:
                received += len(text)
                yield text
            finished = True
        except LLMError as exc:
            record.ok, record.error = False, str(exc)[:300]
            raise
        finally:
            if hasattr(stream, "close"):
                stream.close()  # a stream the caller stopped must release its connection now, not at garbage collection
            record.latency_ms = int((time.perf_counter() - started) * 1000)
            usage = getattr(self._llm, "last_usage", None) if finished else None
            if usage:
                record.input_tokens, record.output_tokens = usage["input_tokens"], usage["output_tokens"]
            elif received:
                sent = sum(len(str(message.get("content", ""))) for message in kwargs.get("messages", []))
                record.input_tokens, record.output_tokens = estimate_tokens("x" * sent), estimate_tokens("x" * received)
            record.cost_usd = self.config.cost(model, record.input_tokens, record.output_tokens)
            self.records.append(record)

    def web_search(self, **kwargs) -> list[dict]:
        """Meter one browser_search call. Tokens come from the usage the provider reported (also when the search then counts as
        failed: they were spent); the tool fee is computed from how many searches and page opens it ran (`last_tool_calls`),
        and the record's unit is 'requests' with their total as quantity."""
        model = kwargs["model"]
        record = UsageRecord(at=self._clock(), provider=self.config.provider(model), model=model, task=WEB_TASK, items=1, unit="requests")
        started = time.perf_counter()
        searches = opens = 0
        called = hasattr(self._llm, "web_search")
        try:
            if not called:
                raise LLMError("this model client cannot search the web")
            result = self._llm.web_search(**kwargs)
        except LLMError as exc:
            record.ok, record.error = False, str(exc)[:300]
            raise
        finally:
            record.latency_ms = int((time.perf_counter() - started) * 1000)
            usage = getattr(self._llm, "last_usage", None) if called else None
            if usage:
                record.input_tokens, record.output_tokens = usage["input_tokens"], usage["output_tokens"]
            calls = (getattr(self._llm, "last_tool_calls", None) or {}) if called else {}
            searches, opens = int(calls.get("search", 0)), int(calls.get("open", 0))
            record.quantity = float(searches + opens)
            record.cost_usd = self.config.cost(model, record.input_tokens, record.output_tokens) + self.config.tool_cost(searches, opens)
            self.records.append(record)
        return result

    def transcribe(self, **kwargs) -> dict:
        """Meter one transcription. The unit is audio seconds: `quantity` is what was billed (the audio's length, at least 10 s), and the
        cost is that many seconds at the model's `per_hour` price. A failed request is recorded with no quantity and no cost."""
        model = kwargs["model"]
        record = UsageRecord(at=self._clock(), provider=self.config.provider(model), model=model, task=TRANSCRIBE_TASK, items=1, unit="seconds")
        started = time.perf_counter()
        try:
            if not hasattr(self._llm, "transcribe"):
                raise LLMError("this model client cannot transcribe speech")
            result = self._llm.transcribe(**kwargs)
            record.quantity = max(float(result.get("seconds") or 0.0), float(TRANSCRIBE_MIN_SECONDS))
            record.cost_usd = self.config.audio_cost(model, record.quantity)
        except LLMError as exc:
            record.ok, record.error = False, str(exc)[:300]
            raise
        finally:
            record.latency_ms = int((time.perf_counter() - started) * 1000)
            self.records.append(record)
        return result

    def speak(self, **kwargs) -> bytes:
        """Meter one text-to-speech request. The unit is characters: `quantity` is the length of the text and the cost is that many characters at
        the model's `per_million_chars` price. A failed request is recorded with no quantity and no cost (Groq does not bill a refused request)."""
        model = kwargs["model"]
        record = UsageRecord(at=self._clock(), provider=self.config.provider(model), model=model, task=SPEAK_TASK, items=1, unit="characters")
        started = time.perf_counter()
        try:
            if not hasattr(self._llm, "speak"):
                raise LLMError("this model client cannot speak")
            audio = self._llm.speak(**kwargs)
            record.quantity = float(len(kwargs.get("text", "")))
            record.cost_usd = self.config.speech_cost(model, len(kwargs.get("text", "")))
        except LLMError as exc:
            record.ok, record.error = False, str(exc)[:300]
            raise
        finally:
            record.latency_ms = int((time.perf_counter() - started) * 1000)
            self.records.append(record)
        return audio

    def mark_failed(self, task: str, error: str) -> None:
        """The newest buffered record of `task` turned out not to have produced anything usable (a search whose pages could not
        be opened): it stays in the books, marked as a failure."""
        for record in reversed(self.records):
            if record.task == task:
                record.ok, record.error = False, error[:300]
                return

    def add(self, record: UsageRecord) -> None:
        """For providers that are not an `LLM` (Jev): the caller builds the record."""
        self.records.append(record)

    def flush(self, conn: sqlite3.Connection) -> None:
        if not self.records:
            return
        conn.executemany(
            """INSERT INTO llm_usage (at, provider, model, task, input_tokens, output_tokens, cost_usd, items, latency_ms, ok, error, unit, quantity)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(iso(r.at), r.provider, r.model, r.task, r.input_tokens, r.output_tokens, r.cost_usd, r.items, r.latency_ms, int(r.ok), r.error, r.unit, r.quantity)
             for r in self.records],
        )
        conn.commit()
        self.records = []


def spent_today(conn: sqlite3.Connection, now: datetime, exclude_tasks: tuple[str, ...] = ()) -> float:
    """Estimated spend since midnight. The daily model budget passes `BUDGET_EXCLUDED_TASKS` so spoken replies, which have their own cap, do not use it up."""
    start = iso(now.replace(hour=0, minute=0, second=0, microsecond=0))
    marks = ", ".join("?" for _ in exclude_tasks)
    sql = "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_usage WHERE at >= ?" + (f" AND task NOT IN ({marks})" if exclude_tasks else "")
    return conn.execute(sql, (start, *exclude_tasks)).fetchone()[0]


def speech_spent_today(conn: sqlite3.Connection, now: datetime) -> float:
    """What spoken replies have cost since midnight; held to `[discuss] speech_daily_usd`."""
    start = iso(now.replace(hour=0, minute=0, second=0, microsecond=0))
    return conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM llm_usage WHERE task = ? AND at >= ?", (SPEAK_TASK, start)).fetchone()[0]


def web_searches_today(conn: sqlite3.Connection, now: datetime) -> int:
    """Web searches made today, failed ones included (they cost tokens and a request all the same). Counted from llm_usage."""
    start = iso(now.replace(hour=0, minute=0, second=0, microsecond=0))
    return conn.execute("SELECT COUNT(*) FROM llm_usage WHERE task = ? AND at >= ?", (WEB_TASK, start)).fetchone()[0]


def transcribed_today(conn: sqlite3.Connection, now: datetime) -> dict:
    """Speech-to-text use today: requests, billed seconds and cost (failed requests are not billed and not counted)."""
    start = iso(now.replace(hour=0, minute=0, second=0, microsecond=0))
    row = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(quantity), 0) AS seconds, COALESCE(SUM(cost_usd), 0) AS usd FROM llm_usage WHERE task = ? AND ok = 1 AND at >= ?",
                       (TRANSCRIBE_TASK, start)).fetchone()
    return {"requests": row["n"], "seconds": round(row["seconds"], 1), "usd": round(row["usd"], 6)}


def usage_summary(conn: sqlite3.Connection, now: datetime, days: int = 30) -> dict:
    since = iso(now.replace(hour=0, minute=0, second=0, microsecond=0)) if days == 0 else iso(now - timedelta(days=days))
    by_task = [dict(row) for row in conn.execute(
        """SELECT task, model, COUNT(*) AS calls, SUM(items) AS items, SUM(input_tokens) AS input_tokens,
                  SUM(output_tokens) AS output_tokens, ROUND(SUM(cost_usd), 5) AS cost_usd, SUM(1 - ok) AS failures
           FROM llm_usage WHERE at >= ? GROUP BY task, model ORDER BY cost_usd DESC""", (since,))]
    by_day = [dict(row) for row in conn.execute(
        "SELECT substr(at, 1, 10) AS day, ROUND(SUM(cost_usd), 5) AS cost_usd, COUNT(*) AS calls FROM llm_usage WHERE at >= ? GROUP BY day ORDER BY day", (since,))]
    return {"days": days, "total_usd": round(sum(row["cost_usd"] or 0 for row in by_task), 5), "today_usd": round(spent_today(conn, now), 5), "by_task": by_task, "by_day": by_day}
