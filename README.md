# Personal Information Acquiring Agent (PIA)

PIA is a personal information intelligence platform. It runs continuously, acquires developments across the
fields you care about, judges what matters, learns your interests, and brings the result to you: a web app with
a Today page, a space per field, an opportunities tracker, and notifications on your desktop.

It is not a news aggregator, an RSS reader or a chatbot. You do not ask it questions; it works in the background
and you read what it found.

> **Status.** A working first release that runs on your own computer: `pia serve`. Cloud hosting is designed and
> packaged (a container) but **not deployed**; Gmail and the Windows companion are implemented and tested but
> **need a one-time setup by you**. [docs/platform/ROADMAP.md](docs/platform/ROADMAP.md) says exactly what is
> implemented, tested, partial or waiting on a decision.

## What it does

- **Today**: seven stories worth your time across every space, each told once, plus what is closing soon. Come back after a
  few days and it shows the best of what you missed. **Surprise me** opens a good story from any space.
- **Spaces**: one per field (AI, software, mathematics, physics, robotics, quantitative finance, economics,
  geopolitics, startups, science and technology, research opportunities, hackathons and competitions, your
  university, security, space). Each has a complete feed with a **Latest** and an **Important** view.
- **Every item**: unread, read, saved or dismissed, on every device. Opening one shows a brief written for the
  kind of thing it is (a paper is explained differently from a model release or a geopolitical development),
  why you are seeing it, connected earlier and later items, and the original link.
- **Opportunities**: internships, programmes, fellowships, hackathons and competitions with deadlines and
  eligibility up front, a tracker (Interested, Planning to apply, Applied, Accepted, Rejected), and monitoring of
  the organisations you choose. Expired opportunities are never shown as open.
- **Interests**: an inspectable profile. Rate topics a space at a time, mark the few that matter most, mute what
  you do not want. PIA also learns from what you save, like and dismiss, and shows you what it learned.
- **Sources**: what is monitored, how healthy each source is, and suggestions PIA found and measured. Nothing
  discovered is followed until you say so.
- **Notifications**: three levels (Interesting, Important, Critical) with thresholds, daily caps and quiet hours,
  delivered to Windows by a small companion script.
- **Search** across everything acquired.

## Quickstart

Requires Python 3.11 or newer.

```bash
git clone https://github.com/aarithooda/personal-information-acquiring-agent.git
cd personal-information-acquiring-agent
python -m venv .venv
# Windows:        .venv\Scripts\activate
# macOS / Linux:  source .venv/bin/activate
pip install -e ".[dev]"
```

