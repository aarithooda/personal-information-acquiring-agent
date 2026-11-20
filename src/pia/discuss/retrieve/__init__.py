"""Retrieval: find sources for one turn of a discussion (SPEC 5.6 steps 5 and 5.7).

A *source registry* says which adapters exist, which needs each serves, and whether it is switched on; the switches
and key names live in config/models.toml `[discuss.sources]`, so a source is added or turned off without touching the
turn code. `Retriever.run` then:

 1. runs the library adapter on the turn's own connection (local, instant),
 2. runs the enabled network adapters side by side (8 s each, 15 s in all; a slow or failing one is reported, never fatal),
 3. merges duplicates (same URL, DOI or arXiv id, even across arXiv and OpenAlex),
 4. ranks what is left (fit to the need, then overlap with the queries, then recency for `current`) and keeps at most
    `max_new_sources` that are new to the discussion.

Nothing here writes to the database; the caller numbers and stores what comes back (`store.add_sources`).
"""

import logging
import math
import os
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime
from types import ModuleType

import httpx

from pia.acquire.safefetch import RobotsCache
from pia.config import PROJECT_ROOT, ConfigError, _find_key
from pia.discuss.retrieve import arxiv, library, openalex, semantic_scholar, web, wikipedia
from pia.discuss.retrieve.base import AdapterError, Candidate, Context, RateLimited, arxiv_id_from, doi_from, keywords
from pia.intel.usage import WEB_TASK, web_searches_today
from pia.normalize import canonicalize_url

log = logging.getLogger(__name__)

NEEDS = ("library", "papers", "background", "current")
MAX_QUERIES_PER_ADAPTER = {"arxiv": 2, "openalex": 2, "semantic_scholar": 1, "wikipedia": 1}  # arXiv's 3 s throttle and S2's one-call rule
PER_ADAPTER_CAP = 3        # one adapter may not fill the whole list while others found something
LIBRARY_CAP = 2
FIT = {  # how well an adapter's kind of source suits what the router said was needed (higher is better)
    "papers": {"arxiv": 3, "openalex": 3, "semantic_scholar": 3, "library": 2, "wikipedia": 0, "web": 1},
    "background": {"wikipedia": 3, "library": 2, "arxiv": 1, "openalex": 1, "semantic_scholar": 1, "web": 1},
    "current": {"web": 3, "arxiv": 2, "openalex": 2, "semantic_scholar": 2, "library": 1, "wikipedia": 1},
    "library": {"library": 3},
}
PRIORITY = ("arxiv", "openalex", "semantic_scholar", "library", "wikipedia", "web")  # which duplicate's URL and text is kept
LABELS = {"library": "your library", "arxiv": "arXiv", "openalex": "OpenAlex", "semantic_scholar": "Semantic Scholar", "wikipedia": "Wikipedia", "web": "the web"}
COOLDOWN_FLOOR = 10.0      # a 429 with no stated wait still pauses the source this long


@dataclass(frozen=True)
class SourceSpec:
    name: str
    needs: tuple[str, ...]            # the needs it serves ("library" serves every one and is always on)
    module: ModuleType | None
    key_env: str = ""
    key_required: bool = False
    default_enabled: bool = True

    @property
    def label(self) -> str:
        return LABELS[self.name]


REGISTRY: dict[str, SourceSpec] = {spec.name: spec for spec in (
    SourceSpec("library", NEEDS, library, default_enabled=True),
    SourceSpec("arxiv", ("papers", "current"), arxiv),
    SourceSpec("openalex", ("papers", "current"), openalex, key_env="OPENALEX_API_KEY"),
    SourceSpec("semantic_scholar", ("papers", "current"), semantic_scholar, key_env="S2_API_KEY", key_required=True),
    SourceSpec("wikipedia", ("background", "current"), wikipedia, default_enabled=False),
    SourceSpec("web", ("current",), web),
)}
WEB_PAGES_SECONDS = 12.0   # on top of the search call's own timeout: time to open and read the pages it names

# When an adapter answers 429, it is left alone until this time (monotonic seconds), across turns and discussions.
COOLDOWNS: dict[str, float] = {}


def lookup_key(name: str, environ: Mapping[str, str], root=PROJECT_ROOT) -> str | None:
    """An optional API key: the environment first, then the project's git-ignored .env files. None when there is none."""
    if not name:
        return None
    try:
        return _find_key((name,), root, environ, "")[0]
    except ConfigError:
        return None


