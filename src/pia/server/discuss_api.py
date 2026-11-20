"""The Discussions endpoints (SPEC 7), registered from `create_app` so app.py does not keep growing.

A turn (POST .../messages and .../retry) answers as a server-sent event stream. The work runs on its own thread
with its own database connection and pushes events onto a queue the response drains; that keeps the SQLite
connection on one thread, lets the model call wait (for example out a rate limit) without blocking the event loop,
and means a dropped connection only has to set a flag: the turn notices, saves what was written as `interrupted`
and releases the discussion's lock in its own `finally`.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from typing import Literal

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from pia.discuss import learning, record, speech, turn, voice
from pia.discuss.anchor import Anchor
from pia.discuss.retrieve import Retriever
from pia.discuss.store import MESSAGE_MAX, TITLE_MAX
from pia.discuss import store
from pia.intel.usage import speech_spent_today, transcribed_today, web_searches_today
from pia.llm.client import LLMBadOutput, LLMError, LLMRateLimited, LLMTermsRequired, LLMTimeout, LLMTooLarge
from pia.worker import Services

log = logging.getLogger(__name__)

KEEPALIVE_SECONDS = 12  # an idle stream (a long rate-limit wait) sends a comment so proxies do not close it
NO_MODEL = "No model is configured, so Discussions is off. Add GROQ_API_KEY to enable it."
AUDIO_MAX_BYTES = 10 * 1024 * 1024  # a 120 s recording from a browser is well under 1 MB; this only stops a runaway upload
READ_CHUNK = 64 * 1024


class MessageIn(BaseModel):
    text: str = Field(max_length=MESSAGE_MAX)
    input_mode: Literal["text", "voice"] = "text"

    @field_validator("text")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("write something first")
        return value.strip()


class SettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    speak_default: bool | None = None
    voice: str | None = Field(default=None, min_length=1, max_length=80)
    auto_send_transcripts: bool | None = None

    @field_validator("voice")
    @classmethod
    def known_voice(cls, value: str | None) -> str | None:
        if value is not None and value not in voice.VOICE_CHOICES:
            raise ValueError("choose one of the listed voices")
        return value


class SpeakIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=600)
    voice: str | None = Field(default=None, max_length=40)


class DiscussionPatch(BaseModel):
    title: str | None = Field(default=None, max_length=TITLE_MAX * 2)
    status: Literal["active", "archived"] | None = None
    speak: bool | None = None


def register(app: FastAPI, *, database, now: Callable, must: Callable, services: Services) -> None:
    def enabled() -> bool:
        return services.groq_key is not None

    def one(conn, discussion_id: int):
        return must(store.get(conn, discussion_id), "discussion")

    # ---------- voice: settings (registered before the /{discussion_id} routes so "settings" is never read as an id) ----------

    def speech_available() -> bool:
        """Whether PIA's own (Groq) voice may be tried: a key, and not switched off. The browser's voice needs neither."""
        return enabled() and speech.groq_voice_enabled(services.config)

    def settings_view(conn) -> dict:
        moment = now()
        heard = transcribed_today(conn, moment)
        return {**voice.load_settings(conn),
                "learning_paused": learning.paused(conn),
                "voices": {"groq": list(speech.VOICES), "verified": speech.VOICES_VERIFIED, "browser": speech.BROWSER_VOICE},
                "usage_today": {"web_searches": web_searches_today(conn, moment), "web_cap": services.config.discuss["web_searches_per_day"],
                                "transcribe_seconds": heard["seconds"], "transcribe_usd": heard["usd"],
                                "speech_usd": round(speech_spent_today(conn, moment), 5), "speech_cap_usd": float(services.config.discuss["speech_daily_usd"])}}

    @app.get("/api/discussions/settings")
    def get_settings():
        with database() as conn:
            return settings_view(conn)

    @app.put("/api/discussions/settings")
    def put_settings(body: SettingsIn):
        with database() as conn:
            voice.save_settings(conn, body.model_dump(exclude_none=True))
            return settings_view(conn)

    # ---------- voice: speech to text ----------

    def transcribe_now(audio: bytes, content_type: str, discussion_id: int | None) -> dict:
        meter = services.new_meter()
        with database() as conn:
            prompt = voice.vocabulary_prompt(conn, discussion_id)
            try:
                return meter.transcribe(model=services.config.model_for("transcribe"), audio=audio, content_type=content_type, prompt=prompt, language="en")
            finally:
                meter.flush(conn)  # also books a failed attempt

    @app.post("/api/speech/transcribe")
    async def transcribe(request: Request, discussion: int | None = None):
        """The recording is the raw request body (`Content-Type: audio/*`): no multipart parser, held in memory for this request only and
        never written to disk. Answers {text, seconds}."""
        content_type = request.headers.get("content-type", "")
        if not content_type.lower().startswith("audio/"):
            raise HTTPException(415, "Send the recording as the request body with an audio Content-Type.")
        if not enabled():
            raise HTTPException(503, NO_MODEL)
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > AUDIO_MAX_BYTES:
            raise HTTPException(413, "That recording is too large. Keep it under two minutes.")
        received = bytearray()
        async for chunk in request.stream():
            received += chunk
            if len(received) > AUDIO_MAX_BYTES:
                raise HTTPException(413, "That recording is too large. Keep it under two minutes.")
        if not received:
            raise HTTPException(422, "No audio was received.")
        audio = bytes(received)
        try:
            return await anyio.to_thread.run_sync(lambda: transcribe_now(audio, content_type, discussion))
        except LLMRateLimited as exc:
            wait = f" Try again in about {int(exc.retry_after) + 1} seconds." if exc.retry_after else " Try again in a moment."
            headers = {"Retry-After": str(int(exc.retry_after) + 1)} if exc.retry_after else {}
            return JSONResponse({"detail": "Groq's free tier is busy, so the recording could not be transcribed." + wait, "code": "rate_limited"}, status_code=429, headers=headers)
        except LLMTooLarge:
            raise HTTPException(413, "That recording is too large. Keep it under two minutes.") from None
        except LLMBadOutput:
            raise HTTPException(502, "PIA could not make out that recording. Try again.") from None
        except LLMError:
            raise HTTPException(502, "The speech service could not be reached. Try again, or type instead.") from None

    # ---------- voice: text to speech ----------

    def refuse(status: int, code: str, message: str | None = None) -> JSONResponse:
        return JSONResponse({"detail": message or speech.MESSAGES[code], "code": code}, status_code=status)

    def speak_now(text: str, chosen: str | None) -> bytes | JSONResponse:
        """One spoken piece, in the order the client's fallback rules need: no key, switched off, the day's cap, then (dev only) a simulated fault,
        and only then Groq. Everything before the call refuses without touching Groq or the usage table."""
        if not enabled():
            return refuse(503, speech.CODE_NO_KEY)
        if not speech.groq_voice_enabled(services.config):
            return refuse(503, speech.CODE_DISABLED)
        with database() as conn:
            if speech_spent_today(conn, now()) >= float(services.config.discuss["speech_daily_usd"]):
                return refuse(429, speech.CODE_CAP)
            stored = voice.load_settings(conn)["voice"]
        simulated = speech.fault()
        if simulated == "terms":
            return refuse(503, speech.CODE_TERMS)
        if simulated == "slow":  # as if Groq took longer than the first-byte allowance
            speech.sleep(float(services.config.discuss["speech_first_byte_seconds"]) + 0.5)
            return refuse(502, speech.CODE_FAILED, "PIA's voice took too long to answer.")
        if simulated == "fail":
            return refuse(502, speech.CODE_FAILED)
        name = chosen or (stored if stored in speech.VOICES else services.config.discuss.get("voice", speech.DEFAULT_VOICE))
        meter = services.new_meter()
        try:
            return meter.speak(model=services.config.model_for("speak"), voice=name, text=text,
                               first_byte_timeout=float(services.config.discuss["speech_first_byte_seconds"]))
        except LLMTermsRequired:
            return refuse(503, speech.CODE_TERMS)
        except LLMRateLimited:
            return refuse(502, speech.CODE_FAILED, "PIA's voice is busy just now.")
        except LLMTimeout:
            return refuse(502, speech.CODE_FAILED, "PIA's voice took too long to answer.")
        except LLMError:
            return refuse(502, speech.CODE_FAILED)
        finally:
            with database() as conn:
                meter.flush(conn)  # also books a failed attempt

    @app.post("/api/speech/speak")
    async def speak(body: SpeakIn):
        """One short piece of a reply, spoken. Answers `audio/wav`. 422 over `speech_chunk_chars` (the client chunks), 429 `speech_cap` past the day's
        allowance, 503 (`speech_terms_required`, `speech_disabled`, `speech_no_key`) when Groq's voice cannot be used at all, 502 `speech_failed`
        when it failed or did not start within the first-byte allowance. The client falls back to the browser's voice on every refusal."""
        text = speech.clean_text(body.text)
        limit = int(services.config.discuss["speech_chunk_chars"])
        if not text:
            raise HTTPException(422, "There is nothing to say.")
        if len(text) > limit:
            return refuse(422, speech.CODE_TOO_LONG, f"Speak at most {limit} characters at a time.")
        if body.voice is not None and body.voice not in speech.VOICES:
            raise HTTPException(422, "That is not one of PIA's voices.")
        result = await anyio.to_thread.run_sync(lambda: speak_now(text, body.voice))
        if isinstance(result, JSONResponse):
            return result
        return Response(content=result, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    # ---------- create, read, change ----------

    def with_speech(detail: dict) -> dict:
        detail["can_speak"] = speech_available()
        return detail

    @app.post("/api/items/{item_id}/discussions", status_code=201)
    def create_discussion(item_id: int):
        if not enabled():
            raise HTTPException(503, NO_MODEL)
        with database() as conn:
            anchor = must(Anchor.from_item(conn, item_id))
            return with_speech(store.detail_of(conn, store.create(conn, anchor, now())))

    @app.get("/api/items/{item_id}/discussions")
    def discussions_for_item(item_id: int):
        with database() as conn:
            must(conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone())
            return {"discussions": store.list_for_item(conn, item_id)}

    @app.get("/api/discussions")
    def list_discussions(q: str = "", status: str = "active", limit: int = 30, offset: int = 0):
        if status not in store.LIST_STATUSES:
            raise HTTPException(422, "status must be active, archived or all")
        with database() as conn:
            return store.search(conn, q=q[:200], status=status, limit=limit, offset=offset)

    @app.get("/api/discussions/{discussion_id}")
    def get_discussion(discussion_id: int):
        with database() as conn:
            one(conn, discussion_id)
            return with_speech(store.detail_of(conn, discussion_id))

    @app.patch("/api/discussions/{discussion_id}")
    def patch_discussion(discussion_id: int, body: DiscussionPatch):
        with database() as conn:
            one(conn, discussion_id)
            try:
                if body.title is not None:
                    store.rename(conn, discussion_id, body.title)
                if body.status is not None:
                    store.set_status(conn, discussion_id, body.status)
                if "speak" in body.model_fields_set:
                    store.set_speak(conn, discussion_id, body.speak)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            return with_speech(store.detail_of(conn, discussion_id))

    @app.get("/api/discussions/{discussion_id}/deletion-impact")
    def deletion_impact(discussion_id: int):
        with database() as conn:
            return must(store.deletion_impact(conn, discussion_id), "discussion")

    @app.delete("/api/discussions/{discussion_id}", status_code=204)
    def delete_discussion(discussion_id: int, confirm: bool = False):
        # Deleting also deletes the learning evidence derived from the discussion, so no client path may do it
        # silently: the owner's confirmation in the dialog is passed on as confirm=true, and without it nothing happens.
        if not confirm:
            raise HTTPException(400, "Deleting a discussion also deletes what PIA learned from it. Send confirm=true once the owner has confirmed.")
        if turn.LOCKS.held(discussion_id):
            raise HTTPException(409, "A reply is still being written. Stop it first.")
        with database() as conn:
            must(store.delete_discussion(conn, discussion_id), "discussion")
        return Response(status_code=204)

    @app.post("/api/discussions/{discussion_id}/sources/{source_id}/open", status_code=204)
    def open_source(discussion_id: int, source_id: int):
        """The owner opened a source from the margin. Only records it (learning evidence from it comes with M8)."""
        with database() as conn:
            one(conn, discussion_id)
            must(store.mark_source_opened(conn, discussion_id, source_id, now()), "source")
            learning.record_resource_opened(conn, discussion_id, source_id, now())
        return Response(status_code=204)

    # ---------- the learning record (only ever made when the owner asks) ----------

    def make_record(discussion_id: int) -> dict:
        meter = services.new_meter() if enabled() else None
        with database() as conn:
            return record.generate(conn, meter, services.config, discussion_id, now())

    @app.post("/api/discussions/{discussion_id}/record")
    async def create_record(discussion_id: int):
        """Write (or rewrite) the record from the conversation so far. One model call, on this request only. 404 unknown discussion, 409 when
        there is too little conversation or a reply is still being written, 429 `budget` or `rate_limited` (retryable, with Retry-After), 502 when
        the model failed or answered unusably, 503 without a model."""
        with database() as conn:
            one(conn, discussion_id)
        if turn.LOCKS.held(discussion_id):
            raise HTTPException(409, "A reply is still being written. Make the record once it has finished.")
        try:
            return await anyio.to_thread.run_sync(lambda: make_record(discussion_id))
        except record.RecordRefused as refusal:
            headers = {"Retry-After": str(refusal.retry_after)} if refusal.retry_after else {}
            return JSONResponse({"detail": refusal.message, "code": refusal.code}, status_code=refusal.status, headers=headers)

    @app.get("/api/discussions/{discussion_id}/record")
    def get_record(discussion_id: int):
        with database() as conn:
            one(conn, discussion_id)
            return must(store.record_shape(conn, discussion_id), "record")

    @app.delete("/api/discussions/{discussion_id}/record", status_code=204)
    def delete_record(discussion_id: int):
        """Removes the record only: the conversation and what PIA learned from it are untouched."""
        with database() as conn:
            one(conn, discussion_id)
            must(store.delete_record(conn, discussion_id), "record")
        return Response(status_code=204)

    # ---------- a turn, as a stream of events ----------

    def stream_turn(discussion_id: int, *, text: str | None, input_mode: str = "text") -> StreamingResponse:
        """The caller has checked the discussion and holds its lock; `text` is None for Try again."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        cancel = threading.Event()

        def emit(event: str | None, data: dict | None) -> None:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, (event, data))
            except RuntimeError:  # the event loop is gone (shutdown): nobody is listening
                pass

        def work() -> None:
            released = False

            def finish() -> None:  # the stream ends and the next message may be sent, before any slow follow-up work
                nonlocal released
                if not released:
                    released = True
                    turn.LOCKS.release(discussion_id)
                    emit(None, None)

            try:
                with database() as conn:
                    discussion = store.get(conn, discussion_id)
                    if text is None:
                        owner = store.retryable_owner_message(conn, discussion_id)
                        if owner is None:
                            emit("error", {"code": "internal", "message": "There is nothing to retry.", "retryable": False})
                            return
                    else:
                        owner = turn.save_owner_message(conn, discussion, text, input_mode, now())
                        emit("owner", store.message_shape(owner))
                    meter = services.new_meter()
                    saved = turn.run_turn(conn, meter, services.config, discussion_id, owner["id"], now=now, emit=emit, cancelled=cancel.is_set,
                                          retriever=getattr(services, "retriever", None) or Retriever(services.http, services.config))
                    if saved:
                        turn.write_title(conn, meter, services.config, discussion_id, emit=emit)
                    if saved:
                        turn.FOLLOWUPS.begin()
                    finish()
                    if saved:  # slow, best-effort, after the stream has closed: the next reply benefits
                        try:
                            turn.fold_summary(conn, meter, services.config, discussion_id, now=now)
                        finally:
                            turn.FOLLOWUPS.end()
            except Exception:  # noqa: BLE001 - always end the stream with a clear event
                log.exception("discussion stream failed")
                emit("error", {"code": "internal", "message": "Something went wrong. Try again.", "retryable": True})
            finally:
                finish()

        threading.Thread(target=work, name=f"discussion-{discussion_id}", daemon=True).start()

        async def body():
            try:
                while True:
                    try:
                        event, data = await asyncio.wait_for(queue.get(), KEEPALIVE_SECONDS)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if event is None:
                        break
                    yield turn.sse(event, data)
            finally:
                cancel.set()  # the owner stopped or left: the turn saves what was written as interrupted

        return StreamingResponse(body(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    def begin(discussion_id: int, *, retry: bool) -> None:
        """Checks that must produce a plain HTTP status, not a stream. Leaves the discussion's lock held on success."""
        if not enabled():
            raise HTTPException(503, NO_MODEL)
        with database() as conn:
            discussion = one(conn, discussion_id)
            if discussion["status"] != "active":
                raise HTTPException(409, "This discussion is archived. Unarchive it to continue.")
            if retry and store.retryable_owner_message(conn, discussion_id) is None:
                raise HTTPException(409, "There is nothing to retry.")
        if not turn.LOCKS.acquire(discussion_id):
            raise HTTPException(409, "A reply is still being written.")

    @app.post("/api/discussions/{discussion_id}/messages")
    async def send_message(discussion_id: int, body: MessageIn):
        await anyio.to_thread.run_sync(lambda: begin(discussion_id, retry=False))
        return stream_turn(discussion_id, text=body.text, input_mode=body.input_mode)

    @app.post("/api/discussions/{discussion_id}/retry")
    async def retry_reply(discussion_id: int):
        await anyio.to_thread.run_sync(lambda: begin(discussion_id, retry=True))
        return stream_turn(discussion_id, text=None)
