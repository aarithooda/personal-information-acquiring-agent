"""Sets as the database sees them: gathering history, composing a set from the pool, the daily allowance, and the cards the
page shows (docs/curiosity/PLAN.md, 3.1, 8.3, A29).

A set is finite: eight discoveries, an end, and a daily allowance (three by default). Earlier sets stay available, and a
discovery is never shown as new twice.
"""

import json
import random
import sqlite3
from datetime import datetime, timedelta

from pia.curiosity import model, store
from pia.curiosity.compose import RATED_WINDOW, SET_SIZE, Composed, History, compose
from pia.curiosity.fields import CuriosityConfig
from pia.store.db import iso

MAX_SETS_PER_DAY = 5


class SetsExhausted(Exception):
    """Today's allowance of sets is used up."""


def day_start(now: datetime) -> datetime:
    """The allowance resets at UTC midnight, like the daily spend."""
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def sets_today(conn: sqlite3.Connection, now: datetime) -> int:
    return store.sets_created_since(conn, day_start(now))


def sets_left(conn: sqlite3.Connection, now: datetime) -> int:
    allowance = min(MAX_SETS_PER_DAY, max(1, int(store.get_settings(conn)["sets_per_day"])))
    return max(0, allowance - sets_today(conn, now))


def gather_history(conn: sqlite3.Connection, pool: list[dict], now: datetime) -> History:
    history = History()
    recent = store.recent_sets(conn, 3)
    for number, one in enumerate(recent):
        for item in one["items"]:
            found = store.get_discovery(conn, item["discovery_id"])
            if found is None:
                continue
            history.recent_ideas.append(f"{found['title']} {found['central_idea']}")
            if number == 0:
                history.last_set_fields.add(found["field"])
    for row in conn.execute(
        """SELECT d.field, COUNT(*) AS n FROM cur_set_items si JOIN cur_sets s ON s.id = si.set_id JOIN cur_discoveries d ON d.id = si.discovery_id
           WHERE s.created_at >= ? GROUP BY d.field""", (iso(now - timedelta(days=30)),)):
        history.shown_30d[row["field"]] = row["n"]
    for row in conn.execute(
        """SELECT si.dimension AS dimension, f.interest AS interest FROM cur_feedback f JOIN cur_set_items si ON si.discovery_id = f.discovery_id
           WHERE f.interest IS NOT NULL ORDER BY f.updated_at DESC LIMIT ?""", (RATED_WINDOW,)):
        history.rated.append((row["dimension"], row["interest"]))
    for row in conn.execute(
        """SELECT d.id, d.title, d.themes FROM cur_feedback f JOIN cur_discoveries d ON d.id = f.discovery_id
           WHERE f.interest IN ('very', 'interesting') ORDER BY f.updated_at ASC"""):
        for theme in json.loads(row["themes"]):
            history.liked_titles[theme] = row["title"]  # the most recent liked discovery wins
    for discovery in pool:
        ref = str(discovery.get("concept_origin_ref", ""))
        if discovery.get("concept_origin") == "bridge" and ref.startswith("discovery:"):
            source_id = int(ref.split(":", 1)[1] or 0)
            source = store.get_discovery(conn, source_id)
            if source:
                history.titles[source_id] = source["title"]
    for row in conn.execute("SELECT c.key FROM cur_concepts c JOIN cur_discoveries d ON d.concept_id = c.id WHERE d.status = 'shown'"):
        history.shown_keys.add(row["key"])
    return history


def compose_from_pool(conn: sqlite3.Connection, config: CuriosityConfig, now: datetime, *, seed: int | None = None, exclude: set[int] | None = None) -> tuple[Composed, model.Profile]:
    """Compose a set from the current pool without storing it (also used for demand planning)."""
    pool = [d for d in store.ready_discoveries(conn) if not exclude or d["id"] not in exclude]
    profile = model.profile_for(conn, config, now)
    history = gather_history(conn, pool, now)
    if seed is None:
        seed = int(now.timestamp()) ^ conn.execute("SELECT COUNT(*) FROM cur_sets").fetchone()[0] * 7919
    exploration = store.get_settings(conn)["exploration"]
    if exploration not in config.presets:
        exploration = "balanced"
    return compose(pool, profile, config, exploration, history, random.Random(seed), seed=seed), profile


def new_set(conn: sqlite3.Connection, config: CuriosityConfig, now: datetime, *, seed: int | None = None, enforce_allowance: bool = True) -> dict | None:
    """Compose and store the next set. Raises SetsExhausted when today's allowance is used up. Returns None when nothing in the
    pool qualifies (an empty set is never stored)."""
    if enforce_allowance and sets_left(conn, now) <= 0:
        raise SetsExhausted("today's sets are used up")
    composed, _ = compose_from_pool(conn, config, now, seed=seed)
    if not composed.items:
        return None
    with conn:
        set_id = store.create_set(conn, composed.plan["exploration"], composed.plan, composed.partial, composed.items, now)
    return store.get_set(conn, set_id)


def field_name(slug: str) -> str:
    from pia.curiosity import fields

    config = fields.load()
    return config.fields[slug].name if slug in config.fields else slug


def card(conn: sqlite3.Connection, discovery_id: int, item: dict | None = None) -> dict | None:
    """What a set shows for one discovery: field, angle, title, hook, level, minutes, the margin note and its states."""
    found = store.get_discovery(conn, discovery_id)
    if found is None:
        return None
    feedback = store.get_feedback(conn, discovery_id) or {}
    return {"id": found["id"], "title": found["title"], "hook": found["hook"], "field": found["field"], "field_name": field_name(found["field"]), "angle": found["angle"], "level": found["level"],
            "minutes": found["minutes"], "why": (item or {}).get("why", ""), "dimension": (item or {}).get("dimension", ""), "position": (item or {}).get("position", 0),
            "saved": found["saved_at"] is not None, "opened": found["opened_at"] is not None, "withdrawn": found["status"] == "withdrawn",
            "interest": feedback.get("interest"), "has_image": bool(found["image"])}


def set_view(conn: sqlite3.Connection, one: dict) -> dict:
    cards = [c for c in (card(conn, item["discovery_id"], item) for item in one["items"]) if c is not None and not c["withdrawn"]]
    mix = {"familiar": 0, "adjacent": 0, "unexpected": 0}
    for c in cards:
        mix[c["dimension"]] = mix.get(c["dimension"], 0) + 1
    return {"id": one["id"], "created_at": one["created_at"], "exploration": one["exploration"], "partial": bool(one["partial"]), "mix": mix, "cards": cards,
            "size": SET_SIZE}
