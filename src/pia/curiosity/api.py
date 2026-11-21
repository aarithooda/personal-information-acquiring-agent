"""The Curiosity HTTP API, mounted under /api/curiosity by `server/app.py` (docs/curiosity/PLAN.md, section 11).

It inherits the app's Host check, Origin check on state changes and session auth, because those are middleware over every
/api path. Handlers are plain `def` (run in a thread pool) and open their own SQLite connection, like the rest of the app.
"""

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from pia.curiosity import fields as cfg
from pia.curiosity import model, pipeline, sets, store
from pia.curiosity.fields import ANGLES, DIFFICULTIES, DIMENSION_NAMES, INTERESTS, LEVEL_NAMES
from pia.store.db import iso

EVENT_KINDS = ("dwell", "source_click", "related_click", "impression")
REPORT_REASONS = ("inaccurate", "confusing", "bad_sources", "not_appropriate")
PREFERENCES = ("more", "less", "muted")
EVENTS_PER_HOUR = 60
OPEN_DEBOUNCE = timedelta(minutes=30)
NUDGE_EVERY = 120.0
MAX_DWELL_SECONDS = 4 * 3600
IMAGE_NAME = re.compile(r"^c\d+\.(jpg|png|webp|gif)$")
IMAGE_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}
DWELL_REF = re.compile(r"^sections=\d{1,3}/\d{1,3}$")


class EventIn(BaseModel):
    kind: str
    value: float = Field(default=0.0, ge=0, le=MAX_DWELL_SECONDS)
    ref: str = Field(default="", max_length=60)


class FeedbackIn(BaseModel):
    interest: str | None = None
    difficulty: str | None = None


class ReportIn(BaseModel):
    reason: str


class ExploreIn(BaseModel):
    from_id: int = Field(alias="from")
    title: str = Field(min_length=1, max_length=200)

    model_config = {"populate_by_name": True}


class FieldPrefIn(BaseModel):
    preference: str | None = None


class SettingsIn(BaseModel):
    exploration: str | None = None
    sets_per_day: int | None = Field(default=None, ge=1, le=sets.MAX_SETS_PER_DAY)
    start_level: int | None = Field(default=None, ge=1, le=5)
    enabled: bool | None = None


class ResetIn(BaseModel):
    confirm: bool = False


def _must(found, what: str = "discovery"):
    if found is None or found is False:
        raise HTTPException(404, f"no such {what}")
    return found


