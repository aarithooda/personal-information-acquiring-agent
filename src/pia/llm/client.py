"""A thin client for Groq's OpenAI-compatible chat API.

An LLM call is just an authenticated HTTP POST, so this reuses our retry layer instead
of pulling in a vendor SDK. The rest of the app depends on the small `LLM` protocol, so
tests use a fake and switching providers later means writing one new class.

The contract: `complete_json` returns a parsed JSON object or raises LLMError. Callers
never see raw HTTP problems, truncated output or non-JSON text.
"""

import json
import re
import time
from collections.abc import Callable, Iterator
from typing import Protocol

import httpx

from pia.http import SourceError, request_with_retry

BASE_URL = "https://api.groq.com/openai/v1"


class LLMError(Exception):
    """The model call failed or returned something unusable. Safe to retry or skip."""


class LLMUnavailable(LLMError):
    """We could not get an answer: network down, rate limited, server error, bad key.
    This says nothing about the input, so it is never held against an item.
    For a stream that broke after it started, `partial` is the text received before the break."""

    partial: str = ""


class LLMRateLimited(LLMUnavailable):
    """Groq said "too many requests" (HTTP 429) and the wait it asked for is longer than a conversation will hold
    for. `retry_after` is that wait in seconds (None when unknown)."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class LLMTooLarge(LLMUnavailable):
    """The request is bigger than the model or the account's tier accepts (HTTP 413). Sending less may work."""


class LLMTermsRequired(LLMUnavailable):
    """Groq refused a model until the organisation's admin accepts its terms in the Groq console (HTTP 400, code `model_terms_required`).
    Nothing PIA does can fix it, so a caller treats the model as unavailable until the owner has accepted them."""


class LLMTimeout(LLMUnavailable):
    """Groq did not start answering in time (a speech request whose first byte took longer than the allowance)."""


class LLMBadOutput(LLMError):
    """We got an answer we cannot use: cut off, not JSON, wrong shape, or empty.
    This MAY be caused by the input, so callers can split a batch to find the culprit."""


class LLM(Protocol):
    def complete_json(
        self,
        *,
        model: str,
        system: str,
        user: str,
        schema_name: str,
        schema: dict,
        max_tokens: int = 4000,
        reasoning_effort: str | None = None,
    ) -> dict: ...


