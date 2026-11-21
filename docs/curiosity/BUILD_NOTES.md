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
