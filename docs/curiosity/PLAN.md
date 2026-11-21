# PIA Curiosity: implementation plan

Status: **draft for the owner's review, 2026-11-21.** Nothing is built. No application code, schema or data has
changed. Planning by Opus; every coding and testing step below is for Sonnet subagents, reviewed by Opus.

Contents

1. [The recommendation in one page](#1-the-recommendation-in-one-page)
2. [What exists, and what it means for Curiosity](#2-what-exists-and-what-it-means-for-curiosity)
3. [Product experience](#3-product-experience)
4. [Decisions and the alternatives rejected](#4-decisions-and-the-alternatives-rejected)
5. [Architecture](#5-architecture)
6. [Data model](#6-data-model)
7. [Content pipeline: from concept to discovery](#7-content-pipeline-from-concept-to-discovery)
8. [Recommendation logic](#8-recommendation-logic)
9. [Feedback and signals](#9-feedback-and-signals)
10. [User interface](#10-user-interface)
11. [API](#11-api)
12. [Reliability, budgets and costs](#12-reliability-budgets-and-costs)
13. [Security, privacy and licensing](#13-security-privacy-and-licensing)
14. [Testing and evaluation](#14-testing-and-evaluation)
15. [Milestones for the build](#15-milestones-for-the-build)
16. [Owner gates and working rules](#16-owner-gates-and-working-rules)
17. [Initial scope and what is deferred](#17-initial-scope-and-what-is-deferred)
18. [Risks](#18-risks)
19. [Decisions for the owner](#19-decisions-for-the-owner)

---

## 1. The recommendation in one page

**A Curiosity discovery is a concept, not a URL.** PIA's existing feeds are built around `items`: one row per web
page, ranked by importance, relevance and recency. A discovery is different. It is an idea (the Antikythera
mechanism, Braess's paradox, the Great Oxygenation Event), explained by PIA, grounded in several sources, and judged
by how interesting it is, not by how new it is. So Curiosity gets its **own small domain** (`src/pia/curiosity/`,
its own tables, its own learning model) and **reuses PIA's lower layers**: the HTTP retry layer, the guarded fetcher,
text extraction, canonical URLs, the Groq client, the cost meter and budget, the worker loop, FTS5, the web app's
shell, design tokens and margin-note identity.

**Where the content comes from (first release).**

- **Wikipedia is the backbone for finding and grounding concepts.** It covers practically every field. Its quality
  markers (Featured and Good articles, plus size and citation counts) give a quality floor. Its topic classifier
  (`articletopic:`) maps articles onto fields. Its citations lead to the original papers and books. It is free, and
  its API needs no key. All of this was probed live on 2026-11-21 (section 2.3).
- **Groq proposes "bridge" concepts** for adjacent discovery (a concept from another field that connects to
  something the owner enjoyed). Every proposal must resolve to a real, good-quality Wikipedia article before it is
  used. A model's idea is never content by itself.
- **PIA's own library** supplies further reading. If an item PIA already acquired (a Quanta article, a Terence Tao
  post) relates to the concept, the discovery links to it.

**How a discovery is made.** The worker keeps a pool of about 24 ready discoveries, so a refresh is instant. Each
concept goes through five steps:

1. Candidate.
2. Cheap batched screen (`gpt-oss-20b`): is this interesting, explainable and timeless?
3. Grounding text and citations fetched.
4. Explainer written (`gpt-oss-120b`), with every block tagged *established*, *interpretation*, *hypothesis* or
   *speculation*, and tied to sources.
5. Independent grounding check (`gpt-oss-20b`), plus a deterministic number check. Unsupported claims are removed;
   a discovery that fails is discarded.

**How the feed is chosen.** A set of 8 discoveries is composed from the pool across three dimensions: *Familiar
ground*, *Next door* and *Far afield*. The dimension is computed from the owner's current interest model, not stored
on the discovery, so a new interest moves from far afield to familiar on its own.

- **The interest model** is a Beta distribution per field, per angle (story, idea, puzzle, experiment...) and per
  theme. It is recomputed from the event log with a 120-day half-life, so it is inspectable, undoable and follows
  changing taste.
- **Choosing within a dimension** uses Thompson sampling, so the model keeps testing what it is unsure of.
- **Hard floors protect surprise.** At least two Far-afield slots in every Balanced set. Never more than two
  discoveries per field. No two discoveries with the same theme. Never the same concept twice, with identity fixed
  by Wikidata ID.

**What it costs.** About **$0.005 per discovery**: roughly $0.04 a day for one set and $0.12 for three. It has its
own daily cap ($0.25) inside PIA's existing $1.00. Tests cost nothing (fake model, recorded Wikipedia fixtures).

**What it is not.** It does not touch Today, Latest, Important, notifications or the main ranking formula. It writes
nothing to `topics.affinity`. Main-profile interests seed Curiosity's priors read-only, and an emerging Curiosity
interest is only ever *suggested* to the main profile, for the owner to accept. It has no dependency on
Discussions; it leaves a clean anchor seam for it.

**The build** is 11 milestones (M0 to M10, section 15), each a Sonnet subagent with tests and acceptance criteria,
plus owner gates for spend and quality (section 16). The first usable version is M0 to M8. M9 and M10 integrate and
harden it.

---

## 2. What exists, and what it means for Curiosity

### 2.1 Inspected

`src/pia/store/schema.py` (2 migrations, real database at `user_version` 2), `store/db.py`, `intel/learn.py`,
`intel/brief.py`, `intel/reader.py`, `intel/usage.py`, `llm/client.py`, `worker.py`, `server/app.py` (routes, CSP),
`server/static/js/*` (Preact and htm, no build step), `config/models.toml`, `config/taxonomy.toml`, the roadmap,
architecture and design docs, the Discussions spec on `feature/discussions`. The real database was queried
read-only for counts.

### 2.2 Findings that shape the plan

| Finding | Consequence for Curiosity |
|---|---|
| 3,460 items from 93 active sources; all are recency-oriented (arXiv listings, blogs, news, jobs). Kinds: paper 1,432, article 961, news 454... | The existing acquisition does not produce concept-level, evergreen material. Curiosity needs a new kind of candidate supply, not another ranking of `items`. |
| `items` rows flow into Latest, Important, assessment, notifications, relations and FTS by default. | Making discoveries (or their Wikipedia sources) into `items` rows would leak them into every news surface, and every query would need an exclusion. **Curiosity uses its own tables.** |
| `learn.record_signal` nudges `topics.affinity`, which feeds `relevance`, which feeds the Important ranking. | Curiosity must not call it. Exploring economics for fun would otherwise reshape the Important feed. **Curiosity has a separate interest model**, with an explicit, owner-confirmed bridge back to the main profile. |
| 9,371 auto-discovered topics, 139 of 167 seed topics rated; domain weights exist. | Good **read-only priors** for "Familiar ground" on day one (cold start). |
| `brief.py` is a proven pattern: strict JSON schema, "use only the supplied text", untrusted-data delimiting, lazy caching. | The explainer writer follows the same pattern, with a richer schema (epistemic labels, source references). |
| `Meter` plus `spent_today` plus `[budget].daily_usd = 1.00`; actual spend is cents a day (assessment $0.20 over the database's life). | Curiosity adds tasks to `[tasks]`, its own sub-cap, and runs after the core steps so it can never starve assessment. |
| CSP is `style-src 'self'; img-src 'self' data:`, and the UI has a no-innerHTML rule. | **Maths renders as MathML** (no inline styles; built with DOM calls, not innerHTML). **Images are fetched once, cached and served by PIA**, never hot-linked. |
| The web app uses hash routes, a rail plus mobile tab bar, the reader sheet with per-kind templates, and blue margin notes as the product's identity. | Curiosity is a new rail section with its own page and a full discovery page. Its "why this is here" note is the margin note. |
| `feature/discussions` uses **migrations 3 and 4** and decision numbers **A16 to A22**. Its spec already anticipates "a Curiosity entry" as a future anchor (F4). | Curiosity's migration becomes v3 on `main`. If Discussions is ever merged, its migrations must be renumbered to follow it. This is recorded in the roadmap. Curiosity's decisions are numbered **A23 to A30** so the branches never collide. Discovery records keep a text snapshot so a future Discussion can anchor on one. |
| The benchmark rules forbid changing the main ranking without a new corpus. | Curiosity does not change the main ranking, so those rules are not engaged. Curiosity's own ranking is evaluated by simulation and the owner's review (section 14). |
| 893 tests, CI on Ubuntu and Windows, Node tests for presentation functions, axe checks in the redesign. | Every milestone keeps the full suite green and adds its own tests in the same style. |

### 2.3 Wikipedia capabilities probed on 2026-11-21 (free, no key)

- `list=search&srsearch=articletopic:physics hastemplate:"Featured article"&srsort=random` returns random Featured
  physics articles (28 hits). With `hastemplate:"Good article"`: physics 100, mathematics 185, philosophy and
  religion 1,107. `articletopic:mathematics` alone has 30,768.
- So **Featured and Good status alone is too thin for STEM**. The quality floor must also accept large,
  well-cited articles (size and citation count). The screening step then judges interest.
- `articletopic:economics` returned 0. The label vocabulary differs from our field names (probably
  `business-and-economics`). M0 confirms the exact labels.

---

## 3. Product experience

### 3.1 The moment it is designed for

A free ten minutes. The owner opens PIA, goes to **Curiosity**, and sees a set of eight discoveries. Each card has a
field, a title, a two-line hook that makes the case for it, the reading time, and a blue margin note saying why it is
here ("Because you enjoyed *The Antikythera mechanism*" or "Far afield: something new"). They open one. They read a
clear explanation with an example, a worked idea or an experiment. They see where the claims come from and which
parts are established or debated. They follow a link to the original paper or book if they want, or press **Explore
next** on a related concept. At the end they give a one-tap rating if they feel like it.

The set **ends**. There is no infinite scroll. At the bottom: "That was this set." A **New set** button shows how many
sets remain today (3 by default, a setting). Earlier sets stay available under **Earlier sets**, so nothing is lost
and nothing is shown again as new.

### 3.2 The three dimensions

| Dimension (UI name) | Definition, computed when a set is composed | Default share of 8 (Balanced) |
|---|---|---|
| **Familiar ground** | The discovery's primary field is one the owner is established in (interest mean ≥ 0.60 with enough evidence, or seeded from a priority space). | 3 |
| **Next door** | The primary field is not established, but it connects to one that is: a secondary field or theme of the discovery is established, or the field is a configured neighbour of an established field. | 3 |
| **Far afield** | Neither. Chosen for quality and for fields the owner has seen least. | 2 |

**Exploration setting** (owner control): *Comfort* 4/3/1, *Balanced* 3/3/2 (default), *Adventurous* 2/3/3. Within
a setting, the mix adapts by at most one slot toward the dimension the owner rates best. The Far-afield floor never
drops below the setting's minimum (1 for Comfort, otherwise 2).

### 3.3 A discovery, top to bottom

1. **Field · angle · level · reading time** (for example "Mathematics · Puzzle · Level 3 · 6 min").
2. **Title** and **hook**: why this is fascinating, in two or three sentences.
3. **The central idea** in one sentence, set apart.
4. **Explanation**: 3 to 6 short sections. A section can contain:
   - paragraphs;
   - an **example** box;
   - a **worked idea or maths** block (LaTeX rendered as MathML);
   - an **experiment** ("try this" or "how they tested it").
5. **Epistemic margin notes.** Unmarked text is *established*. A block that is an *interpretation*, *hypothesis* or
   *speculation* carries a blue margin label, and its sources sit beside it.
6. **Open questions** (always labelled hypothesis or speculation), where the topic has them.
7. **Sources**: what the explanation was written from (for example "Wikipedia: *Braess's paradox*, CC BY-SA"), with
   links.
8. **Go deeper**: original papers (DOI), books (ISBN) and articles selected from the grounding article's own
   citations, plus related items already in the PIA library.
9. **Related concepts**: 3 to 5 linked concepts, each with a one-line reason and an **Explore next** button (makes or
   opens that discovery).
10. **Feedback** (optional, never nagging):
    - Interest: *Very interesting · Interesting · Neutral · Not interesting · Already knew this*.
    - Difficulty: *Too easy · About right · Too advanced*.
    - Plus **Save** and **Report a problem**.

The card itself offers two quick actions, *Not for me* and *Knew this*, because both can be judged from the hook.

### 3.4 What Curiosity will not do

- It will not show news, current events or anything whose interest is that it happened this week (screened out).
- It will not repeat a concept in a new set. Identity is the Wikidata ID, and redirects resolve to the same page.
- It will not stop exploring. Floors, field caps and Thompson sampling keep surprise in every set.
- It will not nag. Ratings are optional and no badges or counts urge you on.
- It will not be a chatbot, and it will not need Discussions.

---

## 4. Decisions and the alternatives rejected

Recorded in `docs/platform/ARCHITECTURE.md` at M10 as A23 to A30 (A16 to A22 belong to the Discussions branch).

| # | Decision | Alternatives considered | Why |
|---|---|---|---|
| A23 | **Curiosity is its own domain** (`pia.curiosity`, its own tables), reusing PIA's lower layers, not `items`. | Discoveries as `items` of kind `discovery`; discoveries as briefs on existing items | A discovery is a concept with several sources, judged on interest rather than recency. As `items` rows they would leak into Latest, Important, assessment, notifications and relations, and every query would need an exclusion. Briefs on items would restrict Curiosity to what news sources happen to publish. |
| A24 | **Wikipedia is the concept backbone in the first release**: candidate discovery, field mapping, grounding text, citations to originals, identity (Wikidata ID) and lead image. Model ideas must resolve to a real article. | Model-generated topics from its own knowledge; new evergreen RSS sources (Aeon, Nautilus, SEP, MacTutor) first; Groq web search | Wikipedia is broad, quality-graded, free, keyless, structured and citable. Ungrounded model topics invite confident fabrication. New RSS sources need a `sources.purpose` migration (a table rebuild in SQLite) and give a narrower supply; they are iteration 2 (section 17). Web search costs money per call and is hard to verify. |
| A25 | **Ground, write, verify.** The explainer may use only the supplied source text. Each block carries an epistemic status and source references. A separate cheaper model checks support block by block. A deterministic check rejects numbers that are not in the sources. | Single-pass writing; human review of each item; no labels | The owner requires grounding and an explicit fact, interpretation, hypothesis and speculation distinction. A second pass costs about $0.0008 and catches unsupported claims. It is not proof, so the report button and the trial review remain (section 14). |
| A26 | **A separate, event-derived interest model** for Curiosity: Beta posteriors per field, angle and theme, recomputed from the event log with time decay. The main profile is a read-only prior. Emerging interests are *suggested* to the main profile. | Reuse `topics.affinity`; write Curiosity signals into the main profile; a learned embedding model | Discovery behaviour must not reshape Important. Beta posteriors give uncertainty, which Thompson sampling needs to keep exploring. Recomputing from events makes undo exact and the profile explainable. Embeddings are deferred in the PRD and need a dependency or provider PIA does not have. |
| A27 | **Dimensions are computed at composition time, not stored on discoveries.** | Generate per dimension and label permanently | Interests change. A pre-labelled "unexpected" discovery becomes familiar once the owner has embraced that field. Computing keeps the meaning honest. |
| A28 | **A pre-generated pool** (target 24, which is 3 sets) topped up by the worker within per-cycle and daily caps. On-demand generation only for *Explore next*. | Generate at refresh time | Eight writes plus verifications take minutes on Groq, and the free tier rate-limits. A pool makes a refresh instant and lets generation run slowly and cheaply in the background. |
| A29 | **Sets, not a stream**: 8 discoveries per set, a daily set allowance (default 3), and history kept. | Infinite scroll; one set per day | The owner asked for an alternative to mindless scrolling. A finite set with an end marker supports that. History keeps every discovery reachable. |
| A30 | **Concept identity is the Wikidata ID** (fallback: Wikipedia page id after redirect resolution). A concept is shown as new at most once. Near-duplicates are blocked by a theme-overlap rule and an FTS similarity check on the central idea. | Title matching only; embeddings | "Repeated recommendations disguised with different titles" happens when identity is a title. A stable external ID solves the hard case for free. The theme and FTS rules catch close neighbours (two framings of one idea). |

---

## 5. Architecture

### 5.1 Shape

```
 worker cycle (existing):  acquire -> classify -> assess -> ... -> briefs -> [curiosity] -> discovery -> decay -> backup
                                                                                  |
  curiosity step: plan demand for the next 2 sets -> fill candidates -> screen -> ground -> write -> verify -> pool
                       |                                   |               |         |        |
                 interest model (pure)          Wikipedia API (free)   Groq 20b  Groq 120b  Groq 20b
                       ^
  API (curiosity router) --- sets, discoveries, events, feedback, explore-next, profile ---> web app #/curiosity
```

### 5.2 Package layout (new code)

```
src/pia/curiosity/
  __init__.py
  fields.py       # load config/curiosity.toml: fields, adjacency, articletopic labels, domain links, presets, weights
  store.py        # all Curiosity SQL: concepts, discoveries, sources, texts, sets, events, feedback
  wikipedia.py    # client: search, page info and Wikidata ID, plain-text extract, citations (Parsoid HTML), pageviews, lead image and licence
  candidates.py   # fill the concept pool per field (G1), bridge ideation (G2); identity and dedup
  screen.py       # batched interest, depth and suitability screen (gpt-oss-20b)
  write.py        # explainer prompt, JSON schema, validation (gpt-oss-120b)
  verify.py       # block-level grounding check (gpt-oss-20b) and deterministic number check
  generate.py     # concept -> discovery orchestration, state machine, retries
  model.py        # interest model: events -> posteriors, dimensions, difficulty (pure functions)
  compose.py      # set composition: mix, Thompson sampling, constraints (pure, injected RNG)
  pipeline.py     # the worker step: demand planning, budget checks, pool top-up
  api.py          # FastAPI APIRouter, mounted by server/app.py (keeps app.py from growing)
config/curiosity.toml                    # committed, non-personal
src/pia/server/static/js/curiosity.js    # Curiosity page, discovery page, feedback, dwell tracking
src/pia/server/static/vendor/temml/      # LaTeX -> MathML, vendored (no CDN), see 10.5
tests/test_curiosity_*.py, tests/fixtures/curiosity/
```

Existing files touched (small, listed so reviews can check scope):

- `store/schema.py`: append migration 3.
- `worker.py`: one `_step` call.
- `server/app.py`: mount the router, add a Curiosity block to `/api/system`, include discoveries in search.
- `intel/usage.py`: default task names.
- `config/models.toml`: tasks and budgets.
- Static JS: route, rail, tab bar, Library tab, Interests tab, palette.

---

## 6. Data model

Migration 3, appended to `MIGRATIONS`. UTC ISO strings, `now` passed in. Draft SQL, which the M1 builder may refine
(names and checks are binding, indexes and defaults may be tuned):

```sql
CREATE TABLE cur_concepts (                -- a candidate idea, before and after it becomes a discovery
    id            INTEGER PRIMARY KEY,
    key           TEXT NOT NULL UNIQUE,    -- 'wd:Q12345', or 'enwiki:<pageid>' when no Wikidata ID exists
    title         TEXT NOT NULL,           -- canonical Wikipedia title after redirects
    pageid        INTEGER,
    field         TEXT NOT NULL,           -- primary field slug (config/curiosity.toml)
    origin        TEXT NOT NULL CHECK (origin IN ('pool','bridge','related','library')),
    origin_ref    TEXT NOT NULL DEFAULT '',   -- e.g. the discovery id a bridge or related concept came from
    quality       TEXT NOT NULL DEFAULT '{}', -- {"badge":"good|featured|none","bytes":..,"refs":..,"views30":..}
    screen        TEXT,                       -- raw screening answer (JSON)
    score         REAL,                       -- screened interest x depth x suitability, 0..1
    status        TEXT NOT NULL DEFAULT 'candidate'
                  CHECK (status IN ('candidate','screened','rejected','writing','ready','failed','quarantined','used')),
    attempts      INTEGER NOT NULL DEFAULT 0,
    reason        TEXT NOT NULL DEFAULT '',   -- why rejected, failed or quarantined
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX idx_cur_concepts_status ON cur_concepts(status, field);

CREATE TABLE cur_discoveries (
    id            INTEGER PRIMARY KEY,
    concept_id    INTEGER NOT NULL UNIQUE REFERENCES cur_concepts(id) ON DELETE CASCADE,
    title         TEXT NOT NULL,
    hook          TEXT NOT NULL,
    central_idea  TEXT NOT NULL,
    body          TEXT NOT NULL,           -- JSON: sections[{heading, blocks[{type,text,latex,status,refs[]}]}], open_questions[]
    field         TEXT NOT NULL,           -- primary field
    fields        TEXT NOT NULL DEFAULT '[]',  -- secondary fields (max 2)
    angle         TEXT NOT NULL CHECK (angle IN ('story','idea','puzzle','phenomenon','experiment','invention','person','debate')),
    themes        TEXT NOT NULL DEFAULT '[]',  -- 2-4 normalised theme slugs
    level         INTEGER NOT NULL CHECK (level BETWEEN 1 AND 5),
    minutes       INTEGER NOT NULL,
    related       TEXT NOT NULL DEFAULT '[]',  -- [{title, key?, why}] resolved to real articles
    image         TEXT,                        -- JSON {path, credit, licence, source_url} or NULL
    verify        TEXT NOT NULL DEFAULT '{}',  -- {"checked":n,"dropped":n,"numbers_flagged":[..],"model":..}
    model         TEXT NOT NULL,
    version       TEXT NOT NULL,               -- prompt version
    status        TEXT NOT NULL DEFAULT 'ready' CHECK (status IN ('ready','shown','withdrawn')),
    created_at    TEXT NOT NULL,
    shown_at      TEXT,                        -- first time it appeared in a set
    opened_at     TEXT,
    saved_at      TEXT,
    withdrawn_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_cur_discoveries_status ON cur_discoveries(status, field);
CREATE INDEX idx_cur_discoveries_saved ON cur_discoveries(saved_at) WHERE saved_at IS NOT NULL;

CREATE TABLE cur_sources (                 -- what a discovery was written from, and where to go deeper
    id            INTEGER PRIMARY KEY,
    discovery_id  INTEGER NOT NULL REFERENCES cur_discoveries(id) ON DELETE CASCADE,
    ref           TEXT NOT NULL,           -- 'S1', 'S2'...: the id blocks cite
    role          TEXT NOT NULL CHECK (role IN ('grounding','deeper','library')),
    kind          TEXT NOT NULL CHECK (kind IN ('encyclopedia','paper','book','article','web','pia_item')),
    title         TEXT NOT NULL,
    url           TEXT,
    publisher     TEXT NOT NULL DEFAULT '',
    year          TEXT NOT NULL DEFAULT '',
    doi           TEXT,
    isbn          TEXT,
    licence       TEXT NOT NULL DEFAULT '',
    item_id       INTEGER REFERENCES items(id) ON DELETE SET NULL,   -- when it is an item PIA already has
    UNIQUE (discovery_id, ref)
);

CREATE TABLE cur_texts (                   -- grounding text cache, by canonical URL (private analysis cache)
    canonical_url TEXT PRIMARY KEY,
    fetched_at    TEXT NOT NULL,
    ok            INTEGER NOT NULL,
    text          TEXT,
    citations     TEXT NOT NULL DEFAULT '[]',  -- parsed from the article's reference list
    revision      TEXT,                        -- Wikipedia revision id, for provenance
    error         TEXT
);

CREATE TABLE cur_sets (
    id            INTEGER PRIMARY KEY,
    created_at    TEXT NOT NULL,
    exploration   TEXT NOT NULL,           -- comfort | balanced | adventurous at the time
    plan          TEXT NOT NULL,           -- JSON: target mix, actual mix, seed, shortfall
    partial       INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE cur_set_items (
    set_id        INTEGER NOT NULL REFERENCES cur_sets(id) ON DELETE CASCADE,
    discovery_id  INTEGER NOT NULL REFERENCES cur_discoveries(id) ON DELETE CASCADE,
    position      INTEGER NOT NULL,
    dimension     TEXT NOT NULL CHECK (dimension IN ('familiar','adjacent','unexpected')),
    why           TEXT NOT NULL,           -- the margin note, written by code from the composition reason
    PRIMARY KEY (set_id, discovery_id)
);
CREATE INDEX idx_cur_set_items_discovery ON cur_set_items(discovery_id);

CREATE TABLE cur_feedback (                -- the CURRENT explicit judgement; changing it replaces it (undo = clear)
    discovery_id  INTEGER PRIMARY KEY REFERENCES cur_discoveries(id) ON DELETE CASCADE,
    interest      TEXT CHECK (interest IN ('very','interesting','neutral','not','knew')),
    difficulty    TEXT CHECK (difficulty IN ('easy','right','hard')),
    updated_at    TEXT NOT NULL
);

CREATE TABLE cur_events (                  -- implicit behaviour; the interest model is recomputed from this + cur_feedback
    id            INTEGER PRIMARY KEY,
    discovery_id  INTEGER REFERENCES cur_discoveries(id) ON DELETE CASCADE,
    kind          TEXT NOT NULL CHECK (kind IN ('impression','open','read','dwell','bounce','save','unsave','revisit',
                                                'source_click','related_click','explore_next','report')),
    value         REAL NOT NULL DEFAULT 0, -- seconds for dwell, fraction for scroll depth
    ref           TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX idx_cur_events_discovery ON cur_events(discovery_id, kind);
CREATE INDEX idx_cur_events_at ON cur_events(created_at);

CREATE TABLE cur_field_prefs (             -- the owner's explicit field controls (never learned)
    field         TEXT PRIMARY KEY,
    preference    TEXT NOT NULL CHECK (preference IN ('more','less','muted')),
    updated_at    TEXT NOT NULL
);

CREATE VIRTUAL TABLE cur_fts USING fts5(title, hook, central_idea, themes, tokenize = 'porter unicode61');
-- kept in step with cur_discoveries by triggers, as items_fts is
```

Settings (existing `settings` table): `curiosity.exploration`, `curiosity.sets_per_day`, `curiosity.start_level`,
`curiosity.enabled`.

**Why no stored profile table.** The interest model is a pure function of `cur_feedback`, `cur_events`, the
discoveries' fields, angles and themes, `cur_field_prefs` and the main profile's priors. A few thousand rows recompute
in milliseconds. It is cached in memory per request, not persisted. This makes undo exact (clearing a rating removes
its evidence completely), keeps the model explainable, and lets weights change without a migration (the same reasoning
as A8 for judgements and scores).

---

## 7. Content pipeline: from concept to discovery

### 7.1 Fields

`config/curiosity.toml` defines about 23 fields. Each has a slug, name, one-line description, the Wikipedia
`articletopic` labels (plus optional search terms) used to find candidates, linked PIA domains (for priors), and 3 to 5
neighbours (for *Next door*). Starting list, to be checked in M0 against the real articletopic vocabulary:

| Field | Wikipedia articletopic (verify in M0) | PIA domains (prior) | Neighbours |
|---|---|---|---|
| ancient-world: Ancient civilisations and archaeology | history + "ancient", "archaeolog" | | world-history, art-literature, linguistics, history-of-science |
| world-history: History and how societies changed | history, military-and-warfare | geopolitics | ancient-world, politics, economics, exploration |
| history-of-science: Discoveries and the people behind them | history + science terms; biography (scientists) | science-tech | physics, mathematics, medicine, engineering |
| mathematics | mathematics | mathematics | computing, physics, strategy, philosophy |
| physics: Physics and the nature of reality | physics | physics | mathematics, astronomy, chemistry, philosophy |
| astronomy: Astronomy, space and cosmology | space | space | physics, earth, history-of-science, engineering |
| computing: Computer science and information | computing | software, cybersecurity | mathematics, minds-machines, linguistics, engineering |
| minds-machines: AI, minds and cognition | computing, technology + terms | ai | computing, psychology, neuroscience, philosophy |
| biology: Life, evolution and ecology | biology | | medicine, chemistry, earth, psychology |
| medicine: Medicine and the human body | medicine-and-health | | biology, neuroscience, history-of-science, chemistry |
| neuroscience: The brain | medicine-and-health, biology + "neuro" | | psychology, medicine, minds-machines, biology |
| chemistry: Chemistry and materials | chemistry | | physics, biology, engineering |
| earth: Earth, climate and oceans | earth-and-environment | | biology, exploration, astronomy, chemistry |
| economics: Economics, money and markets | business-and-economics | economics, quant-finance | strategy, world-history, psychology, politics |
| strategy: Game theory, decisions and strategy | mathematics, business-and-economics + terms | quant-finance | economics, mathematics, psychology, politics |
| politics: Politics, law and institutions | politics-and-government, society | geopolitics | world-history, economics, philosophy |
| philosophy: Philosophy and ideas | philosophy-and-religion | | mathematics, physics, psychology, minds-machines |
| psychology: Psychology and behaviour | society, medicine-and-health + terms | | neuroscience, economics, philosophy, linguistics |
| linguistics: Language and writing | linguistics | | psychology, ancient-world, computing, philosophy |
| engineering: Engineering and inventions | engineering, technology | robotics | physics, architecture, computing, history-of-science |
| architecture: Architecture, design and cities | architecture, visual-arts | | engineering, art-literature, world-history |
| art-literature: Art, music and literature | visual-arts, music, literature | | ancient-world, architecture, psychology, mathematics |
| exploration: Exploration and geography | geographical, transportation | | earth, world-history, astronomy |

"Paradoxes, experiments and unusual ideas" are **angles**, not fields, so they occur in every field:
`story` (how it was found), `idea`, `puzzle` (paradox, problem), `phenomenon` (a surprising fact of nature),
`experiment`, `invention`, `person` (only when an idea is at the centre), `debate` (an open or contested question).

### 7.2 Candidate generators (first release)

**G1, field pool.** For a field that the demand plan needs, query Wikipedia search with the field's articletopic
labels and `srsort=random`, in two tiers:

1. Featured or Good articles.
2. Other articles that pass the size and citation floor: at least 25 KB and at least 25 references (thresholds in
   config; M0 calibrates them).

Filters (deterministic):

- **Excluded titles**: lists, disambiguations, "Timeline of", "Outline of", "Index of", years, "in 2025"-style
  titles.
- **Excluded categories**: living-person biographies, current events, sports seasons, elections after 2015, companies
  and products, and fictional works (M0 finalises the category and word rules).

Each passing article gets its Wikidata ID (`pageprops.wikibase_item`) and its 30-day page views, and is upserted into
`cur_concepts` (the unique key blocks duplicates).

**G2, bridges.** For the *Next door* demand, take 3 to 5 recent discoveries the owner rated *Interesting* or better
(or a seeded priority field on cold start). Ask `gpt-oss-120b` for 8 concepts from *other* fields that connect to
them, each with a one-line reason and its exact Wikipedia article title. Every title is resolved through the search
API, which must return an exact or redirect match, pass the G1 filters and pass the quality floor. Unresolved ideas
are dropped and counted. The bridge's source discovery is stored as `origin_ref`, so the margin note can say
"Connects to *X*, which you enjoyed".

**Related concepts (on demand).** A discovery's related concepts come from links in its grounding article (the writer
picks from the supplied link list only). *Explore next* creates a `related` concept and generates it immediately.

### 7.3 Screening (batched, cheap)

`gpt-oss-20b`, strict schema, 10 candidates per call. Each candidate is sent as title, field, quality badge and the
first 1,200 characters of the article. The model returns:

- `interest` 0 to 1: would a curious, educated reader find this fascinating? Is there a hook?
- `depth` 0 to 1: is there enough substance for a 4 to 8 minute explanation?
- `timeless`: bool, not news or current affairs.
- `suitable`: bool. False for a list, a biography without an idea, trivia, or graphic or exploitative material.
- The suggested angle, up to 2 secondary fields, 2 to 4 themes, and the natural level (1 to 5).

`score = interest × (0.5 + 0.5·depth)`. A candidate passes if `timeless`, `suitable` and `score ≥ 0.55` (config).
Poison isolation follows `assess.py`: split the batch on bad output. The raw answer is stored in `cur_concepts.screen`.

### 7.4 Grounding

For a screened concept, fetch:

1. The **plain-text extract** of the article (Action API `prop=extracts&explaintext`), capped at 14,000 characters,
   with section headings kept.
2. The **citation list** from the Parsoid HTML (`/api/rest_v1/page/html/{title}`), keeping entries with a DOI, an
   ISBN or an external URL (title, authors, year, publisher). At most 40.
3. The **internal link list** of the article (for related concepts), filtered to main-namespace articles. At most 60.
4. The **lead image** with its licence metadata (`imageinfo` and `extmetadata`). If the licence is free, the image is
   fetched once through `safefetch.guarded_get` (at most 1 MB, raster types only), stored under
   `data/curiosity/images/`, and served by PIA.

Everything is cached in `cur_texts` with the revision id. Wikipedia requests go through the shared `http` client with
PIA's generic User-Agent (no personal details), `maxlag=5`, one request at a time, and the existing retry layer.

**Library further reading.** An FTS query over `items_fts` with the concept title and themes finds at most 2 items
from the owner's library whose title matches strongly. They are attached as `role='library'` sources. They are not
used as grounding in the first release.

### 7.5 Writing the explainer

`gpt-oss-120b`, strict JSON schema, `reasoning_effort="low"`, `max_tokens` about 3,500. The inputs are delimited as
untrusted data:

- the article text;
- the numbered source list: S1 is the article itself; S2 onward are citations the writer may name as "go deeper";
- the link list;
- the target level and its definition;
- the angle.

Output schema (outline):

```
title, hook (2-3 sentences), central_idea (1 sentence), level (1-5), minutes (estimated reading time),
sections: [ {heading, blocks: [ {type: paragraph|example|math|experiment, text, latex?, status: established|interpretation|hypothesis|speculation, refs: ["S1", ...]} ]} ]  (3-6 sections)
open_questions: [ {text, status: hypothesis|speculation, refs} ]  (0-3)
deeper: [ "S4", "S7", ... ]   (2-5 citations worth reading, chosen ONLY from the list)
related: [ {title (from the link list ONLY), why} ]  (3-5)
themes: [slug], angle
```

Prompt rules (the builder writes the full text):

- Use only the supplied text; no outside facts, numbers, names or dates.
- **Status is the source's own framing.** If the source says "proposed", "it is thought", "disputed", "one theory",
  the block is not *established*.
- An *interpretation* is the significance or meaning the source attributes. The writer adds no opinion of its own.
- Maths only when the source contains it or it is a standard restatement of something the source states.
- Examples must be from the source, or clearly framed as an illustration ("For instance, imagine...") and labelled
  *interpretation*.
- Write at the level's definition. No hype words. Define unusual terms.

Level definitions (also shown in the UI tooltip):

| Level | Name | Definition |
|---|---|---|
| 1 | Anyone | No background assumed; no formulas |
| 2 | General reader | School science; simple numbers |
| 3 | Curious undergraduate (default) | Comfortable with basic algebra and scientific ideas; one formula if it helps |
| 4 | Advanced | Undergraduate STEM; formulas and technical terms used directly |
| 5 | Specialist | Assumes the field's standard vocabulary |

### 7.6 Verifying

1. **Deterministic checks** (code, free):
   - every `refs` id exists;
   - every `deeper` id is a citation;
   - every `related` title is in the link list (otherwise dropped);
   - every number of 2 or more digits, every year, and every percentage in the text appears in the source text,
     after normalising "1,000" and "1000". A block with an unmatched number is flagged.
   - LaTeX passes a size limit and a character allowlist.
2. **Model check** (`gpt-oss-20b`): send the blocks (id, text, status) with the source passages, in chunks if long.
   For each block the model returns `supported | partly | unsupported` and `status_ok: bool`. The outcome:
   - an *unsupported* block, or a deterministically flagged block the model does not mark *supported*, is removed;
   - a *partly* block is downgraded to *interpretation* if it was *established*;
   - a block with `status_ok=false` gets its status raised one step toward caution.
3. **Reject the discovery** if any of these hold: the hook or central idea is unsupported; more than 25% of blocks
   are removed; fewer than 3 blocks remain. The concept's `attempts` goes up; after 2 failures it is quarantined.
   Verification statistics are stored in `cur_discoveries.verify` and shown on the System page.

### 7.7 State machine and failure handling

```
candidate --screen--> screened | rejected
screened  --ground+write+verify--> ready (discovery created) | failed (attempts < 2, retried next cycle) | quarantined
ready     --shown in a set--> used     (the discovery's status becomes 'shown')
writing   --older than 30 min--> screened   (a crash mid-write is recovered)
```

- `LLMUnavailable` (network, rate limit) stops the step for this cycle and is never held against a concept.
- `LLMBadOutput` increments attempts.
- A Wikipedia failure skips that concept for this cycle.

---

## 8. Recommendation logic

### 8.1 The interest model (`model.py`, pure)

There are three families of arms, each with Beta(α, β):

- **fields** (about 23);
- **angles** (8);
- **themes** (open-ended slugs; only themes with evidence exist).

**Priors** (never decayed):

| Main profile | Prior Beta | Mean |
|---|---|---|
| Field linked to a PIA domain with weight ≥ 1.2, or containing a topic rated level ≥ 2 | (4, 2) | 0.67, established on day one |
| Field linked to a domain of normal weight | (2, 1.6) | 0.56 |
| Unlinked field | (1.5, 1.5) | 0.50 |
| Linked domain hidden (weight 0) | (1, 2) | 0.33. Still eligible for Far afield. |
| Owner preference *more* | +2 α | |
| Owner preference *less* | +2 β | |
| Owner preference *muted* | | Field excluded from every dimension, until unmuted |

Angles and themes start at (1, 1).

**Evidence.** Each discovery's signals (section 9) produce `(Δα, Δβ)`. They are applied with weight 1.0 to the primary
field, 0.4 to each secondary field, 0.6 to the angle and 0.8 to each theme. Every piece of evidence is multiplied by
`0.5 ^ (age_days / 120)`. This is how changing preferences are followed: a phase from a year ago has a sixteenth of
its original weight.

**Derived per field:**

- `mean = α/(α+β)`;
- `n = α+β−prior_strength` (the evidence mass);
- `established = mean ≥ 0.60 and (n ≥ 3 or prior established)`;
- `emerging = established and the prior was not established, with at least 3 positive discoveries in 60 days`.

**Difficulty per field.** Start at `curiosity.start_level` (default 3). Each *Too easy* adds 0.5, *Too advanced*
subtracts 0.5, *Knew this* adds 0.25. All are decayed the same way, and the result is clamped to 1 to 5. The target
level is the rounded value.

### 8.2 Dimension of a discovery (computed per composition)

- `familiar` if the primary field is established;
- else `adjacent` if a secondary field or a theme is established (theme mean ≥ 0.65 with n ≥ 2), or the primary field
  is a configured neighbour of an established field;
- else `unexpected`.

### 8.3 Composing a set (`compose.py`, pure, injected RNG)

1. **Target mix** from the exploration setting (3.2). Then the adaptive shift: over the last 40 rated discoveries,
   take the mean rating score per dimension (very 1.0, interesting 0.75, neutral 0.4, not 0.0; *knew* excluded). If
   the best and worst dimensions differ by ≥ 0.15 and each has ≥ 6 ratings, move one slot from worst to best, within
   bounds: each dimension stays within ±1 of the preset, and Far afield never goes below its floor.
2. **Eligible pool**: discoveries with status `ready`, whose field is not muted, and whose concept was never shown
   before.
3. **Score each eligible discovery** with one Thompson draw per arm per set:
   - Familiar or Next door: `s = q · θ_field · (0.7 + 0.3·θ_angle) · fit_level · fresh`.
   - Far afield: `s = q · novelty · (0.6 + 0.4·θ_angle) · max(0.35, θ_field)`.
   - Terms:
     - `q` is the screening score;
     - `θ` are samples from the Betas;
     - `fit_level = 1 − 0.2·|level − target_level(field)|`;
     - `fresh = 0.7` if the field appeared in the previous set, else 1;
     - `novelty = 1/(1 + times the field was shown in the last 30 days)`.
   - The `max(0.35, …)` floor means a disliked field becomes rarer but is never impossible in Far afield (anti echo
     chamber). Muting is the only way to exclude a field, and it is the owner's explicit choice.
4. **Greedy fill**, Far-afield slots first (they are scarcest), then Next door, then Familiar. Take the highest score
   that satisfies the constraints:
   - at most 2 per primary field in a set;
   - at most 3 per angle;
   - no two discoveries sharing a theme;
   - no FTS near-duplicate of the central idea among the set and the last 3 sets (bm25 above a calibrated threshold;
     M5 calibrates on fixtures).
5. **Shortfall**: if a dimension cannot be filled, give its slot to the next dimension in the order Next door,
   Familiar, Far afield, and record the shortfall in `cur_sets.plan`. If fewer than 8 qualify in total, the set is
   `partial`: shown honestly ("PIA is preparing more"), never padded with discoveries below the quality floor.
6. **Order on the page**: interleave the dimensions so the set does not read as three blocks. Lead with the
   highest-scoring discovery.
7. **The "why" margin note**, written by code from the reason:
   - Familiar: "In your field: Mathematics", or "Because you enjoyed *X*" when there is a strong theme link.
   - Next door: "Connects to *X*" for a bridge, or "Next door to Physics".
   - Far afield: "Far afield: something new".
   - Emerging: "You've been enjoying Economics".

### 8.4 Demand planning (`pipeline.py`)

Each cycle, run the composer twice in **dry-run** over the current pool, with fixed seeds and with the first set's
picks removed for the second run, to simulate the next two sets. Every slot that falls short becomes a generation
order:

- **Familiar slot**: G1 for the established field with the highest Thompson draw.
- **Next-door slot**: G2 bridges (G1 on a neighbour field as fallback).
- **Far-afield slot**: G1 on the field with the lowest novelty-weighted exposure.

Orders are capped by `curiosity_per_cycle` (default 4 discoveries) and the daily cap. Screening runs ahead of writing
so the screened stock stays about twice the writing demand.

### 8.5 Anti-repetition, explicitly

- **Concept level**: the unique `cur_concepts.key` (Wikidata ID) means a concept is never generated twice. Redirects
  resolve to the same page before the key is computed. A concept once shown is never eligible again as new.
- **Idea level**: the theme constraint and the FTS check across the last 3 sets.
- **Field level**: the per-set cap and the `fresh` penalty.
- **Generation level**: a G2 bridge whose resolved key already exists is discarded, so bridges can never re-introduce
  a known concept under a new title.

### 8.6 Anti-echo chamber, explicitly

- Far-afield slots exist in every set and are filled first.
- Field caps and theme exclusion prevent any area from crowding out the others.
- Thompson sampling keeps testing fields with high uncertainty.
- The 120-day half-life keeps old enthusiasms from dominating.
- Far afield actively prefers *least-shown* fields.
- **Simulation tests enforce all of this** (14.2).

---

## 9. Feedback and signals

### 9.1 Evidence weights (config, `[weights]` in `curiosity.toml`)

| Signal | How it is captured | Δα | Δβ | Notes |
|---|---|---|---|---|
| Very interesting | rating | 2.5 | | |
| Interesting | rating | 1.5 | | |
| Neutral | rating | 0.5 | 0.5 | Moves the mean toward 0.5, adds certainty |
| Not interesting | rating, or *Not for me* on the card | | 2.0 | |
| Already knew this | rating, or *Knew this* on the card | 0.5 | | The subject is welcome. Also raises field difficulty by 0.25 and lowers the popularity cap (9.3). Excluded from dimension satisfaction. |
| Open | opened the discovery | 0.15 | | The hook worked. **Not proof of liking.** |
| Engaged read | active reading ≥ max(45 s, 40% of expected time) and ≥ 60% of sections reached | 0.6 | | |
| Deep read | active ≥ 150% of expected time | +0.3 | | On top of the engaged read |
| Bounce | opened, active < 15 s, no rating | | 0.15 | Weak; an action, not absence |
| Save | | 1.0 | | Unsave removes it |
| Revisit | opened again ≥ 6 h after the first open | 0.5 | | Once per day per discovery |
| Source or deeper link clicked | | 0.3 | | Once per discovery |
| Related clicked or Explore next | | 0.8 | | Also applies 0.4 Δα to the *target* concept's field |
| Impression without open | shown in a set the owner viewed, never opened | | 0.02 | **Capped at 0.3 per field per 30 days.** Not engaging is not dislike. A test pins that 50 ignored impressions move a field less than one *Not interesting*. |

When an explicit rating exists for a discovery, its implicit evidence is halved (the owner's words outrank the
inference). A changed rating replaces the old one, and undo clears it. Because the model is recomputed from current
state, nothing lingers.

### 9.2 Dwell measurement (client)

The discovery page counts **active** time:

- it counts only while the tab is visible and the page has focus, with input or scroll activity in the last 30 s;
- it ticks once per second and tracks the deepest section reached (IntersectionObserver).

On leaving (route change, `visibilitychange` to hidden, `pagehide`) it sends one
`POST /events {kind:'dwell', value:seconds, ref:'sections=4/5'}` with `fetch(..., {keepalive:true})`. The server
derives `read`, `bounce` and `revisit` from these (code, deterministic), so the rules live in one place and can be
re-derived. Expected reading time is about 230 words a minute over the body.

### 9.3 Difficulty and popularity

- The difficulty target per field drives selection (`fit_level`) and is the requested level for new writing in that
  field.
- *Knew this* twice in a field lowers that field's **popularity cap**: concepts above the field's 90th page-view
  percentile get `q × 0.8`, steering away from what an educated reader already knows.

### 9.4 Bridges to the main profile (owner-confirmed only)

When a field is `emerging` and maps to a PIA domain, or a Curiosity theme with ≥ 4 positive discoveries matches an
existing topic name, the **Interests** page shows a suggestion: "You've enjoyed 5 discoveries in Economics. Raise
*Economics* to Priority in your spaces?" or "Follow the topic *Game theory*?". Accepting uses the existing
`set_domain_weight` or `create_topic`. Nothing reaches the main profile without that click.

---

## 10. User interface

Follow `docs/design/DESIGN.md` (research desk, blue margin notes, serif reading measure, tokens in `tokens.css`).
No new visual language; Curiosity is a section of the same desk.

### 10.1 Navigation

- **Rail**: a new link **Curiosity** (icon: a small compass) directly under Today.
- **Mobile tab bar**: replace **Spaces** with **Curiosity**. Spaces moves under **More**. This is the default; the
  owner may veto it (section 19).
- Routes:
  - `#/curiosity`: the current set;
  - `#/curiosity/sets`: earlier sets;
  - `#/curiosity/d/:id`: a discovery;
  - `#/interests?tab=curiosity`: what PIA has learned.

### 10.2 Curiosity page (`#/curiosity`)

- **Header**: "Curiosity" and one line, for example "8 discoveries · 3 close to home, 3 next door, 2 far afield".
  Then the exploration control as a small segmented switch (Comfort · Balanced · Adventurous).
- **Cards** in an editorial column (desktop: two columns of cards; phone: one). Each card has:
  - the field and angle eyebrow;
  - the title, as a link;
  - the hook (3 lines);
  - the level dot and minutes;
  - the margin note (the *why*);
  - the quick actions *Not for me* and *Knew this* (each with undo, like the existing row actions);
  - a saved state.
  - Opened discoveries are marked quietly.
- **End of set**: "That was this set." Then **New set** (or "That's today's sets. Come back tomorrow", plus **Earlier
  sets**). If the pool is short: "PIA is preparing more discoveries (5 in progress)."
- **Empty state**:
  - With no Groq key: say why, and show any discoveries already generated.
  - With a key and an empty pool on first use: "Preparing your first set...". The worker is nudged and the page
    polls every 10 s, up to 3 minutes.

### 10.3 Discovery page (`#/curiosity/d/:id`)

A full page, not the reader sheet: a discovery is longer than a brief and has its own structure. It reuses the
sheet's typography (680 px serif measure) and margin column.

- **Main column**: eyebrow, title, hook, the central idea, then the sections.
  - Block types render distinctly: example in a tinted box, math as MathML, experiment with a flask glyph.
  - Non-established blocks carry a margin label in annotation blue, *Interpretation*, *Hypothesis* or *Speculation*,
    with their source ids.
- **Margin column**:
  - the lead image with its credit;
  - "Written from: Wikipedia, *Title* (revision date, CC BY-SA)";
  - the source list (S1...);
  - the verification note ("12 statements checked against the sources; 1 removed").
- **After the body**: Open questions, **Go deeper** (papers, books and articles with type badges; library items
  open in the existing reader sheet), **Related concepts** with *Explore next*.
- **Feedback footer**:
  - two labelled radio groups (interest: 5 options; difficulty: 3 options), each changeable and clearable;
  - Save;
  - Report a problem (reasons: *inaccurate*, *confusing*, *bad sources*, *not appropriate*; marks the discovery
    `withdrawn`, removes it from sets, keeps it out of the pool, and counts against the field's generation
    statistics).
- **Explore next** shows progress ("Reading Wikipedia... writing... checking sources...") while the API call runs,
  up to 90 s. On failure it explains and offers to try later. A concept already generated opens at once.
- **Keyboard**: J and K move to the next and previous discovery in the set. S saves. 1 to 5 set interest (only when
  the footer has focus, to avoid accidental ratings).

### 10.4 Interests page, Curiosity tab

- One row per field: the interest bar (mean, with a quiet uncertainty band), the evidence count, the difficulty
  level, and the state (*established*, *emerging*, *exploring*).
- **More**, **Less** and **Mute** controls.
- Top angles and themes.
- The exploration setting, sets per day, starting level, and **Reset Curiosity learning** (clears evidence, with a
  confirmation; keeps discoveries, saved items and history).
- The suggestion cards from 9.4.

### 10.5 Maths rendering

Vendor **Temml** (LaTeX to MathML, MIT licence, no inline styles, about 160 KB) under `static/vendor/temml/`, loaded
only on discovery pages. Its DOM render API is used with `trust: false` and `maxSize` and `maxExpand` limits. No
innerHTML. M7 confirms under the real CSP that the output carries no `style` attributes; if it does, fall back to
showing the LaTeX source in monospace. KaTeX in MathML-only mode is the alternative if Temml fails the check.

### 10.6 Library and search

- **Library** gains a **Discoveries** tab: saved discoveries, plus an "Opened" filter.
- The **palette search** includes discoveries through `cur_fts` (results labelled "Discovery").

### 10.7 Accessibility

- Cards are articles with headings.
- Ratings are native radio groups.
- Margin labels are also present inline for screen readers.
- MathML gets the LaTeX source as `alttext`.
- Colour is never the only carrier of epistemic status.
- axe clean at 1440 px light and dark and at 375 px, as in the redesign.

---

## 11. API

Router `pia.curiosity.api`, mounted under `/api/curiosity`. It inherits the auth, Host and Origin middleware.

| Method and path | Purpose |
|---|---|
| `GET /api/curiosity` | Current set (composing the first one if none exists), cards, `sets_today`, `sets_left`, `pool {ready, screened, writing}`, `can_generate` |
| `POST /api/curiosity/sets` | Compose a new set; 409 when the daily allowance is used up; `partial` flag when short |
| `GET /api/curiosity/sets?before=<id>&limit=10` | Earlier sets with their cards |
| `GET /api/curiosity/discoveries/{id}` | Full discovery with sources, related concepts, feedback and states; records `open` on first fetch from the discovery page (`?view=1`) |
| `POST /api/curiosity/discoveries/{id}/events` | `{kind: dwell, source_click, related_click, impression, value, ref}`; validated, rate-limited per discovery |
| `PUT /api/curiosity/discoveries/{id}/feedback` | `{interest?: very…knew or null, difficulty?: easy, right, hard or null}` |
| `PUT /api/curiosity/discoveries/{id}/save` / `DELETE .../save` | Save, unsave |
| `POST /api/curiosity/discoveries/{id}/report` | `{reason}`; withdraws the discovery |
| `POST /api/curiosity/explore` | `{from: discovery_id, title}`: the title must be in that discovery's `related` list. Returns the existing or a newly generated discovery. 503 with no key; 429 over the daily cap |
| `GET /api/curiosity/images/{discovery_id}` | The cached lead image (from a file, with the correct content type) |
| `GET /api/curiosity/profile` | Fields, angles, themes, difficulties, states, suggestions, settings |
| `PUT /api/curiosity/fields/{slug}` | `{preference: more, less, muted or null}` |
| `PUT /api/curiosity/settings` | `{exploration, sets_per_day (1-5), start_level (1-5), enabled}` |
| `POST /api/curiosity/profile/reset` | Clears `cur_feedback` and the learning events (keeps saves and history); requires `{"confirm": true}` |
| `GET /api/curiosity/saved` | For the Library tab |

Additions to existing endpoints: `/api/system` gains a `curiosity` block (pool by status, last 7 days generated,
failed, rejected and removed blocks, spend today). `/api/bootstrap` gains `curiosity_enabled`. The search endpoint
gains discovery results.

---

## 12. Reliability, budgets and costs

### 12.1 Worker step

`pipeline.run(conn, services, now)` runs as one `_step("curiosity", ...)` **after briefs** in `run_cycle`. It is
skipped when:

- `curiosity.enabled` is false;
- there is no LLM;
- PIA's global daily budget is reached;
- Curiosity's own daily spend (`SUM(cost_usd) WHERE task LIKE 'curiosity_%'` today) is ≥ `curiosity_daily_usd`;
- the ready pool is at target and no order is pending.

Within the step, Wikipedia work happens first (free), then screening, then writing. It stops cleanly on
`LLMUnavailable`.

### 12.2 Configuration (`config/models.toml`)

```toml
[tasks]
curiosity_screen = "openai/gpt-oss-20b"
curiosity_ideate = "openai/gpt-oss-120b"
curiosity_write  = "openai/gpt-oss-120b"
curiosity_verify = "openai/gpt-oss-20b"

[budget]
curiosity_per_cycle = 4        # discoveries written per worker cycle, at most
curiosity_pool_target = 24     # ready discoveries to keep
curiosity_daily_usd = 0.25     # Curiosity's own cap, inside daily_usd
curiosity_explore_per_day = 10 # on-demand Explore next generations
```

`intel/usage.py` `DEFAULT_TASKS` and `DEFAULT_BUDGET` gain the same defaults, so a missing toml entry never raises.

### 12.3 Cost estimate (Groq prices from `models.toml`)

| Step | Model | Tokens (in / out) | Cost | Per discovery |
|---|---|---|---|---|
| Screen, 10 per call, about 50% pass | 20b | 4,000 / 1,500 per call | $0.00075 per call | $0.00015 |
| Bridge ideation, 8 ideas per call, about 50% resolve | 120b | 2,000 / 1,500 | $0.0012 per call | $0.0003 (Next door only) |
| Write | 120b | 7,000 / 3,000 (including reasoning) | | $0.0029 |
| Verify | 20b | 7,000 / 1,000 | | $0.0008 |
| **Total** | | | | **≈ $0.004 to $0.005** |

- One set a day costs about $0.04 a day ($1.20 a month).
- Three sets a day cost about $0.12 a day.
- Initial pool fill (24) costs about $0.12, once.
- Retries and rejections add perhaps 30%.

The $0.25 cap bounds the worst case. All Curiosity spend shows on the System page under its own task names.
**Building it costs nothing**: every test uses a fake LLM and recorded Wikipedia fixtures. The only live spend is the
owner-approved trial (16.2).

### 12.4 Failure behaviour

| Failure | Behaviour |
|---|---|
| Groq down or rate-limited | The step ends for this cycle; the pool still serves sets; Explore next returns a clear 503 |
| Wikipedia down | The step skips grounding; the pool still serves sets |
| Bad model output | Attempts up; quarantined after 2 |
| Pool empty | Partial set, honest message, worker nudged |
| Crash mid-write | Concepts in `writing` for more than 30 min revert to `screened` |
| Lead image fails | Discovery without an image (never blocks) |
| Migration on the real database | `platform_cli` already takes a file backup before any schema upgrade (`copy_file_backup`); verified at M10 |

---

## 13. Security, privacy and licensing

- **Untrusted text**: Wikipedia text and citations are data, delimited and never followed (same rule as `brief.py`).
  Model output is schema-constrained. The UI renders text nodes only. URLs shown are http(s) only, with
  `rel="noopener noreferrer"`.
- **Outbound data**: requests to Wikipedia carry only article titles and PIA's generic User-Agent. Requests to Groq
  carry Wikipedia text, liked discovery titles and themes, and the owner's stage (via the existing `reader_text`,
  which already excludes university and opportunity spaces). No institution names, no mail-derived data, no personal
  identifiers.
- **Images**: fetched through the guarded fetcher (public addresses only, size cap) and served locally, so the CSP
  stays `img-src 'self'`.
- **Licensing**: an explainer derived from a Wikipedia article is an adaptation of CC BY-SA text. PIA is a private,
  single-user tool, so it attributes on every discovery (title, link, licence, revision) and does not redistribute.
  Images show the author and licence from `extmetadata`, and only freely licensed images are stored. If the owner ever
  publishes discoveries, the share-alike terms apply; this is noted in OPERATIONS.md.
- **Public repository**: `config/curiosity.toml` and these docs contain nothing personal. Curiosity data lives in
  `data/` (git-ignored). The existing test that scans tracked files for private terms covers new files.

---

## 14. Testing and evaluation

### 14.1 Automated tests (no network, no keys, no cost)

- **Fixtures**: recorded Wikipedia responses (search, page info, extracts, Parsoid HTML, pageviews, image info) for
  about 12 articles across fields, captured in M0 with the free API and stored under `tests/fixtures/curiosity/`. A
  fake `LLM` returns canned, schema-valid answers, and malformed ones for failure tests.
- **Unit tests**, per module:
  - field config validation (every neighbour exists, every domain link exists in `taxonomy.toml`);
  - Wikipedia parsing (citations with DOI and ISBN, redirects, missing Wikidata ID);
  - candidate filters;
  - identity and dedup;
  - screening split on bad output;
  - writer validation;
  - every verifier rule (numbers, refs, related, status downgrades, rejection thresholds);
  - the state machine and crash recovery;
  - budget gating;
  - event derivation (read, bounce, revisit);
  - the evidence weights;
  - undo exactness: rate, clear, and the profile is identical to before;
  - decay;
  - priors from the main profile;
  - dimension assignment;
  - composer constraints;
  - partial sets.
- **API tests** with the FastAPI test client: every endpoint, validation, daily allowance, no-key mode, the Explore
  next whitelist (a title not in `related` is refused), and the reset confirmation.
- **Isolation tests** (non-negotiable):
  - any Curiosity action leaves `topics.affinity`, `domains.affinity`, `items.*` scores, `events` and `feedback`
    unchanged;
  - the Today, Latest and Important responses are byte-identical before and after a Curiosity session;
  - no Curiosity code imports `pia.discuss`, and no main-pipeline code imports `pia.curiosity` except `worker.py` and
    `server/app.py`.
- **Node tests** for presentation functions (card text, margin note, dwell accumulator, the Temml wrapper's
  fallback).
- The full suite stays green, as it is in CI on Ubuntu and Windows.

### 14.2 Recommender simulation (`tests/test_curiosity_simulation.py`)

A deterministic simulated owner (a hidden "true taste" per field and angle, noisy ratings, sometimes ignoring
items) runs against a synthetic pool of 600 discoveries over 40 sets, with fixed seeds. Pass criteria:

| Property | Criterion |
|---|---|
| Learns | For a user who loves `history-of-science` × `story`, the share of that pair rises from baseline to ≥ 2× baseline by set 15 |
| Emerging interest | A user who starts loving `economics` at set 10 (unseeded field) gets economics classified *established* by set 25, and economics appears in Familiar or Next door slots afterward |
| Changing taste | When a loved field turns to neutral at set 20, its share falls by ≥ 40% by set 40 |
| No echo chamber | In every Balanced set, Far afield ≥ 2. Over 40 sets ≥ 18 of 23 fields appear, and no field takes > 20% of Far-afield slots |
| No repeats | No concept key appears twice across 40 sets; no theme appears twice within a set |
| Ignoring is not disliking | 50 unopened impressions in a field lower its mean less than one *Not interesting* |
| Bounded | Every set has ≤ 2 per field and ≤ 3 per angle |

### 14.3 Content quality (owner gate, small live spend)

Automated tests cannot judge whether a discovery is *interesting* or *correct*. So, at the trial gate (16.2), PIA
generates 16 discoveries on the scratch database (about $0.10), spread across at least 10 fields. The owner reviews
them on the real UI. Pass criteria:

- ≥ 12 of 16 rated "glad I saw this" (*Interesting* or better);
- in a spot check of 5 against their Wikipedia articles (Opus does the comparison and reports, the owner confirms),
  no factual error that survived verification and no mislabelled speculation;
- every discovery has at least 2 "go deeper" sources with working links.

If the gate fails, the prompts are revised and a fresh batch is generated. The rejected ones are never used to tune
against again, following the spirit of the benchmark rule.

### 14.4 Browser verification

Each UI milestone runs the app on `data/scratch/curiosity.db` through the preview tooling: no console errors, light
and dark, 1440 px and 375 px, axe clean, MathML rendered under the real CSP, and keyboard paths working.

---

## 15. Milestones for the build

Branch `feature/curiosity` from `main`, in a worktree. One commit per milestone, each with its tests. Each milestone
is a Sonnet subagent with this plan section as its brief. Opus reviews the diff against the acceptance criteria
(correctness, scope, isolation) before the next one starts. Nothing is pushed or merged without the owner.

**M0. Spike and fixtures** (no code in `src/`; no paid calls)

- Confirm the exact `articletopic` labels for every field.
- Measure the per-field pool size for both quality tiers and calibrate the size and citation thresholds so each field
  has ≥ 300 eligible articles.
- Confirm extracts, Parsoid citation markup (DOI and ISBN), `pageprops.wikibase_item`, the pageviews endpoint,
  `extmetadata` licences, and redirect resolution.
- Measure Wikipedia latency.
- Record the fixtures.
- Check Temml's output under the CSP in a scratch HTML page.
- *Accept*: `docs/curiosity/SPIKE.md` with the measured numbers and the final articletopic map;
  `tests/fixtures/curiosity/` with ≥ 12 articles across ≥ 8 fields; a go or adjust note for any plan assumption that
  failed.

**M1. Config, schema, store**

- Write `config/curiosity.toml` (fields, neighbours, labels, presets, weights) and `fields.py` with validation.
- Write migration 3 (section 6) with the FTS triggers.
- Write `store.py` with typed helpers.
- *Accept*: migration applies on a copy of a v2 database and on an empty one; `user_version` is 3; config validation
  tests; store round-trip tests; the existing suite is green; no existing table changed.

**M2. Wikipedia client and candidate pool (G1)**

- Write `wikipedia.py` (search, info and ID, extract, citations, links, pageviews, image metadata) on the shared HTTP
  layer. Handle maxlag and retry.
- Write `candidates.fill_pool(field, n)` with the filters, identity and upsert.
- *Accept*: fixture-based tests for every parser; dedup by Wikidata ID, including a redirect pair; the filters
  reject list, disambiguation, current-event and living-person fixtures; no network in tests.

**M3. Screening and bridges (G2)**

- Write `screen.py` (batched, strict schema, split on bad output) and `candidates.bridges(...)` with resolution and
  rejection accounting.
- Add the task names and defaults in `usage.py` and `models.toml`.
- *Accept*: the fake LLM drives pass, fail and poison-split paths; unresolved and duplicate bridges are dropped and
  counted; usage is recorded under `curiosity_screen` and `curiosity_ideate`.

**M4. Grounding, writing, verification**

- Grounding fetch and cache (`cur_texts`).
- `write.py` (prompt, schema, validation).
- `verify.py` (deterministic rules plus model check).
- `generate.py` (state machine, attempts, quarantine, crash recovery, image caching through `guarded_get`).
- *Accept*: every verifier rule has a test, including number normalisation, status downgrade and each rejection
  threshold; a full fake run turns a fixture concept into a stored discovery with sources S1 to Sn; an image over
  1 MB or with a non-free licence is skipped; the prompt contains no personal fields beyond `reader_text`.

**M5. Interest model and signals**

- Write `model.py` (priors, evidence, decay, posteriors, states, difficulty, dimensions, popularity cap) and the
  server-side event derivation (read, bounce, revisit).
- *Accept*: the unit tests listed in 14.1 for these; undo exactness; isolation tests (main profile untouched).

**M6. Composer, sets, worker step**

- Write `compose.py` (8.3, with an injected RNG), set creation and history, `pipeline.py` (demand planning, budget
  gating), and the `worker.py` step.
- *Accept*: the full simulation suite in 14.2 passes; budget gating tests (global cap, own cap, per-cycle cap); a
  worker cycle with Curiosity disabled is identical to today's.

**M7. API**

- Write `api.py` (section 11), mount it, and add the system, bootstrap and search additions.
- *Accept*: an API test for every endpoint and error path; the Explore next whitelist; the daily allowance; no-key
  mode; the Origin and Host guards apply (an existing auth test pattern extended to the new routes).

**M8. Curiosity UI** (first usable version)

- Write `curiosity.js` (set page, discovery page, feedback, quick actions with undo, dwell tracker, Explore next
  progress) and the Temml vendoring.
- Add the route, rail link and mobile tab, with CSS on the existing tokens.
- *Accept*: browser verification (14.4) on a scratch database seeded by a fixture generator (no live model); Node
  tests for the presentation functions; no innerHTML; no CSP violations.

**M9. Integration**

- The Library Discoveries tab, palette search, the Interests page Curiosity tab, main-profile suggestions (9.4), and
  the System page block.
- *Accept*: browser checks; an accepted suggestion changes the main profile only through the existing functions, and
  the test proves nothing changes without the click.

**M10. Hardening and docs**

- An accessibility pass.
- Update ARCHITECTURE.md (A23 to A30, data model, pipeline, model routing rows), ROADMAP.md (status, and the
  Discussions migration renumbering note), OPERATIONS.md (costs, licensing, how to switch Curiosity off), README
  feature list.
- A migration dry-run on a **copy** of the real database, with timing.
- *Accept*: axe clean; docs reviewed by Opus; the full suite is green on the Windows venv; the migration dry run
  succeeds on the copy; a final Opus `code-review` of the whole branch with findings fixed.

After M10: the owner gates in section 16 (trial, quality review, enable, merge).

---

## 16. Owner gates and working rules

### 16.1 Rules for every milestone

- Sonnet builds and tests; Opus plans and reviews. Use the subagent-driven approach: one subagent per milestone, its
  brief being the milestone plus the sections it cites.
- Work only on `feature/curiosity`. Do not touch `feature/discussions`. Do not change `main`.
- Do not modify `data/platform.db`. Development uses `data/scratch/curiosity.db`. The migration is tested on a copy.
- **No paid API calls** during M0 to M10 (Wikipedia is free; Groq is faked). A test asserts that the Curiosity test
  modules build no `GroqClient`.
- Keep Groq as the only model provider (A15). No new dependencies except vendored Temml (a front-end asset).
- Write files containing backslash escapes with the editor tools, not shell heredocs (known issue on this machine).

### 16.2 Gates that need the owner

| Gate | When | What the owner decides |
|---|---|---|
| G1 | Now | Approve this plan (and the defaults in section 19) |
| G2 | After M8 | Approve a live trial spend of about $0.15 to $0.25 on the scratch database (16 discoveries plus a pool fill) |
| G3 | After the trial | Review the 16 discoveries against the 14.3 criteria |
| G4 | After M10 | Enable on the real database (automatic backup before the migration) and start using it |
| G5 | After a week of use | Merge `feature/curiosity` into `main` (push and PR on the owner's word) |

---

## 17. Initial scope and what is deferred

**First release (M0 to M10)**: everything in sections 3 to 14 except what is listed below.

**Iteration 2** (each a small, separate piece of work, decided on evidence from real use):

| Deferred item | Why later |
|---|---|
| Evergreen sources beyond Wikipedia (Quanta, Aeon, Nautilus, Stanford Encyclopedia of Philosophy, MacTutor, Public Domain Review) as additional grounding and as candidate supply, with `sources.purpose = 'curiosity'` (a table-rebuild migration) | Wikipedia alone gives enough breadth to start. Multi-source grounding is the biggest quality upgrade, and it is worth doing once the format is proven. |
| G3, "the idea behind the news": derive a discovery from a concept in a recent library item (a Quanta article leads to its underlying theorem) | Ties Curiosity to acquisition more deeply; needs the format to be stable first. |
| OpenAlex and Crossref enrichment of "go deeper" (seminal and review papers, open-access PDFs) | Wikipedia citations already supply originals. |
| A "Curious about this?" link from the item reader to a matching discovery | Easy once the FTS links are proven. |
| Follow-up discoveries ("go deeper on this concept", part 2 at a higher level) | Needs a concept-to-sequel model; wait for feedback data. |
| Spaced resurfacing ("a discovery you loved, 3 months ago") | Nice, not core. |
| Generated diagrams or interactive illustrations | Costly to do well and safely; the lead images and worked examples cover v1. |
| Discussions anchored on a discovery | Only if the owner brings Discussions back. The seam is ready: a stable discovery id, a text snapshot, and cached grounding text. |
| Notifications ("Your evening set is ready") | Curiosity is pull, by design. |
| Embeddings for similarity | Deferred in the PRD; Wikidata ID plus FTS plus themes suffice. |

---

## 18. Risks

| # | Risk | Likelihood and impact | Mitigation |
|---|---|---|---|
| R1 | Wikipedia-grounded explainers feel encyclopaedic and dry | Medium, high | Hook-first schema; angle variety; screening for interest; the trial gate judges exactly this; iteration 2 adds narrative sources |
| R2 | Hallucinated or overstated claims slip through | Medium, high | Source-only prompt; block-level verification; number check; status downgrade; visible sources; report button; trial spot check |
| R3 | Groq free-tier rate limits slow generation | High, low | A pre-generated pool; small per-cycle caps; retries; generation runs in the background over hours |
| R4 | Cold start feels generic | Medium, medium | Priors from the main profile; Balanced mix; the first sets lean on quality |
| R5 | Learning drifts into an echo chamber | Low (by design), high | Floors, caps, least-shown Far afield, decay, Thompson sampling; simulation tests make it a regression |
| R6 | Feedback is sparse | High, medium | Implicit signals with conservative weights; two one-tap card actions; priors |
| R7 | Cost creep | Low, low | Own daily cap; per-cycle caps; separate usage task names on the System page |
| R8 | Migration number clash with Discussions | Certain if Discussions merges, low | Documented: Discussions renumbers to 4 and 5 on merge (its migrations never ran on the real database) |
| R9 | `articletopic` labels are noisy (they are model predictions) | Medium, low | Screening confirms the field; the owner's report button; M0 measures it |
| R10 | Maths rendering under the strict CSP | Low, low | Temml MathML, checked in M0; monospace LaTeX fallback |
| R11 | Licence obligations misunderstood | Low, medium | Attribution on every discovery; free-licence images only; private use; documented |
| R12 | Distressing or inappropriate topics in Far afield | Low, medium | `suitable` screen; field muting; report button |
| R13 | A finite set feels too little | Medium, low | The daily allowance is a setting (1 to 5); Explore next gives depth without endless breadth |

---

## 19. Decisions for the owner

Engineering decisions are made above. These are product preferences. Each has a default that the build will use
unless you say otherwise.

| # | Question | Default |
|---|---|---|
| Q1 | Mobile tab bar: should Curiosity replace Spaces (Spaces moves under More)? | **Yes**, Curiosity replaces Spaces |
| Q2 | How many sets per day before "come back tomorrow"? | **3** (adjustable 1 to 5 in settings) |
| Q3 | Names for the three dimensions | **Familiar ground · Next door · Far afield** |
| Q4 | Starting difficulty | **Level 3, curious undergraduate** (adapts per field from your feedback) |
| Q5 | Starting exploration setting | **Balanced** (3 / 3 / 2) |
| Q6 | Ongoing Curiosity spend cap | **$0.25 a day** (expected about $0.04 to $0.12) |
| Q7 | Any fields to mute from the start (never shown)? | **None** |
