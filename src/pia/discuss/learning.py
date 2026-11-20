"""The learning context (SPEC 5.8): what PIA has noticed about what the owner has explored and understood.

Everything here is evidence the owner can read and correct (Interests > Learning), kept apart from the feed's interest signals:

* Item-level facts live in `learning_item_events`: `read` (the reader stayed open with text on screen for at least 45 seconds, at
  most one a day per item) and `discussed` (written by turn.py). **PIA's own item read state (`items.read_at`, `opened_at`) is never
  read as evidence and never written from here.** Nothing in this module touches `topics.affinity` either.
* Concept-level evidence lives in `concept_events`: `encountered` and `read` (deterministic, for concepts already linked to an item's
  topics), `resource_opened`, and, after a discussion has been idle, the model-extracted `discussed`, `asked`, `understood`,
  `misconception` and `connected`, each pointing at the message that is the evidence. `understood` and `asked` can only point at the
  owner's own messages: that is checked in code (`validate`), whatever the model says.
* A concept's level is derived (`derive`), never stored; the owner's override wins. Removed evidence and hidden concepts are
  never shown and never used again. While learning is paused nothing is written and no slice reaches a prompt.
"""

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from pia.discuss import privacy, store
from pia.discuss.prompts import LEARN_SCHEMA, LEARN_SYSTEM, LEARNER_FRAME
from pia.intel.usage import BUDGET_EXCLUDED_TASKS, CHARS_PER_TOKEN, Meter, ModelConfig, estimate_tokens, spent_today
from pia.llm.client import LLMBadOutput, LLMError
from pia.store.db import get_setting, iso, set_setting
from pia.store.seed import slugify

log = logging.getLogger(__name__)

TASK = "discuss_learn"
PAUSED_KEY = "learning_paused"
ATTEMPTS_KEY = "discuss_learn_attempts"

DWELL_MIN_SECONDS = 45          # reader time with text visible before an article counts as read
DWELL_MAX_SECONDS = 3600        # one reading is recorded as at most an hour
MAX_CONCEPTS = 12               # per extraction run
MAX_CONNECTIONS = 6
MAX_ATTEMPTS_PER_DAY = 3        # failed extraction attempts per discussion per day
EXISTING_SHOWN = 60             # known concept names offered to the model for reuse
NAME_WORDS = 6
NAME_CHARS = 60
NOTE_CHARS = 240
MESSAGE_CLIP_CHARS = 1500       # one message is shortened for the extractor; the conversation keeps all of it
SLICE_MAX = 8
EVIDENCE_SHOWN = 40             # evidence rows per concept in the API

PAIRED = ("understood", "asked")                       # kinds that must point at the owner's own message
EXTRACTED = ("discussed", "asked", "understood", "misconception")
RANK = {"encountered": 0, "read": 1, "discussed": 2, "asked": 2, "understood": 3}
LEVEL_WORDS = {"understood": "showed understanding", "discussed": "discussed", "asked": "asked about", "read": "read about", "encountered": "came across",
               "not_understood": "the student says they do not understand this yet", "noted": "noted"}
STATES = ("understood", "discussed", "asked", "corrected", "connections", "met")
_PERSONAL = re.compile(r"^(my|your|our|i|we|me|the student|the owner|student|owner|the user|user)\b", re.I)
_BAD_NAME = re.compile(r"[<>{}\[\]\\\n\r|`]")


# ---------- pause ----------


def paused(conn: sqlite3.Connection) -> bool:
    return bool(get_setting(conn, PAUSED_KEY, False))


def set_paused(conn: sqlite3.Connection, value: bool) -> bool:
    set_setting(conn, PAUSED_KEY, bool(value))
    conn.commit()
    return bool(value)


# ---------- deterministic evidence: opening and reading an article ----------


def _linked_concepts(conn: sqlite3.Connection, item_id: int) -> list[int]:
    """Concepts already tied to one of the item's topics (never hidden ones). No concept is ever created from an item alone."""
    return [row[0] for row in conn.execute(
        """SELECT DISTINCT c.id FROM concepts c JOIN item_topics it ON it.topic_id = c.topic_id
           WHERE it.item_id = ? AND c.hidden = 0 ORDER BY c.id""", (item_id,))]


