# PIA Curiosity: M0 spike results

Run on 2026-11-21 against the live English Wikipedia (free, keyless) from this machine. No Groq call was made. Every
number below was measured, not assumed. Fixtures recorded here are in `tests/fixtures/curiosity/wikipedia/`.

## Verdict

**Go.** The plan's assumptions held, with four adjustments (A to D below). None changes the product or the schema.

| # | Plan assumption | Result | Adjustment |
|---|---|---|---|
| A | A generic User-Agent is enough | **Wrong.** Wikimedia answers `403` to a User-Agent with no URL (`pia-personal-agent/0.1 (personal learning project)` and `python-httpx` were both refused). A User-Agent that carries a URL is accepted. | The client sends `PIA-Curiosity/0.1 (+https://www.mediawiki.org/wiki/API:Etiquette; low-volume personal reader)`: generic, no personal detail. `PIA_WIKIPEDIA_USER_AGENT` overrides it if the owner wants to give a real contact. |
| B | Pacing "one request at a time" is enough | **Not quite.** Search and REST calls answer `429` (Retry-After 5 to 33 s) at 1.5 s spacing, roughly every 10 to 20 requests. | Default spacing 2.0 s, Retry-After honoured by the shared retry layer. A pool fill of 4 concepts is about 10 requests, about a minute. That is fine for a background step and is why it never runs in a request path. |
| C | `articlesize:` and per-article reference counts can be filtered inside the search | **Wrong.** `articlesize:>25000` combined with `articletopic:` returned 6 physics articles, some under 15 KB: it is not a reliable filter. Reference counts are not available from search at all. | Tier 2 sorts by `incoming_links_desc` (a good importance proxy), samples a random window of the top 2,000, and filters on the `size` each search hit already carries (at least 25 KB). The reference floor (25) is enforced at grounding, when the Parsoid HTML has been fetched anyway. Featured and Good articles skip the reference floor. |
| D | The `articletopic` labels in the plan are all valid | **Four are not**: `economics`, `astronomy`, `psychology`, `history-and-society` return 0. `architecture` and `music` are valid as written; `visual-arts.architecture` and `media.music` are not. | Final map below. Fields that have no label of their own (psychology, economics, strategy, neuroscience, ...) use a broader label plus search terms, which works (`articletopic:a\|b (term OR "a phrase")`). |

## The articletopic labels (measured)

Total articles carrying the label, and how many are Good or Featured:

| Label | Articles | Good | Featured |
|---|---:|---:|---:|
| physics | 21,017 | 100 | 28 |
| mathematics | 30,768 | 185 | 15 |
| chemistry | 39,818 | 147 | 26 |
| biology | 607,699 | 2,259 | 748 |
| computing | 53,024 | 145 | 7 |
| earth-and-environment | 76,450 | 1,797 | 360 |
| engineering | 85,327 | 584 | 85 |
| space | 43,021 | 333 | 167 |
| technology | 85,524 | 335 | 71 |
| medicine-and-health | 88,694 | 397 | 47 |
| philosophy-and-religion | 181,047 | 1,107 | 195 |
| society | 67,384 | 397 | 45 |
| politics-and-government | 361,286 | 1,576 | n/m |
| business-and-economics | 131,780 | 279 | n/m |
| linguistics | 203,890 | 67 | 15 |
| visual-arts | 321,067 | 2,752 | n/m |
| architecture | 179,940 | 1,106 | n/m |
| music | 484,406 | 5,934 | n/m |
| literature | 208,842 | 2,356 | n/m |
| military-and-warfare | 253,208 | 5,358 | n/m |
| transportation | 267,275 | 3,801 | n/m |
| geographical | 339,560 | 602 | n/m |
| history | 170,166 | 1,838 | n/m |
| education | 85,503 | 259 | n/m |
| libraries-and-information | 7,207 | 11 | n/m |
| internet-culture | 54,442 | 2,570 | n/m |
| stem | 1,136,346 | 6,204 | n/m |

Not labels (0 results): `economics`, `astronomy`, `psychology`, `history-and-society`, `visual-arts.architecture`,
`media.music`. (n/m: not measured, the Featured count was not needed for the decision.)

`config/curiosity.toml` uses only labels from this table, and `fields.KNOWN_TOPICS` rejects any other.

## Pool size per field (the plan's "at least 300 eligible" criterion)

**Featured and Good alone are too thin for STEM, as the plan feared** (physics 128, mathematics 200, linguistics 82,
economics 261, computing 152). Tier 2 carries the load. For every configured field query, the number of articles in the
top 2,000 by incoming links that are at least 25 KB was estimated from the share at offsets 0, 600 and 1,500 of the
label's ranking:

| Share of the most-linked articles that are at least 25 KB | Label |
|---|---|
| 77% | philosophy-and-religion, medicine-and-health |
| 71% | business-and-economics |
| 67% | computing |
| 56% / 53% | physics / mathematics |
| 55% | geographical |
| 46% | space |
| 42% | biology |
| 39% | linguistics |
| 37% | chemistry |
| **25%** | **architecture (the lowest)** |

