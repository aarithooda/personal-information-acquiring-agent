"""One turn of a discussion, end to end: save what the owner wrote, check the budget, stream the answer, save it.

`run_turn` is a plain function that reports progress through `emit(event, data)`; the HTTP layer turns those calls
into server-sent events (SPEC 7) and tests collect them in a list. `cancelled()` says the owner stopped or left:
the reply written so far is then saved as `interrupted`. Everything is in one try/finally, so however the turn
ends (finished, stopped, failed, an unexpected exception) the model usage is recorded and the lock is released by
the caller.

Order of a turn (SPEC 5.6): route (answer from knowledge, or go and find sources), retrieve, build the context, stream the
answer, validate the citations, save. Routing and retrieval can only help: if the router fails the reply is written
without sources, and a source that fails never fails the turn.

Citation rule (SPEC build note M3): a `[n]` in a reply is kept only if source n was *shown to the model with its text* in
this turn or in an earlier turn of the discussion. A source that exists but whose text the model never saw (it did not
fit the budget, or it was only found by a search that then failed) cannot be cited, because the model would be citing
something it has not read. Everything else is removed before the reply is saved and counted in `retrieval`.

Reliability rules (SPEC N4): the owner's message is saved before any model call; a reply that breaks half way is
saved as `failed` with its partial text; a failure before the first word saves no reply, so Try again re-runs it.
"""

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from pia.discuss import citations, context, route as router, store, summary, title, verify
from pia.discuss.anchor import Anchor
from pia.discuss.prompts import DISCUSS_VERSION, SEARCH_EMPTY_NOTE, SEARCH_FAILED_NOTE, WEB_CAPPED_NOTE, WEB_FAILED_NOTE
from pia.discuss.retrieve import Retriever, describe
from pia.intel.usage import BUDGET_EXCLUDED_TASKS, Meter, ModelConfig, spent_today
from pia.llm.client import LLMBadOutput, LLMError, LLMRateLimited, LLMTooLarge

log = logging.getLogger(__name__)

Emit = Callable[[str, dict], None]
SHRINK_ON_TOO_LARGE = 0.6  # a 413 means the request was too big: send 60% of the context once, then give up


class DiscussionLocks:
    """At most one turn per discussion at a time (a second send gets HTTP 409, not a second, interleaved reply)."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._held: set[int] = set()

    def acquire(self, discussion_id: int) -> bool:
        with self._guard:
            if discussion_id in self._held:
                return False
            self._held.add(discussion_id)
            return True

    def release(self, discussion_id: int) -> None:
        with self._guard:
            self._held.discard(discussion_id)

    def held(self, discussion_id: int) -> bool:
        with self._guard:
            return discussion_id in self._held


LOCKS = DiscussionLocks()


class Followups:
    """Counts the slow jobs that run after a reply's stream has closed (the summary update), so a test or a shutdown
    can wait for them instead of guessing."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._running = 0

    def begin(self) -> None:
        with self._condition:
            self._running += 1

    def end(self) -> None:
        with self._condition:
            self._running -= 1
            self._condition.notify_all()

    def wait(self, timeout: float = 10.0) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: self._running == 0, timeout)


FOLLOWUPS = Followups()


def budget_message(limit: float) -> str:
    return f"PIA has reached today's model budget of ${limit:.2f}. Discussions resume tomorrow, or raise the budget in config/models.toml."


def busy_message(seconds: float | None) -> str:
    wait = f" Try again in about {round(seconds)} s." if seconds else " Try again in a minute."
    return "Groq's free tier is busy right now." + wait


def save_owner_message(conn: sqlite3.Connection, discussion: sqlite3.Row, text: str, input_mode: str, now: datetime) -> sqlite3.Row:
    """Step 1: the owner's message is saved before anything else, and the first one records that the article was
    discussed (never that it was read, and never a change to the item's read state)."""
    first = conn.execute("SELECT 1 FROM discussion_messages WHERE discussion_id = ? AND role = 'owner' LIMIT 1", (discussion["id"],)).fetchone() is None
    message_id = store.add_message(conn, discussion["id"], "owner", text, now, input_mode=input_mode)
    if first:
        store.record_discussed(conn, discussion["id"], discussion["item_id"], now)
    return conn.execute("SELECT * FROM discussion_messages WHERE id = ?", (message_id,)).fetchone()


