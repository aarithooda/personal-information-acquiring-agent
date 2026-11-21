"""The worker step and the on-demand "Explore next" (docs/curiosity/PLAN.md, 8.4, 12.1, 12.2, 10.3).

The worker keeps a pool of ready discoveries so a new set is instant. Each cycle it simulates the next two sets over the pool,
turns every missing slot into a generation order, and works in a fixed order: free Wikipedia work first, then the cheap screen,
then the expensive writing. Every model call is gated: the step is skipped when Curiosity is off, when there is no model, when the
global daily budget is spent, or when Curiosity's own daily cap is. It stops cleanly on the first outage.
"""

import json
import logging
import random
import sqlite3
from datetime import datetime
from pathlib import Path

from pia.curiosity import candidates, fields, generate, model, screen, sets, store
from pia.curiosity.compose import SET_SIZE
from pia.curiosity.fields import CuriosityConfig
from pia.curiosity.wikipedia import Wikipedia, WikipediaError, shared as shared_wikipedia
from pia.intel.usage import spent_today, spent_today_on
from pia.llm.client import LLMError, LLMUnavailable
from pia.store.db import get_setting, iso

log = logging.getLogger(__name__)

TASK_PREFIX = "curiosity_"
FILL_PER_ORDER = 2  # about half of the candidates survive the screen
SCREEN_PER_CYCLE = 20
MAX_NEW_CANDIDATES = 12
LIKED_FOR_BRIDGES = 5


class ExploreError(Exception):
    """Explore next could not be done; `status` is the HTTP status the API answers with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ---------- spend gating ----------


def _unflushed(llm, prefix: str = "") -> float:
    return sum(record.cost_usd for record in getattr(llm, "records", []) if record.task.startswith(prefix))


def own_spend(conn: sqlite3.Connection, now: datetime, llm) -> float:
    """Curiosity's spend today: recorded rows plus what this cycle has spent so far and not yet flushed."""
    return spent_today_on(conn, now, TASK_PREFIX) + _unflushed(llm, TASK_PREFIX)


def budget_block(conn: sqlite3.Connection, now: datetime, llm, budget: dict) -> str | None:
    """Why no further model call may be made right now, or None."""
    if spent_today(conn, now) + _unflushed(llm) >= float(budget["daily_usd"]):
        return "the daily model budget is reached"
    if own_spend(conn, now, llm) >= float(budget["curiosity_daily_usd"]):
        return "Curiosity's own daily cap is reached"
    return None


# ---------- demand planning ----------


def plan_demand(conn: sqlite3.Connection, config: CuriosityConfig, now: datetime, target: int) -> tuple[list[str], int]:
    """Simulate the next two sets over the pool. Returns (orders, ready): one order (a dimension) for every slot that falls short,
    plus neutral orders when the pool is simply below its target size."""
    orders: list[str] = []
    taken: set[int] = set()
    for seed, extra in ((1, "familiar"), (2, "adjacent")):
        composed, _ = sets.compose_from_pool(conn, config, now, seed=seed, exclude=taken)
        taken |= {item["discovery_id"] for item in composed.items}
        short = [dimension for dimension, missed in composed.plan["shortfall"].items() for _ in range(missed)]
        orders += short + [extra] * max(0, SET_SIZE - len(composed.items) - len(short))
    ready = conn.execute("SELECT COUNT(*) FROM cur_discoveries WHERE status = 'ready'").fetchone()[0]
    gap = target - ready - len(orders)
    pattern = ["familiar", "adjacent", "unexpected", "familiar", "adjacent", "unexpected", "familiar", "unexpected"]
    for index in range(max(0, gap)):
        orders.append(pattern[index % len(pattern)])
    return orders, ready


def field_for_order(dimension: str, profile: model.Profile, config: CuriosityConfig, exposure: dict[str, int], rng: random.Random) -> str | None:
    """The field to find candidates in for one order (8.4): the established field with the best Thompson draw, a neighbour of an
    established field, or the field the owner has seen least."""
    muted = {slug for slug, state in profile.fields.items() if state.muted}
    live = [slug for slug in config.fields if slug not in muted]
    if not live:
        return None
    established = [slug for slug in live if profile.fields[slug].established]
    if dimension == "familiar":
        if established:
            return max(established, key=lambda slug: profile.sample_field(rng, slug))
        return max(live, key=lambda slug: profile.fields[slug].mean)
    neighbours = {n for slug in established for n in config.neighbours_of(slug)} - set(established)
    if dimension == "adjacent":
        pool = [slug for slug in live if slug in neighbours] or live
    else:
        pool = [slug for slug in live if slug not in established and slug not in neighbours] or [slug for slug in live if slug not in established] or live
    best = min(exposure.get(slug, 0) for slug in pool)
    return rng.choice([slug for slug in pool if exposure.get(slug, 0) == best])