def record_open(conn: sqlite3.Connection, item_id: int, now: datetime) -> int:
    """The reader opened an item: an `encountered` event for each existing concept linked to its topics, once per concept and item.
    Says nothing about reading, creates no concept, and leaves the item's read state alone. Returns how many events were written."""
    if paused(conn):
        return 0
    written = 0
    for concept_id in _linked_concepts(conn, item_id):
        if conn.execute("SELECT 1 FROM concept_events WHERE concept_id = ? AND kind = 'encountered' AND item_id = ?", (concept_id, item_id)).fetchone():
            continue  # also stands for evidence the owner removed: it is not written again
        conn.execute("INSERT INTO concept_events (concept_id, kind, item_id, note, created_at) VALUES (?, 'encountered', ?, 'Opened an article on this topic.', ?)",
                     (concept_id, item_id, iso(now)))
        written += 1
    conn.commit()
    return written


def has_readable_text(conn: sqlite3.Connection, item_id: int) -> bool:
    """Whether PIA holds text the owner could have been reading: a brief, the page text, or what the source supplied."""
    return conn.execute(
        """SELECT 1 FROM items WHERE id = ? AND (TRIM(COALESCE(content, '')) != '' OR TRIM(COALESCE(summary, '')) != ''
                 OR EXISTS (SELECT 1 FROM item_texts WHERE item_id = items.id AND ok = 1)
                 OR EXISTS (SELECT 1 FROM briefs WHERE item_id = items.id))""", (item_id,)).fetchone() is not None


def record_dwell(conn: sqlite3.Connection, item_id: int, seconds: float, now: datetime) -> bool:
    """The reader closed (or the page hid) after `seconds` of visible reading time (the browser leaves out time the tab was hidden).
    Writes one `read` row for the item, at most one per day, and a `read` event for each concept linked to the item's topics, only when
    the time reaches 45 seconds, text was there to read and learning is not paused. Never touches `items.read_at`, `opened_at`, the
    `events` table or topic affinity. Returns whether a row was written."""
    if paused(conn) or seconds < DWELL_MIN_SECONDS or not has_readable_text(conn, item_id):
        return False
    stamp = iso(now)
    if conn.execute("SELECT 1 FROM learning_item_events WHERE item_id = ? AND kind = 'read' AND substr(created_at, 1, 10) = ?", (item_id, stamp[:10])).fetchone():
        return False  # one reading a day per item (a reading the owner removed still counts as today's)
    held = int(min(seconds, DWELL_MAX_SECONDS))
    conn.execute("INSERT INTO learning_item_events (item_id, kind, seconds, created_at) VALUES (?, 'read', ?, ?)", (item_id, held, stamp))
    note = f"Read for {max(1, round(held / 60))} min."
    for concept_id in _linked_concepts(conn, item_id):
        conn.execute("INSERT INTO concept_events (concept_id, kind, item_id, note, created_at) VALUES (?, 'read', ?, ?, ?)", (concept_id, item_id, note, stamp))
    conn.commit()
    return True


# ---------- levels ----------


def derive(override: str | None, events: list[sqlite3.Row | dict]) -> dict:
    """The level shown for a concept, from its non-removed events and the owner's override. `level` is one of understood, discussed,
    asked, read, encountered, not_understood, or noted (only evidence that is not a level: a connection, a correction, an opened
    resource). `at` is when the evidence that decided it happened (None for an override: that is the owner's word, not an event).
    `corrected_at` is the latest misconception, shown separately."""
    best = None
    corrected = None
    for event in events:
        kind = event["kind"]
        if kind == "misconception" and (corrected is None or event["created_at"] > corrected):
            corrected = event["created_at"]
        if kind in RANK and (best is None or (RANK[kind], event["created_at"], event["id"]) > (RANK[best["kind"]], best["created_at"], best["id"])):
            best = event
    if override == "understood":
        return {"level": "understood", "at": None, "by_owner": True, "corrected_at": corrected}
    if override == "not_understood":
        return {"level": "not_understood", "at": None, "by_owner": True, "corrected_at": corrected}
    if best is None:
        return {"level": "noted" if events else None, "at": max((e["created_at"] for e in events), default=None), "by_owner": False, "corrected_at": corrected}
    return {"level": best["kind"], "at": best["created_at"], "by_owner": False, "corrected_at": corrected}


