# PIA platform architecture

How the platform is built and why. Decisions are numbered so later changes can refer to them. The baseline they
start from is in [AUDIT.md](AUDIT.md); what they must deliver is in [PRD.md](PRD.md).

## Shape

One Python process, one SQLite file, one static web app.

```
                 +------------------------------ pia serve ------------------------------+
 sources         |  worker thread (scheduler)                    FastAPI (HTTP API)      |
 RSS / Atom  --> |   acquire -> classify -> assess -> rank        /api/...   <---------- | <-- web app (browser)
 arXiv, HN,      |      |          |          |        |          /api/device/... <----- | <-- Windows companion
 GitHub, HF,     |      v          v          v        v                                 |
 JSON APIs,      |   +-------------------------------------------------------------+     |
 page watch,     |   |  SQLite (WAL): items, sources, topics, states, briefs,      |     |
 Gmail (r/o)     |   |  opportunities, relations, notifications, usage, FTS5 index |     |
                 |   +-------------------------------------------------------------+     |
                 |      relate -> notify -> discover -> expire                           |
                 +-----------------------------------------------------------------------+
                                  |                       |
                              Groq (LLM)       Jev (integrated, dormant)
```

The same code runs on a laptop (`pia serve`, loopback, no login) and on a small cloud host (a container with a
volume, password login, the companion pointed at its URL).

## Decisions

