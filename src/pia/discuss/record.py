"""Learning records (SPEC 5.9, F33-F34): a structured summary of what a discussion worked through, written only when the owner asks.

One strict-JSON call to `[tasks] discuss_record` (temperature 0, `retries=0`: the owner is waiting and a busy free tier is reported, not
waited out). The input is the rolling summary (only when the conversation was too long to include whole) plus as many of the most recent
messages as fit `[discuss] record_input_tokens`, the article's title, and the numbered sources the model was shown during the discussion.

Sources are never invented: a next step may name a source only by its number, and the number is kept only if that source's text was shown
to the model in the discussion (the citation rule, `store.provided_ordinals`); any other number becomes null. Links, DOIs and arXiv numbers
the model typed from memory are replaced as in replies, and `[n]` markers in the text are removed (the `source` field is the only place a
source is named). The record is stored in `learning_records` (one per discussion; a new one replaces it) and never changes the conversation
or the learning evidence.
"""

import logging
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime

from pia.discuss import citations, context, store, summary
from pia.discuss.prompts import RECORD_SCHEMA, RECORD_SYSTEM, RECORD_VERSION
from pia.intel.usage import BUDGET_EXCLUDED_TASKS, Meter, ModelConfig, estimate_tokens, spent_today
from pia.llm.client import LLMBadOutput, LLMError, LLMRateLimited, LLMTooLarge

log = logging.getLogger(__name__)

TASK = "discuss_record"
DEFAULT_INPUT_TOKENS = 4500   # sized for Groq's free tier (about 8,000 tokens a minute per model, counting the reply); raise on a paid tier
DEFAULT_REPLY_TOKENS = 2200
MESSAGE_CLIP_TOKENS = 700

LIMITS = {"key_concepts": 8, "explanations": 6, "conclusions": 6, "open_questions": 6, "related_topics": 8, "next_steps": 5}
CHARS = {"title": 120, "name": 80, "explanation": 700, "question": 300, "answer": 900, "line": 400, "topic": 80, "step": 300}

_running: set[int] = set()
_guard = threading.Lock()


class RecordRefused(Exception):
    """The record was not made, for a reason the owner can be told. `status` is the HTTP code, `code` a stable word, `retry_after` seconds."""

    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.retry_after = status, code, message, retry_after


@dataclass
class Prepared:
    user: str
    upto: int            # the last message the record covers
    shown: frozenset     # source numbers the model was shown (the only ones a next step may cite)
    messages: int
    known: citations.KnownIdentifiers


def usable_messages(conn: sqlite3.Connection, discussion_id: int) -> list[sqlite3.Row]:
    """What the owner sees of the conversation, with text: failed replies are left out (they are hidden in the page too)."""
    return [row for row in store.visible_messages(conn, discussion_id) if row["status"] != "failed" and row["content"]]


def _source_lines(conn: sqlite3.Connection, discussion_id: int, shown: set[int]) -> str:
    lines = []
    for row in store.sources(conn, discussion_id):
        if row["ordinal"] not in shown:
            continue
        year = (row["published"] or "")[:4]
        label = ", ".join(part for part in (row["authors"], row["venue"], year) if part)
        lines.append(f"[{row['ordinal']}] {context._plain(row['title'])}" + (f" ({context._plain(label)})" if label else ""))
    return "\n".join(lines) or "(none: the conversation had no numbered sources, so every next step has source null)"


def prepare(conn: sqlite3.Connection, config: ModelConfig, discussion: sqlite3.Row) -> Prepared:
    rows = usable_messages(conn, discussion["id"])
    budget = int(config.discuss.get("record_input_tokens", DEFAULT_INPUT_TOKENS))
    cost = lambda row: min(summary.message_tokens(row), MESSAGE_CLIP_TOKENS + 4)  # noqa: E731 - a long message is clipped in the transcript
    kept = rows
    use_summary = False
    if sum(cost(row) for row in rows) > budget:
        # the earlier part does not fit: the rolling summary stands in for it and takes its own share of the budget
        use_summary = bool(discussion["summary"])
        room = budget - (min(estimate_tokens(discussion["summary"]), int(config.discuss["summary_tokens"])) if use_summary else 0)
        kept, used = [], 0
        for row in reversed(rows):
            if kept and used + cost(row) > room:
                break
            kept.append(row)
            used += cost(row)
        kept.reverse()
    shown = set(store.provided_ordinals(conn, discussion["id"])) & {row["ordinal"] for row in store.sources(conn, discussion["id"])}
    anchor = store.row_anchor(discussion)
    parts = [f"<article_title>{' '.join(str(anchor.get('title') or discussion['title']).split())[:200]}</article_title>"]
    if use_summary:
        parts.append(f"<earlier_notes>\n{summary.clip(discussion['summary'], int(config.discuss['summary_tokens']))}\n</earlier_notes>")
    parts.append(f"<sources>\n{_source_lines(conn, discussion['id'], shown)}\n</sources>")
    parts.append(f"<conversation>\n{summary.transcript(kept)}\n</conversation>")
    urls = [row["url"] for row in store.sources(conn, discussion["id"])] + [anchor.get("url") or ""]
    owner_text = [row["content"] for row in rows if row["role"] == "owner"]
    return Prepared("\n\n".join(parts), rows[-1]["id"], frozenset(shown), len(kept), citations.KnownIdentifiers(urls, owner_text))


# ---------- validation ----------


