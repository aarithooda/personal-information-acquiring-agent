"""Discussions in the database: create, read, rename, archive, delete, messages and the search index.

Plain SQL, `now` passed in, functions commit their own work. Nothing here writes `items.read_at` or `opened_at`.
The one write that touches the feed is the single `discuss` interest signal recorded when a discussion is created
(SPEC F32); it is deliberately NOT undone when the discussion is deleted.
"""

import json
import sqlite3
from datetime import datetime

from pia.discuss.anchor import Anchor
from pia.intel import learn
from pia.normalize import canonicalize_url
from pia.store.db import get_setting, iso
from pia.store.queries import fts_query

TITLE_MAX = 200
MESSAGE_MAX = 8000
STATUSES = ("active", "archived")
LIST_STATUSES = ("active", "archived", "all")


# ---------- shapes ----------


def _summary(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    anchor = json.loads(row["anchor"])
    return {
        "id": row["id"], "title": row["title"], "origin": row["origin"], "item_id": row["item_id"],
        "anchor": {"title": anchor.get("title", ""), "kind": anchor.get("kind", "article"), "source": anchor.get("source", "")},
        "status": row["status"], "message_count": row["message_count"], "last_message_at": row["last_message_at"], "created_at": row["created_at"],
        "has_record": conn.execute("SELECT 1 FROM learning_records WHERE discussion_id = ?", (row["id"],)).fetchone() is not None,
    }


def message_shape(row: sqlite3.Row, cited: list[int] | None = None) -> dict:
    retrieval = json.loads(row["retrieval"] or "{}")
    return {
        "id": row["id"], "role": row["role"], "content": row["content"], "input_mode": row["input_mode"], "status": row["status"],
        "cited": cited or [], "searched": retrieval.get("searched"), "verification": _verification_shape(retrieval.get("verification")),
        "error": row["error"], "created_at": row["created_at"],
    }


def _verification_shape(record: object) -> dict | None:
    """What the page needs of the citation check: whether it ran to the end, which markers are only partly supported and which were
    not checked ([marker number, source number] pairs, see verify.py), and how many citations it removed. None for a reply that was not checked at all."""
    if not isinstance(record, dict) or not record:
        return None
    return {"checked": record.get("checked") is True, "partial": record.get("partial_markers") or [], "unchecked": record.get("unchecked_markers") or [],
            "removed": len(record.get("removed") or [])}


def visible_messages(conn: sqlite3.Connection, discussion_id: int) -> list[sqlite3.Row]:
    """The conversation as the owner sees it: a failed reply is kept for the record but hidden once a later reply
    (from Try again, or after the owner moved on) has succeeded."""
    rows = conn.execute("SELECT * FROM discussion_messages WHERE discussion_id = ? ORDER BY id", (discussion_id,)).fetchall()
    last_good = max((row["id"] for row in rows if row["role"] == "assistant" and row["status"] != "failed"), default=0)
    return [row for row in rows if not (row["role"] == "assistant" and row["status"] == "failed" and row["id"] < last_good)]


def summary_of(conn: sqlite3.Connection, discussion_id: int) -> dict | None:
    row = get(conn, discussion_id)
    return _summary(conn, row) if row else None


def detail_of(conn: sqlite3.Connection, discussion_id: int) -> dict | None:
    row = get(conn, discussion_id)
    if row is None:
        return None
    anchor = Anchor.for_discussion(conn, row)
    cited = citations_by_message(conn, discussion_id)
    shape = _summary(conn, row)
    shape["anchor"] = {**row_anchor(row), "item_available": row["item_id"] is not None}
    shape.update(
        speak=None if row["speak"] is None else bool(row["speak"]),
        messages=[message_shape(message, cited.get(message["id"])) for message in visible_messages(conn, discussion_id)],
        sources=source_shapes(conn, discussion_id), record=record_shape(conn, discussion_id), can_speak=False,
        suggested=anchor.suggested_questions() if row["message_count"] == 0 else [],
    )
    return shape


def row_anchor(row: sqlite3.Row) -> dict:
    return json.loads(row["anchor"])


# ---------- create, read ----------


def get(conn: sqlite3.Connection, discussion_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM discussions WHERE id = ?", (discussion_id,)).fetchone()


def list_for_item(conn: sqlite3.Connection, item_id: int) -> list[dict]:
    rows = conn.execute("SELECT * FROM discussions WHERE item_id = ? AND status = 'active' ORDER BY last_message_at DESC, id DESC", (item_id,)).fetchall()
    return [_summary(conn, row) for row in rows]


def search(conn: sqlite3.Connection, *, q: str = "", status: str = "active", limit: int = 30, offset: int = 0) -> dict:
    """The Library's list of discussions, newest activity first. With `q`, the discussions whose title or messages match
    every word (the last as a prefix), best match first. `q` is turned into a safe FTS5 query, so what a person types
    can never be read as query syntax; text with no usable word matches nothing. `status` is active, archived or all."""
    if status not in LIST_STATUSES:
        raise ValueError("status must be active, archived or all")
    limit, offset = max(1, min(int(limit), 100)), max(0, int(offset))
    where, params, joins, order = [], [], "", "d.last_message_at DESC, d.id DESC"
    if status != "all":
        where.append("d.status = ?")
        params.append(status)
    if q.strip():
        match = fts_query(q)
        if not match:
            return {"discussions": [], "total": 0}
        joins = "JOIN discussions_fts ON discussions_fts.rowid = d.id"
        where.append("discussions_fts MATCH ?")
        params.append(match)
        order = "bm25(discussions_fts, 8.0, 1.0), d.last_message_at DESC, d.id DESC"
    sql = f"FROM discussions d {joins} {'WHERE ' + ' AND '.join(where) if where else ''}"
    total = conn.execute(f"SELECT COUNT(*) {sql}", params).fetchone()[0]
    rows = conn.execute(f"SELECT d.* {sql} ORDER BY {order} LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
    return {"discussions": [_summary(conn, row) for row in rows], "total": total}


def create(conn: sqlite3.Connection, anchor: Anchor, now: datetime, *, origin: str = "item", origin_ref: str = "") -> int:
    """Start a discussion from an anchor. There is no way to make one without an anchor (SPEC F4).

    Records the one `discuss` interest signal for the anchor item's topics (a save is worth the same), once per
    discussion, then refreshes relevance, exactly as other feedback does. Does not touch the item's read state."""
    if not anchor.title.strip():
        raise ValueError("a discussion needs an anchor with a title")
    stamp = iso(now)
    discussion_id = conn.execute(
        """INSERT INTO discussions (title, title_source, origin, item_id, origin_ref, anchor, created_at, last_message_at)
           VALUES (?, 'anchor', ?, ?, ?, ?, ?, ?)""",
        (anchor.title.strip()[:TITLE_MAX], origin, anchor.item_id, origin_ref, json.dumps(anchor.snapshot(), ensure_ascii=False), stamp, stamp),
    ).lastrowid
    conn.execute("INSERT INTO discussions_fts (rowid, title, body) VALUES (?, ?, '')", (discussion_id, anchor.title.strip()[:TITLE_MAX]))
    if anchor.item_id is not None:
        learn.record_signal(conn, anchor.item_id, "discuss", now, ref=f"discussion:{discussion_id}")
    conn.commit()
    if anchor.item_id is not None:
        learn.apply_profile_change(conn, now)
    return discussion_id


def rename(conn: sqlite3.Connection, discussion_id: int, title: str) -> bool:
    title = " ".join(title.split())[:TITLE_MAX]
    if not title:
        raise ValueError("a title cannot be empty")
    changed = conn.execute("UPDATE discussions SET title = ?, title_source = 'owner' WHERE id = ?", (title, discussion_id)).rowcount
    _reindex(conn, discussion_id)
    conn.commit()
    return bool(changed)


def set_model_title(conn: sqlite3.Connection, discussion_id: int, title: str) -> bool:
    """The model's title, only while the title is still the one taken from the article. One conditional UPDATE, so a
    rename by the owner that lands first is never overwritten. Returns whether the title changed."""
    title = " ".join(title.split())[:TITLE_MAX]
    if not title:
        return False
    changed = conn.execute("UPDATE discussions SET title = ?, title_source = 'model' WHERE id = ? AND title_source = 'anchor'", (title, discussion_id)).rowcount
    if changed:
        _reindex(conn, discussion_id)
    conn.commit()
    return bool(changed)


def set_summary(conn: sqlite3.Connection, discussion_id: int, summary: str, upto: int) -> None:
    """Store the rolling summary and how far it reaches. It only ever moves forward."""
    conn.execute("UPDATE discussions SET summary = ?, summary_upto = ? WHERE id = ? AND summary_upto <= ?", (summary, upto, discussion_id, upto))
    conn.commit()


def set_status(conn: sqlite3.Connection, discussion_id: int, status: str) -> bool:
    if status not in STATUSES:
        raise ValueError("status must be active or archived")
    changed = conn.execute("UPDATE discussions SET status = ? WHERE id = ?", (status, discussion_id)).rowcount
    conn.commit()
    return bool(changed)


def set_speak(conn: sqlite3.Connection, discussion_id: int, speak: bool | None) -> bool:
    changed = conn.execute("UPDATE discussions SET speak = ? WHERE id = ?", (None if speak is None else int(speak), discussion_id)).rowcount
    conn.commit()
    return bool(changed)


# ---------- messages ----------


def add_message(conn: sqlite3.Connection, discussion_id: int, role: str, content: str, now: datetime, *, input_mode: str = "text", status: str = "complete",
                error: str | None = None, model: str = "", prompt_version: str = "", retrieval: dict | None = None) -> int:
    """Save one message, keep the discussion's count, last activity and search index current."""
    message_id = conn.execute(
        """INSERT INTO discussion_messages (discussion_id, role, content, input_mode, status, retrieval, error, model, prompt_version, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (discussion_id, role, content, input_mode, status, json.dumps(retrieval or {}), error, model, prompt_version, iso(now)),
    ).lastrowid
    conn.execute("UPDATE discussions SET last_message_at = ? WHERE id = ?", (iso(now), discussion_id))
    recount(conn, discussion_id)
    _reindex(conn, discussion_id)
    conn.commit()
    return message_id


def recount(conn: sqlite3.Connection, discussion_id: int) -> None:
    conn.execute("UPDATE discussions SET message_count = ? WHERE id = ?", (len(visible_messages(conn, discussion_id)), discussion_id))


def _reindex(conn: sqlite3.Connection, discussion_id: int) -> None:
    """Rebuild the search row: the title plus every message that has text. Maintained here rather than by
    triggers because one row aggregates many."""
    row = conn.execute("SELECT title FROM discussions WHERE id = ?", (discussion_id,)).fetchone()
    if row is None:
        return
    body = "\n".join(m["content"] for m in conn.execute("SELECT content FROM discussion_messages WHERE discussion_id = ? ORDER BY id", (discussion_id,)) if m["content"])
    conn.execute("DELETE FROM discussions_fts WHERE rowid = ?", (discussion_id,))
    conn.execute("INSERT INTO discussions_fts (rowid, title, body) VALUES (?, ?, ?)", (discussion_id, row["title"], body))


def messages(conn: sqlite3.Connection, discussion_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM discussion_messages WHERE discussion_id = ? ORDER BY id", (discussion_id,)).fetchall()


def last_message(conn: sqlite3.Connection, discussion_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM discussion_messages WHERE discussion_id = ? ORDER BY id DESC LIMIT 1", (discussion_id,)).fetchone()


def retryable_owner_message(conn: sqlite3.Connection, discussion_id: int) -> sqlite3.Row | None:
    """The owner message Try again would answer: the discussion's last message is that owner message (no reply was
    saved) or a failed reply to it. A reply that finished or was stopped on purpose is not retried."""
    last = last_message(conn, discussion_id)
    if last is None:
        return None
    if last["role"] == "owner":
        return last
    if last["status"] == "failed":
        return conn.execute("SELECT * FROM discussion_messages WHERE discussion_id = ? AND role = 'owner' AND id < ? ORDER BY id DESC LIMIT 1",
                            (discussion_id, last["id"])).fetchone()
    return None


# ---------- sources and citations ----------

SOURCE_KINDS = ("library", "arxiv", "openalex", "semantic_scholar", "wikipedia", "web")


def sources(conn: sqlite3.Connection, discussion_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM discussion_sources WHERE discussion_id = ? ORDER BY ordinal", (discussion_id,)).fetchall()


def source_shape(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "ordinal": row["ordinal"], "kind": row["kind"], "item_id": row["item_id"], "url": row["url"], "title": row["title"],
            "authors": row["authors"], "venue": row["venue"], "published": row["published"], "opened": row["opened_at"] is not None}


def source_shapes(conn: sqlite3.Connection, discussion_id: int) -> list[dict]:
    return [source_shape(row) for row in sources(conn, discussion_id)]


def add_sources(conn: sqlite3.Connection, discussion_id: int, candidates: list, first_message_id: int | None, now: datetime) -> list[sqlite3.Row]:
    """Number and store new sources, in the order given. Ordinals only ever grow within a discussion, so a `[3]` written
    in an old reply keeps meaning the same source. A source whose canonical URL is already in the discussion is skipped.
    Returns the rows that were added."""
    added: list[sqlite3.Row] = []
    for candidate in candidates:
        if candidate.kind not in SOURCE_KINDS or not candidate.title.strip():
            continue
        try:
            url = canonicalize_url(candidate.url)
        except ValueError:
            continue
        ordinal = (conn.execute("SELECT COALESCE(MAX(ordinal), 0) FROM discussion_sources WHERE discussion_id = ?", (discussion_id,)).fetchone()[0]) + 1
        cursor = conn.execute(
            """INSERT OR IGNORE INTO discussion_sources
                 (discussion_id, ordinal, kind, item_id, url, title, authors, venue, published, excerpt, first_message_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (discussion_id, ordinal, candidate.kind, candidate.item_id, url, candidate.title.strip()[:300], candidate.authors[:200], candidate.venue[:160],
             candidate.published[:10], candidate.excerpt[:2000], first_message_id, iso(now)))
        if cursor.rowcount:
            added.append(conn.execute("SELECT * FROM discussion_sources WHERE id = ?", (cursor.lastrowid,)).fetchone())
    conn.commit()
    return added


def provided_ordinals(conn: sqlite3.Connection, discussion_id: int) -> set[int]:
    """Sources whose text the model has been shown in an earlier turn of this discussion (recorded in each reply's
    `retrieval.provided`). Only these may be cited later without being shown again."""
    seen: set[int] = set()
    for row in conn.execute("SELECT retrieval FROM discussion_messages WHERE discussion_id = ? AND role = 'assistant'", (discussion_id,)):
        try:
            seen.update(int(number) for number in json.loads(row["retrieval"] or "{}").get("provided", []))
        except (ValueError, TypeError):
            continue
    return seen


def record_citations(conn: sqlite3.Connection, discussion_id: int, message_id: int, ordinals: list[int]) -> None:
    for ordinal in ordinals:
        conn.execute("INSERT OR IGNORE INTO message_citations (message_id, source_id) SELECT ?, id FROM discussion_sources WHERE discussion_id = ? AND ordinal = ?",
                     (message_id, discussion_id, ordinal))
    conn.commit()


def citations_by_message(conn: sqlite3.Connection, discussion_id: int) -> dict[int, list[int]]:
    cited: dict[int, list[int]] = {}
    for row in conn.execute(
        """SELECT c.message_id, s.ordinal FROM message_citations c JOIN discussion_sources s ON s.id = c.source_id
           WHERE s.discussion_id = ? ORDER BY c.message_id, s.ordinal""", (discussion_id,)):
        cited.setdefault(row["message_id"], []).append(row["ordinal"])
    return cited


def cited_ordinals(conn: sqlite3.Connection, message_id: int) -> list[int]:
    return [row[0] for row in conn.execute(
        "SELECT s.ordinal FROM message_citations c JOIN discussion_sources s ON s.id = c.source_id WHERE c.message_id = ? ORDER BY s.ordinal", (message_id,))]


def mark_source_opened(conn: sqlite3.Connection, discussion_id: int, source_id: int, now: datetime) -> bool:
    """The owner opened a source from the margin. Keeps the first time; says whether the source belongs to the discussion."""
    row = conn.execute("SELECT id FROM discussion_sources WHERE id = ? AND discussion_id = ?", (source_id, discussion_id)).fetchone()
    if row is None:
        return False
    conn.execute("UPDATE discussion_sources SET opened_at = COALESCE(opened_at, ?) WHERE id = ?", (iso(now), source_id))
    conn.commit()
    return True


# ---------- the learning record (SPEC 5.9) ----------

RECORD_FIELDS = ("title", "key_concepts", "explanations", "conclusions", "open_questions", "related_topics", "next_steps")


def has_messages_after(conn: sqlite3.Connection, discussion_id: int, message_id: int) -> bool:
    """Whether the conversation has a message the owner can see after `message_id` (a failed reply does not count)."""
    return conn.execute("SELECT 1 FROM discussion_messages WHERE discussion_id = ? AND id > ? AND status != 'failed' AND content != '' LIMIT 1",
                        (discussion_id, message_id)).fetchone() is not None


def record_shape(conn: sqlite3.Connection, discussion_id: int) -> dict | None:
    """The stored record with `stale: true` when the conversation has moved on since it was written; None when there is none."""
    row = conn.execute("SELECT * FROM learning_records WHERE discussion_id = ?", (discussion_id,)).fetchone()
    if row is None:
        return None
    try:
        content = json.loads(row["content"])
    except ValueError:
        content = {}
    shape = {key: content.get(key, "" if key == "title" else []) for key in RECORD_FIELDS}
    shape.update(created_at=row["created_at"], upto_message=row["upto_message"], model=row["model"], version=row["version"],
                 stale=has_messages_after(conn, discussion_id, row["upto_message"]))
    return shape


def save_record(conn: sqlite3.Connection, discussion_id: int, content: dict, upto_message: int, model: str, version: str, now: datetime) -> None:
    """One record per discussion: a new one replaces the old. Touches nothing else (not the conversation, not the learning evidence)."""
    conn.execute("INSERT OR REPLACE INTO learning_records (discussion_id, content, upto_message, model, version, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                 (discussion_id, json.dumps(content, ensure_ascii=False), upto_message, model, version, iso(now)))
    conn.commit()


def delete_record(conn: sqlite3.Connection, discussion_id: int) -> bool:
    deleted = conn.execute("DELETE FROM learning_records WHERE discussion_id = ?", (discussion_id,)).rowcount
    conn.commit()
    return bool(deleted)


# ---------- learning evidence tied to a discussion ----------


def learning_paused(conn: sqlite3.Connection) -> bool:
    return bool(get_setting(conn, "learning_paused", False))


def record_discussed(conn: sqlite3.Connection, discussion_id: int, item_id: int | None, now: datetime) -> bool:
    """The item-level `discussed` fact (SPEC F27): one row per discussion, written when the first owner message is
    saved, never by creating an empty discussion, and never a `read` row. Does nothing while learning is paused."""
    if item_id is None or learning_paused(conn):
        return False
    if conn.execute("SELECT 1 FROM learning_item_events WHERE kind = 'discussed' AND discussion_id = ?", (discussion_id,)).fetchone():
        return False
    conn.execute("INSERT INTO learning_item_events (item_id, kind, discussion_id, created_at) VALUES (?, 'discussed', ?, ?)", (item_id, discussion_id, iso(now)))
    conn.commit()
    return True


def deletion_impact(conn: sqlite3.Connection, discussion_id: int) -> dict | None:
    """What deleting this discussion would remove, counted from the same rows the cascade removes (evidence the
    owner already removed is not counted: they no longer see it)."""
    if get(conn, discussion_id) is None:
        return None
    distinct = lambda kind: conn.execute(  # noqa: E731
        "SELECT COUNT(DISTINCT concept_id) FROM concept_events WHERE discussion_id = ? AND kind = ? AND removed_at IS NULL", (discussion_id, kind)).fetchone()[0]
    return {
        "messages": len(visible_messages(conn, discussion_id)),
        "sources": conn.execute("SELECT COUNT(*) FROM discussion_sources WHERE discussion_id = ?", (discussion_id,)).fetchone()[0],
        "has_record": conn.execute("SELECT 1 FROM learning_records WHERE discussion_id = ?", (discussion_id,)).fetchone() is not None,
        "understood": distinct("understood"), "discussed": distinct("discussed"), "asked": distinct("asked"), "misconceptions": distinct("misconception"),
        # concepts discussed OR asked about, each counted once (the dialog's line; `discussed` + `asked` could count one concept twice)
        "explored": conn.execute("SELECT COUNT(DISTINCT concept_id) FROM concept_events WHERE discussion_id = ? AND kind IN ('discussed', 'asked') AND removed_at IS NULL",
                                 (discussion_id,)).fetchone()[0],
        "connections": conn.execute("SELECT COUNT(*) FROM concept_events WHERE discussion_id = ? AND kind = 'connected' AND removed_at IS NULL", (discussion_id,)).fetchone()[0],
        "items_discussed": [
            {"id": row["id"], "title": row["title"]} for row in conn.execute(
                """SELECT DISTINCT i.id, i.title FROM learning_item_events e JOIN items i ON i.id = e.item_id
                   WHERE e.discussion_id = ? AND e.kind = 'discussed' AND e.removed_at IS NULL""", (discussion_id,))],
    }


def delete_discussion(conn: sqlite3.Connection, discussion_id: int) -> bool:
    """Delete the discussion and the learning evidence derived from it (SPEC F6a). The foreign keys remove its
    messages, sources, citations, record, concept events and item `discussed` events. Concepts left with nothing
    behind them are removed too, unless the owner corrected or hid them (that is the owner's own decision, not
    derived from the discussion) or another concept's connection points at them. Evidence from elsewhere stays:
    reader-time `read` events, `encountered`, other discussions. The `discuss` feed signal also stays (SPEC 6.7)."""
    if get(conn, discussion_id) is None:
        return False
    touched = [row[0] for row in conn.execute("SELECT DISTINCT concept_id FROM concept_events WHERE discussion_id = ?", (discussion_id,))]
    conn.execute("DELETE FROM discussions_fts WHERE rowid = ?", (discussion_id,))
    conn.execute("DELETE FROM discussions WHERE id = ?", (discussion_id,))
    for concept_id in touched:
        conn.execute(
            """DELETE FROM concepts WHERE id = ? AND override IS NULL AND hidden = 0
                 AND NOT EXISTS (SELECT 1 FROM concept_events WHERE concept_id = concepts.id)
                 AND NOT EXISTS (SELECT 1 FROM concept_events WHERE other_concept = concepts.id)""", (concept_id,))
    conn.commit()
    return True