@dataclass
class Retrieved:
    new: list[Candidate] = field(default_factory=list)       # at most max_new_sources, best first, none already in the discussion
    known: list[int] = field(default_factory=list)           # ordinals of earlier sources that this search found again
    searched: list[dict] = field(default_factory=list)       # [{adapter, query, count, error?}]
    adapters: list[str] = field(default_factory=list)        # names that were actually asked
    found: int = 0                                           # results before merging and ranking
    errors: int = 0


class Retriever:
    def __init__(self, http: httpx.Client, config, *, environ: Mapping[str, str] | None = None, root=PROJECT_ROOT,
                 clock: Callable[[], float] = time.monotonic, resolver=None):
        self.http, self.config, self.root, self._clock = http, config, root, clock
        self.resolver = resolver       # DNS lookup for the web adapter's page fetches; None means the system's (tests pass a fake)
        self.robots = RobotsCache()    # robots.txt per site, fetched once and kept for the life of the process
        self.environ = os.environ if environ is None else environ

    # ---------- which adapters ----------

    def _settings(self, name: str) -> dict:
        configured = (self.config.discuss.get("sources") or {}).get(name)
        return configured if isinstance(configured, dict) else {}

    def key_for(self, spec: SourceSpec) -> str | None:
        env = self._settings(spec.name).get("key_env", spec.key_env)
        return lookup_key(env, self.environ, self.root) if env else None

    def enabled(self, spec: SourceSpec) -> bool:
        """Library is always on. Another adapter needs `enabled = true` (its default, unless the registry says off) and,
        when it requires a key, that key to exist, so a missing key means it is never called."""
        if spec.name == "library":
            return True
        settings = self._settings(spec.name)
        if settings.get("enabled", spec.default_enabled) is not True:
            return False
        return not (settings.get("key_required", spec.key_required) is True and not self.key_for(spec))

    def plan(self, needs: list[str]) -> list[SourceSpec]:
        wanted = [need for need in needs if need in NEEDS] or ["papers"]
        return [spec for spec in REGISTRY.values() if self.enabled(spec) and (spec.name == "library" or any(need in spec.needs for need in wanted))]

    # ---------- one turn ----------

    def run(self, conn: sqlite3.Connection, *, needs: list[str], queries: list[str], existing: list[sqlite3.Row], now: datetime,
            exclude_item: int | None = None, meter=None) -> Retrieved:
        discuss = self.config.discuss
        each, total = float(discuss.get("source_timeout_seconds", 8)), float(discuss.get("retrieval_timeout_seconds", 15))
        web_search_seconds = float(discuss.get("web_timeout_seconds", 45))
        limit = int(discuss.get("max_new_sources", 5))
        out = Retrieved()
        pooled: list[SourceSpec] = []
        results: dict[str, list[Candidate]] = {}
        for spec in self.plan(needs):
            out.adapters.append(spec.name)
            if spec.module is library:
                results[spec.name] = self._run_library(conn, queries, exclude_item, out)
            elif spec.name == "web" and self._web_blocked(conn, meter, queries, now, out):
                continue
            elif self._paused(spec, queries, out):
                continue
            else:
                pooled.append(spec)
        if any(spec.name == "web" for spec in pooled):  # the web search is slow (10 to 45 s): it gets its own, longer allowance
            total = max(total, web_search_seconds + WEB_PAGES_SECONDS + 2)
        if pooled:
            self._run_pool(pooled, queries, now, each, total, results, out, extras={"web": self._web_extras(meter)} if meter is not None else {},
                           web_budget=web_search_seconds + WEB_PAGES_SECONDS)
        out.found = sum(len(found) for found in results.values())
        merged = merge([c for spec in REGISTRY for c in results.get(spec, [])])
        self._rank_and_keep(merged, queries, needs, existing, limit, now, out)
        return out

    def _run_library(self, conn, queries, exclude_item, out: Retrieved) -> list[Candidate]:
        found: list[Candidate] = []
        for query in queries:
            try:
                hits = library.search(conn, query, 5, exclude_item=exclude_item)
            except sqlite3.Error:
                log.exception("library search failed")
                out.searched.append({"adapter": "library", "query": query, "count": 0, "error": "could not be searched"})
                out.errors += 1
                continue
            found += hits
            out.searched.append({"adapter": "library", "query": query, "count": len(hits)})
        return found

    def _web_blocked(self, conn, meter, queries: list[str], now: datetime, out: Retrieved) -> bool:
        """The daily cap on web searches (counted from llm_usage) and the no-model case. Returns True when the web adapter must be
        skipped, after noting why in the search line."""
        cap = int(self.config.discuss.get("web_searches_per_day", 10))
        query = queries[0] if queries else ""
        if meter is None:
            out.searched.append({"adapter": "web", "query": query, "count": 0, "error": "is not available"})
        elif web_searches_today(conn, now) >= cap:
            out.searched.append({"adapter": "web", "query": query, "count": 0, "capped": True,
                                 "error": f"could not be checked today (PIA's limit of {cap} web searches a day is used up)"})
        else:
            return False
        out.errors += 1
        return True

    def _web_extras(self, meter) -> dict:
        discuss = self.config.discuss
        model = self.config.model_for("web_search")
        limit, timeout = int(discuss.get("web_max_candidates", 6)), float(discuss.get("web_timeout_seconds", 45))
        return {"web_search": lambda query: meter.web_search(model=model, query=query, max_results=limit, timeout=timeout),
                "mark_failed": lambda why: meter.mark_failed(WEB_TASK, why), "resolver": self.resolver, "robots": self.robots, "max_candidates": limit,
                "timeout": timeout}

    def _paused(self, spec: SourceSpec, queries: list[str], out: Retrieved) -> bool:
        until = COOLDOWNS.get(spec.name, 0.0)
        left = until - self._clock()
        if left <= 0:
            return False
        out.searched.append({"adapter": spec.name, "query": queries[0] if queries else "", "count": 0,
                             "error": f"was busy a moment ago, so PIA left it alone (about {round(left)} s more)"})
        out.errors += 1
        return True

    def _run_pool(self, specs, queries, now, each, total, results, out: Retrieved, *, extras=None, web_budget: float = 0.0) -> None:
        extras = extras or {}
        pool = ThreadPoolExecutor(max_workers=len(specs), thread_name_prefix="discuss-search")
        futures = {pool.submit(self._run_adapter, spec, queries, now, web_budget if spec.name == "web" else each, extras.get(spec.name)): spec for spec in specs}
        done, pending = wait(futures, timeout=total)
        pool.shutdown(wait=False, cancel_futures=True)  # a straggler finishes on its own (each request has a timeout) and is ignored
        for future in done:
            spec = futures[future]
            found, searched = future.result()
            results[spec.name] = found
            out.searched += searched
            out.errors += sum(1 for entry in searched if entry.get("error"))
        for future in pending:
            out.searched.append({"adapter": futures[future].name, "query": queries[0] if queries else "", "count": 0, "error": "did not answer in time"})
            out.errors += 1

    def _run_adapter(self, spec: SourceSpec, queries: list[str], now: datetime, each: float, extra: dict | None = None) -> tuple[list[Candidate], list[dict]]:
        """Runs in a pool thread; never raises. Returns (candidates, [searched entries])."""
        extra = dict(extra or {})
        ctx = Context(http=self.http, environ=self.environ, now=now, deadline=self._clock() + each, timeout=extra.pop("timeout", each), key=self.key_for(spec), **extra)
        found: list[Candidate] = []
        searched: list[dict] = []
        for query in queries[: MAX_QUERIES_PER_ADAPTER.get(spec.name, 1)]:
            try:
                hits = spec.module.search(ctx, query, 5)
            except RateLimited as exc:
                COOLDOWNS[spec.name] = self._clock() + max(COOLDOWN_FLOOR, exc.retry_after or 0.0)
                wait_note = f" (it asked for {round(exc.retry_after)} s)" if exc.retry_after else ""
                searched.append({"adapter": spec.name, "query": query, "count": 0, "error": f"is busy right now, so PIA skipped it this time{wait_note}"})
                break
            except AdapterError as exc:
                searched.append({"adapter": spec.name, "query": query, "count": 0, "error": str(exc), **({"dropped": ctx.dropped} if ctx.dropped else {})})
                break
            except Exception:  # noqa: BLE001 - an adapter bug must not fail the turn
                log.exception("source adapter %s failed", spec.name)
                searched.append({"adapter": spec.name, "query": query, "count": 0, "error": "could not be searched"})
                break
            for hit in hits:
                hit.adapter, hit.queries = spec.name, [query]
            found += hits
            searched.append({"adapter": spec.name, "query": query, "count": len(hits), **({"dropped": ctx.dropped} if ctx.dropped else {})})
        return found, searched

    def _rank_and_keep(self, merged: list[Candidate], queries, needs, existing, limit, now: datetime, out: Retrieved) -> None:
        known = _existing_keys(existing)
        fresh: list[Candidate] = []
        for candidate in merged:
            ordinal = next((known[key] for key in keys_of(candidate) if key in known), None)
            if ordinal is None:
                fresh.append(candidate)
            elif ordinal not in out.known:
                out.known.append(ordinal)
        ranked = sorted(fresh, key=lambda c: (-score(c, queries, needs, now), _priority(c)))
        kept: list[Candidate] = []
        per: dict[str, int] = {}
        for strict in (True, False):  # first honour the per-adapter caps, then fill any remaining room
            for candidate in ranked:
                if len(kept) >= limit:
                    break
                if candidate in kept:
                    continue
                cap = LIBRARY_CAP if candidate.adapter == "library" else PER_ADAPTER_CAP
                if strict and per.get(candidate.adapter, 0) >= cap:
                    continue
                kept.append(candidate)
                per[candidate.adapter] = per.get(candidate.adapter, 0) + 1
        out.new = sorted(kept, key=lambda c: (-score(c, queries, needs, now), _priority(c)))