def build_router(database: Callable[[], AbstractContextManager[sqlite3.Connection]], now: Callable[[], datetime], services, worker, db_path: str | Path) -> APIRouter:
    router = APIRouter(prefix="/api/curiosity")
    config = cfg.load()
    images_dir = Path(db_path).parent / "curiosity" / "images" if str(db_path) != ":memory:" else None
    last_nudge = [0.0]
    compose_lock = threading.Lock()  # two requests must not both compose the next set and spend two of today's sets

    def can_generate() -> bool:
        return services.groq_key is not None

    def visible(conn, discovery_id: int) -> dict:
        found = _must(store.get_discovery(conn, discovery_id))
        if found["status"] == "withdrawn":
            raise HTTPException(404, "no such discovery")
        return found

    def pool_view(conn) -> dict:
        counts = store.pool_counts(conn)
        return {"ready": counts["ready"], "screened": counts["screened"], "writing": counts["writing"], "candidates": counts["candidates"]}

    def maybe_nudge(conn) -> None:
        """First use, or an empty pool: wake the worker so it starts preparing, at most every two minutes."""
        if worker is None or not can_generate() or not store.get_settings(conn)["enabled"] or worker.running:
            return
        if time.monotonic() - last_nudge[0] >= NUDGE_EVERY:
            last_nudge[0] = time.monotonic()
            worker.nudge()

    def current(conn, moment: datetime) -> dict:
        settings = store.get_settings(conn)
        latest = store.latest_set(conn)
        if latest is None:
            with compose_lock:
                latest = store.latest_set(conn)  # another request may have composed it while this one waited
                if latest is None:
                    try:
                        latest = sets.new_set(conn, config, moment)
                    except sets.SetsExhausted:
                        latest = None
        pool = pool_view(conn)
        if latest is None or pool["ready"] < 3:
            maybe_nudge(conn)
        return {
            "enabled": settings["enabled"], "settings": settings, "set": sets.set_view(conn, latest) if latest else None, "sets_today": sets.sets_today(conn, moment),
            "sets_left": sets.sets_left(conn, moment), "pool": pool, "can_generate": can_generate(), "preparing": bool(settings["enabled"] and can_generate() and pool["ready"] < sets.SET_SIZE),
            "has_earlier": conn.execute("SELECT COUNT(*) FROM cur_sets").fetchone()[0] > 1,
        }

    # ---------- sets ----------

    @router.get("")
    def get_current():
        with database() as conn:
            return current(conn, now())

    @router.post("/sets")
    def new_set():
        with database() as conn:
            moment = now()
            try:
                with compose_lock:
                    created = sets.new_set(conn, config, moment)
            except sets.SetsExhausted as exc:
                raise HTTPException(409, "That is today's sets. Come back tomorrow, or raise the daily number in Settings.") from exc
            if created is None:
                maybe_nudge(conn)
            return {"set": sets.set_view(conn, created) if created else None, "partial": bool(created and created["partial"]), "sets_left": sets.sets_left(conn, moment), "pool": pool_view(conn)}

    @router.get("/sets")
    def earlier_sets(before: int | None = None, limit: int = 10):
        with database() as conn:
            rows = store.sets_before(conn, before, max(1, min(limit, 30)))
            return {"sets": [sets.set_view(conn, one) for one in rows]}

    @router.get("/saved")
    def saved():
        with database() as conn:
            return {"discoveries": [sets.card(conn, d["id"]) for d in store.saved_discoveries(conn) if d["status"] != "withdrawn"]}

    @router.get("/opened")
    def opened():
        with database() as conn:
            return {"discoveries": [sets.card(conn, d["id"]) for d in store.opened_discoveries(conn)]}

    @router.get("/search")
    def search(q: str = "", limit: int = 6):
        from pia.store.queries import fts_query

        match = fts_query(q) if q else None
        if not match:
            return {"results": []}
        with database() as conn:
            try:
                rows = store.search_discoveries(conn, match, max(1, min(limit, 20)))
            except sqlite3.OperationalError:
                rows = []
            return {"results": [{"id": r["id"], "title": r["title"], "hook": r["hook"], "field": r["field"], "field_name": config.fields[r["field"]].name if r["field"] in config.fields else r["field"]} for r in rows]}

    # ---------- a discovery ----------

    def source_view(row: dict) -> dict:
        return {"ref": row["ref"], "role": row["role"], "kind": row["kind"], "title": row["title"], "url": row["url"], "publisher": row["publisher"], "year": row["year"],
                "doi": row["doi"], "isbn": row["isbn"], "licence": row["licence"], "item_id": row["item_id"]}

    def detail(conn, found: dict) -> dict:
        sources = [source_view(row) for row in store.discovery_sources(conn, found["id"])]
        by_ref = {s["ref"]: s for s in sources}
        body = found["body"]
        deeper = [by_ref[ref] for ref in body.get("deeper", []) if ref in by_ref]
        library = [s for s in sources if s["role"] == "library"]
        related = []
        for entry in found["related"]:
            known = store.concept_by_title(conn, entry["title"])
            target = store.discovery_for_concept(conn, known["id"]) if known else None
            related.append({"title": entry["title"], "why": entry.get("why", ""), "discovery_id": target["id"] if target and target["status"] != "withdrawn" else None})
        feedback = store.get_feedback(conn, found["id"]) or {}
        grounding = next((s for s in sources if s["role"] == "grounding"), None)
        verify = found["verify"]
        sequence = [row["discovery_id"] for row in conn.execute(
            "SELECT discovery_id FROM cur_set_items WHERE set_id = (SELECT set_id FROM cur_set_items WHERE discovery_id = ? LIMIT 1) ORDER BY position", (found["id"],))]
        index = sequence.index(found["id"]) if found["id"] in sequence else -1
        return {
            "id": found["id"], "title": found["title"], "hook": found["hook"], "central_idea": found["central_idea"], "sections": body.get("sections", []),
            "open_questions": body.get("open_questions", []), "field": found["field"], "field_name": config.fields[found["field"]].name if found["field"] in config.fields else found["field"],
            "fields": found["fields"], "angle": found["angle"], "themes": found["themes"], "level": found["level"], "level_name": LEVEL_NAMES.get(found["level"], ""),
            "minutes": found["minutes"], "sources": sources, "grounding": grounding, "deeper": deeper, "library": library, "related": related,
            "image": {"url": f"/api/curiosity/images/{found['id']}", "credit": found["image"]["credit"], "licence": found["image"]["licence"],
                      "source_url": found["image"]["source_url"]} if found["image"] else None,
            "verification": {"checked": verify.get("checked", 0), "dropped": verify.get("dropped", 0), "revision": verify.get("revision", "")},
            "interest": feedback.get("interest"), "difficulty": feedback.get("difficulty"), "saved": found["saved_at"] is not None, "created_at": found["created_at"],
            "previous_id": sequence[index - 1] if index > 0 else None, "next_id": sequence[index + 1] if 0 <= index < len(sequence) - 1 else None,
            "can_generate": can_generate(),
        }

    @router.get("/discoveries/{discovery_id}")
    def get_discovery(discovery_id: int, view: int = 0):
        with database() as conn:
            found = visible(conn, discovery_id)
            if view:
                moment = now()
                store.mark_opened(conn, discovery_id, moment)
                recent = store.events_for(conn, discovery_id, "open")
                if not recent or moment - datetime.fromisoformat(recent[-1]["created_at"]) >= OPEN_DEBOUNCE:
                    store.add_event(conn, discovery_id, "open", moment)
                conn.commit()
                found = store.get_discovery(conn, discovery_id)
            return detail(conn, found)

    @router.post("/discoveries/{discovery_id}/events")
    def add_event(discovery_id: int, body: EventIn):
        with database() as conn:
            visible(conn, discovery_id)
            if body.kind not in EVENT_KINDS:
                raise HTTPException(422, "unknown event kind")
            moment = now()
            if body.kind == "dwell" and (not DWELL_REF.match(body.ref) or body.value > MAX_DWELL_SECONDS):
                raise HTTPException(422, "a dwell event needs seconds and a sections=n/m reference")
            if body.kind == "related_click" and body.ref and not (body.ref.startswith("field:") and body.ref[6:] in config.fields):
                raise HTTPException(422, "a related click names the target's field as field:<slug>")
            recent = conn.execute("SELECT COUNT(*) FROM cur_events WHERE discovery_id = ? AND created_at >= ?", (discovery_id, iso(moment - timedelta(hours=1)))).fetchone()[0]
            if recent >= EVENTS_PER_HOUR:
                raise HTTPException(429, "too many events for this discovery just now")
            if body.kind == "impression" and store.events_for(conn, discovery_id, "impression"):
                return {"recorded": False}  # one impression per discovery is all the model uses
            store.add_event(conn, discovery_id, body.kind, moment, value=body.value, ref=body.ref)
            conn.commit()
            return {"recorded": True}

    @router.put("/discoveries/{discovery_id}/feedback")
    def put_feedback(discovery_id: int, body: FeedbackIn):
        with database() as conn:
            visible(conn, discovery_id)
            given = body.model_fields_set
            if "interest" in given and body.interest is not None and body.interest not in INTERESTS:
                raise HTTPException(422, "unknown interest")
            if "difficulty" in given and body.difficulty is not None and body.difficulty not in DIFFICULTIES:
                raise HTTPException(422, "unknown difficulty")
            moment = now()
            result = store.set_feedback(conn, discovery_id, moment, interest=body.interest if "interest" in given else None, difficulty=body.difficulty if "difficulty" in given else None,
                                        clear_interest="interest" in given and body.interest is None, clear_difficulty="difficulty" in given and body.difficulty is None)
            conn.commit()
            return {"interest": (result or {}).get("interest"), "difficulty": (result or {}).get("difficulty")}

    @router.put("/discoveries/{discovery_id}/save")
    def save(discovery_id: int):
        with database() as conn:
            found = visible(conn, discovery_id)
            if found["saved_at"] is None:
                moment = now()
                store.set_saved(conn, discovery_id, True, moment)
                store.add_event(conn, discovery_id, "save", moment)
                conn.commit()
            return {"saved": True}

    @router.delete("/discoveries/{discovery_id}/save")
    def unsave(discovery_id: int):
        with database() as conn:
            found = visible(conn, discovery_id)
            if found["saved_at"] is not None:
                moment = now()
                store.set_saved(conn, discovery_id, False, moment)
                store.add_event(conn, discovery_id, "unsave", moment)
                conn.commit()
            return {"saved": False}

    @router.post("/discoveries/{discovery_id}/report")
    def report(discovery_id: int, body: ReportIn):
        if body.reason not in REPORT_REASONS:
            raise HTTPException(422, "unknown reason")
        with database() as conn:
            visible(conn, discovery_id)
            store.withdraw(conn, discovery_id, body.reason)
            store.add_event(conn, discovery_id, "report", now(), ref=body.reason)
            conn.commit()
            return {"withdrawn": True}

    @router.post("/explore")
    def explore(body: ExploreIn):
        with database() as conn:
            visible(conn, body.from_id)
            meter = services.new_meter()
            moment = now()
            try:
                result = pipeline.explore(conn, services, meter, body.from_id, body.title, moment, db_path=db_path)
            except pipeline.ExploreError as exc:
                raise HTTPException(exc.status, str(exc)) from exc
            target = store.get_discovery(conn, result["discovery_id"])
            store.add_event(conn, body.from_id, "explore_next", moment, ref=f"field:{target['field']}")
            conn.commit()
            return result

    @router.get("/images/{discovery_id}")
    def image(discovery_id: int):
        with database() as conn:
            found = visible(conn, discovery_id)
        name = (found["image"] or {}).get("path", "")
        if images_dir is None or not IMAGE_NAME.match(name):
            raise HTTPException(404, "no image")
        path = (images_dir / name).resolve()
        if images_dir.resolve() not in path.parents or not path.is_file():
            raise HTTPException(404, "no image")
        return FileResponse(path, media_type=IMAGE_TYPES[name.rsplit(".", 1)[1]], headers={"Cache-Control": "private, max-age=86400"})

    # ---------- what PIA has learned ----------

    def profile_view(conn, moment: datetime) -> dict:
        profile = model.profile_for(conn, config, moment)
        rows = []
        for slug, spec in config.fields.items():
            state = profile.fields[slug]
            rows.append({"slug": slug, "name": spec.name, "description": spec.description, "mean": round(state.mean, 3), "evidence": round(state.evidence, 2), "uncertainty": round(state.uncertainty, 3),
                         "state": state.state, "level": profile.level_for(slug), "preference": state.preference, "positives": profile.positives.get(slug, 0)})
        return {
            "fields": rows, "angles": [{"slug": s, "mean": round(a.mean, 3), "evidence": round(a.evidence, 2)} for s, a in profile.top_angles(8)],
            "themes": [{"slug": s, "mean": round(a.mean, 3), "evidence": round(a.evidence, 2)} for s, a in profile.top_themes(12)],
            "settings": store.get_settings(conn), "exploration_options": {name: preset.mix() for name, preset in config.presets.items()},
            "dimension_names": DIMENSION_NAMES, "levels": LEVEL_NAMES, "angle_slugs": list(ANGLES), "suggestions": suggestions(conn, profile),
        }

    def suggestions(conn, profile) -> list[dict]:
        """Things Curiosity noticed that the main profile could use. READ-ONLY: nothing here changes the main profile. Accepting
        one is the owner's click on the existing endpoints (PUT /api/domains/{slug}, PUT /api/topics/{id}), never a side effect (9.4)."""
        out = []
        weights = {row["slug"]: (row["name"], row["weight"]) for row in conn.execute("SELECT slug, name, weight FROM domains")}
        priority = float(config.priors["priority_weight"])
        for slug, state in profile.fields.items():
            if not state.emerging:
                continue
            for domain in config.fields[slug].domains:
                if domain in weights and weights[domain][1] < priority:
                    count = profile.positives.get(slug, 0)
                    out.append({"kind": "raise_space", "field": slug, "field_name": config.fields[slug].name, "domain": domain, "domain_name": weights[domain][0], "count": count,
                                "text": f"You've enjoyed {count} discoveries in {config.fields[slug].name}. Raise {weights[domain][0]} to Priority in your spaces?"})
                    break
        liked: dict[str, int] = {}
        for row in conn.execute("SELECT d.themes FROM cur_feedback f JOIN cur_discoveries d ON d.id = f.discovery_id WHERE f.interest IN ('very', 'interesting')"):
            for theme in json.loads(row["themes"]):
                liked[theme] = liked.get(theme, 0) + 1
        topics = {row["name"].lower(): row for row in conn.execute("SELECT id, name, level FROM topics")}
        for theme, count in sorted(liked.items(), key=lambda pair: -pair[1]):
            topic = topics.get(theme.replace("-", " "))
            if count >= 4 and topic is not None and (topic["level"] is None or topic["level"] < 2):
                out.append({"kind": "follow_topic", "topic_id": topic["id"], "topic_name": topic["name"], "count": count, "text": f"You've enjoyed {count} discoveries about {topic['name']}. Follow the topic {topic['name']}?"})
        return out

    @router.get("/profile")
    def get_profile():
        with database() as conn:
            return profile_view(conn, now())

    @router.put("/fields/{slug}")
    def put_field(slug: str, body: FieldPrefIn):
        if slug not in config.fields:
            raise HTTPException(404, "no such field")
        if body.preference is not None and body.preference not in PREFERENCES:
            raise HTTPException(422, "unknown preference")
        with database() as conn:
            store.set_field_pref(conn, slug, body.preference, now())
            conn.commit()
            return {"slug": slug, "preference": body.preference}

    @router.put("/settings")
    def put_settings(body: SettingsIn):
        if body.exploration is not None and body.exploration not in config.presets:
            raise HTTPException(422, "unknown exploration setting")
        with database() as conn:
            for key in ("exploration", "sets_per_day", "start_level", "enabled"):
                value = getattr(body, key)
                if value is not None:
                    store.put_setting(conn, key, value)
            conn.commit()
            if body.enabled and worker is not None and can_generate():
                worker.nudge()
            return store.get_settings(conn)

    @router.post("/profile/reset")
    def reset(body: ResetIn):
        if body.confirm is not True:
            raise HTTPException(422, "Resetting what PIA has learned needs confirm: true.")
        with database() as conn:
            store.clear_all_feedback(conn)
            store.clear_learning_events(conn)
            conn.commit()
            return {"reset": True}

    return router


