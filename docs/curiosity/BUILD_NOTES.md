# PIA Curiosity: build notes

A running log of the autonomous build (Sonnet), one entry per milestone: what was done, the test count, deviations from
`PLAN.md` and why, and measured numbers. `PLAN.md` stays the source of truth; this file records where reality differed.

## M0. Spike and fixtures

- Done: probed the live Wikipedia API (labels, pool sizes, parsers' inputs, rate limits, licences), recorded 14
  article fixtures and a negatives fixture, and checked Temml under PIA's real CSP. Results: [SPIKE.md](SPIKE.md).
- Tests: none yet (fixtures only). Existing suite before the work: 889 passed, 1 skipped; 3 launcher tests failed only
  because the worktree had no `.venv\Scripts\pia.exe` (they pass once the worktree has its own venv).
- Deviations (all in SPIKE.md): the User-Agent needs a URL (403 otherwise); pacing raised to 2.0 s; tier 2 uses
  `incoming_links_desc` plus a client-side size floor instead of `articlesize:`; the reference floor moves to grounding;
  four planned labels do not exist (final map in `config/curiosity.toml`).
- Measured: Wikipedia latency median 0.43 to 0.78 s (max 3.0 s); 429s every 10 to 20 requests at 1.5 s spacing;
  smallest field has about 500 tier-2 candidates (plan needed 300).

## M1. Config, schema, store

- Done: `config/curiosity.toml` (23 fields, presets, weights, model constants, quality floors), `curiosity/fields.py`
  (loads and validates it), migration 3 in `store/schema.py` (nine `cur_*` tables, `cur_fts` and its triggers) and
  `curiosity/store.py` (all Curiosity SQL).
- Tests: 23 new (`test_curiosity_config.py`, `test_curiosity_store.py`); full suite 984 passed, 1 skipped at this point.
  The migration test proves migration 3 changes no existing object, and a version 2 file on disk upgrades with its data.
- Deviations: `cur_texts` gained a `links` column (the article's internal links, cached beside its text, which the
  related-concepts step needs and the plan's draft SQL omitted). `cur_set_items` and the other tables follow the plan exactly.
- Config: `fields.KNOWN_TOPICS` pins the Wikipedia labels measured in M0; four labels in the plan do not exist and were
  replaced (SPIKE.md).

## M2. Wikipedia client and candidate pool (G1)

- Done: `curiosity/wikipedia.py` (paced client with maxlag, Retry-After and a generic User-Agent; parsers for search,
  resolve, extracts, intros, Parsoid citations and links, page views, image licence) and `candidates.fill_pool` (two tiers,
  deterministic filters, identity by Wikidata ID, upsert). The G2 bridge function lives in the same file and is tested in M3.
- Tests: 53 new (`test_curiosity_wikipedia.py` 41, `test_curiosity_candidates.py` 12), all on recorded fixtures or a fake;
  no network. Every one of the 14 recorded articles parses; a redirect pair resolves to one key; the lists, timelines, years,
  disambiguation, living-person and current-event fixtures are rejected.
- Deviations: see SPIKE.md (tier 2 sorts by incoming links and filters size client-side; the reference floor is applied at
  grounding in M4). Pacing default is 2.0 s, not 1.5 s.

## M3. Screening and bridges (G2)

- Done: `curiosity/screen.py` (batched screen on `gpt-oss-20b`, ten per call, strict schema, poison split, two-in-a-row
  outage breaker, field correction, theme normalisation), `candidates.bridges` (Groq proposes, Wikipedia disposes: every idea
  must resolve to a real, new, large, read article), the four task names and four budget keys in `intel/usage.py` and
  `config/models.toml`, and `spent_today_on` for Curiosity's own cap.
- Tests: 18 new (`test_curiosity_screen.py`): pass, fail and poison-split paths, an outage never held against a candidate,
  unusable entries dropped, unresolved, duplicate and poor bridges counted, usage recorded as `curiosity_screen` and
  `curiosity_ideate`, and the prompt treating Wikipedia text as data. Model: a scripted fake; no `GroqClient` anywhere.
- Deviations: the model returns `interest` and `depth` as numbers in 0 to 1 as planned; out-of-range values are dropped
  rather than clamped (a malformed entry is retried, not trusted). The screening prompt also asks for the field and
  secondary fields, so a candidate Wikipedia's topic classifier mislabelled is corrected (risk R9).

## M4. Grounding, writing, verification

- Done: `curiosity/write.py` (prompt, strict schema, validation; `gpt-oss-120b`), `curiosity/verify.py` (deterministic checks:
  source ids, deeper ids, related titles against the link list, numbers/years/percentages against the source text with
  separator normalisation, a LaTeX command allowlist and size cap; then the block-by-block `gpt-oss-20b` check with removal,
  downgrade and caution rules and the three rejection thresholds), `curiosity/generate.py` (grounding cache in `cur_texts`,
  the state machine, quarantine after two failures, crash recovery, library further-reading, lead-image caching) and a
  backward-compatible `accept_types` option on `acquire/safefetch.guarded_get` so a binary image can be fetched under the
  same SSRF, redirect and size rules.
- Tests: 45 in `test_curiosity_generate.py` and 3 in `test_curiosity_no_paid_calls.py` (plus a conftest guard that makes
  building the real model client inside any `test_curiosity_*` module an error). A full fake run turns the recorded Braess
  article into a stored discovery with sources S1..Sn; every verifier rule, every rejection threshold, each image refusal
  (non-free, over 1 MB, non-image, private address, 404) and the no-personal-detail prompt check have a test. Full suite
  1034 passed, 1 skipped.
- Deviations: (1) the reference-count floor is applied at grounding on a fresh fetch (SPIKE.md C), not on a cached one;
  (2) the writer prompt carries no `reader_text` at all (the plan allowed it; a discovery is not personalised at write time,
  so nothing about the owner needs to leave the machine); (3) a deterministically flagged block survives only if the model
  marks it supported, exactly as 7.6 says, and a claim the model skipped is treated as "partly", never as supported;
  (4) the stored `minutes` is computed from the words kept (230 per minute), not the model's estimate.

## M5. Interest model and signals

- Done: `curiosity/model.py`, a pure module (plus a read-only loader): Beta arms for fields, angles and themes; priors from the
  main profile (priority space or highly rated topic: (4, 2); linked: (2, 1.6); unlinked: (1.5, 1.5); hidden: (1, 2); owner
  more/less/muted); evidence from ratings and from behaviour derived from the raw events (open, engaged read, deep read, bounce,
  revisit, save/unsave, source click, related click, impressions with a per-field rolling cap), spread over primary field,
  secondary fields, angle and themes, each decayed with a 120-day half-life; established/emerging/exploring states; per-field
  difficulty; the popularity penalty; dimensions computed at composition time; Thompson draws; and the rating satisfaction used
  by the adaptive mix. Nothing is stored: the profile is recomputed from current rows, so undo is exact.
- Tests: 44 in `test_curiosity_model.py` and 4 in `test_curiosity_isolation.py`. Undo exactness is tested against a real
  database (rate then clear, change a rating, save then unsave, reset learning). 50 ignored impressions move a field less
  than one "Not interesting". The isolation tests prove: no Curiosity code imports Discussions; only `worker.py` and
  `server/app.py` import Curiosity; no Curiosity SQL writes a table outside `cur_*` (apart from `settings`); and a whole
  Curiosity session (fill, screen, write, verify, rate, save, prefer, profile) leaves every main-feed table byte-identical.
- Deviations: (1) read, bounce and revisit are derived from raw events when the profile is built rather than stored as
  derived events, so the rules can change without a data migration (the `read`, `bounce` and `revisit` event kinds the
  schema allows stay unused); (2) "round" for the target level is Python's round-half-to-even, which is symmetric around
  level 3 (one "Too easy" gives 3.5 and so level 4, one "Too advanced" gives 2.5 and so level 2).

## M6. Composer, sets, worker step

- Done: `curiosity/compose.py` (pure: target mix and the adaptive shift of at most one slot, one Thompson draw per arm per set,
  the scores for Familiar/Next door and Far afield, greedy fill with the field, angle, theme and near-duplicate constraints,
  shortfall hand-over, honest partial sets, interleaved page order, code-written margin notes), `curiosity/sets.py` (history
  from the database, set storage, the daily allowance, card and set views), `curiosity/pipeline.py` (demand planning from two
  simulated sets, field choice per order, the gated Wikipedia / screen / write step, Explore next) and one `_step("curiosity")`
  in `worker.py`.
- Tests: 31 in `test_curiosity_pipeline.py`, 21 in `test_curiosity_compose.py`, 19 in `test_curiosity_simulation.py`. The
  simulation is the plan's 14.2 on a synthetic pool of 600 over 40 sets, through the real model, composer and storage. Measured
  (fixed seeds): a loved field-and-angle pair rose from 0 of the first 4 sets to 6.2% of sets 12 to 15; a new love (economics from
  set 10) was unestablished at set 9, established by set 25 and then only in Familiar or Next door slots; a field the owner
  stopped liking fell from 10% of picks (sets 11 to 20) to 0% (sets 31 to 40); every one of the 40 Balanced sets in four scenarios
  had 8 discoveries, at least 2 Far afield, at most 2 per field and 3 per angle; no concept or in-set theme repeated; no field took
  more than 20% of Far afield slots; every run saw at least 18 of the 23 fields. Budget gating is tested for the global cap, the
  own cap (counting spend not yet flushed), the per-cycle cap and a pool at its target, and a disabled cycle is identical to
  today's (no extra stats key, no extra table touched).
- Deviations: (1) Curiosity is OFF by default (`curiosity.enabled` false). The plan listed the setting without a default; an
  opt-in default means no network or model spend happens before the owner's gate G4, and the worker adds nothing to a cycle
  while it is off. (2) Near-duplicate ideas are detected by content-word overlap (at least three shared words and 60% of the
  shorter text) in the pure composer, not by FTS bm25, so the composer needs no database and the check is deterministic and
  calibrated on fixtures. (3) When a broad owner makes every remaining field look Familiar or Next door, Far afield falls back to
  the discoveries from the fields the owner has seen least (recorded as `far_fallbacks` in the set's plan), so the Far-afield floor
  holds; the simulation exposed this. (4) The pool is capped at its target plus one set, so a persistent shortfall in one dimension
  cannot grow it without bound. (5) Explore next is not held to the 25-reference floor (the owner chose it by name); it is still
  screened for suitability, grounded, written and verified.

## M7. API

- Done: `curiosity/api.py` (a router built by `build_router` and mounted from `server/app.py`): the current set (composing the
  first one on first use), new set with the 409 allowance, earlier sets, the discovery page data with `?view=1` recording the
  first open and a debounced open event, validated and rate-limited events, feedback (replace, clear, validate), save and unsave,
  report (withdraws everywhere), Explore next, the cached lead image, the profile, field preferences, settings, confirmed reset,
  saved and opened lists, and discovery search. Additions to existing endpoints: `/api/system` gains a `curiosity` block and
  `/api/bootstrap` gains `curiosity_enabled`.
- Tests: 32 in `test_curiosity_api.py`: every endpoint and error path; the Explore next whitelist; the daily allowance and its
  midnight reset; no-key mode (empty state, 503); the Origin guard (403), Host guard (400) and session auth (401 on every route,
  with a password set); image serving refuses traversal and odd names; and a Curiosity session (open, dwell, rate, save, report,
  prefer, settings, new set) leaves `/api/home`, `/api/items` (latest, important, all), `/api/profile` and every main table
  byte-identical. Full suite 1185 passed, 1 skipped.
- Deviations: (1) discovery search is its own `GET /api/curiosity/search` rather than extra rows inside `/api/items?q=`, so a
  search for items can never change shape or order because of Curiosity; the palette (M9) merges the two. (2) A first visit with
  no prior profile has no established fields, so every card is honestly "Far afield"; with the owner's prioritised spaces and
  rated topics, Familiar ground and Next door exist from the first set. (3) The first `GET /api/curiosity` nudges the worker
  at most every two minutes when generation is possible and the pool is thin, so "Preparing your first set" resolves without
  waiting for the 10-minute cycle.

## M8. Curiosity UI

- Done: `js/curiosity.js` (set page with exploration switch, cards with margin notes and quick actions with undo, impressions,
  keyboard J K O S, end-of-set and daily allowance, first-use "preparing" state that polls every 10 s for up to 3 min; earlier
  sets; the discovery page with epistemic labels, example/maths/experiment blocks, margin column, go deeper, related concepts with
  Explore next progress, feedback radios, save, report, dwell tracking), `js/curiosity-util.js` (pure rules), `js/maths.js`
  (Temml loaded on demand, DOM-only drawing, fallback to monospace source), vendored Temml 0.14.0 (MIT), a Curiosity rail link,
  a Curiosity phone tab (Spaces moved under More), styles on the existing tokens, and `tests/curiosity_seed.py` (synthetic scratch data, no model).
- Tests: 8 in `test_curiosity_web.py` (Node tests of card text, margin note, epistemic labels, link safety, end-of-set text,
  dwell accumulator, maths fallback, Interests helpers; static rules: no innerHTML or outside addresses, token-only colours, Temml
  vendored with licence, shell wiring). Full suite is green.
- Browser verification (scratch DB, no model; screens in `docs/curiosity/screens/`): set, discovery and earlier-sets pages at 1440
  and 375 px, light and dark: no console errors or CSP violations under PIA's real CSP, no horizontal overflow, **axe reports zero
  violations on all 12 combinations**, MathML rendered for a `T(x) = a + b x` block. Interactions checked live: quick action then
  undo (the server row clears), radio pick, toggle-off and the 1-5 key, impressions/open/dwell events arriving server-side.
- Fixes found by the browser: undo sent `undefined` instead of `null` (so did not clear); a pre-existing axe finding (search box
  accessible name did not contain its visible text) is fixed in the shell.
- Deviations: Temml's IIFE build (`temml.min.js`, loaded as a classic script on demand) replaces the plan's ESM, to ship the
  168 KB minified file; style attributes Temml sets through the DOM are not CSP violations (SPIKE.md). The Explore next progress
  text is covered by code but was not driven live in the browser (it needs a model); its API path is tested.

## M9. Integration

- Done: the Library **Discoveries** tab (Saved and Opened), discovery results in the search palette (merged from
  `GET /api/curiosity/search`), the Interests **Curiosity** tab (suggestions, exploration, sets a day, starting level, on/off,
  every field with a mean bar and uncertainty band and More/Less/Mute, top angles and themes, confirmed reset), main-profile
  suggestions in `GET /api/curiosity/profile`, and a Curiosity block and task names on the System page.
- Suggestions (9.4): an *emerging* field linked to a space that is not yet a priority offers "Raise to Priority"; a theme enjoyed
  four times that matches an existing topic not yet followed offers "Follow it". They are computed read-only. Accepting calls the
  existing `PUT /api/domains/{slug}` or `PUT /api/topics/{id}` from a click; tests prove the main tables are unchanged by reading
  them and that the suggestion clears only after the click.
- Tests: 4 API tests (suggestions) and 1 web test (wiring). Browser (scratch DB): Interests Curiosity tab, Library Discoveries
  tab and System page pass axe with zero violations at 1440 px light, no console errors; the palette lists discoveries; muting a
  field in the UI struck it through and persisted.
- Deviations: the plan said the search endpoint "gains discovery results"; a separate endpoint is used (M7 note). The raise-space
  suggestion needs a field linked to a space in `config/curiosity.toml`; fields with no linked space (for example linguistics)
  can only produce the follow-topic suggestion.

## M10. Hardening and docs

- Docs: ARCHITECTURE.md (decisions A23 to A30, data-model rows, pipeline step 11, model routing rows), ROADMAP.md (status row and
  the Discussions migration renumbering note: Discussions must take 4 and 5 if it is ever merged after Curiosity), OPERATIONS.md
  (a Curiosity section: cost, Wikipedia etiquette, licensing, how to switch it off and reset it, the migration), README feature list.
- Accessibility: axe reports zero violations on the set, discovery, earlier-sets, Interests Curiosity, Library Discoveries and
  System pages (desktop light), and on the first three in dark and at 375 px light and dark. The audit also fixed a pre-existing
  finding in the shell (the search box's accessible name did not contain its visible text). Ratings are native radio groups,
  epistemic labels are visible text, formulas carry their LaTeX as `alttext` and a group label.
- **Migration dry run on a copy of the real database** (a consistent copy made with SQLite's backup API from a read-only
  connection; the real file was never opened for writing and still reports `user_version` 2): 25.9 MB, version 2 to 3 in **0.008 s**,
  `integrity_check` ok, `foreign_key_check` clean, every main table's row count identical (3,460 items, 9,538 topics, 15 spaces,
  168 sources, 187 events, 11 feedback, 82 briefs, 796 usage rows), 10 `cur_*` objects created, no `curiosity.*` setting rows (so
  Curiosity stays off). `platform_cli` already takes a file backup before any schema upgrade.
- Full suite on the Windows venv: green (see the final report for the count).

## Final review (code-review, high effort, whole branch against main)

Seven findings, all fixed with tests except one skipped: (1) a rating's timestamp was refreshed when only difficulty changed, so
old ratings regained full weight (cur_feedback now has `difficulty_at`; each answer keeps its own date; migration 3 is unreleased,
so it was edited in place); (2) an invalid JSON body from Wikipedia escaped as `ValueError` (now `WikipediaError`); (3) two
concurrent first loads could compose two sets (set creation is serialised by a lock and re-checked); (4) the Wikipedia client was
rebuilt per call, losing pacing (one shared client per HTTP client); (6) three UI components fetched the whole profile only for
field names (cards now carry `field_name`); (7) dead code removed. Skipped: (5) the model/pool is rebuilt three times per cycle
(about 25 cheap queries every ten minutes; not worth the added plumbing). Full suite: 1,199 passed, 1 skipped.
