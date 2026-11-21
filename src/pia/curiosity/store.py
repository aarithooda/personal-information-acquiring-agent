"""All Curiosity SQL, in one place. Callers pass `now` (UTC datetime) and own the transaction unless a function says
it commits. Rows come back as plain dicts with JSON columns already decoded.

Nothing here touches a table that does not start with `cur_`, except reading `items` / `items_fts` for library
links and `settings` for the owner's Curiosity settings.
"""

import json
import sqlite3
from datetime import datetime, timedelta

from pia.store.db import get_setting, iso, set_setting

CONCEPT_STATUSES = ("candidate", "screened", "rejected", "writing", "ready", "failed", "quarantined", "used")
STALE_WRITING = timedelta(minutes=30)
MAX_ATTEMPTS = 2

# Curiosity is OFF until the owner switches it on: no network and no model spend happen before that (the plan's gate G4).
SETTING_DEFAULTS = {"exploration": "balanced", "sets_per_day": 3, "start_level": 3, "enabled": False}


def _row(row: sqlite3.Row | None, *json_columns: str) -> dict | None:
    if row is None:
        return None
    data = dict(row)
    for column in json_columns:
        if column in data and isinstance(data[column], str):
            data[column] = json.loads(data[column])
    return data


# ---------- settings ----------


def get_settings(conn: sqlite3.Connection) -> dict:
    return {key: get_setting(conn, f"curiosity.{key}", default) for key, default in SETTING_DEFAULTS.items()}


def put_setting(conn: sqlite3.Connection, key: str, value) -> None:
    if key not in SETTING_DEFAULTS:
        raise ValueError(f"unknown Curiosity setting {key!r}")
    set_setting(conn, f"curiosity.{key}", value)


# ---------- concepts ----------


