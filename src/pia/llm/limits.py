"""Request-size preflight and a per-provider rate limiter (rpm, tpm, tpd).

Providers differ: a free tier may allow 8,000 tokens per request and per minute, a paid tier far more. These are
per-provider SETTINGS (`max_request_tokens`, `rpm`, `tpm`, `tpd`; 0 = no local limit), not code. The limiter is
in-process: one per provider, shared by every thread through the object that owns the adapters. It never sleeps
while holding its lock, and time and sleep are injected so tests need no real waiting.
"""

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import date

from pia.llm.errors import LLMBadOutput, LLMUnavailable

WINDOW = 60.0


def estimate_tokens(*texts: str) -> int:
    """A cheap, deliberately conservative estimate: characters / 3 (real text averages nearer 4)."""
    return math.ceil(sum(len(t) for t in texts) / 3)


def preflight(*, provider: str, max_request_tokens: int, system: str, user: str, max_tokens: int) -> int:
    """Refuse a request that cannot fit the provider's per-request limit, before any call is made. Raises
    LLMBadOutput so the caller splits the batch (the same way it handles a 413 from the provider).
    Returns the input-token estimate."""
    estimate = estimate_tokens(system, user)
    if max_request_tokens and estimate + max_tokens > max_request_tokens:
        raise LLMBadOutput(
            f"request too large for {provider}: about {estimate} input + {max_tokens} output tokens, limit {max_request_tokens}"
        )
    return estimate


class RateLimiter:
    def __init__(self, *, rpm: int = 0, tpm: int = 0, tpd: int = 0, name: str = "provider",
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 today: Callable[[], date] = date.today):
        self.rpm, self.tpm, self.tpd, self.name = rpm, tpm, tpd, name
        self._clock, self._sleep, self._today = clock, sleep, today
        self._lock = threading.Lock()
        self._sent: deque[list] = deque()  # [ticket, time, tokens] for calls in the last minute
        self._day = today()
        self._day_tokens = 0
        self._next_ticket = 0

    @property
    def active(self) -> bool:
        return bool(self.rpm or self.tpm or self.tpd)

    def tokens_today(self) -> int:
        with self._lock:
            self._roll_day()
            return self._day_tokens

    def _roll_day(self) -> None:
        today = self._today()
        if today != self._day:
            self._day, self._day_tokens = today, 0

    def acquire(self, estimate: int) -> int:
        """Wait (never longer than needed) until a call of about `estimate` tokens fits the per-minute limits.
        Raises LLMUnavailable once the daily token limit is spent. Returns a ticket for `record`."""
        while True:
            with self._lock:
                self._roll_day()
                if self.tpd and self._day_tokens >= self.tpd:
                    raise LLMUnavailable(f"daily token limit for {self.name} reached ({self._day_tokens} of {self.tpd}); "
                                         "calls resume tomorrow or when the limit is raised")
                now = self._clock()
                while self._sent and now - self._sent[0][1] >= WINDOW:
                    self._sent.popleft()
                wait = 0.0
                if self.rpm and len(self._sent) >= self.rpm:
                    wait = WINDOW - (now - self._sent[0][1])
                if self.tpm and self._sent:
                    used = sum(entry[2] for entry in self._sent)
                    if used + estimate > self.tpm:
                        # wait until enough of the oldest calls have aged out of the window
                        needed, freed = used + estimate - self.tpm, 0
                        for _, at, tokens in self._sent:
                            freed += tokens
                            if freed >= needed:
                                break
                        wait = max(wait, WINDOW - (now - at))
                if wait <= 0:
                    self._next_ticket += 1
                    self._sent.append([self._next_ticket, now, estimate])
                    return self._next_ticket
            self._sleep(max(wait, 0.01))

    def record(self, ticket: int, actual: int | None) -> None:
        """Swap the estimate for the real token count when the provider reported one, and add it to today's total.
        A failed call is recorded with 0: it still counted as a request."""
        with self._lock:
            tokens = 0
            for entry in self._sent:
                if entry[0] == ticket:
                    if actual is not None:
                        entry[2] = actual
                    tokens = entry[2]
                    break
            else:  # aged out of the window while the call ran
                tokens = actual or 0
            self._roll_day()
            self._day_tokens += tokens