# ---------- merging, keys, ranking (pure) ----------


def _canonical(url: str) -> str:
    try:
        return canonicalize_url(url)
    except ValueError:
        return url.strip().lower()


def keys_of(candidate: Candidate) -> set[str]:
    """The identities a result can be matched by: its canonical URL, its DOI and its arXiv id (the last two found by
    looking inside the URL too, so a doi.org or arxiv.org link matches the same paper from another index)."""
    keys = {"url:" + _canonical(candidate.url)}
    doi = candidate.doi or doi_from(candidate.url.removeprefix("https://doi.org/").removeprefix("http://doi.org/"))
    arxiv_id = candidate.arxiv_id or arxiv_id_from(candidate.url, candidate.doi)
    if doi:
        keys.add("doi:" + doi)
    if arxiv_id:
        keys.add("arxiv:" + arxiv_id)
    return keys


def _existing_keys(rows: list[sqlite3.Row]) -> dict[str, int]:
    keys: dict[str, int] = {}
    for row in rows:
        probe = Candidate(kind=row["kind"], url=row["url"], title=row["title"])
        for key in keys_of(probe):
            keys.setdefault(key, row["ordinal"])
    return keys


def _priority(candidate: Candidate) -> int:
    return PRIORITY.index(candidate.adapter) if candidate.adapter in PRIORITY else len(PRIORITY)