def _exposure(conn: sqlite3.Connection, history) -> dict[str, int]:
    """How much of each field the owner has seen lately, plus what is waiting unseen in the pool."""
    exposure = dict(history.shown_30d)
    for row in conn.execute("SELECT field, COUNT(*) AS n FROM cur_discoveries WHERE status = 'ready' GROUP BY field"):
        exposure[row["field"]] = exposure.get(row["field"], 0) + row["n"]
    return exposure


def liked_discoveries(conn: sqlite3.Connection, limit: int = LIKED_FOR_BRIDGES) -> list[dict]:
    rows = conn.execute(
        """SELECT d.id, d.title, d.field, d.themes FROM cur_feedback f JOIN cur_discoveries d ON d.id = f.discovery_id
           WHERE f.interest IN ('very', 'interesting') ORDER BY f.updated_at DESC LIMIT ?""", (limit,)).fetchall()
    return [{"id": r["id"], "title": r["title"], "field": r["field"], "themes": json.loads(r["themes"])} for r in rows]


# ---------- the worker step ----------


def _dimension_of(profile: model.Profile, concept: dict) -> str | None:
    screen_info = concept.get("screen") or {}
    return profile.dimension({"field": concept["field"], "fields": screen_info.get("fields", []), "themes": screen_info.get("themes", [])})


def pick_writes(conn: sqlite3.Connection, profile: model.Profile, orders: list[str], count: int) -> list[dict]:
    """The screened concepts to write this cycle: best score first, preferring the dimensions the orders are short of."""
    pool = store.concepts(conn, "screened", limit=200) + [c for c in store.concepts(conn, "failed", limit=50) if c["attempts"] < store.MAX_ATTEMPTS]
    pool.sort(key=lambda c: (-(c["score"] or 0.0), c["id"]))
    chosen: list[dict] = []
    wanted = list(orders)
    for concept in list(pool):
        if len(chosen) >= count:
            break
        dimension = _dimension_of(profile, concept)
        if dimension in wanted:
            wanted.remove(dimension)
            chosen.append(concept)
            pool.remove(concept)
    chosen += pool[: max(0, count - len(chosen))]
    return chosen