class ChatModel(Protocol):
    """A model that writes prose as a stream of text fragments. Only the answer text is yielded, never reasoning.
    `last_usage` ({input_tokens, output_tokens}) is set when the stream has been read to its end. A failure after
    the first fragment raises LLMUnavailable whose `partial` attribute holds the text received so far."""

    def stream_chat(
        self,
        *,
        model: str,
        messages: list[dict],
        max_tokens: int,
        temperature: float = 0.6,
        reasoning_effort: str | None = "low",
        on_wait: Callable[[float], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        max_wait: float = 20.0,
    ) -> Iterator[str]: ...


class WebSearch(Protocol):
    """A model that can search the open web. Returns candidate pages [{url, title}] taken from the search tool's own results,
    never from the model's prose. After a call `last_usage` (tokens) and `last_tool_calls` ({search, open}) describe what it
    spent, whether or not the search then counted as a success."""

    def web_search(self, *, model: str, query: str, max_results: int = 6, timeout: float = 45.0) -> list[dict]: ...


class SpeechModel(Protocol):
    """A model that turns speech into text. `transcribe` returns {"text", "seconds"} (seconds of audio, as the provider measured it).
    Raises LLMRateLimited (busy free tier), LLMUnavailable (cannot be reached, refused) or LLMBadOutput (an answer that cannot be used).
    The audio is passed as bytes and is never stored."""

    def transcribe(self, *, model: str, audio: bytes, content_type: str, prompt: str = "", language: str = "en") -> dict: ...

    def speak(self, *, model: str, voice: str, text: str, first_byte_timeout: float = 4.0) -> bytes:
        """Text to speech: returns `text` (at most 200 characters) spoken in `voice` as WAV bytes. Raises LLMTermsRequired (the model's terms are not accepted),
        LLMRateLimited (busy), LLMTimeout (no first byte in time), LLMUnavailable (cannot be reached, refused) or LLMBadOutput (an empty answer)."""
        ...


STREAM_RETRIES = 2  # extra attempts before the first byte for network errors and 5xx; someone is waiting for this reply
STREAM_BACKOFF_CAP = 4.0
DEFAULT_RATE_LIMIT_WAIT = 20.0  # seconds of waiting on a 429 that a conversation will tolerate
WAIT_SLICE = 0.25  # waits are taken in slices so Stop is noticed quickly
_TRY_AGAIN_IN = re.compile(r"try again in ([0-9.]+)\s*(ms|s)", re.I)


def _retry_after_seconds(response: httpx.Response, message: str) -> float | None:
    """How long Groq asks us to wait: the Retry-After header (seconds), else the 'try again in 46.5s' in its message."""
    header = response.headers.get("retry-after", "").strip()
    try:
        return max(0.0, float(header))
    except ValueError:
        pass
    found = _TRY_AGAIN_IN.search(message or "")
    if found:
        value = float(found.group(1))
        return value / 1000 if found.group(2).lower() == "ms" else value
    return None


SPEAK_FIRST_BYTE_SECONDS = 4.0  # spoken replies: a voice that has not started answering by now is "too slow" and the browser's voice takes over
TRANSCRIBE_TIMEOUT = 30.0
NO_SPEECH_LIMIT = 0.9  # a segment whose `no_speech_prob` is above this is treated as silence
TRANSCRIBE_RETRIES = 1 # one more try after a network error or 5xx: someone is waiting, but a recording is easy to lose
AUDIO_FILE_TYPES = {"webm": "webm", "ogg": "ogg", "opus": "ogg", "mp4": "mp4", "m4a": "m4a", "mpeg": "mp3", "mp3": "mp3", "wav": "wav", "x-wav": "wav", "wave": "wav", "flac": "flac"}


def audio_filename(content_type: str) -> str:
    """The file name Groq sees: it decides the format from the extension, so it comes from the MIME type ('audio/webm;codecs=opus' -> clip.webm)."""
    subtype = content_type.split(";")[0].strip().lower().partition("/")[2]
    return "clip." + AUDIO_FILE_TYPES.get(subtype, "webm")


def _error_message(response: httpx.Response) -> str:
    try:
        data = json.loads(response.read() or b"{}")
        error = data.get("error") if isinstance(data, dict) else None
        return str(error.get("message", "")) if isinstance(error, dict) else ""
    except (ValueError, httpx.HTTPError):
        return ""


def _error_parts(response: httpx.Response) -> tuple[str, str]:
    """(code, message) of a Groq error body; empty strings when the body is not the usual {"error": {...}}."""
    try:
        error = json.loads(response.read() or b"{}").get("error")
    except (ValueError, httpx.HTTPError, AttributeError):
        return "", ""
    if not isinstance(error, dict):
        return "", ""
    return str(error.get("code") or ""), str(error.get("message") or "")


WEB_MAX_CANDIDATES = 6
WEB_TIMEOUT = 45.0
WEB_MAX_REPLY_TOKENS = 500
WEB_SEARCH_SYSTEM = (
    "You search the open web for a student. Run one search for the topic. Open a page only if the results do not already make "
    "clear which pages matter, and never open more than two. Then reply in at most 80 words saying what the pages say. "
    "Do not answer from memory.")


def _search_results(tools: list) -> list[dict]:
    """{url, title} for every page in the tool results, `browser.search` hits before `browser.open` pages, each URL once."""
    ordered = sorted((tool for tool in tools if isinstance(tool, dict)), key=lambda tool: 0 if tool.get("name") == "browser.search" else 1)
    found: list[dict] = []
    seen: set[str] = set()
    for tool in ordered:
        results = (tool.get("search_results") or {}).get("results") if isinstance(tool.get("search_results"), dict) else None
        for result in results or []:
            if not isinstance(result, dict):
                continue
            url, title = result.get("url"), result.get("title")
            if not isinstance(url, str) or not url.strip().lower().startswith(("http://", "https://")) or url.strip() in seen:
                continue
            seen.add(url.strip())
            found.append({"url": url.strip(), "title": " ".join(title.split())[:300] if isinstance(title, str) else ""})
    return found


class GroqClient:
    def __init__(
        self,
        api_key: str,
        http: httpx.Client,
        *,
        base_url: str = BASE_URL,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._api_key = api_key
        self._http = http
        self._url = f"{base_url}/chat/completions"
        self._transcribe_url = f"{base_url}/audio/transcriptions"
        self._speech_url = f"{base_url}/audio/speech"
        self._sleep = sleep
        self.last_usage: dict | None = None  # token counts of the most recent successful call
        self.last_finish_reason: str | None = None  # 'stop' or 'length' for the most recent stream
        self.last_tool_calls: dict | None = None  # {"search": n, "open": n}: what the most recent web search ran (its tool fee is computed from this)

    def complete_json(
        self,
        *,
        model: str,
        system: str,
        user: str,
        schema_name: str,
        schema: dict,
        max_tokens: int = 4000,
        reasoning_effort: str | None = None,
        retries: int = 4,  # extra attempts after a 429 or 5xx; a caller that must not keep anyone waiting (a title) passes 0
    ) -> dict:
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            # Strict mode = constrained decoding: the model can only emit tokens that fit
            # the schema, which is much stronger than asking nicely for JSON in the prompt.
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
            "max_completion_tokens": max_tokens,
            "temperature": 0,  # classification should be as repeatable as possible
        }
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort

        try:
            response = request_with_retry(
                self._http,
                "POST",
                self._url,
                json=body,
                headers={"Authorization": f"Bearer {self._api_key}"},
                retries=retries,
                max_wait=60,
                sleep=self._sleep,
            )
        except SourceError as exc:
            if exc.status == 429:  # a caller that passed retries=0 (a learning record) tells "busy, try again" from "broken"
                raise LLMRateLimited("Groq's free tier is busy.") from exc
            if exc.status == 413:
                raise LLMTooLarge("That request is larger than Groq allows for this model.") from exc
            raise LLMUnavailable(f"Groq request failed: {exc}") from exc
        try:  # token counts for the platform's cost meter; absent or odd usage is simply not recorded
            usage = response.json().get("usage") or {}
            self.last_usage = {"input_tokens": int(usage.get("prompt_tokens", 0)), "output_tokens": int(usage.get("completion_tokens", 0))}
        except (ValueError, TypeError, AttributeError):
            self.last_usage = None
        return self._extract_json(response)

    # ---------- speech to text ----------

    def transcribe(self, *, model: str, audio: bytes, content_type: str, prompt: str = "", language: str = "en") -> dict:
        """Transcribe one recording (multipart upload, `verbose_json` so the audio's duration comes back for the cost meter).

        `prompt` is Whisper's vocabulary hint (at most 224 tokens, built by the caller). Returns {"text", "seconds"}; `seconds` falls back
        to 0.0 when Groq's answer has no usable duration. A 429 is not waited out (the owner is looking at the page): it raises
        LLMRateLimited with the wait Groq asked for. The audio bytes live only in this call."""
        data = {"model": model, "response_format": "verbose_json", "language": language, "temperature": "0"}
        if prompt:
            data["prompt"] = prompt
        files = {"file": (audio_filename(content_type), audio, content_type.split(";")[0].strip() or "audio/webm")}
        attempt = 0
        while True:
            try:
                response = self._http.post(self._transcribe_url, data=data, files=files, headers={"Authorization": f"Bearer {self._api_key}"}, timeout=TRANSCRIBE_TIMEOUT)
            except httpx.TransportError as exc:
                if attempt < TRANSCRIBE_RETRIES:
                    attempt += 1
                    self._sleep(1.0)
                    continue
                raise LLMUnavailable(f"Groq request failed: network error ({exc.__class__.__name__})") from exc
            status = response.status_code
            if status < 400:
                break
            message = _error_message(response)
            if status == 429:
                raise LLMRateLimited("Groq's free tier is busy.", retry_after=_retry_after_seconds(response, message))
            if status == 413:
                raise LLMTooLarge("The recording is too large for Groq.")
            if status == 400:
                raise LLMBadOutput("Groq could not read that recording.")
            if status >= 500 and attempt < TRANSCRIBE_RETRIES:
                attempt += 1
                self._sleep(1.0)
                continue
            raise LLMUnavailable(f"Groq request failed: HTTP {status}")
        try:
            body = response.json()
            text = body["text"]
        except (ValueError, KeyError, TypeError) as exc:
            raise LLMBadOutput(f"unexpected response shape from Groq: {exc!r}") from exc
        if not isinstance(text, str):
            raise LLMBadOutput("Groq returned no text")
        try:
            seconds = max(0.0, float(body.get("duration") or 0.0))
        except (TypeError, ValueError):
            seconds = 0.0
        segments = [s for s in (body.get("segments") or []) if isinstance(s, dict)]
        if segments and all(isinstance(s.get("no_speech_prob"), (int, float)) and s["no_speech_prob"] > NO_SPEECH_LIMIT for s in segments):
            text = ""  # Whisper writes "Thank you." over silence; when it says every segment is probably not speech, believe it
        return {"text": " ".join(text.split()), "seconds": seconds}

    # ---------- text to speech ----------

    def speak(self, *, model: str, voice: str, text: str, first_byte_timeout: float = SPEAK_FIRST_BYTE_SECONDS) -> bytes:
        """Speak one short piece of text (at most 200 characters; the caller keeps to 190) and return it as WAV bytes (the only format Groq's
        voice writes). No retries and no rate-limit wait: someone is listening, and the caller's fallback (the browser's voice) is the retry.

        The answer must begin within `first_byte_timeout` seconds (LLMTimeout otherwise). A 400 with `model_terms_required` raises LLMTermsRequired
        (the owner has not accepted the model's terms yet), a 429 LLMRateLimited, any other failure LLMUnavailable, an empty body LLMBadOutput."""
        body = {"model": model, "voice": voice, "input": text, "response_format": "wav"}
        try:
            response = self._http.post(self._speech_url, json=body, headers={"Authorization": f"Bearer {self._api_key}"},
                                       timeout=httpx.Timeout(10.0, read=first_byte_timeout))
        except httpx.TimeoutException as exc:
            raise LLMTimeout(f"Groq's voice did not start within {first_byte_timeout:g} seconds") from exc
        except httpx.TransportError as exc:
            raise LLMUnavailable(f"Groq request failed: network error ({exc.__class__.__name__})") from exc
        status = response.status_code
        if status >= 400:
            code, message = _error_parts(response)
            if status == 400 and code == "model_terms_required":
                raise LLMTermsRequired("Groq's voice needs its terms accepted in the Groq console.")
            if status == 429:
                raise LLMRateLimited("Groq's voice is busy.", retry_after=_retry_after_seconds(response, message))
            raise LLMUnavailable(f"Groq request failed: HTTP {status}")
        if not response.content:
            raise LLMBadOutput("Groq's voice returned no audio")
        return response.content

    # ---------- web search ----------

    def web_search(self, *, model: str, query: str, max_results: int = WEB_MAX_CANDIDATES, timeout: float = WEB_TIMEOUT) -> list[dict]:
        """One non-streamed call to a model with Groq's built-in `browser_search` tool (and no other tool: the combination is not
        supported). The candidates are the pages in `executed_tools[].search_results.results`, searches first, de-duplicated, each
        {url, title}. The model's prose is ignored entirely (in M0 two of five URLs it wrote were not in any tool result), and its
        reasoning is never read. No retries: a search that fails is recorded as failed and the next question may try again.

        Raises LLMBadOutput when the model's reply is empty (it kept searching and never answered) or when no page came back, and
        LLMUnavailable when Groq could not be reached or refused (a 429 included). Tokens and tool use are noted in `last_usage` and
        `last_tool_calls` before either is raised, because a failed search is still paid for."""
        self.last_usage, self.last_tool_calls = None, None
        body = {
            "model": model,
            "messages": [{"role": "system", "content": WEB_SEARCH_SYSTEM}, {"role": "user", "content": query}],
            "tools": [{"type": "browser_search"}], "tool_choice": "required", "reasoning_effort": "low",
            "max_completion_tokens": WEB_MAX_REPLY_TOKENS, "temperature": 0.2,
        }
        try:
            response = request_with_retry(self._http, "POST", self._url, json=body, headers={"Authorization": f"Bearer {self._api_key}"},
                                          retries=0, max_wait=1, sleep=self._sleep, timeout=timeout)
        except SourceError as exc:
            raise LLMUnavailable(f"Groq request failed: {exc}") from exc
        try:
            data = response.json()
            message = data["choices"][0]["message"]
            tools = message.get("executed_tools") or []
            usage = data.get("usage") or {}
            self.last_usage = {"input_tokens": int(usage.get("prompt_tokens", 0)), "output_tokens": int(usage.get("completion_tokens", 0))}
            content = message.get("content")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise LLMBadOutput(f"unexpected response shape from Groq: {exc!r}") from exc
        names = [tool.get("name") for tool in tools if isinstance(tool, dict)]
        self.last_tool_calls = {"search": names.count("browser.search"), "open": names.count("browser.open")}
        if not isinstance(content, str) or not content.strip():
            raise LLMBadOutput("the web search ended without an answer")
        found = _search_results(tools)[: max(1, max_results)]
        if not found:
            raise LLMBadOutput("the web search returned no pages")
        return found

    # ---------- streaming ----------

    def stream_chat(
        self,
        *,
        model: str,
        messages: list[dict],
        max_tokens: int,
        temperature: float = 0.6,
        reasoning_effort: str | None = "low",
        on_wait: Callable[[float], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        max_wait: float = DEFAULT_RATE_LIMIT_WAIT,
    ) -> Iterator[str]:
        """Stream a reply, yielding only the answer text (`delta.content`); reasoning fields are never read out.

        Before the first byte, network errors and 5xx are retried with a short backoff, and a 429 is waited out when
        Groq asks for no more than `max_wait` seconds (`on_wait(seconds)` is called first so the caller can tell the
        owner); a longer wait raises LLMRateLimited and a 413 raises LLMTooLarge. After the first byte nothing is
        retried: a broken stream raises LLMUnavailable carrying the text received so far in `.partial`.
        """
        body = {
            "model": model, "messages": messages, "stream": True, "stream_options": {"include_usage": True},
            "max_completion_tokens": max_tokens, "temperature": temperature,
        }
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort
        self.last_usage = None
        self.last_finish_reason = None
        opened = self._open_stream(body, on_wait, cancelled, max_wait)
        if opened is None:  # cancelled while waiting
            return
        manager, response = opened
        received: list[str] = []
        finish_reason, saw_done, usage = None, False, None

        def broken(why: str) -> LLMUnavailable:
            failure = LLMUnavailable(why)
            failure.partial = "".join(received)
            return failure

        try:
            for line in response.iter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    saw_done = True
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError as exc:
                    raise broken("Groq sent an unreadable stream chunk") from exc
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("error"):
                    detail = chunk["error"].get("message", "") if isinstance(chunk["error"], dict) else str(chunk["error"])
                    raise broken(f"Groq reported an error mid-reply: {detail[:160]}")
                found = chunk.get("usage") or (chunk.get("x_groq") or {}).get("usage")
                if isinstance(found, dict):
                    usage = found
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    text = delta.get("content")  # delta.reasoning and delta.channel are deliberately ignored
                    if isinstance(text, str) and text:
                        received.append(text)
                        yield text
                    finish_reason = choice.get("finish_reason") or finish_reason
        except httpx.HTTPError as exc:  # transport failure after the stream started (timeout, reset, decode)
            raise broken(f"the connection to Groq broke mid-reply ({exc.__class__.__name__})") from exc
        finally:
            manager.__exit__(None, None, None)
        if usage:
            try:
                self.last_usage = {"input_tokens": int(usage.get("prompt_tokens", 0)), "output_tokens": int(usage.get("completion_tokens", 0))}
            except (TypeError, ValueError):
                self.last_usage = None
        self.last_finish_reason = finish_reason
        if not saw_done and finish_reason is None:
            raise broken("the reply from Groq ended before it was finished")

    def _open_stream(self, body: dict, on_wait, cancelled, max_wait: float):
        """Open the streaming response, handling everything that can go wrong before the first byte.
        Returns (context manager, response), or None if the caller cancelled while a rate-limit wait was running."""
        waited = 0.0
        attempt = 0
        while True:
            manager = self._http.stream("POST", self._url, json=body, headers={"Authorization": f"Bearer {self._api_key}"})
            try:
                response = manager.__enter__()
            except httpx.TransportError as exc:
                if attempt < STREAM_RETRIES:
                    self._sleep(min(2.0**attempt, STREAM_BACKOFF_CAP))
                    attempt += 1
                    continue
                raise LLMUnavailable(f"Groq request failed: network error ({exc.__class__.__name__})") from exc
            if response.status_code < 400:
                return manager, response
            message = _error_message(response)
            status = response.status_code
            retry_after = _retry_after_seconds(response, message)
            manager.__exit__(None, None, None)
            if status == 413:
                raise LLMTooLarge("The request was too large for Groq's current limits.")
            if status == 429:
                delay = retry_after if retry_after is not None else 5.0
                if waited + delay > max_wait:
                    raise LLMRateLimited("Groq's rate limit is reached.", retry_after=retry_after)
                if on_wait:
                    on_wait(delay)
                if not self._wait(delay, cancelled):
                    return None
                waited += delay
                continue
            if status >= 500 and attempt < STREAM_RETRIES:
                self._sleep(min(2.0**attempt, STREAM_BACKOFF_CAP))
                attempt += 1
                continue
            raise LLMUnavailable(f"Groq request failed: HTTP {status}")

    def _wait(self, seconds: float, cancelled) -> bool:
        """Wait in short slices so Stop is noticed. Returns False if the caller cancelled."""
        remaining = seconds
        while remaining > 0:
            if cancelled and cancelled():
                return False
            step = min(WAIT_SLICE, remaining)
            self._sleep(step)
            remaining -= step
        return not (cancelled and cancelled())

    @staticmethod
    def _extract_json(response: httpx.Response) -> dict:
        try:
            choice = response.json()["choices"][0]
            content = choice["message"]["content"]
            finish_reason = choice.get("finish_reason")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMBadOutput(f"unexpected response shape from Groq: {exc!r}") from exc

        if finish_reason == "length":
            raise LLMBadOutput("model output was cut off (hit the token limit)")
        if not content or not content.strip():
            raise LLMBadOutput("model returned empty content")
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise LLMBadOutput(f"model returned invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise LLMBadOutput("model returned JSON that is not an object")
        return data