def upsert_concept(conn: sqlite3.Connection, *, key: str, title: str, field: str, origin: str, now: datetime, pageid: int | None = None,
                   origin_ref: str = "", quality: dict | None = None) -> tuple[int, bool]:
    """Add a candidate concept. The unique `key` (Wikidata ID, or the page id) is the concept's identity, so a
    concept that exists in any state is never added again. Returns (id, created)."""
    existing = conn.execute("SELECT id FROM cur_concepts WHERE key = ?", (key,)).fetchone()
    if existing:
        return existing["id"], False
    cursor = conn.execute(
        """INSERT INTO cur_concepts (key, title, pageid, field, origin, origin_ref, quality, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (key, title, pageid, field, origin, origin_ref, json.dumps(quality or {}), iso(now), iso(now)),
    )
    return cursor.lastrowid, True


def get_concept(conn: sqlite3.Connection, concept_id: int) -> dict | None:
    return _row(conn.execute("SELECT * FROM cur_concepts WHERE id = ?", (concept_id,)).fetchone(), "quality", "screen")


def concept_by_key(conn: sqlite3.Connection, key: str) -> dict | None:
    return _row(conn.execute("SELECT * FROM cur_concepts WHERE key = ?", (key,)).fetchone(), "quality", "screen")


def concept_by_title(conn: sqlite3.Connection, title: str) -> dict | None:
    return _row(conn.execute("SELECT * FROM cur_concepts WHERE title = ? COLLATE NOCASE", (title,)).fetchone(), "quality", "screen")


def concepts(conn: sqlite3.Connection, status: str, *, field: str | None = None, limit: int = 100, order: str = "score DESC, id") -> list[dict]:
    if status not in CONCEPT_STATUSES:
        raise ValueError(f"unknown concept status {status!r}")
    allowed_orders = {"score DESC, id", "id", "updated_at"}
    if order not in allowed_orders:
        raise ValueError("unsupported ordering")
    sql = f"SELECT * FROM cur_concepts WHERE status = ?{' AND field = ?' if field else ''} ORDER BY {order} LIMIT ?"
    params = [status, *([field] if field else []), limit]
    return [_row(row, "quality", "screen") for row in conn.execute(sql, params)]


def set_concept_status(conn: sqlite3.Connection, concept_id: int, status: str, now: datetime, *, reason: str = "", attempt: bool = False) -> None:
    if status not in CONCEPT_STATUSES:
        raise ValueError(f"unknown concept status {status!r}")
    conn.execute(
        "UPDATE cur_concepts SET status = ?, reason = ?, attempts = attempts + ?, updated_at = ? WHERE id = ?",
        (status, reason[:300], 1 if attempt else 0, iso(now), concept_id),
    )


def save_screen(conn: sqlite3.Connection, concept_id: int, screen: dict, score: float, passed: bool, now: datetime, reason: str = "") -> None:
    conn.execute(
        "UPDATE cur_concepts SET screen = ?, score = ?, status = ?, reason = ?, updated_at = ? WHERE id = ?",
        (json.dumps(screen), score, "screened" if passed else "rejected", reason[:300], iso(now), concept_id),
    )


def update_concept_field(conn: sqlite3.Connection, concept_id: int, field: str, now: datetime) -> None:
    conn.execute("UPDATE cur_concepts SET field = ?, updated_at = ? WHERE id = ?", (field, iso(now), concept_id))


def recover_stuck(conn: sqlite3.Connection, now: datetime) -> int:
    """A concept left in `writing` for more than 30 minutes was interrupted (a crash, a closed laptop): put it back."""
    return conn.execute(
        "UPDATE cur_concepts SET status = 'screened', updated_at = ? WHERE status = 'writing' AND updated_at < ?",
        (iso(now), iso(now - STALE_WRITING)),
    ).rowcount


def concept_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {status: 0 for status in CONCEPT_STATUSES}
    for row in conn.execute("SELECT status, COUNT(*) AS n FROM cur_concepts GROUP BY status"):
        counts[row["status"]] = row["n"]
    return counts


# ---------- texts (the grounding cache) ----------


def put_text(conn: sqlite3.Connection, url: str, now: datetime, *, ok: bool, text: str | None = None, citations: list | None = None,
             links: list | None = None, revision: str | None = None, error: str | None = None) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO cur_texts (canonical_url, fetched_at, ok, text, citations, links, revision, error)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (url, iso(now), int(ok), text, json.dumps(citations or []), json.dumps(links or []), revision, error),
    )


def get_text(conn: sqlite3.Connection, url: str) -> dict | None:
    return _row(conn.execute("SELECT * FROM cur_texts WHERE canonical_url = ?", (url,)).fetchone(), "citations", "links")


# ---------- discoveries ----------


def create_discovery(conn: sqlite3.Connection, concept_id: int, data: dict, sources: list[dict], now: datetime) -> int:
    """Store a verified discovery with its sources and mark its concept `ready`. One transaction (the caller commits)."""
    cursor = conn.execute(
        """INSERT INTO cur_discoveries (concept_id, title, hook, central_idea, body, field, fields, angle, themes, level, minutes,
                                        related, image, verify, model, version, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (concept_id, data["title"], data["hook"], data["central_idea"], json.dumps(data["body"]), data["field"],
         json.dumps(data.get("fields", [])), data["angle"], json.dumps(data.get("themes", [])), data["level"], data["minutes"],
         json.dumps(data.get("related", [])), json.dumps(data["image"]) if data.get("image") else None, json.dumps(data.get("verify", {})),
         data["model"], data["version"], iso(now)),
    )
    discovery_id = cursor.lastrowid
    for source in sources:
        conn.execute(
            """INSERT INTO cur_sources (discovery_id, ref, role, kind, title, url, publisher, year, doi, isbn, licence, item_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (discovery_id, source["ref"], source["role"], source["kind"], source["title"], source.get("url"), source.get("publisher", ""),
             source.get("year", ""), source.get("doi"), source.get("isbn"), source.get("licence", ""), source.get("item_id")),
        )
    set_concept_status(conn, concept_id, "ready", now)
    return discovery_id


_DISCOVERY_JSON = ("body", "fields", "themes", "related", "image", "verify")


def get_discovery(conn: sqlite3.Connection, discovery_id: int) -> dict | None:
    return _row(conn.execute("SELECT * FROM cur_discoveries WHERE id = ?", (discovery_id,)).fetchone(), *_DISCOVERY_JSON)


def discovery_for_concept(conn: sqlite3.Connection, concept_id: int) -> dict | None:
    return _row(conn.execute("SELECT * FROM cur_discoveries WHERE concept_id = ?", (concept_id,)).fetchone(), *_DISCOVERY_JSON)


def discovery_sources(conn: sqlite3.Connection, discovery_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT * FROM cur_sources WHERE discovery_id = ? ORDER BY id", (discovery_id,))]


def ready_discoveries(conn: sqlite3.Connection) -> list[dict]:
    """The pool a set is composed from: ready, never shown. Joined with the concept for its quality score."""
    rows = conn.execute(
        """SELECT d.*, c.score AS score, c.key AS concept_key, c.quality AS concept_quality, c.origin AS concept_origin, c.origin_ref AS concept_origin_ref
           FROM cur_discoveries d JOIN cur_concepts c ON c.id = d.concept_id WHERE d.status = 'ready' ORDER BY d.id""").fetchall()
    return [_row(row, *_DISCOVERY_JSON, "concept_quality") for row in rows]


def pool_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = concept_counts(conn)
    return {"ready": conn.execute("SELECT COUNT(*) FROM cur_discoveries WHERE status = 'ready'").fetchone()[0],
            "screened": counts["screened"], "writing": counts["writing"], "candidates": counts["candidate"],
            "failed": counts["failed"], "quarantined": counts["quarantined"], "rejected": counts["rejected"]}


def mark_opened(conn: sqlite3.Connection, discovery_id: int, now: datetime) -> bool:
    """True the first time a discovery is opened."""
    return bool(conn.execute("UPDATE cur_discoveries SET opened_at = ? WHERE id = ? AND opened_at IS NULL", (iso(now), discovery_id)).rowcount)


def set_saved(conn: sqlite3.Connection, discovery_id: int, saved: bool, now: datetime) -> None:
    conn.execute("UPDATE cur_discoveries SET saved_at = ? WHERE id = ?", (iso(now) if saved else None, discovery_id))


def withdraw(conn: sqlite3.Connection, discovery_id: int, reason: str) -> None:
    conn.execute("UPDATE cur_discoveries SET status = 'withdrawn', withdrawn_reason = ? WHERE id = ?", (reason[:300], discovery_id))


def saved_discoveries(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    return [_row(row, *_DISCOVERY_JSON) for row in conn.execute(
        "SELECT * FROM cur_discoveries WHERE saved_at IS NOT NULL ORDER BY saved_at DESC LIMIT ?", (limit,))]


def opened_discoveries(conn: sqlite3.Connection, limit: int = 100) -> list[dict]:
    return [_row(row, *_DISCOVERY_JSON) for row in conn.execute(
        "SELECT * FROM cur_discoveries WHERE opened_at IS NOT NULL AND status != 'withdrawn' ORDER BY opened_at DESC LIMIT ?", (limit,))]


def search_discoveries(conn: sqlite3.Connection, match: str, limit: int = 8) -> list[dict]:
    """Full-text search over title, hook, central idea and themes. `match` is an FTS5 expression the caller has made safe."""
    rows = conn.execute(
        """SELECT d.id, d.title, d.hook, d.field FROM cur_fts JOIN cur_discoveries d ON d.id = cur_fts.rowid
           WHERE cur_fts MATCH ? AND d.status != 'withdrawn' ORDER BY bm25(cur_fts) LIMIT ?""", (match, limit)).fetchall()
    return [dict(row) for row in rows]


# ---------- sets ----------


def create_set(conn: sqlite3.Connection, exploration: str, plan: dict, partial: bool, items: list[dict], now: datetime) -> int:
    """Store a composed set. Its discoveries become `shown` (never eligible again) and their concepts `used`."""
    set_id = conn.execute("INSERT INTO cur_sets (created_at, exploration, plan, partial) VALUES (?, ?, ?, ?)",
                          (iso(now), exploration, json.dumps(plan), int(partial))).lastrowid
    for position, item in enumerate(items):
        conn.execute("INSERT INTO cur_set_items (set_id, discovery_id, position, dimension, why) VALUES (?, ?, ?, ?, ?)",
                     (set_id, item["discovery_id"], position, item["dimension"], item["why"]))
        conn.execute("UPDATE cur_discoveries SET status = 'shown', shown_at = COALESCE(shown_at, ?) WHERE id = ? AND status = 'ready'",
                     (iso(now), item["discovery_id"]))
        conn.execute("UPDATE cur_concepts SET status = 'used', updated_at = ? WHERE id = (SELECT concept_id FROM cur_discoveries WHERE id = ?)",
                     (iso(now), item["discovery_id"]))
    return set_id


def get_set(conn: sqlite3.Connection, set_id: int) -> dict | None:
    row = _row(conn.execute("SELECT * FROM cur_sets WHERE id = ?", (set_id,)).fetchone(), "plan")
    if row is None:
        return None
    row["items"] = [dict(item) for item in conn.execute(
        "SELECT discovery_id, position, dimension, why FROM cur_set_items WHERE set_id = ? ORDER BY position", (set_id,))]
    return row


def latest_set(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT id FROM cur_sets ORDER BY id DESC LIMIT 1").fetchone()
    return get_set(conn, row["id"]) if row else None


def sets_before(conn: sqlite3.Connection, before: int | None, limit: int = 10) -> list[dict]:
    ids = [row["id"] for row in conn.execute("SELECT id FROM cur_sets WHERE (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?", (before, before, limit))]
    return [get_set(conn, set_id) for set_id in ids]


def recent_sets(conn: sqlite3.Connection, count: int) -> list[dict]:
    return sets_before(conn, None, count)


def sets_created_since(conn: sqlite3.Connection, since: datetime) -> int:
    return conn.execute("SELECT COUNT(*) FROM cur_sets WHERE created_at >= ?", (iso(since),)).fetchone()[0]


# ---------- feedback, events, field preferences ----------


def set_feedback(conn: sqlite3.Connection, discovery_id: int, now: datetime, *, interest: str | None = None, difficulty: str | None = None,
                 clear_interest: bool = False, clear_difficulty: bool = False) -> dict | None:
    """Replace the current explicit judgement. A row with neither field set is deleted (that is what undo is). Each answer keeps its
    own timestamp, so answering one question never re-dates the other (the model decays evidence by age)."""
    existing = get_feedback(conn, discovery_id)
    current = dict(existing) if existing else {"interest": None, "difficulty": None, "updated_at": iso(now), "difficulty_at": None}
    if clear_interest:
        current["interest"] = None
    elif interest is not None and interest != current["interest"]:
        current["interest"], current["updated_at"] = interest, iso(now)
    if clear_difficulty:
        current["difficulty"], current["difficulty_at"] = None, None
    elif difficulty is not None and difficulty != current["difficulty"]:
        current["difficulty"], current["difficulty_at"] = difficulty, iso(now)
    if current["interest"] is None and current["difficulty"] is None:
        conn.execute("DELETE FROM cur_feedback WHERE discovery_id = ?", (discovery_id,))
        return None
    conn.execute(
        """INSERT INTO cur_feedback (discovery_id, interest, difficulty, updated_at, difficulty_at) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(discovery_id) DO UPDATE SET interest = excluded.interest, difficulty = excluded.difficulty, updated_at = excluded.updated_at,
                                                   difficulty_at = excluded.difficulty_at""",
        (discovery_id, current["interest"], current["difficulty"], current["updated_at"], current["difficulty_at"]),
    )
    return get_feedback(conn, discovery_id)


def get_feedback(conn: sqlite3.Connection, discovery_id: int) -> dict | None:
    return _row(conn.execute("SELECT * FROM cur_feedback WHERE discovery_id = ?", (discovery_id,)).fetchone())


def all_feedback(conn: sqlite3.Connection) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT * FROM cur_feedback")]


def clear_all_feedback(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM cur_feedback")


def add_event(conn: sqlite3.Connection, discovery_id: int | None, kind: str, now: datetime, *, value: float = 0.0, ref: str = "") -> int:
    return conn.execute("INSERT INTO cur_events (discovery_id, kind, value, ref, created_at) VALUES (?, ?, ?, ?, ?)",
                        (discovery_id, kind, value, ref[:200], iso(now))).lastrowid


def events_since(conn: sqlite3.Connection, since: datetime | None = None) -> list[dict]:
    if since is None:
        rows = conn.execute("SELECT * FROM cur_events ORDER BY id")
    else:
        rows = conn.execute("SELECT * FROM cur_events WHERE created_at >= ? ORDER BY id", (iso(since),))
    return [dict(row) for row in rows]


def events_for(conn: sqlite3.Connection, discovery_id: int, kind: str | None = None) -> list[dict]:
    if kind:
        rows = conn.execute("SELECT * FROM cur_events WHERE discovery_id = ? AND kind = ? ORDER BY id", (discovery_id, kind))
    else:
        rows = conn.execute("SELECT * FROM cur_events WHERE discovery_id = ? ORDER BY id", (discovery_id,))
    return [dict(row) for row in rows]


def clear_learning_events(conn: sqlite3.Connection) -> None:
    """Reset learning: drop behaviour evidence. Saves are kept by the saved_at column, which this does not touch."""
    conn.execute("DELETE FROM cur_events WHERE kind != 'report'")


def field_prefs(conn: sqlite3.Connection) -> dict[str, str]:
    return {row["field"]: row["preference"] for row in conn.execute("SELECT field, preference FROM cur_field_prefs")}


def set_field_pref(conn: sqlite3.Connection, field: str, preference: str | None, now: datetime) -> None:
    if preference is None:
        conn.execute("DELETE FROM cur_field_prefs WHERE field = ?", (field,))
        return
    conn.execute(
        """INSERT INTO cur_field_prefs (field, preference, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(field) DO UPDATE SET preference = excluded.preference, updated_at = excluded.updated_at""",
        (field, preference, iso(now)),
    )