def run(conn: sqlite3.Connection, services, llm, now: datetime, *, db_path: str | Path | None = None, rng: random.Random | None = None,
        wiki: Wikipedia | None = None, resolver=None) -> dict:
    """One worker cycle's Curiosity work. Returns the stats that are stored with the run."""
    settings = store.get_settings(conn)
    if not settings["enabled"]:
        return {"skipped": "Curiosity is switched off"}
    if llm is None:
        return {"skipped": "no model is configured"}
    budget = services.config.budget
    blocked = budget_block(conn, now, llm, budget)
    if blocked:
        return {"skipped": blocked}
    config = fields.load()
    rng = rng or random.Random()
    wiki = wiki or shared_wikipedia(services.http)
    store.recover_stuck(conn, now)
    conn.commit()

    target = int(budget["curiosity_pool_target"])
    per_cycle = int(budget["curiosity_per_cycle"])
    orders, ready = plan_demand(conn, config, now, target)
    counts = store.pool_counts(conn)
    writable = counts["screened"] + conn.execute("SELECT COUNT(*) FROM cur_concepts WHERE status = 'failed' AND attempts < ?", (store.MAX_ATTEMPTS,)).fetchone()[0]
    stats: dict = {"ready": ready, "orders": len(orders), "screened_stock": writable, "added": 0, "screened": 0, "written": 0, "failed": 0, "rejected": 0}
    ceiling = target + SET_SIZE  # shortfalls in one dimension must not grow the pool without bound
    if (not orders and writable == 0 and counts["candidates"] == 0) or ready >= ceiling:
        stats["skipped"] = "the pool is at its target"
        return stats

    profile = model.profile_for(conn, config, now)
    history = sets.gather_history(conn, store.ready_discoveries(conn), now)
    exposure = _exposure(conn, history)
    try:
        # 1. Wikipedia only (free): find candidates until the screened stock covers about twice the writing demand.
        need = max(0, 2 * per_cycle - writable) * FILL_PER_ORDER - counts["candidates"]
        added = 0
        bridged = False
        for dimension in orders:
            if added >= min(need, MAX_NEW_CANDIDATES):
                break
            if dimension == "adjacent" and not bridged and (liked := liked_discoveries(conn)):
                bridged = True
                if budget_block(conn, now, llm, budget) is None:
                    report = candidates.bridges(conn, llm, services.config.model_for("curiosity_ideate"), wiki, config, now, liked)
                    added += report.added
                    stats["bridges"] = {"proposed": report.proposed, "added": report.added, "unresolved": report.unresolved, "duplicate": report.duplicate, "filtered": report.filtered}
                    if report.added:
                        continue
            slug = field_for_order(dimension, profile, config, exposure, rng)
            if slug is None:
                continue
            report = candidates.fill_pool(conn, wiki, config, slug, FILL_PER_ORDER, now, rng=rng)
            if report.failed:  # Wikipedia is down: one failure is enough for this cycle
                stats["wikipedia"] = "unavailable"
                break
            added += report.added
            exposure[slug] = exposure.get(slug, 0) + report.added
        stats["added"] = added

        # 2. The cheap screen.
        if budget_block(conn, now, llm, budget) is None:
            report = screen.screen_pending(conn, llm, services.config.model_for("curiosity_screen"), wiki, config, now, limit=SCREEN_PER_CYCLE)
            stats["screened"], stats["rejected"] = report.passed, report.rejected
            if report.unavailable:
                stats["stopped"] = "the model was unavailable"
                return stats

        # 3. Writing, the expensive step: at most `curiosity_per_cycle` discoveries, re-checking the budget before each.
        images_dir = Path(db_path).parent / "curiosity" / "images" if db_path and str(db_path) != ":memory:" else None
        gen = generate.GenServices(wiki=wiki, llm=llm, models=services.config, config=config, http=services.http, images_dir=images_dir, resolver=resolver)
        for concept in pick_writes(conn, profile, orders, per_cycle):
            blocked = budget_block(conn, now, llm, budget)
            if blocked:
                stats["stopped"] = blocked
                break
            if conn.execute("SELECT COUNT(*) FROM cur_discoveries WHERE status = 'ready'").fetchone()[0] >= ceiling:
                break
            result = generate.generate(conn, concept["id"], gen, now, level=profile.level_for(concept["field"]))
            if result.status == "ready":
                stats["written"] += 1
            elif result.status in ("failed", "quarantined"):
                stats["failed"] += 1
            elif result.status == "rejected":
                stats["rejected"] += 1
    except LLMUnavailable as exc:
        log.warning("Curiosity stopped: %s", exc)
        stats["stopped"] = "the model was unavailable"
    except WikipediaError as exc:
        log.warning("Curiosity stopped: %s", exc)
        stats["stopped"] = "Wikipedia was unavailable"
    except LLMError as exc:
        log.warning("Curiosity stopped: %s", exc)
        stats["stopped"] = f"the model returned something unusable: {str(exc)[:80]}"
    finally:
        if hasattr(llm, "flush"):
            llm.flush(conn)
        conn.commit()
    stats["ready_after"] = conn.execute("SELECT COUNT(*) FROM cur_discoveries WHERE status = 'ready'").fetchone()[0]
    return stats


# ---------- Explore next ----------


def explores_today(conn: sqlite3.Connection, now: datetime) -> int:
    return conn.execute("SELECT COUNT(*) FROM cur_concepts WHERE origin = 'related' AND created_at >= ?", (iso(sets.day_start(now)),)).fetchone()[0]


def _mark_read(conn: sqlite3.Connection, discovery: dict, now: datetime) -> None:
    """A discovery the owner is reading through Explore next is not new again later."""
    conn.execute("UPDATE cur_discoveries SET status = 'shown', shown_at = COALESCE(shown_at, ?) WHERE id = ? AND status = 'ready'", (iso(now), discovery["id"]))
    conn.execute("UPDATE cur_concepts SET status = 'used', updated_at = ? WHERE id = ?", (iso(now), discovery["concept_id"]))