def system_block(conn: sqlite3.Connection, moment: datetime) -> dict:
    """The Curiosity block of /api/system: the pool, the last week's work and today's spend."""
    from pia.intel.usage import spent_today_on

    since = iso(moment - timedelta(days=7))
    dropped = 0
    for row in conn.execute("SELECT verify FROM cur_discoveries WHERE created_at >= ?", (since,)):
        dropped += int(json.loads(row["verify"]).get("dropped", 0))
    return {
        "enabled": store.get_settings(conn)["enabled"], "pool": store.pool_counts(conn), "generated_7d": conn.execute("SELECT COUNT(*) FROM cur_discoveries WHERE created_at >= ?", (since,)).fetchone()[0],
        "failed_7d": conn.execute("SELECT COUNT(*) FROM cur_concepts WHERE status IN ('failed', 'quarantined') AND updated_at >= ?", (since,)).fetchone()[0],
        "rejected_7d": conn.execute("SELECT COUNT(*) FROM cur_concepts WHERE status = 'rejected' AND updated_at >= ?", (since,)).fetchone()[0],
        "removed_statements_7d": dropped, "withdrawn": conn.execute("SELECT COUNT(*) FROM cur_discoveries WHERE status = 'withdrawn'").fetchone()[0],
        "spend_today_usd": round(spent_today_on(conn, moment, "curiosity_"), 5), "sets_today": sets.sets_today(conn, moment),
    }