def _live_events(conn: sqlite3.Connection, concept_ids: list[int] | None = None) -> dict[int, list[sqlite3.Row]]:
    sql = ("""SELECT e.*, d.title AS discussion_title, i.title AS item_title, o.name AS other_name
              FROM concept_events e LEFT JOIN discussions d ON d.id = e.discussion_id LEFT JOIN items i ON i.id = e.item_id
              LEFT JOIN concepts o ON o.id = e.other_concept WHERE e.removed_at IS NULL""")
    params: list = []
    if concept_ids is not None:
        if not concept_ids:
            return {}
        sql += f" AND e.concept_id IN ({','.join('?' * len(concept_ids))})"
        params = list(concept_ids)
    grouped: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute(sql + " ORDER BY e.created_at DESC, e.id DESC", params):
        grouped.setdefault(row["concept_id"], []).append(row)
    return grouped


def _event_shape(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "kind": row["kind"], "note": row["note"], "created_at": row["created_at"], "discussion_id": row["discussion_id"],
            "discussion_title": row["discussion_title"], "message_id": row["message_id"], "item_id": row["item_id"], "item_title": row["item_title"],
            "other": row["other_name"]}


def concept_shape(row: sqlite3.Row, events: list[sqlite3.Row]) -> dict:
    kinds = sorted({event["kind"] for event in events})
    return {"id": row["id"], "name": row["name"], "slug": row["slug"], "topic_id": row["topic_id"], "override": row["override"], **derive(row["override"], events),
            "kinds": kinds, "events": [_event_shape(event) for event in events[:EVIDENCE_SHOWN]]}


def in_state(shape: dict, state: str) -> bool:
    kinds = shape["kinds"]
    return {"understood": shape["level"] == "understood", "discussed": "discussed" in kinds, "asked": "asked" in kinds, "corrected": "misconception" in kinds,
            "connections": "connected" in kinds, "met": shape["level"] in ("encountered", "read", "noted")}.get(state, True)


def overview(conn: sqlite3.Connection, *, state: str = "", q: str = "") -> dict:
    """Everything PIA believes, for Interests > Learning: the visible concepts (not hidden; with evidence or an override) with their
    derived level and evidence, group counts, and the articles read and discussed."""
    events = _live_events(conn)
    shapes = []
    for row in conn.execute("SELECT * FROM concepts WHERE hidden = 0 ORDER BY name COLLATE NOCASE"):
        found = events.get(row["id"], [])
        if not found and row["override"] is None:
            continue
        shapes.append(concept_shape(row, found))
    counts = {name: sum(1 for shape in shapes if in_state(shape, name)) for name in STATES}
    needle = " ".join(q.lower().split())
    shown = [shape for shape in shapes if (not state or in_state(shape, state)) and (not needle or needle in shape["name"].lower())]
    shown.sort(key=lambda shape: shape["events"][0]["created_at"] if shape["events"] else "", reverse=True)
    articles = {"read": [], "discussed": []}
    for row in conn.execute(
        """SELECT e.id, e.item_id, e.kind, e.seconds, e.discussion_id, e.created_at, i.title, d.title AS discussion_title
           FROM learning_item_events e JOIN items i ON i.id = e.item_id LEFT JOIN discussions d ON d.id = e.discussion_id
           WHERE e.removed_at IS NULL ORDER BY e.created_at DESC, e.id DESC"""):
        articles[row["kind"]].append({"id": row["id"], "item_id": row["item_id"], "title": row["title"], "seconds": row["seconds"], "discussion_id": row["discussion_id"],
                                      "discussion_title": row["discussion_title"], "created_at": row["created_at"]})
    return {"paused": paused(conn), "concepts": shown, "counts": counts,
            "articles": {**articles, "read_count": len({a["item_id"] for a in articles["read"]}), "discussed_count": len({a["item_id"] for a in articles["discussed"]})}}