def _clean(value: object, limit: int, prepared: Prepared) -> str:
    """One text field: whitespace collapsed, `[n]` markers removed, identifiers the model typed from memory replaced, cut to size."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    text, _, _ = citations.validate(text, frozenset())
    text, _ = citations.strip_unverified(text, prepared.known)
    return summary.clip(text.strip(), max(1, int(limit / 3.6)))


def _lines(values: object, limit: int, prepared: Prepared, cap: int) -> list[str]:
    seen, found = set(), []
    for value in values if isinstance(values, list) else []:
        text = _clean(value, limit, prepared)
        if text and text.lower() not in seen:
            seen.add(text.lower())
            found.append(text)
    return found[:cap]


def validate(data: object, prepared: Prepared, fallback_title: str) -> dict:
    """The stored record from the model's answer. Anything malformed is dropped; a `source` that was not shown to the model becomes null.
    Raises LLMBadOutput when nothing of substance is left."""
    if not isinstance(data, dict):
        raise LLMBadOutput("the record was not an object")
    concepts, explanations, steps = [], [], []
    for entry in data.get("key_concepts") or []:
        if isinstance(entry, dict):
            name, text = _clean(entry.get("name"), CHARS["name"], prepared), _clean(entry.get("explanation"), CHARS["explanation"], prepared)
            if name and text:
                concepts.append({"name": name, "explanation": text})
    for entry in data.get("explanations") or []:
        if isinstance(entry, dict):
            question, answer = _clean(entry.get("question"), CHARS["question"], prepared), _clean(entry.get("answer"), CHARS["answer"], prepared)
            if question and answer:
                explanations.append({"question": question, "answer": answer})
    for entry in data.get("next_steps") or []:
        if isinstance(entry, dict):
            text = _clean(entry.get("text"), CHARS["step"], prepared)
            source = entry.get("source")
            ok = isinstance(source, int) and not isinstance(source, bool) and source in prepared.shown
            if text:
                steps.append({"text": text, "source": source if ok else None})
    record = {
        "title": _clean(data.get("title"), CHARS["title"], prepared) or fallback_title[:CHARS["title"]],
        "key_concepts": concepts[:LIMITS["key_concepts"]],
        "explanations": explanations[:LIMITS["explanations"]],
        "conclusions": _lines(data.get("conclusions"), CHARS["line"], prepared, LIMITS["conclusions"]),
        "open_questions": _lines(data.get("open_questions"), CHARS["line"], prepared, LIMITS["open_questions"]),
        "related_topics": _lines(data.get("related_topics"), CHARS["topic"], prepared, LIMITS["related_topics"]),
        "next_steps": steps[:LIMITS["next_steps"]],
    }
    if not (record["key_concepts"] or record["explanations"] or record["conclusions"]):
        raise LLMBadOutput("the record had no concepts, explanations or conclusions")
    return record


# ---------- generating ----------


def generate(conn: sqlite3.Connection, meter: Meter | None, config: ModelConfig, discussion_id: int, now: datetime) -> dict:
    """Write (or rewrite) the record of one discussion and return it as the API shows it. Raises RecordRefused with a plain message for every
    way it can fail. Called only from the endpoint the owner's click reaches: nothing else in PIA makes a record."""
    discussion = store.get(conn, discussion_id)
    if discussion is None:
        raise RecordRefused(404, "not_found", "That discussion was not found.")
    if meter is None:
        raise RecordRefused(503, "no_model", "No model is configured, so a record cannot be made.")
    rows = usable_messages(conn, discussion_id)
    if not any(row["role"] == "owner" for row in rows) or not any(row["role"] == "assistant" for row in rows):
        raise RecordRefused(409, "nothing_to_record", "There is not enough conversation yet to make a record of. Talk it through first.")
    daily = float(config.budget["daily_usd"])
    if spent_today(conn, now, exclude_tasks=BUDGET_EXCLUDED_TASKS) >= daily:
        raise RecordRefused(429, "budget", f"PIA has reached today's model budget of ${daily:.2f}. Try again tomorrow, or raise the budget in config/models.toml.")
    with _guard:
        if discussion_id in _running:
            raise RecordRefused(409, "busy", "A record is already being written for this discussion.")
        _running.add(discussion_id)
    try:
        prepared = prepare(conn, config, discussion)
        model = config.model_for(TASK)
        try:
            meter.for_task(TASK, prepared.messages)
            data = meter.complete_json(model=model, system=RECORD_SYSTEM, user=prepared.user, schema_name="learning_record", schema=RECORD_SCHEMA,
                                       max_tokens=int(config.discuss.get("record_reply_tokens", DEFAULT_REPLY_TOKENS)), reasoning_effort="low", retries=0)
        except LLMRateLimited as exc:
            raise RecordRefused(429, "rate_limited", "Groq's free tier is busy, so the record was not made. Nothing was lost: try again in a minute.",
                                retry_after=int(exc.retry_after) + 1 if exc.retry_after else 60) from exc
        except LLMTooLarge as exc:
            raise RecordRefused(502, "too_large", "This conversation is too long for the model's per-minute limit on the free tier. Lower "
                                "record_input_tokens in config/models.toml, or try again.") from exc
        except LLMBadOutput as exc:
            log.info("learning record for discussion %s unusable: %s", discussion_id, exc)
            raise RecordRefused(502, "bad_output", "PIA could not write a usable record this time. Try again.") from exc
        except LLMError as exc:
            log.info("learning record for discussion %s not written: %s", discussion_id, exc)
            raise RecordRefused(502, "unavailable", "The model could not be reached, so the record was not made. Try again.") from exc
        finally:
            meter.flush(conn)
        try:
            content = validate(data, prepared, discussion["title"])
        except LLMBadOutput as exc:
            log.info("learning record for discussion %s unusable: %s", discussion_id, exc)
            raise RecordRefused(502, "bad_output", "PIA could not write a usable record this time. Try again.") from exc
        store.save_record(conn, discussion_id, content, prepared.upto, model, RECORD_VERSION, now)
        return store.record_shape(conn, discussion_id)
    finally:
        with _guard:
            _running.discard(discussion_id)
