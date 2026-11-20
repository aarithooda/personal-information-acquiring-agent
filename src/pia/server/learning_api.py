"""The learning endpoints (SPEC 7): what PIA has noticed about the owner's learning, and the owner's corrections.

Registered from `create_app`. Reading time arrives as `POST /api/items/{id}/dwell`; it writes learning evidence only and never the
item's read state (`items.read_at`, `opened_at`) or the feed's interest profile.
"""

from collections.abc import Callable
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from pia.discuss import learning


class DwellIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seconds: float = Field(ge=0, le=86400)


class ConceptPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    override: Literal["understood", "not_understood"] | None = None
    hidden: bool | None = None  # false restores a concept the owner removed (the Undo of Remove)


class EvidencePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    removed: bool  # false restores evidence the owner removed (the Undo of Remove)


class PauseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool


def register(app: FastAPI, *, database, now: Callable, must: Callable) -> None:
    @app.post("/api/items/{item_id}/dwell", status_code=204)
    def dwell(item_id: int, body: DwellIn):
        """The reader was open with text visible for `seconds` (the browser leaves out time the tab was hidden). At 45 seconds or more,
        with text to read and learning not paused, one `read` fact is kept for the item (at most one a day); otherwise nothing is written.
        Always 204, so a short visit is not an error."""
        with database() as conn:
            must(conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone())
            learning.record_dwell(conn, item_id, body.seconds, now())
        return Response(status_code=204)

    @app.get("/api/learning")
    def get_learning(state: str = "", q: str = ""):
        if state and state not in learning.STATES:
            raise HTTPException(422, "state must be one of " + ", ".join(learning.STATES))
        with database() as conn:
            return learning.overview(conn, state=state, q=q[:100])

    @app.patch("/api/learning/concepts/{concept_id}")
    def patch_concept(concept_id: int, body: ConceptPatch):
        """The owner's correction. `override` ("understood", "not_understood", or null for "let PIA decide") wins over what the
        evidence says; `hidden: false` brings back a concept that was removed."""
        with database() as conn:
            if "hidden" in body.model_fields_set and body.hidden is False:
                must(learning.set_hidden(conn, concept_id, False), "concept")
            if "override" in body.model_fields_set:
                must(learning.set_override(conn, concept_id, body.override), "concept")
            return must(learning.concept_detail(conn, concept_id), "concept")

    @app.delete("/api/learning/concepts/{concept_id}", status_code=204)
    def hide_concept(concept_id: int):
        with database() as conn:
            must(learning.set_hidden(conn, concept_id, True), "concept")
        return Response(status_code=204)

    @app.patch("/api/learning/events/{event_id}", status_code=204)
    def restore_event(event_id: int, body: EvidencePatch):
        with database() as conn:
            must(learning.set_event_removed(conn, event_id, body.removed, now()), "evidence")
        return Response(status_code=204)

    @app.delete("/api/learning/events/{event_id}", status_code=204)
    def remove_event(event_id: int):
        with database() as conn:
            must(learning.set_event_removed(conn, event_id, True, now()), "evidence")
        return Response(status_code=204)

    @app.patch("/api/learning/item-events/{event_id}", status_code=204)
    def restore_item_event(event_id: int, body: EvidencePatch):
        with database() as conn:
            must(learning.set_item_event_removed(conn, event_id, body.removed, now()), "evidence")
        return Response(status_code=204)

    @app.delete("/api/learning/item-events/{event_id}", status_code=204)
    def remove_item_event(event_id: int):
        with database() as conn:
            must(learning.set_item_event_removed(conn, event_id, True, now()), "evidence")
        return Response(status_code=204)

    @app.put("/api/learning/settings")
    def put_settings(body: PauseIn):
        with database() as conn:
            return {"paused": learning.set_paused(conn, body.paused)}