def concept_detail(conn: sqlite3.Connection, concept_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM concepts WHERE id = ?", (concept_id,)).fetchone()
    if row is None or row["hidden"]:
        return None
    return concept_shape(row, _live_events(conn, [concept_id]).get(concept_id, []))


# ---------- the owner's corrections ----------


def set_override(conn: sqlite3.Connection, concept_id: int, override: str | None) -> bool:
    if override not in (None, "understood", "not_understood"):
        raise ValueError("override must be understood, not_understood or null")
    changed = conn.execute("UPDATE concepts SET override = ? WHERE id = ? AND hidden = 0", (override, concept_id)).rowcount
    conn.commit()
    return bool(changed)


def set_hidden(conn: sqlite3.Connection, concept_id: int, hidden: bool) -> bool:
    changed = conn.execute("UPDATE concepts SET hidden = ? WHERE id = ?", (int(hidden), concept_id)).rowcount
    conn.commit()
    return bool(changed)


def set_event_removed(conn: sqlite3.Connection, event_id: int, removed: bool, now: datetime) -> bool:
    changed = conn.execute("UPDATE concept_events SET removed_at = ? WHERE id = ?", (iso(now) if removed else None, event_id)).rowcount
    conn.commit()
    return bool(changed)


def set_item_event_removed(conn: sqlite3.Connection, event_id: int, removed: bool, now: datetime) -> bool:
    """Remove (or restore) an article's `read` or `discussed` fact. A removed reading also removes the `read` evidence it gave the
    concepts linked to the article (written together, with the same time)."""
    row = conn.execute("SELECT * FROM learning_item_events WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        return False
    stamp = iso(now) if removed else None
    conn.execute("UPDATE learning_item_events SET removed_at = ? WHERE id = ?", (stamp, event_id))
    if row["kind"] == "read":
        conn.execute("UPDATE concept_events SET removed_at = ? WHERE kind = 'read' AND item_id = ? AND created_at = ?", (stamp, row["item_id"], row["created_at"]))
    conn.commit()
    return True


# ---------- the slice that goes into a prompt ----------


def _day(stamp: str | None) -> str:
    return (stamp or "")[:10]


def _slice_line(shape: dict) -> str:
    level = shape["level"]
    text = f"- {shape['name']}: {LEVEL_WORDS.get(level, level)}"
    if shape["by_owner"]:
        text += " (the student's own correction)"
    elif shape["at"]:
        text += f" ({_day(shape['at'])})"
    if shape["corrected_at"] and level != "not_understood":
        text += f"; misunderstanding corrected on {_day(shape['corrected_at'])}"
    return text


def relevant_concepts(conn: sqlite3.Connection, discussion: sqlite3.Row, recent_text: str) -> list[dict]:
    """Up to eight visible concepts that matter to this turn: named in the recent messages first, then those linked to the anchor's
    topics, each with a derived level. Hidden concepts, and concepts with no evidence and no override, are never included."""
    topic_ids: set[int] = set()
    if discussion["item_id"] is not None:
        topic_ids = {row[0] for row in conn.execute("SELECT topic_id FROM item_topics WHERE item_id = ?", (discussion["item_id"],))}
    lowered = recent_text.lower()
    named: dict[int, int] = {}
    linked: set[int] = set()
    for row in conn.execute("SELECT id, name, topic_id FROM concepts WHERE hidden = 0"):
        position = lowered.find(row["name"].lower()) if len(row["name"]) >= 3 else -1
        if position >= 0:
            named[row["id"]] = position
        elif row["topic_id"] in topic_ids:
            linked.add(row["id"])
    wanted = [*named, *linked]
    events = _live_events(conn, wanted)
    shapes = []
    for concept_id in wanted:
        row = conn.execute("SELECT * FROM concepts WHERE id = ?", (concept_id,)).fetchone()
        found = events.get(concept_id, [])
        if not found and row["override"] is None:
            continue
        shape = concept_shape(row, found)
        shape["_named"] = concept_id in named
        shape["_latest"] = max((e["created_at"] for e in found), default="")
        shapes.append(shape)
    shapes.sort(key=lambda s: s["_latest"], reverse=True)   # newest evidence first, then (a stable sort) the ones named in the conversation first
    shapes.sort(key=lambda s: not s["_named"])
    return shapes[:SLICE_MAX]


def slice_for(conn: sqlite3.Connection, discussion: sqlite3.Row, recent_text: str, tokens: int) -> tuple[str, list[dict]]:
    """The learner slice for one turn (SPEC 5.5, 5.8) and the concepts in it as [{id, level}] (kept with the reply so what a prompt
    carried can be inspected). Empty while learning is paused. Lines are added while they fit in `tokens`."""
    if paused(conn) or tokens <= 0:
        return "", []
    used = estimate_tokens(LEARNER_FRAME) + 8
    lines: list[str] = []
    chosen: list[dict] = []
    for shape in relevant_concepts(conn, discussion, recent_text):
        line = _slice_line(shape)
        cost = estimate_tokens(line) + 1
        if used + cost > tokens:
            break
        lines.append(line)
        chosen.append({"id": shape["id"], "level": shape["level"]})
        used += cost
    if not lines:
        return "", []
    return LEARNER_FRAME + "\n" + "\n".join(lines), chosen


# ---------- extraction after a discussion has gone idle ----------


@dataclass
class Found:
    name: str
    slug: str
    concept_id: int | None
    events: list[tuple[str, int, str]] = field(default_factory=list)  # (kind, message_id, note)


@dataclass
class Validated:
    concepts: list[Found] = field(default_factory=list)
    connections: list[tuple[str, str, int, str]] = field(default_factory=list)  # (slug a, slug b, message_id, note)
    rejected: int = 0


def clean_name(raw: object) -> str | None:
    """A concept name made safe to store and to put in a prompt: one short general phrase. None when it is not one (empty, a sentence,
    personal, built from markup, or naming something from the owner's private terms)."""
    if not isinstance(raw, str):
        return None
    text = " ".join(raw.split()).strip(" \"'“”‘’.,;:")
    if not (2 <= len(text) <= NAME_CHARS) or len(text.split()) > NAME_WORDS or _BAD_NAME.search(text) or _PERSONAL.match(text):
        return None
    if slugify(text) == "x" or privacy.has_private_term(text):
        return None
    return text


def _clean_note(raw: object, fallback: str) -> str:
    text = " ".join(raw.split()) if isinstance(raw, str) else ""
    return (text[:NOTE_CHARS].rstrip() if text else fallback)


def validate(data: object, roles: dict[int, str], known: dict[str, sqlite3.Row]) -> Validated:
    """Check the model's answer against what the code knows (SPEC 5.8). `roles` maps every message id of THIS discussion to its role;
    `known` maps concept slugs to existing concepts. Rejected: any event whose message is not in this discussion, `understood` or
    `asked` that does not point at an owner message, an unknown event kind, a hidden concept, a name that is not a general concept name,
    more than 12 concepts. An unknown `existing` slug is treated as a new concept. A concept left with no valid event is dropped, so
    nothing is created from a bare claim."""
    result = Validated()
    if not isinstance(data, dict):
        raise LLMBadOutput("the learning notes were not an object")
    raw_concepts = data.get("concepts")
    if not isinstance(raw_concepts, list):
        raise LLMBadOutput("the learning notes had no list of concepts")
    by_slug: dict[str, Found] = {}
    for entry in raw_concepts:
        if not isinstance(entry, dict):
            result.rejected += 1
            continue
        name = clean_name(entry.get("name"))
        existing = known.get(entry.get("existing")) if isinstance(entry.get("existing"), str) else None
        if existing is None and name is not None:
            existing = known.get(slugify(name))
        if existing is not None and existing["hidden"]:
            result.rejected += 1  # the owner removed it: never used again
            continue
        if name is None and existing is None:
            result.rejected += 1
            continue
        slug = existing["slug"] if existing is not None else slugify(name or "")
        shown_name = existing["name"] if existing is not None else name
        found = by_slug.get(slug) or Found(name=shown_name, slug=slug, concept_id=existing["id"] if existing is not None else None)
        for event in entry.get("events") if isinstance(entry.get("events"), list) else []:
            if not isinstance(event, dict):
                result.rejected += 1
                continue
            kind, message_id = event.get("kind"), event.get("message_id")
            if kind not in EXTRACTED or isinstance(message_id, bool) or not isinstance(message_id, int) or message_id not in roles:
                result.rejected += 1
                continue
            if kind in PAIRED and roles[message_id] != "owner":
                result.rejected += 1  # the evidence of understanding or asking must be the owner's own words
                continue
            triple = (kind, message_id, _clean_note(event.get("note"), ""))
            if not any(t[0] == kind and t[1] == message_id for t in found.events):
                found.events.append(triple)
        if found.events and slug not in by_slug:
            if len(by_slug) >= MAX_CONCEPTS:
                result.rejected += 1
                continue
            by_slug[slug] = found
        elif not found.events:
            result.rejected += 1
    result.concepts = list(by_slug.values())
    for link in data.get("connections") if isinstance(data.get("connections"), list) else []:
        if not isinstance(link, dict) or len(result.connections) >= MAX_CONNECTIONS:
            continue
        a, b, message_id = clean_name(link.get("a")), clean_name(link.get("b")), link.get("message_id")
        if a is None or b is None or isinstance(message_id, bool) or message_id not in roles or slugify(a) == slugify(b):
            result.rejected += 1
            continue
        slugs = []
        for name in (a, b):
            slug = slugify(name)
            if slug in by_slug or (slug in known and not known[slug]["hidden"]):
                slugs.append(slug)
        if len(slugs) == 2:
            result.connections.append((slugs[0], slugs[1], message_id, _clean_note(link.get("note"), "Linked these two ideas.")))
        else:
            result.rejected += 1
    return result


def _topic_lookup(conn: sqlite3.Connection) -> dict[str, int]:
    """Topic ids by slug, name and alias (lower case), for linking a concept to the existing taxonomy."""
    found: dict[str, int] = {}
    for row in conn.execute("SELECT id, slug, name, aliases FROM topics"):
        found.setdefault(row["slug"], row["id"])
        found.setdefault(row["name"].lower(), row["id"])
        try:
            for alias in json.loads(row["aliases"] or "[]"):
                if isinstance(alias, str):
                    found.setdefault(alias.lower(), row["id"])
        except ValueError:
            continue
    return found


def _concept_id(conn: sqlite3.Connection, found: Found, topics: dict[str, int], now: datetime) -> int:
    if found.concept_id is not None:
        return found.concept_id
    topic = topics.get(found.slug) or topics.get(found.name.lower())
    cursor = conn.execute("INSERT INTO concepts (slug, name, topic_id, created_at) VALUES (?, ?, ?, ?)", (found.slug, found.name, topic, iso(now)))
    found.concept_id = cursor.lastrowid
    return found.concept_id


def _add_event(conn: sqlite3.Connection, concept_id: int, kind: str, discussion_id: int, message_id: int, note: str, now: datetime,
               other: int | None = None) -> bool:
    if conn.execute("SELECT 1 FROM concept_events WHERE concept_id = ? AND kind = ? AND discussion_id = ? AND message_id = ? AND other_concept IS ?",
                    (concept_id, kind, discussion_id, message_id, other)).fetchone():
        return False  # the same evidence (even if the owner removed it) is not written twice
    # The date of a piece of evidence is the date of the message it points at (what Interests > Learning shows), not the day extraction ran.
    said = conn.execute("SELECT created_at FROM discussion_messages WHERE id = ?", (message_id,)).fetchone()
    conn.execute("INSERT INTO concept_events (concept_id, kind, discussion_id, message_id, other_concept, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (concept_id, kind, discussion_id, message_id, other, note, said["created_at"] if said else iso(now)))
    return True


def write(conn: sqlite3.Connection, discussion_id: int, checked: Validated, now: datetime) -> dict:
    """Store validated evidence. Creates the concepts that are new, links them to a topic when a name or alias matches."""
    topics = _topic_lookup(conn)
    created = conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0]
    events = 0
    ids: dict[str, int] = {}
    for found in checked.concepts:
        concept_id = _concept_id(conn, found, topics, now)
        ids[found.slug] = concept_id
        for kind, message_id, note in found.events:
            events += _add_event(conn, concept_id, kind, discussion_id, message_id, note or f"{LEVEL_WORDS.get(kind, kind).capitalize()}.", now)
    for slug_a, slug_b, message_id, note in checked.connections:
        a = ids.get(slug_a) or (conn.execute("SELECT id FROM concepts WHERE slug = ?", (slug_a,)).fetchone() or [None])[0]
        b = ids.get(slug_b) or (conn.execute("SELECT id FROM concepts WHERE slug = ?", (slug_b,)).fetchone() or [None])[0]
        if a and b:
            events += _add_event(conn, a, "connected", discussion_id, message_id, note, now, other=b)
    conn.commit()
    return {"concepts_new": conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0] - created, "events": events}


def _batch(conn: sqlite3.Connection, discussion: sqlite3.Row, token_cap: int) -> list[sqlite3.Row]:
    """The oldest messages after `learned_upto` that fit the extractor's input allowance (always at least one)."""
    rows = conn.execute("SELECT * FROM discussion_messages WHERE discussion_id = ? AND id > ? AND status != 'failed' AND content != '' ORDER BY id",
                        (discussion["id"], discussion["learned_upto"])).fetchall()
    chosen, used = [], 0
    for row in rows:
        cost = estimate_tokens(row["content"][:MESSAGE_CLIP_CHARS]) + 12
        if chosen and used + cost > token_cap:
            break
        chosen.append(row)
        used += cost
    return chosen


def _existing_for_prompt(conn: sqlite3.Connection, discussion: sqlite3.Row) -> list[dict]:
    """Up to 60 visible concepts the model may reuse: those linked to the anchor's topics first, then the most recently touched."""
    topic_ids = {row[0] for row in conn.execute("SELECT topic_id FROM item_topics WHERE item_id = ?", (discussion["item_id"],))} if discussion["item_id"] is not None else set()
    rows = conn.execute(
        """SELECT c.slug, c.name, c.topic_id, COALESCE(MAX(e.created_at), c.created_at) AS touched FROM concepts c
           LEFT JOIN concept_events e ON e.concept_id = c.id WHERE c.hidden = 0 GROUP BY c.id ORDER BY touched DESC""").fetchall()
    rows.sort(key=lambda row: row["topic_id"] not in topic_ids)  # stable: linked ones first, otherwise newest first
    return [{"name": row["name"], "slug": row["slug"]} for row in rows[:EXISTING_SHOWN]]


def _messages_json(rows: list[sqlite3.Row]) -> str:
    return "\n".join(json.dumps({"id": row["id"], "role": row["role"], "text": row["content"][:MESSAGE_CLIP_CHARS]}, ensure_ascii=False) for row in rows)


def _attempts(conn: sqlite3.Connection, now: datetime) -> dict:
    stored = get_setting(conn, ATTEMPTS_KEY, {}) or {}
    return stored if isinstance(stored, dict) and stored.get("day") == iso(now)[:10] and isinstance(stored.get("n"), dict) else {"day": iso(now)[:10], "n": {}}


def attempts_today(conn: sqlite3.Connection, discussion_id: int, now: datetime) -> int:
    return int(_attempts(conn, now)["n"].get(str(discussion_id), 0))


def _count_failure(conn: sqlite3.Connection, discussion_id: int, now: datetime) -> None:
    record = _attempts(conn, now)
    record["n"][str(discussion_id)] = int(record["n"].get(str(discussion_id), 0)) + 1
    set_setting(conn, ATTEMPTS_KEY, record)
    conn.commit()


def pending(conn: sqlite3.Connection, config: ModelConfig, now: datetime, limit: int) -> list[sqlite3.Row]:
    """Discussions that have been idle long enough and have messages learning has not read, oldest first, leaving out any that already
    failed three times today."""
    idle = int(config.discuss["idle_minutes_before_learning"])
    cutoff = iso(now - timedelta(minutes=idle))
    rows = conn.execute(
        """SELECT d.* FROM discussions d WHERE d.last_message_at <= ? AND EXISTS (
             SELECT 1 FROM discussion_messages m WHERE m.discussion_id = d.id AND m.id > d.learned_upto AND m.status != 'failed' AND m.content != '')
           ORDER BY d.last_message_at""", (cutoff,)).fetchall()
    return [row for row in rows if attempts_today(conn, row["id"], now) < MAX_ATTEMPTS_PER_DAY][:limit]


def learn_one(conn: sqlite3.Connection, meter: Meter, config: ModelConfig, discussion: sqlite3.Row, now: datetime) -> dict:
    """Read the new messages of one discussion for learning evidence and advance `learned_upto`. Returns a small report. A model that is
    unavailable (a busy free tier included) leaves everything as it was and is tried again next cycle; an unusable answer counts as a
    failed attempt (three a day at most) and also leaves `learned_upto` alone."""
    batch = _batch(conn, discussion, int(config.discuss["learn_input_tokens"]))
    if not batch:
        return {"status": "nothing"}
    upto = batch[-1]["id"]
    if not any(row["role"] == "owner" for row in batch):  # only the assistant spoke: there is nothing of the owner's to note
        conn.execute("UPDATE discussions SET learned_upto = ? WHERE id = ? AND learned_upto < ?", (upto, discussion["id"], upto))
        conn.commit()
        return {"status": "no_owner_messages"}
    anchor_title = store.row_anchor(discussion).get("title", discussion["title"])
    roles = {row["id"]: row["role"] for row in conn.execute("SELECT id, role FROM discussion_messages WHERE discussion_id = ?", (discussion["id"],))}
    known = {row["slug"]: row for row in conn.execute("SELECT * FROM concepts")}
    user = (f"<article_title>{' '.join(anchor_title.split())[:200]}</article_title>\n<existing_ideas>{json.dumps(_existing_for_prompt(conn, discussion), ensure_ascii=False)}"
            f"</existing_ideas>\n<messages>\n{_messages_json(batch)}\n</messages>")
    try:
        meter.for_task(TASK, len(batch))
        data = meter.complete_json(model=config.model_for("discuss_learn"), system=LEARN_SYSTEM, user=user, schema_name="learning_notes", schema=LEARN_SCHEMA,
                                   max_tokens=2500, reasoning_effort="low", retries=0)
    except LLMBadOutput as exc:
        log.info("learning notes for discussion %s unusable: %s", discussion["id"], exc)
        _count_failure(conn, discussion["id"], now)
        return {"status": "bad_output"}
    except LLMError as exc:  # busy, offline: try again next cycle, not held against the discussion
        log.info("learning notes for discussion %s not written: %s", discussion["id"], exc)
        return {"status": "unavailable"}
    finally:
        meter.flush(conn)
    try:
        checked = validate(data, roles, known)
    except LLMBadOutput as exc:
        log.info("learning notes for discussion %s unusable: %s", discussion["id"], exc)
        _count_failure(conn, discussion["id"], now)
        return {"status": "bad_output"}
    if paused(conn):  # paused while the model was working: nothing is written
        return {"status": "paused"}
    wrote = write(conn, discussion["id"], checked, now)
    for message_id in {m for found in checked.concepts for _, m, _ in found.events}:
        _opened_for_message(conn, discussion["id"], message_id, now)
    conn.execute("UPDATE discussions SET learned_upto = ? WHERE id = ? AND learned_upto < ?", (upto, discussion["id"], upto))
    conn.commit()
    return {"status": "ok", "rejected": checked.rejected, **wrote}


def learn_pending(conn: sqlite3.Connection, meter: Meter | None, config: ModelConfig, now: datetime) -> dict:
    """The worker step `discussions_learn`: read idle discussions for learning evidence, a few per cycle. Skipped while paused, without a
    model or over the day's budget. Stops at the first busy answer so a rate-limited free tier is left alone until the next cycle."""
    if meter is None:
        return {"skipped": "no model"}
    if paused(conn):
        return {"skipped": "paused"}
    if spent_today(conn, now, exclude_tasks=BUDGET_EXCLUDED_TASKS) >= float(config.budget["daily_usd"]):
        return {"skipped": "budget"}
    report = {"discussions": 0, "concepts_new": 0, "events": 0, "failed": 0}
    for discussion in pending(conn, config, now, int(config.discuss["learn_discussions_per_cycle"])):
        outcome = learn_one(conn, meter, config, discussion, now)
        if outcome["status"] == "unavailable":
            report["skipped"] = "model busy"
            break
        if outcome["status"] in ("ok", "no_owner_messages"):
            report["discussions"] += 1
        else:
            report["failed"] += outcome["status"] == "bad_output"
        report["concepts_new"] += outcome.get("concepts_new", 0)
        report["events"] += outcome.get("events", 0)
    return report


# ---------- resources the owner opened ----------


def _opened_for_message(conn: sqlite3.Connection, discussion_id: int, message_id: int, now: datetime) -> int:
    """A `resource_opened` event for every concept extracted from `message_id`, for each source that message cites and the owner opened."""
    if paused(conn):
        return 0
    concepts = [row[0] for row in conn.execute(
        "SELECT DISTINCT concept_id FROM concept_events WHERE discussion_id = ? AND message_id = ? AND kind IN ('discussed', 'asked', 'understood', 'misconception')",
        (discussion_id, message_id))]
    sources = conn.execute(
        """SELECT s.ordinal, s.title FROM message_citations c JOIN discussion_sources s ON s.id = c.source_id
           WHERE c.message_id = ? AND s.discussion_id = ? AND s.opened_at IS NOT NULL""", (message_id, discussion_id)).fetchall()
    written = 0
    for concept_id in concepts:
        if conn.execute("SELECT 1 FROM concepts WHERE id = ? AND hidden = 1", (concept_id,)).fetchone():
            continue
        for source in sources:
            written += _add_event(conn, concept_id, "resource_opened", discussion_id, message_id, f"Opened source [{source['ordinal']}]: {source['title'][:160]}", now)
    conn.commit()
    return written


def record_resource_opened(conn: sqlite3.Connection, discussion_id: int, source_id: int, now: datetime) -> int:
    """The owner opened a source from the margin: a `resource_opened` event for the concepts extracted from each message that cited it.
    Nothing when no concept has been extracted from those messages yet (extraction runs after the discussion has been idle; it adds the
    event then if the source was already opened), or while learning is paused."""
    if paused(conn):
        return 0
    return sum(_opened_for_message(conn, discussion_id, row[0], now)
               for row in conn.execute("SELECT message_id FROM message_citations WHERE source_id = ?", (source_id,)).fetchall())