def merge(candidates: list[Candidate]) -> list[Candidate]:
    """One result per paper: candidates sharing any URL, DOI or arXiv id are merged. The best-placed adapter's URL and
    text are kept and its gaps are filled from the others (a journal name, a DOI, the library item to open)."""
    groups: list[tuple[set[str], list[Candidate]]] = []
    for candidate in candidates:
        mine = keys_of(candidate)
        joined = [group for group in groups if group[0] & mine]
        merged_keys, members = set(mine), [candidate]
        for group in joined:
            merged_keys |= group[0]
            members = group[1] + members
            groups.remove(group)
        groups.append((merged_keys, members))
    return [_combine(members) for _, members in groups]


def _combine(members: list[Candidate]) -> Candidate:
    members = sorted(members, key=_priority)
    best = members[0]
    out = Candidate(**{**best.__dict__, "queries": []})
    for other in members[1:]:
        if not out.authors:
            out.authors = other.authors
        if not out.venue or (out.venue.startswith("arXiv") and other.venue and not other.venue.startswith("arXiv")):
            out.venue = other.venue or out.venue
        out.published = out.published or other.published
        out.excerpt = out.excerpt or other.excerpt
        out.doi, out.arxiv_id = out.doi or other.doi, out.arxiv_id or other.arxiv_id
        out.item_id = out.item_id if out.item_id is not None else other.item_id
    for member in members:
        out.queries += [query for query in member.queries if query not in out.queries]
    return out


def score(candidate: Candidate, queries: list[str], needs: list[str], now: datetime) -> float:
    wanted = [need for need in needs if need in FIT] or ["papers"]
    fit = max(FIT[need].get(candidate.adapter, 0) for need in wanted)
    words = [word for query in queries for word in keywords(query)]
    overlap = 0.0
    if words:
        title, text = candidate.title.lower(), candidate.excerpt.lower()
        overlap = sum(0.7 * (word in title) + 0.3 * (word in text) for word in set(words)) / len(set(words))
    recency = 0.0
    if "current" in wanted and re.fullmatch(r"\d{4}", candidate.published[:4] or ""):
        recency = max(0.0, 1 - (now.year - int(candidate.published[:4])) / 10) * 0.5
    fame = 0.3 * min(1.0, math.log10(1 + candidate.cited_by) / 4)  # a much-cited work is more likely to be the foundational one
    return fit + 2 * overlap + recency + fame - (0.5 if not candidate.excerpt else 0.0)


def describe(adapters: list[str]) -> str:
    """Adapter names in plain words, in order: 'your library, arXiv and OpenAlex'."""
    names = [LABELS.get(name, name) for name in dict.fromkeys(adapters)]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""
