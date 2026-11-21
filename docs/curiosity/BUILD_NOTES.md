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