Optional but recommended, for summaries and briefs: choose a model provider (see [Bring your own model](#bring-your-own-model)
below). Without one PIA still acquires, classifies, ranks and links items; it just cannot write summaries.

Optional: copy `config/personal.example.toml` to `config/personal.toml` and edit it (your university's name, your
stage, starting interest levels). It is git-ignored.

```bash
pia serve --open
```

That starts the web app at http://127.0.0.1:8765 and the background agent. On Windows you can double-click
`run-pia.bat` instead. The first cycle fetches about 75 sources and takes a few minutes; items appear as it goes.

If you used PIA v1, bring its data across (the old file is only read, never changed):

```bash
pia import-legacy
```

## Commands

| Command | What it does |
|---|---|
| `pia serve` | The web app plus the background agent. `--open` opens the browser, `--no-agent` serves only. |
| `pia web` | The same as `pia serve` (kept so old shortcuts work). |
| `pia run-once` | One cycle of the agent, then exit. For cron-style hosts. `--no-fetch`, `--no-models`, `--force`. |
| `pia seed` | Adds new spaces, topics and catalogue sources from `config/`. Never overwrites your edits. |
| `pia import-legacy` | Imports v1's items, triage results and favourites. |
| `pia backup` | Writes a consistent snapshot to `data/backups/` (safe while running; also taken daily). |
| `pia set-password` | Protects PIA when it listens on anything other than this computer. |
| `pia add-device` | Creates a token for the Windows companion. |
| `pia gmail-connect`, `pia gmail-disconnect` | Authorise or remove **read-only** Gmail access. See [docs/platform/GMAIL.md](docs/platform/GMAIL.md). |

The platform keeps its data in `data/platform.db` (`--data` or `PIA_DATA` to change it).

## Configuration

| File | Purpose | Committed? |
|---|---|---|
| `config/taxonomy.toml` | The spaces, their vocabulary and seed topics | yes |
| `config/catalog.toml` | The vetted source catalogue (142 sources, each one fetched and checked) | yes |
| `config/models.example.toml` | Reference for choosing a model provider: one commented block per provider | yes |
| `config/models.toml` | Your model provider, which model does which job, budgets, and prices for the cost meter | **no** (git-ignored; copy it from the example) |
| `config/personal.toml` | Your starting profile | **no** (git-ignored) |
| `config/interests.toml` | Your written taste; read only by v1 and by Jev when it is switched on | **no** (git-ignored) |
| `.env` | API keys: one per provider you use (see `.env.example`) | **no** (git-ignored) |

A catalogue entry looks like this. Day to day you add sources in the app (Sources, Add a source) instead:

```toml
[[source]]
name = "Example Lab Blog"
kind = "rss"
url = "https://lab.example/feed.xml"
homepage = "https://lab.example"
description = "Research posts from an example laboratory."
domains = ["ai"]
tier = "core"        # "core" starts active; "optional" starts as a suggestion
trust = 0.75
interval = 240       # minutes between fetches
```

## How it works

```
sources -> acquire -> classify -> assess -> rank -> relate -> notify
            (code)     (code)    (model)   (code)   (code)    (code)
```

Deterministic code does everything it can: deduplication by canonical URL, sorting items into spaces, matching
topics, popularity percentiles, finding related items, and ranking. Models are called in three places only:
a batched assessment of new items (a cheap model), full briefs and opportunity extraction (a stronger one), and
evaluating suggested sources. You choose the provider and models. Every call is metered; the System page shows the cost,
and a daily budget stops model calls when reached.

**Any chat-model provider works** (Groq, OpenAI, Anthropic, Gemini, Mistral, DeepSeek, OpenRouter, Together, or a
local model through Ollama or LM Studio): providers are configuration, not code. Jev (TypeSafe's decision model) is still integrated, as
an optional second opinion on personal fit, but it is **dormant**: with `jev = false` under `[providers]` in
`config/models.toml` (the default) PIA makes no Jev call, does not read the Jev key, and ignores any Jev
judgement stored earlier when ranking. The project's own blind evaluation
([docs/evaluation.md](docs/evaluation.md)) showed Jev ranks above chance and could **not** show it is better
than the LLM triage, so no claim of superiority is made and nothing depends on it.

## Bring your own model

PIA works with any chat-model provider, and its own judgements never depend on a particular one.

1. **Choose a provider.** Verified by the maintainer: Groq, which is in regular use.
   OpenAI, Anthropic, Ollama (a model on your own machine), Gemini, Mistral, DeepSeek, OpenRouter, Together and LM Studio
   should work and are covered by tests with simulated replies; they are not verified by the maintainer.
2. Copy `config/models.example.toml` to `config/models.toml` and uncomment **one** provider block. There is no
   default: until you choose, PIA runs without models.
3. Put that provider's key in `.env` (the variable name is in the block and in `.env.example`). Local providers need no key.
   For Anthropic, also run `pip install -e ".[anthropic]"`.
4. Run `pia doctor` (offline checks) and then `pia doctor --online`, which makes **one tiny billed call per remote
   provider**, typically a small fraction of a cent.

Things to know:

- **Quality varies.** PIA's prompts were tuned on OpenAI's gpt-oss models. Another model may judge significance more
  strictly or loosely, or write thinner briefs. Every answer is checked against its schema locally, with one repair
  retry, but whether the judgement is good is yours to decide. Judgements store the provider, model and prompt
  version, so a mixed history stays traceable.
- **Cost.** Prices live in `config/models.toml`. A remote model with no price is **not counted** toward the daily
  budget, and PIA says so (System page, `pia doctor`) instead of showing $0. Set `unpriced = "stop"` under `[budget]`
  to refuse such models. Local models are shown as local.
- **Privacy.** Item text goes to the provider you configure (see below). Check its data-handling terms.
- **Local models.** Ollama's default context window is small and long prompts are cut silently: raise it (for example
  `OLLAMA_CONTEXT_LENGTH=16384`) and keep `max_request_tokens` at or below it. Batched assessment on a laptop is slow.
- **Limits.** `max_request_tokens`, `rpm`, `tpm` and `tpd` can be set per provider so PIA stays inside a free tier.
- Trying PIA with no key: `PIA_FAKE_MODELS=1 pia run-once --data data/scratch/demo.db` fetches real public items and answers every
  model job with a clearly marked placeholder.

Design documents: [product requirements](docs/platform/PRD.md), [architecture and decisions](docs/platform/ARCHITECTURE.md),
[audit of v1](docs/platform/AUDIT.md), [sources](docs/platform/SOURCES.md), [operations](docs/platform/OPERATIONS.md).
Status: [what remains and who it waits on](docs/platform/ROADMAP.md), and
[every original requirement with its status](docs/platform/COMPLETION.md).

## Security and privacy

- **Your data stays local.** The database, backups, keys, `config/personal.toml` and `config/interests.toml` are
  git-ignored.
- **What leaves your machine.**
  - **Sent to the provider(s) you configure:** item titles and source text for assessment and briefs; for briefs, a
    short description of you (your stage, the spaces and topics you rate highly). Not your name, not your
    university, not your reading history. Nothing leaves the machine for a `local` provider (Ollama, LM Studio).
    With no provider configured, nothing is sent anywhere.
  - **Sent to Jev (TypeSafe):** nothing. Jev is switched off. If you ever switch it on (`[providers] jev = true`,
    plus a key and `config/interests.toml`), it would receive the item (source type, title, up to 500 characters
    of text) and the slices of that profile its questions point at, not your name.
  - Check each vendor's current data-handling terms before sending anything you consider sensitive.
- **Fetching pages** goes through one guarded fetcher: public addresses only, redirects re-checked, size and time
  capped, robots.txt honoured. Full text is shown in full only for open-access papers; otherwise an excerpt.
- **The web app** listens on this computer only unless a password is set; it refuses to start on a public
  address without one. It serves no inline script and loads nothing from other sites.
- **Gmail** is read-only by scope and is off until you authorise it.

## Testing

```bash
pytest
```

About 1,200 tests, no network (a guard makes any real connection fail), no API keys. GitHub Actions runs them on every
pull request to `main`, on Ubuntu and Windows. They cover acquisition and
failure handling, deduplication, migrations, ranking, personalisation, state transitions, opportunity extraction
and deadlines, notifications, the API, authentication, the guarded fetcher, and the browser-side logic (with Node).

## Limitations

- Not deployed to the cloud yet, so acquisition stops when this computer is off.
- No source for university announcements yet: the institute's website could not be reached for verification. Mail
  integration or a page address you supply will fill this.
- The opportunities space is thin until you list organisations to monitor; broad opportunity listings are
  deliberately off.
- Ranking weights are stated priors, not fitted values. No labelled evaluation of the platform's ranking exists
  yet, and the v1 benchmark corpus is spent.
- Sources that render entirely with JavaScript cannot be watched as pages.
- arXiv is sampled (the newest N per category group), not complete.

## The v1 briefing pipeline

PIA began as a terminal briefing tool ("what happened since I last checked?"). That pipeline is frozen, still
runnable and still tested, because the published evaluation describes exactly that code. Its commands use their
own database (`data/pia.db`):

| Command | What it does |
|---|---|
| `pia` | Fetch, triage, rank and print a briefing (needs a configured model provider). |
| `pia collect`, `pia enrich` | The two halves of that, separately. |
| `pia status`, `pia history`, `pia show` | Read-only inspection of past briefings. |
| `pia doctor` | Checks setup; never prints a key. `--online` also tests the network. |

v1 uses your configured model by default (`--triage llm`; the `v1_triage` and `v1_editor` tasks follow `assess` and `brief`). Its Stage 1 can use Jev only when asked for: set
`TYPESAFE_API_KEY`, copy `config/interests.example.toml` to `config/interests.toml`, and pass `--triage jev`
(or `--triage auto`). Details: [docs/jev.md](docs/jev.md),
[docs/design.md](docs/design.md) (the v1 decision log) and [docs/reading-the-code.md](docs/reading-the-code.md).

## License

MIT. See [LICENSE](LICENSE).