def run_turn(conn: sqlite3.Connection, meter: Meter | None, config: ModelConfig, discussion_id: int, owner_message_id: int, *, now: Callable[[], datetime],
             emit: Emit, cancelled: Callable[[], bool] = lambda: False, retriever: Retriever | None = None) -> bool:
    """Steps 3 to 7 for the owner message already saved as `owner_message_id`: budget, context, stream, finish.
    `meter` is the metered chat model (`None` when no model is configured, which the caller has already refused).
    Returns whether a reply was saved (complete or stopped), which is when `write_title` and `fold_summary` apply."""
    discussion = store.get(conn, discussion_id)
    owner_message = conn.execute("SELECT * FROM discussion_messages WHERE id = ?", (owner_message_id,)).fetchone()
    if discussion is None or owner_message is None or meter is None:
        emit("error", {"code": "internal", "message": "This discussion could not be found.", "retryable": False})
        return False
    saved = False
    try:
        daily = float(config.budget["daily_usd"])
        if spent_today(conn, now(), exclude_tasks=BUDGET_EXCLUDED_TASKS) >= daily:
            emit("error", {"code": "budget", "message": budget_message(daily), "retryable": False})
            return False
        saved = _answer(conn, meter, config, discussion, owner_message, now=now, emit=emit, cancelled=cancelled, retriever=retriever)
    except Exception:  # noqa: BLE001 - the stream must end with a clear event, whatever went wrong
        log.exception("discussion turn failed")
        emit("error", {"code": "internal", "message": "Something went wrong writing that reply. Try again.", "retryable": True})
    finally:
        try:
            meter.flush(conn)
        except sqlite3.Error:
            log.exception("could not record model usage")
    return saved


def write_title(conn: sqlite3.Connection, meter: Meter | None, config: ModelConfig, discussion_id: int, *, emit: Emit) -> None:
    """After the first complete exchange: a model-written title (SPEC 5.6 step 8), told to the page as a `title` event.
    Best effort, so it never raises, and may arrive after `done`."""
    try:
        written = title.write(conn, meter, config, discussion_id)
    except Exception:  # noqa: BLE001 - a missing title must never turn a good reply into an error
        log.exception("could not write a discussion title")
        return
    if written:
        emit("title", {"title": written})


def fold_summary(conn: sqlite3.Connection, meter: Meter | None, config: ModelConfig, discussion_id: int, *, now: Callable[[], datetime]) -> bool:
    """After a saved reply: fold older messages into the rolling summary when they have piled up (SPEC 5.5). Never raises."""
    try:
        return summary.update(conn, meter, config, discussion_id, now)
    except Exception:  # noqa: BLE001 - the old summary stays; the next reply tries again
        log.exception("could not update the discussion summary")
        return False


def _stream(meter: Meter, config: ModelConfig, messages: list[dict], emit: Emit, cancelled: Callable[[], bool]):
    discuss = config.discuss

    def waiting(seconds: float) -> None:
        emit("status", {"stage": "waiting", "detail": f"Groq's free tier is busy, trying again in {round(seconds)} s."})

    meter.for_task("discuss", 1)
    return meter.stream_chat(
        model=config.model_for("discuss"), messages=messages, max_tokens=int(discuss["max_reply_tokens"]), temperature=float(discuss["temperature"]),
        reasoning_effort=discuss.get("reasoning_effort") or None, on_wait=waiting, cancelled=cancelled, max_wait=float(discuss["rate_limit_wait_seconds"]),
    )


@dataclass
class Gathered:
    """What routing and retrieval produced for one turn."""

    route: router.Route
    retrieved: list[int] = field(default_factory=list)   # ordinals of sources new to the discussion
    referred: list[int] = field(default_factory=list)    # earlier sources the owner pointed at, or that a search found again
    searched: list[dict] | None = None                   # None when no search was made
    note: str = ""                                       # tells the model a search found nothing or failed
    web_note: str = ""                                   # tells the model the open web could not be checked (daily limit, or the search failed)
    found: int = 0
    new_ordinals: list[int] = field(default_factory=list)