So the lowest field has roughly 0.25 x 2,000 = **500** tier-2 candidates, and the rest have 740 to 1,540. The full
per-field query totals (all 23 fields) ranged from 7,500 (minds-machines) to 969,256 (art-literature), and every
query returned more than 50 Good articles. **Criterion met for all 23 fields.** The size floor stays at 25 KB and the
window at 2,000. The screening step judges interest, so a large article on a dull subject still costs nothing beyond
one batched screen.

## What Wikipedia returns (and what the parsers rely on)

| Need | Source | Confirmed |
|---|---|---|
| Canonical title, page id, size, revision | `action=query&prop=info&redirects=1` | Yes. `redirects` maps "Prisoner dilemma" to "Prisoner's dilemma". |
| Identity | `prop=pageprops&ppprop=wikibase_item` | Yes (`Q` ids). A redirect pair resolves to the same item, so it is one concept. |
| Disambiguation flag | `pageprops.disambiguation` | Yes ("Mercury"). |
| Excluded categories | `prop=categories&clcategories=...` filtered to the exclusion list | Yes ("Living people" found on a living mathematician). One cheap request for 50 titles. |
| Plain text | `prop=extracts&explaintext=1&exsectionformat=wiki` | Yes, with `== headings ==`. Capped at 14,000 characters by PIA. |
| Citations | Parsoid HTML (`/api/rest_v1/page/html/{title}`) | Yes. Each `<li>` in `ol.mw-references` holds a `<cite class="citation journal cs1">`; DOIs are `doi.org` links, ISBNs are `./Special:BookSources/<isbn>` links, and the COinS `<span class="Z3988" title="rft.atitle=...">` gives title, authors, date and publisher. |
| Internal links | the same HTML, `rel="mw:WikiLink"` anchors | Yes. |
| 30-day page views | `wikimedia.org/api/rest_v1/metrics/pageviews/per-article/...` | Yes (daily array; a 404 means no record). |
| Lead image and licence | `prop=pageimages` then `prop=imageinfo&iiprop=extmetadata` | Yes: `LicenseShortName`, `Artist`, `NonFree`. |

Latency (n = 99 requests): median 0.43 to 0.78 s, maximum 3.0 s. The cost of a request is not the limit; the rate limit is.

## Maths under the real CSP

Temml 0.14.0 (MIT, 168 KB minified, `temml.mjs` ESM build) was loaded in a scratch page served with PIA's exact
Content-Security-Policy (`style-src 'self'`, `script-src 'self'`). Rendered with `trust: false`, `maxSize: 20`,
`maxExpand: 200`:

- 12 of 16 test expressions rendered; **zero `securitypolicyviolation` events**.
- `\href`, `\url`, `\includegraphics` and an infinite macro (`\def\a{\a\a}\a`) all **throw** and render nothing.
- Three outputs carried a `style` attribute (a `pmatrix`, `\color`, `\overbrace`). They are set through the DOM's
  CSSOM, which the CSP does not block (no violation was reported). The plan's fallback (show the LaTeX source in
  monospace) therefore applies only to a render that throws or that reports a violation.
- Temml does not set `alttext`; the page wrapper sets it from the LaTeX source.

Adjustment E: the writer's verifier only admits a small allowlist of LaTeX commands (no colour, rule, link, include or
macro commands), so the three style-producing constructs cannot reach the page in the first place.

## Fixtures recorded

14 articles across 13 fields, one of them reached through a redirect (`Prisoner dilemma`):
Antikythera mechanism (ancient-world, history-of-science), Braess's paradox (strategy, mathematics), Great Oxidation
Event (earth, biology), Prisoner's dilemma (strategy), Gödel's incompleteness theorems (mathematics, philosophy),
Double-slit experiment (physics), Halting problem (computing), Tardigrade (biology), Roman concrete (engineering),
Linear B (linguistics, ancient-world), Tragedy of the commons (economics), Olbers's paradox (astronomy), Ship of Theseus
(philosophy), Germ theory of disease (medicine). Per article: the `action=query` response (extract cut to 5,000
characters), the Parsoid HTML reduced to its category links, opening paragraphs and the first 30 references of each
list, the page-view series, and the lead-image metadata where there is one. Plus `negatives_query.json`: a list, a
timeline, an outline, a year, a disambiguation page, a living person, a recent election, a recent sporting event and a
missing page, for the filters. About 0.9 MB in total.

## Decisions that follow

1. `config/curiosity.toml` carries the final labels; `fields.KNOWN_TOPICS` pins them.
2. `wikipedia.py` paces at 2.0 s and sends the generic User-Agent above.
3. `candidates.fill_pool` tier 2 uses `incoming_links_desc` with a random window offset and falls back to offset 0 when a
   narrow field has fewer hits than the offset.
4. The reference-count floor moves from candidate time to grounding time (a deviation recorded in BUILD_NOTES.md).