| # | Decision | Alternatives considered | Why |
|---|---|---|---|
| A1 | **Evolve, do not restart.** Keep the proven lower layers (HTTP retry, canonical URLs, source parsers, Groq and Jev clients) and build a new store, pipeline, API and UI on them. | Rewrite from scratch; bolt features onto the briefing schema | The lower layers are small, tested and correct. The briefing schema encodes the wrong lifecycle (an item is consumed by a briefing), so it cannot simply grow. |
| A2 | **The v1 briefing pipeline is frozen, not deleted.** It keeps its own database and tests. The old web UI is removed because the new one replaces it. | Delete v1; keep both UIs | The published evaluation describes exactly that code; keeping it runnable keeps the evidence checkable. It costs nothing at runtime. Retire it once a new benchmark supersedes the old one. |
| A3 | **SQLite (WAL) with FTS5, plain SQL, forward-only migrations.** | PostgreSQL; an ORM | One user, one writer process, tens of thousands of rows a year. SQLite gives transactions, full-text search and a single file to back up, with zero operations. The SQL is ordinary, so a move to Postgres later is mechanical. Revisit if a second writer process or vector search is needed. |
| A4 | **A new database file** (`data/platform.db`). v1 data is imported read-only by `pia import-legacy`. | Migrate `pia.db` in place | The old file is never modified, so nothing of value can be lost and v1 keeps working. |
| A5 | **One process: API plus an in-process scheduler thread.** `pia run-once` exists for hosts that prefer cron. | Celery/Redis; separate worker service | The workload is a few hundred HTTP fetches and a few dozen model calls an hour. A queue would be more moving parts than work. Each thread uses its own connection; WAL and a busy timeout handle the rest. |
| A6 | **FastAPI JSON API + a no-build web app (Preact and htm as vendored ES modules).** | React/Vite/TypeScript build; server-rendered templates with HTMX | The app needs real client state (optimistic state changes, drawers, filters), which templates make awkward. A build pipeline would add a Node toolchain to a Python project for a single maintainer. Vendored ES modules give components with nothing to compile and nothing fetched from a CDN at runtime. |
| A7 | **Deterministic first, models second.** Classification, dedup, topic matching, popularity and relation finding are code. Models are called in three places only (assessment, briefs and extraction, source evaluation). | Send every item through an LLM | Cost, latency, rate limits, and the benchmark's finding that a model-free ordering was competitive. The product must keep working with no keys. |
| A8 | **Raw model output is stored separately from derived scores.** `judgements` keeps what each model said; item score columns are recomputable. | Store only final scores | Same rule v1 established (D4, J2): formulas change, model calls should not have to be repeated. |
| A9 | **Importance and relevance are different numbers.** Importance is "how significant is this in its field"; relevance is "how much does this owner care". Rank blends them; notifications read both. | One score | The owner's own profile states the distinction. It also makes personalisation inspectable: a model judges significance, the interest profile judges fit. |
| A10 | **Interest profile lives in the database**: topics with an explicit level and a learned affinity. The legacy TOML seeds it and still supplies taste lists (high-value signals, low-value patterns) to prompts. | Keep TOML as the source of truth | The UI must edit it and behaviour must update it. |
| A11 | **Sources have a lifecycle** (`candidate`, `active`, `paused`, `rejected`) and an origin (`builtin`, `user`, `discovered`). Discovery only ever creates candidates. | Auto-follow discovered sources | The brief requires oversight; it also contains the damage of a bad discovery. |
| A12 | **Server decides notifications, clients deliver.** A `notifications` row is the fact; the web app and the Windows companion each track their own delivery. | Client-side rules | Rules stay in one place and work when the laptop is off. |
| A13 | **Auth: none on loopback, password + session cookie otherwise, bearer tokens for devices.** Refuse to bind a public address with no password set. | Always require login; OAuth provider | Local use stays frictionless; a cloud deployment is never accidentally open. Stdlib scrypt, no auth dependency. |
| A14 | **Personal details stay out of the repository.** The database, env files, `config/interests.toml` and `config/personal.toml` are git-ignored. | Commit the profile | The repository is public. |
| A15 | **Groq only: Jev is integrated but dormant** (owner's decision, 2026-11-16). `[providers] jev = false` in `config/models.toml`. While off, PIA builds no Jev client, does not read the Jev key, runs no fit step, and ranking ignores Jev judgements stored earlier (they stay in the database). The v1 briefing also defaults to Groq (`--triage llm`). The code (`pia.jev`, `intel/jevfit.py`) and its tests are kept. | Remove Jev; leave it enabled whenever a key exists | One external provider is simpler to reason about, to cost and to audit, and the evaluation gives no evidence that Jev improves ranking. Keeping the code costs nothing and keeps the option open. A key in the environment must never be enough to switch a provider on. |
| A16 | **Discussions live in the same process, database and app** (`pia.discuss`, `server/discuss_api.py`, front-end modules `discuss*.js`). | A separate service; Groq's built-in agent doing everything | One user, one process, one file to back up. A second service would add a second security boundary and config for no benefit. Long streaming requests run on their own threads and connections, so the worker is not blocked. |
| A17 | **Route-then-answer; PIA runs the retrieval.** A small structured call decides whether to look anything up and what for; PIA runs the searches itself (library, arXiv, OpenAlex, optional Semantic Scholar and Wikipedia, Groq web search); then one streamed answer call with no tools. Groq's browser search is one adapter, called only for questions about what is current. | A tool-calling loop; letting the model search and answer in one call | A deterministic retrieval step is testable, capped and auditable; PIA can verify that every source exists and can cap searches. gpt-oss on Groq cannot combine browser search with structured output, and one unconstrained search was measured at 57,000 to 528,000 prompt tokens. |
| A18 | **Citations are validated against stored sources; unverifiable web results are dropped.** A `[n]` survives only if source n's text was shown to the model in this discussion; links, DOIs and arXiv numbers that are not among the sources, the article or the owner's own words are replaced by "not verified"; a web result is kept only if PIA could itself fetch the page through the guarded fetcher and read at least 400 characters of text. | Trust the model's citations; check only that URLs resolve | The owner's rule is that a source's existence is not proof of support. Real sources were seen cited for sentences their text did not support. |
| A19 | **Speech through Groq (Whisper for input, Orpheus for output) with its own daily cap, a browser-voice fallback, audio never stored, and transcripts reviewed in the composer before sending by default.** Voice is accepted only on the measured thresholds of SPEC 9.1 and the owner's sign-off, not on API success. | Browser-only speech; hands-free voice now | Groq voice is better and cheap but a Preview model that can be withdrawn, so the browser voice must always work. Hands-free voice is deferred; the recorder and queue do not block it. |
| A20 | **Learning context is separate from interest affinity.** Concepts, evidence and levels live in their own tables; only the anchor item's topics get a single `discuss` interest signal (the weight of a save) when a discussion is started, and that signal is kept if the discussion is deleted. Tangents never change the feed. | Feed discussed topics into the normal affinity | One evening on black holes must not fill Today with physics. |
| A20a | **Learning `read` and `discussed` are evidence-based facts in `learning_item_events`, independent of the item read state.** `items.read_at` keeps its existing meaning (set on open, Save, Dismiss, Mark read) and is never written by Discussions or by learning; learning `read` needs 45 seconds of reader time with text visible. | Reuse `read_at` as evidence of reading | Opening an item says nothing about having read it. |
| A20b | **Deleting a discussion deletes the learning evidence derived from it**, only after an explicit modal confirmation that states the counts, enforced server-side (`DELETE ... ?confirm=true`, 400 otherwise). Reader-time `read` evidence, other discussions' evidence and the one feed signal are kept. | Soft delete; a normal inline confirmation | Deletion removes more than the visible thing, so the confirmation must say what goes. |
| A21 | **Model text is rendered through a sanitising subset renderer** (`markup.js`: paragraphs, lists, emphasis, code, `[n]`, maths); no model text is injected as HTML except KaTeX's MathML, vendored (0.16.47, MIT) and accepted only if it contains no script, handler or link. Links in model text are never links. | Markdown library with innerHTML; plain text only | Replies need structure and maths; a hostile page that reaches a reply must still be inert. |
| A22 | **Server-sent events over `fetch` for streaming** (POST body, parsed from a `ReadableStream`). A turn runs on its own thread and reports through a queue; a disconnect sets a flag and the partial reply is saved as interrupted. | WebSocket; polling | No new dependency; works through the existing auth, Host and Origin checks. |
| A23 | **Citation support check.** After a reply that cites sources, one strict-JSON call judges each (sentence, source) pair against the text PIA holds; unsupported markers are removed, partial ones are kept and shown muted, a failed check is shown as "not checked", never as verified. It reduces unsupported citations; it does not prove support. | Prompt rules only | Proving a source was shown is necessary but not sufficient. |
| A24 | **Sources are a registry in `config/models.toml` (`[discuss.sources.*]`)**: each adapter can be switched off or require a key without code changes elsewhere. Defaults: arXiv, OpenAlex and web on; Semantic Scholar only with `S2_API_KEY`; Wikipedia off (it refuses a client that does not identify itself, and PIA sends no contact details). | Hard-wired adapters | Providers change terms often; switching a source must be a configuration change. |
| A25 | **Free-tier defaults, Developer-tier ceilings in configuration.** Defaults (`input_token_budget = 3500`, `max_reply_tokens = 900`, 10 web searches a day, 429s waited out up to 20 s with a visible status) work on Groq's free tier; every limit is a `[discuss]` key that can be raised on a paid tier. Background jobs (titles, summaries, routing, learning, verification, records) never retry automatically, so a busy tier never holds a stream or a lock. | Design for the paid tier; hard-code free-tier limits | Limits are the provider's and change; they must not shape the architecture. |

## Data model

SQLite, UTC ISO-8601 timestamps, `now` passed in rather than read from the clock (as in v1).

| Table | Purpose |
|---|---|
| `domains` | The information spaces. Slug, name, position, personal `weight`, learned `affinity`. |
| `topics` | Flat topic and entity set. `kind` (topic, org, person, tech), `domain_id`, explicit `level` (-2 muted .. 3 priority, NULL = unrated), learned `affinity`, `origin`, `aliases`. |
| `sources` | Registry and lifecycle. `kind`, `config` JSON, `status`, `origin`, `purpose` (news or opportunities), `trust`, schedule (`interval_minutes`, `next_fetch_at`), health (`last_ok_at`, `last_error`, `failures`), `evaluation` JSON for candidates, `org_id`. |
| `fetch_runs` | One row per fetch attempt; the per-source cursor is the last successful `fetched_until`. |
| `items` | One row per canonical URL. Facts (title, source text, dates, signals), `kind`, primary domain, derived scores (`importance`, `relevance`, `quality`, `context_boost`, `score`), state timestamps (`read_at`, `saved_at`, `dismissed_at`), processing stage. |
| `item_sources` | Every source that reported an item (multi-source sightings merge here). |
| `item_domains`, `item_topics` | Associations with a strength. |
| `judgements` | Raw model output per item, task, provider, model and prompt version. |
| `briefs` | The written explanation: summary, why it matters, key points, kind-specific sections. |
| `item_texts` | Fetched full text (reader cache) with provenance and failures. |
| `relations` | Typed, scored links between items. |
| `opportunities` | Extracted fields and the owner's tracking status for opportunity items. |
| `organisations` | The owner's watch list; watched pages are `sources` rows pointing at an organisation. |
| `feedback`, `events` | Explicit feedback and the behaviour log that personalisation learns from. |
| `notifications`, `devices`, `deliveries` | Notification facts, registered companions, per-device delivery. |
| `discussions`, `discussion_messages` | A conversation anchored to an item (an anchor snapshot survives the item's deletion) and its messages (status complete, interrupted or failed; the retrieval record and prompt version of each reply), a rolling summary and the cursors for summaries and learning. `discussions_fts` indexes title and text. |
| `discussion_sources`, `message_citations` | The sources a discussion has seen, numbered stably (`[n]`), with the text shown to the model; which sources each reply cites after validation. |
| `learning_records` | The optional record a discussion produced (one per discussion). |
| `concepts`, `concept_events` | The learning context: concepts and dated evidence (encountered, read, discussed, asked, understood, misconception, connected, resource opened), with the owner's corrections (`override`, `hidden`, removed evidence). Separate from topic affinity. |
| `learning_item_events` | Article-level evidence: `read` (45 s of reader time) and `discussed`; independent of `items.read_at`. |
| `llm_usage` | One row per model call: provider, model, task, tokens, estimated cost, latency, outcome; `unit` and `quantity` hold audio seconds, characters spoken and search requests. |
| `runs` | Background job history (acquire, process, discover) for the status page. |
| `settings`, `sessions` | Key-value settings; login sessions. |
| `items_fts` | FTS5 index over title, text and summary. |

Migrations: 1 and 2 are the platform schema; **3** adds the Discussions tables above and the two `llm_usage` columns; **4** re-dates existing concept evidence by its message (one UPDATE). All are forward-only.

## Pipeline

Each stage is idempotent and resumable; an item records the stage it has reached.

1. **Acquire.** For every `active` source that is due: compute the window from its cursor (with overlap), fetch
   through the shared retry layer, parse, upsert by canonical URL. A failure is recorded against the source, backs
   it off exponentially, and never affects other sources. Repeated failure marks the source unhealthy in the UI
   but never deletes it.
2. **Classify (deterministic).** Domains from the source's declared domains, arXiv categories and a per-domain
   keyword lexicon; item kind from source kind and patterns; topics by matching topic names and aliases.
3. **Prescore (deterministic).** Popularity percentile within the source, cross-source sightings, source trust and
   interest match give a provisional importance and relevance, so every item is rankable before any model runs.
4. **Assess (model, batched, budgeted).** `gpt-oss-20b`, strict JSON schema, about ten items per call: confirms
   domain and kind, scores significance, extracts topics and entities, writes a one or two sentence summary.
   Highest prescore first, capped per run; anything not reached keeps its deterministic scores.
5. **Personal fit (dormant).** Off by default. Only if `[providers] jev = true` in `config/models.toml`, a key
   and `config/interests.toml` are all present do shortlisted items get a typed personal-fit judgement from Jev,
   blended into relevance and stored raw. While it is off this step does not exist: no call, no key read, and
   judgements stored earlier are ignored by ranking.
6. **Rank.** `score = 0.45 importance + 0.40 relevance + 0.15 popularity`, then multiplied by a slow recency decay
   and raised by `context_boost`. Muted topics and low source quality subtract. All weights are named constants in
   one module.
7. **Relate.** Candidates share a topic or entity, or match in the FTS index; scored by title-token overlap and
   shared entities; explicit links (an item whose text cites another item's URL) become `references`. A new item
   raises the `context_boost` of the older items it relates to.
8. **Extract opportunities.** Items classified as opportunities go through a structured extraction
   (`gpt-oss-120b`), with deterministic date parsing as a check and a fallback.
9. **Notify.** Unnotified items above the owner's thresholds become notifications, subject to caps, quiet hours
   and one-per-story.
10. **Brief (lazy).** The full structured brief is written for featured items and on first open of any item.

## Model routing

| Task | Default | Why this model | Without keys |
|---|---|---|---|
| Classification, dedup, topic match, relations | Code | Exact and free | Same |
| Assessment (significance, topics, short summary) | Groq `openai/gpt-oss-20b`, batched | The benchmark could not separate it from Jev on ranking, and it also returns text. About a tenth of Jev v2's cost per item when batched. | Deterministic prescore only |
| Personal fit | The interest profile, in code | Explicit levels and learned affinity are inspectable and free. **Jev is integrated but dormant** (decision A15): it would add typed probabilities against the owner's written taste, but no superiority over the LLM triage is established. | Same |
| Full brief | Groq `openai/gpt-oss-120b` | Longer, structured writing from source text | One-line summary or source text |
| Opportunity extraction, source evaluation | Groq `openai/gpt-oss-120b` | Low volume, accuracy matters (deadlines, eligibility) | Regex dates; heuristics-only evaluation |
| Discussion replies | Groq `openai/gpt-oss-120b`, streamed, no tools | The conversation itself | Discussions disabled with a plain explanation |
| Routing, titles, rolling summaries | Groq `openai/gpt-oss-20b`, strict JSON, no retries | Small and frequent | A router failure means "answer directly" |
| Retrieval | Code: library (FTS5), arXiv, OpenAlex (optional key), Semantic Scholar (key required), Wikipedia (off) | Free, capped, testable | A failing source never fails the turn |
| Web search | Groq `openai/gpt-oss-20b` with `browser_search`, one search per turn, daily cap | Only for what is current; every page re-fetched by PIA | "Could not check the web today" |
| Citation check, learning extraction, learning records | Groq `openai/gpt-oss-120b`, strict JSON, no retries | Accuracy matters; low volume | Citations kept and marked "not checked"; learning waits; no record |
| Speech to text / text to speech | Groq `whisper-large-v3-turbo` / `canopylabs/orpheus-v1-english` (Preview) | Cheap and fast; separate speech cap | Browser voice for output; typing for input |

Every row above that calls a model calls Groq. Providers sit behind small protocols (`LLM.complete_json`, `ChatModel`, `SpeechModel`, `WebSearch`, and the Jev client), and every call goes through one
usage recorder, so swapping a provider or model is a configuration change plus a price entry. Prices are
configuration (`config/models.toml`), not constants in code, because they change; the status page shows spend per
day, per task and per model.

## Security

- **Untrusted text.** Everything fetched is data. Prompts delimit it and forbid following it; outputs are
  schema-constrained; models have no tools. The UI renders text nodes only, except Discussions replies, which go through the subset renderer of A21.
- **Fetching arbitrary URLs** (reader, feed discovery, page watch) goes through one guarded fetcher: http(s) only,
  resolved addresses must be public (no loopback, private, link-local or metadata ranges), redirects re-validated
  and capped, response size and time capped, no cookies, robots.txt honoured for page fetches.
- **Auth.** Loopback binding needs no login and validates the `Host` header (DNS-rebinding defence). Any other
  binding requires a password (scrypt), issues an HttpOnly SameSite=Strict session cookie, and checks `Origin` on
  state-changing requests. Devices use hashed bearer tokens that can be revoked.
- **Secrets** come from the environment or a git-ignored env file and are never logged or returned by the API.
- **Gmail** is read-only by scope (`gmail.readonly`), so the integration cannot send, modify or delete mail even
  if the code were wrong.

## Deployment

Cloud-first target: one container (`Dockerfile`) with a persistent volume for `data/`, HTTPS in front, the
environment providing the keys and `PIA_PASSWORD`. Any host that runs a container with a disk works; the
operations guide compares options. Backups: `pia backup` writes a consistent snapshot (SQLite online backup API)
and prunes old ones; the worker takes one daily.

Deploying is the owner's decision (it has a recurring cost) and is not done by the build.