def _gather(conn: sqlite3.Connection, meter: Meter, config: ModelConfig, discussion: sqlite3.Row, owner_message: sqlite3.Row, *, retriever: Retriever | None,
            now, emit: Emit) -> Gathered:
    """Steps 4 and 5: decide whether to search, and search. Never raises for a model or source problem."""
    decision = router.decide(conn, meter, config, discussion, owner_message,
                             on_slow=lambda: emit("status", {"stage": "routing", "detail": "Deciding whether to look anything up…"}))
    gathered = Gathered(route=decision, referred=list(decision.refers))
    if decision.action != "retrieve" or retriever is None:
        return gathered
    planned = [spec.name for spec in retriever.plan(decision.needs)]
    slow = " The web search can take up to a minute." if "web" in planned else ""
    emit("status", {"stage": "searching", "detail": f"Searching {describe(planned)}…{slow}"})
    result = retriever.run(conn, needs=decision.needs, queries=decision.queries, existing=store.sources(conn, discussion["id"]), now=now(),
                           exclude_item=discussion["item_id"], meter=meter)
    added = store.add_sources(conn, discussion["id"], result.new, owner_message["id"], now())
    gathered.retrieved = [row["ordinal"] for row in added]
    gathered.new_ordinals = list(gathered.retrieved)
    gathered.referred += [ordinal for ordinal in result.known if ordinal not in gathered.referred]
    gathered.searched, gathered.found = result.searched, result.found
    network = [entry for entry in result.searched if entry["adapter"] != "library"]
    if not added and not result.known:
        everything_failed = result.found == 0 and bool(network) and all(entry.get("error") for entry in network)
        gathered.note = SEARCH_FAILED_NOTE if everything_failed else SEARCH_EMPTY_NOTE
    web = [entry for entry in result.searched if entry["adapter"] == "web"]
    if web and all(entry.get("error") for entry in web):  # the question needed the web and the web gave nothing: the reply must say so
        gathered.web_note = WEB_CAPPED_NOTE if any(entry.get("capped") for entry in web) else WEB_FAILED_NOTE
    emit("sources", {"sources": [store.source_shape(row) for row in added], "searched": result.searched})
    return gathered


def _answer(conn: sqlite3.Connection, meter: Meter, config: ModelConfig, discussion: sqlite3.Row, owner_message: sqlite3.Row, *, now, emit: Emit, cancelled,
            retriever: Retriever | None = None) -> bool:
    model = config.model_for("discuss")
    gathered = _gather(conn, meter, config, discussion, owner_message, retriever=retriever, now=now, emit=emit)
    if cancelled():  # stopped while routing or searching: nothing was written, and Try again can re-run the question
        return False
    scale, shrunk = 1.0, False
    while True:
        built = context.build(conn, discussion, owner_message, config.discuss, scale=scale, retrieved=gathered.retrieved, referred=gathered.referred,
                              search_note=gathered.note, web_note=gathered.web_note)
        emit("status", {"stage": "writing", "detail": "Writing…"})
        pieces: list[str] = []
        stream = _stream(meter, config, built.messages, emit, cancelled)
        failure: LLMError | None = None
        stopped = False
        try:
            for delta in stream:
                if cancelled():
                    stopped = True
                    break
                pieces.append(delta)
                emit("delta", {"text": delta})
            else:
                stopped = cancelled()
        except LLMError as exc:
            failure = exc
        finally:
            stream.close()  # releases the connection at once when the owner stopped the reply
        if isinstance(failure, LLMTooLarge) and not pieces and not shrunk:
            shrunk, scale = True, SHRINK_ON_TOO_LARGE  # too big for the current limits: send less, once
            continue
        break

    text = "".join(pieces)
    allowed = frozenset(built.provided) | store.provided_ordinals(conn, discussion["id"])
    retrieval = {"input_tokens_estimated": built.input_tokens, "dropped_messages": built.dropped_messages, "context_shrunk": shrunk,
                 "route": gathered.route.record(), "provided": built.provided, "not_shown": built.not_shown, "new_sources": gathered.new_ordinals,
                 "referred": gathered.referred}
    if built.learner:  # which concepts the learner slice carried (names are in the learning record): the way to inspect what a prompt held
        retrieval["learner_slice"] = built.learner
    if gathered.searched is not None:
        retrieval["searched"] = gathered.searched
        retrieval["found"] = gathered.found
    if failure is not None:
        _fail(conn, failure, text, discussion, now=now, emit=emit, model=model, retrieval=retrieval, allowed=allowed)
        return False
    if not text.strip():
        if stopped:  # stopped before the first word: nothing to keep, and Try again can re-run the question
            return False
        emit("error", {"code": "bad_output", "message": "The model returned an empty reply. Try again.", "retryable": True})
        return False
    cleaned, cited, removed = citations.validate(text, allowed)
    cleaned, unverified = citations.strip_unverified(cleaned, _known_identifiers(conn, discussion))
    retrieval["citations_removed"] = removed
    retrieval["identifiers_removed"] = unverified
    status = "interrupted" if stopped else "complete"
    cleaned, cited = _support_check(conn, meter, config, discussion, cleaned, cited, retrieval, stopped=stopped, now=now, emit=emit)
    message_id = store.add_message(conn, discussion["id"], "assistant", cleaned, now(), status=status, model=model, prompt_version=DISCUSS_VERSION, retrieval=retrieval)
    store.record_citations(conn, discussion["id"], message_id, cited)
    meter.flush(conn)
    saved = store.message_shape(conn.execute("SELECT * FROM discussion_messages WHERE id = ?", (message_id,)).fetchone(), cited)
    emit("done", {"message": saved, "usage": _last_usage(conn, config)})
    return True


