"""The one place that talks to the network, and the one place that retries.

Retry only what can plausibly succeed later: rate limits (429), server errors
(5xx) and network failures. A 404 or 400 will fail the same way forever.
"""

import logging
import time
from collections.abc import Callable

import httpx

log = logging.getLogger(__name__)

USER_AGENT = "pia-personal-agent/0.1 (personal learning project)"


class SourceError(Exception):
    """A request could not be completed. `status` is the HTTP status of the last response, or None if there
    was none (network failure). Callers use it to tell "the server refused this request" from "the server is down"."""

    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body  # the start of a refusal's response body; never part of the message, never logged


def _retry_delay(response: httpx.Response | None, attempt: int, max_wait: float) -> float:
    """Server-directed wait if given (Retry-After seconds), else 1s, 2s, 4s..."""
    if response is not None:
        header = response.headers.get("Retry-After", "")
        if header.isdigit():
            return min(float(header), max_wait)
    return min(2.0**attempt, max_wait)


def get_with_retry(client: httpx.Client, url: str, *, params: dict | None = None, **options) -> httpx.Response:
    return request_with_retry(client, "GET", url, params=params, **options)


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    retries: int = 3,
    max_wait: float = 30,
    give_up_after: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    **request_kwargs,  # params / json / headers, passed straight to httpx
) -> httpx.Response:
    """Send a request, retrying only failures that can plausibly succeed later.

    `give_up_after`: if the server asks for a longer wait than this many seconds (a spent daily quota, say), fail at
    once instead of retrying early: every early retry is certain to be refused.

    Error messages contain the URL and status only, never headers, so an API key in an
    Authorization header cannot leak into logs or tracebacks.
    """
    last_problem = "no attempt made"
    last_status: int | None = None
    for attempt in range(retries + 1):
        response = None
        try:
            response = client.request(method, url, **request_kwargs)
        except httpx.TransportError as exc:  # timeouts, DNS, connection resets
            last_problem = f"network error: {exc}"
            last_status = None
        else:
            if response.status_code < 400:
                return response
            last_problem = f"HTTP {response.status_code}"
            last_status = response.status_code
            retryable = response.status_code == 429 or response.status_code >= 500
            if not retryable:
                raise SourceError(f"{url}: {last_problem}", status=response.status_code, body=response.text[:2000])

            asked = response.headers.get("Retry-After", "")
            if give_up_after is not None and asked.isdigit() and float(asked) > give_up_after:
                raise SourceError(f"{url}: {last_problem} (the server asked for a wait of {asked}s)", status=last_status)

        if attempt < retries:
            delay = _retry_delay(response, attempt, max_wait)
            log.warning("%s: %s, retrying in %.0fs", url, last_problem, delay)
            sleep(delay)
    raise SourceError(f"{url}: {last_problem} (gave up after {retries + 1} attempts)", status=last_status)
