"""The rolling summary of a long discussion (SPEC 5.5).

Only the most recent messages travel verbatim (`recent_messages_tokens`). Once the messages the summary does not
cover yet outgrow that share by half, the oldest half of them is folded into `discussions.summary` by a small model
and `summary_upto` moves forward. The update is cumulative: the model is given the previous summary together with the
newly covered messages and writes the whole thing again, so a fact from the first message survives as long as it
still matters. The summary is capped (`summary_tokens`), and a failed update leaves the old summary exactly as it was.
"""

import logging
import sqlite3
import threading

from pia.discuss import store
from pia.discuss.prompts import INTERRUPTED_MARK, SUMMARY_SCHEMA, SUMMARY_SYSTEM
from pia.intel.usage import BUDGET_EXCLUDED_TASKS, CHARS_PER_TOKEN, Meter, ModelConfig, estimate_tokens, spent_today
from pia.llm.client import LLMError

log = logging.getLogger(__name__)

TRIGGER_FACTOR = 1.5   # uncovered messages beyond recent_messages_tokens x this start an update
KEEP_RECENT = 2        # the newest messages are never folded in: they are the live thread
MESSAGE_CLIP_TOKENS = 600  # one very long message is shortened for the summariser; the verbatim text stays in the discussion
MIN_SUMMARY_CHARS = 20
WORDS_PER_TOKEN = 0.65
TASK = "discuss_summary"

_running: set[int] = set()
_guard = threading.Lock()


def uncovered(conn: sqlite3.Connection, discussion_id: int, upto: int) -> list[sqlite3.Row]:
    """The messages after the summary's reach that carry text and belong in the conversation."""
    return conn.execute("SELECT * FROM discussion_messages WHERE discussion_id = ? AND id > ? AND status != 'failed' AND content != '' ORDER BY id",
                        (discussion_id, upto)).fetchall()


def message_tokens(row: sqlite3.Row) -> int:
    return estimate_tokens(row["content"]) + 4


def due(rows: list[sqlite3.Row], discuss: dict) -> bool:
    return sum(message_tokens(row) for row in rows) > int(discuss["recent_messages_tokens"]) * TRIGGER_FACTOR


def clip(text: str, tokens: int) -> str:
    limit = max(0, int(tokens * CHARS_PER_TOKEN))
    if len(text) <= limit:
        return text
    cut = text[:limit]
    stop = max(cut.rfind(". "), cut.rfind("\n"))
    return (cut[:stop + 1] if stop > limit * 0.6 else cut).rstrip()


def choose(rows: list[sqlite3.Row], input_cap: int) -> list[sqlite3.Row]:
    """The oldest half (by size) of the uncovered messages, leaving the newest alone and reading at most `input_cap`
    tokens at a time (a long backlog is folded in over several replies)."""
    total = sum(message_tokens(row) for row in rows)
    chosen, covered, read = [], 0, 0
    for row in rows[:max(0, len(rows) - KEEP_RECENT)]:
        size = min(message_tokens(row), MESSAGE_CLIP_TOKENS)
        if chosen and (covered * 2 >= total or read + size > input_cap):
            break
        chosen.append(row)
        covered += message_tokens(row)
        read += size
    return chosen


def transcript(rows: list[sqlite3.Row]) -> str:
    lines = []
    for row in rows:
        who = "Student" if row["role"] == "owner" else "PIA"
        lines.append(f"{who}: {clip(row['content'], MESSAGE_CLIP_TOKENS)}{INTERRUPTED_MARK if row['status'] == 'interrupted' else ''}")
    return "\n\n".join(lines)


def update(conn: sqlite3.Connection, meter: Meter | None, config: ModelConfig, discussion_id: int, now) -> bool:
    """Fold the oldest uncovered messages into the summary if enough have piled up. Returns whether it advanced.
    Never raises for a model failure: the old summary and `summary_upto` stay as they were."""
    if meter is None:
        return False
    discussion = store.get(conn, discussion_id)
    if discussion is None:
        return False
    discuss = config.discuss
    rows = uncovered(conn, discussion_id, discussion["summary_upto"])
    if not due(rows, discuss):
        return False
    with _guard:
        if discussion_id in _running:
            return False
        _running.add(discussion_id)
    try:
        if spent_today(conn, now(), exclude_tasks=BUDGET_EXCLUDED_TASKS) >= float(config.budget["daily_usd"]):
            return False
        chosen = choose(rows, int(discuss["summary_input_tokens"]))
        if not chosen:
            return False
        cap = int(discuss["summary_tokens"])
        system = SUMMARY_SYSTEM.replace("{limit}", str(max(60, int(cap * WORDS_PER_TOKEN))))
        user = f"<notes_so_far>\n{discussion['summary'] or '(none yet)'}\n</notes_so_far>\n\n<next_stretch>\n{transcript(chosen)}\n</next_stretch>"
        try:
            meter.for_task(TASK, len(chosen))
            data = meter.complete_json(model=config.model_for("discuss_summary"), system=system, user=user, schema_name="discussion_summary",
                                       schema=SUMMARY_SCHEMA, max_tokens=cap + 600, reasoning_effort="low")
        except LLMError as exc:
            log.info("summary not updated: %s", exc)
            return False
        finally:
            meter.flush(conn)
        text = data.get("summary") if isinstance(data, dict) else None
        if not isinstance(text, str) or len(text.strip()) < MIN_SUMMARY_CHARS:
            return False
        store.set_summary(conn, discussion_id, clip(" ".join(text.split()) if "\n" not in text else text.strip(), cap), chosen[-1]["id"])
        return True
    finally:
        with _guard:
            _running.discard(discussion_id)