def _support_check(conn: sqlite3.Connection, meter: Meter, config: ModelConfig, discussion: sqlite3.Row, text: str, cited: list[int], retrieval: dict, *,
                   stopped: bool, now, emit: Emit) -> tuple[str, list[int]]:
    """Judge whether each cited source supports the sentence that cites it (verify.py). Returns the text to save and what it cites; the
    verdicts go into `retrieval["verification"]`. With nothing cited, or the check switched off, nothing is recorded and no call is made."""
    if not cited or config.discuss.get("verify_citations", True) is not True:
        return text, cited
    if stopped:
        outcome = verify.not_checked("stopped", cited, text)
    elif spent_today(conn, now(), exclude_tasks=BUDGET_EXCLUDED_TASKS) >= float(config.budget["daily_usd"]):
        outcome = verify.not_checked("budget", cited, text)
    else:
        emit("status", {"stage": "checking", "detail": "Checking citations…"})
        outcome = verify.check(conn, meter, config, discussion["id"], text, cited)
    retrieval["verification"] = outcome.verification
    return outcome.text, outcome.cited


def _fail(conn: sqlite3.Connection, failure: LLMError, partial: str, discussion: sqlite3.Row, *, now, emit: Emit, model: str, retrieval: dict,
          allowed: frozenset[int] = frozenset()) -> None:
    """A failure is shown in plain words. If some of the reply had already arrived it is kept (marked failed) so the
    owner does not lose it; otherwise nothing is saved and Try again re-runs the owner's message."""
    if isinstance(failure, LLMRateLimited):
        code, message = "unavailable", busy_message(failure.retry_after)
    elif isinstance(failure, LLMTooLarge):
        code, message = "unavailable", "That was too much for the model to take in at once. Try a shorter message."
    elif isinstance(failure, LLMBadOutput):
        code, message = "bad_output", "The model's reply could not be used. Try again."
    else:
        code, message = "unavailable", "The model could not be reached just now. Try again in a moment."
    partial = partial or getattr(failure, "partial", "")
    if partial.strip():
        cleaned, cited, removed = citations.validate(partial, allowed)
        cleaned, _ = citations.strip_unverified(cleaned, _known_identifiers(conn, discussion))
        unchecked = {"verification": {"checked": False, "reason": "unfinished"}} if cited else {}
        message_id = store.add_message(conn, discussion["id"], "assistant", cleaned, now(), status="failed", error=message, model=model, prompt_version=DISCUSS_VERSION,
                                      retrieval={**retrieval, "citations_removed": removed, **unchecked})
        store.record_citations(conn, discussion["id"], message_id, cited)
    emit("error", {"code": code, "message": message, "retryable": True})


def _known_identifiers(conn: sqlite3.Connection, discussion: sqlite3.Row) -> citations.KnownIdentifiers:
    """Links, DOIs and arXiv numbers a reply may mention: the discussion's sources, its article, and what the owner wrote."""
    anchor = Anchor.for_discussion(conn, discussion)
    rows = store.sources(conn, discussion["id"])
    owner_text = [row["content"] for row in conn.execute("SELECT content FROM discussion_messages WHERE discussion_id = ? AND role = 'owner'", (discussion["id"],))]
    return citations.KnownIdentifiers(urls=[row["url"] for row in rows] + [anchor.url], texts=[*owner_text, *(row["excerpt"] for row in rows), anchor.summary, anchor.text(conn)[:60000]])


def _last_usage(conn: sqlite3.Connection, config: ModelConfig) -> dict:
    row = conn.execute("SELECT input_tokens, output_tokens, cost_usd FROM llm_usage WHERE task = 'discuss' ORDER BY id DESC LIMIT 1").fetchone()
    return {"input_tokens": row["input_tokens"], "output_tokens": row["output_tokens"], "cost_usd": row["cost_usd"]} if row else {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}


def sse(event: str, data: dict) -> str:
    """One server-sent event, as text."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