def explore(conn: sqlite3.Connection, services, meter, from_id: int, title: str, now: datetime, *, db_path: str | Path | None = None,
            wiki: Wikipedia | None = None, resolver=None) -> dict:
    """Make (or open) the discovery for a related concept. `title` must be one of the source discovery's related concepts.
    Raises ExploreError with the HTTP status to answer with."""
    source = store.get_discovery(conn, from_id)
    if source is None:
        raise ExploreError(404, "no such discovery")
    asked = " ".join(title.split()).lower()
    related = next((item for item in source["related"] if item["title"].lower() == asked), None)
    if related is None:
        raise ExploreError(422, "That concept is not one of this discovery's related concepts.")
    title = related["title"]  # the canonical title from the article's own link list, not whatever the client typed
    config = fields.load()
    wiki = wiki or shared_wikipedia(services.http)
    try:
        info = wiki.resolve([title], list(config.quality["excluded_categories"]))[0]
    except WikipediaError as exc:
        raise ExploreError(503, "Wikipedia could not be reached just now. Try again shortly.") from exc
    if info.key is None or info.disambiguation or info.excluded_categories or config.excluded_title(info.title):
        raise ExploreError(422, "PIA cannot make a discovery from that page.")
    existing = store.concept_by_key(conn, info.key)
    if existing:
        found = store.discovery_for_concept(conn, existing["id"])
        if found and found["status"] != "withdrawn":
            with conn:
                _mark_read(conn, found, now)
            return {"discovery_id": found["id"], "created": False}
        if existing["status"] in ("rejected", "quarantined") or (found and found["status"] == "withdrawn"):
            raise ExploreError(422, "PIA could not make a good discovery of that one.")
    if meter is None:
        raise ExploreError(503, "No model is configured, so PIA cannot write a new discovery. Add GROQ_API_KEY to enable it.")
    budget = services.config.budget
    if explores_today(conn, now) >= int(budget["curiosity_explore_per_day"]):
        raise ExploreError(429, "That is today's limit for Explore next. Try again tomorrow.")
    if budget_block(conn, now, meter, budget):
        raise ExploreError(429, "Curiosity has reached its daily spending cap. Try again tomorrow.")
    if existing is None:
        concept_id, _ = store.upsert_concept(conn, key=info.key, title=info.title, field=source["field"], origin="related", origin_ref=f"discovery:{from_id}", now=now,
                                             pageid=info.pageid, quality={"badge": "none", "tier": 0, "bytes": info.length, "revid": info.revid})
    else:
        concept_id = existing["id"]
    conn.commit()
    try:
        concept = store.get_concept(conn, concept_id)
        if concept["status"] == "candidate":
            report = screen.screen_pending(conn, meter, services.config.model_for("curiosity_screen"), wiki, config, now, only=[concept_id], lenient=True)
            if report.unavailable:
                raise LLMUnavailable("the model could not be reached")
            concept = store.get_concept(conn, concept_id)
        if concept["status"] == "rejected":
            raise ExploreError(422, "PIA judged that page unsuitable for a discovery.")
        gen = generate.GenServices(wiki=wiki, llm=meter, models=services.config, config=config, http=services.http,
                                   images_dir=Path(db_path).parent / "curiosity" / "images" if db_path and str(db_path) != ":memory:" else None, resolver=resolver)
        profile = model.profile_for(conn, config, now)
        result = generate.generate(conn, concept_id, gen, now, level=profile.level_for(concept["field"]))
    except LLMUnavailable as exc:
        raise ExploreError(503, "The model could not be reached just now. Try again shortly.") from exc
    except LLMError as exc:
        raise ExploreError(502, f"The model returned something unusable ({str(exc)[:80]}). Try again shortly.") from exc
    finally:
        meter.flush(conn)
    if result.status != "ready" or result.discovery_id is None:
        raise ExploreError(422 if result.status in ("rejected", "quarantined") else 502, f"PIA could not make a discovery of that just now ({result.reason or result.status}).")
    found = store.get_discovery(conn, result.discovery_id)
    with conn:
        _mark_read(conn, found, now)
    return {"discovery_id": result.discovery_id, "created": True}
