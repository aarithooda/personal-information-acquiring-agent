# Operating PIA

## Run it on this computer

```bash
pia serve --open
```

or double-click `run-pia.bat`. The web app is at http://127.0.0.1:8765 and the agent runs a cycle every ten
minutes while the window is open. Nothing is reachable from other machines and no login is needed.

- `pia serve --no-agent` serves the app without fetching anything.
- `pia run-once` runs a single cycle and exits; `--no-models` uses no API key at all.
- The System page shows the last runs, source health and model cost, and has a "Run a cycle now" button.

## What a cycle does and costs

Every ten minutes: fetch the sources that are due (each has its own interval, 1 to 12 hours), classify and score
new items, send up to 160 of the most promising to the assessment model (Groq), extract opportunities, re-rank,
link related items, decide notifications, and write up to 12 briefs for the top of Home (Groq). Once a day: look
for new sources, take a backup. Groq is the only external model provider; Jev is switched off (see
ARCHITECTURE.md, decision A15).

Measured on the first real run (2026-11-15): 1,325 new items from 76 sources in 133 seconds; assessing 120
items cost $0.008; 11 briefs cost $0.006. A steady day is expected to stay in the low tens of cents. `config/models.toml` sets a daily budget (default $1.00) at which model calls stop for the
day; everything else keeps running.

Groq's free tier rate-limits requests. The retry layer waits and continues, so a cycle with many new items can
take several minutes. That is normal.

## Discussions

Discussions are conversations about an item PIA found (open an item, choose **Discuss**). They need `GROQ_API_KEY`;
without it the button is visible but disabled. Everything is stored in the same database. Design and build record:
[docs/discussions/SPEC.md](../discussions/SPEC.md).

### Upgrading: the first start migrates the database

The first time `pia serve` (or any PIA command that opens the database) runs from a version with Discussions, it
migrates `data/platform.db` forward: migration 3 adds the Discussions tables and two columns on `llm_usage`,
migration 4 corrects the dates of learning evidence. Both are forward-only, and PIA copies the file to
`data/backups/` before any schema upgrade. **Run `pia backup` yourself first anyway**, and do not start an older
version of PIA on a migrated database (it refuses: "database schema is newer than this code"). To go back, restore
the snapshot.

### Settings (all in `config/models.toml`)

| Key | Default | Meaning |
|---|---|---|
| `[tasks] discuss`, `discuss_route`, `discuss_summary`, `discuss_verify`, `discuss_learn`, `discuss_record`, `web_search`, `transcribe`, `speak` | see file | Which model does each job. Titles use `discuss_route`'s model and are metered as `discuss_title`. |
| `[discuss] input_token_budget` / `max_reply_tokens` | 3500 / 900 | Everything sent with one message, and the longest reply. **Free-tier values**; on the Groq Developer tier use about 6000 / 1400. |
| `anchor_tokens`, `recent_messages_tokens`, `sources_tokens`, `summary_tokens`, `learner_tokens` | 1000, 1200, 1000, 450, 250 | The shares of that budget. |
| `rate_limit_wait_seconds` | 20 | When Groq says "busy, try again in N s", wait up to this long (the page says so); longer is an error with Try again. |
| `web_searches_per_day` | 10 | Groq web searches a day (failed ones count). Past it the web is skipped and the reply says so. One search can use 3,000 to 500,000 tokens, so on the free tier expect about 0 to 3. |
| `speech_daily_usd` | 0.50 | Spoken replies use Groq's voice up to this estimated spend, then the browser's voice takes over for the day. Separate from `[budget] daily_usd`, which Discussions share with the worker (speech is excluded from it). |
| `voice`, `speech_chunk_chars`, `speech_first_byte_seconds`, `groq_voice` | hannah, 190, 4, true | The Groq voice, the most characters per request (Groq allows 200), how long it may take to start before the browser voice reads, and a switch: `groq_voice = false` never calls Groq's voice. |
| `verify_citations` | true | After a reply that cites sources, check each cited sentence against the source text (one model call). |
| `idle_minutes_before_learning`, `learn_discussions_per_cycle` | 10, 3 | When a quiet discussion is read for learning evidence. |
| `record_input_tokens` / `record_reply_tokens` | 4500 / 2200 | Learning records (about 12000 on a paid tier). |
| `[discuss.sources.<name>] enabled`, `key_env`, `key_required` | arXiv, OpenAlex, web on; Semantic Scholar needs a key; Wikipedia off | Where Discussions looks for sources. |
| `[prices.*]` | see file | Prices for the cost meter, including Groq web search (third-party figures, unconfirmed), Whisper and Orpheus. |

Environment variables (or the git-ignored `.env`): `GROQ_API_KEY` (required); `OPENALEX_API_KEY` (optional: a free
OpenAlex key gives its own daily allowance; anonymous use is rationed per network address and sometimes answers
"busy", which is skipped for that turn); `S2_API_KEY` (optional: without it Semantic Scholar is never called);
`PIA_GROQ_VOICE=off` (same as `groq_voice = false`); `PIA_SPEECH_FAULT=fail`, `slow` or `terms` is a **development switch**
that makes the speech endpoint simulate a failure, a slow start or a "terms not accepted" refusal without calling
Groq. Never set it in a normal run.

### Free tier and Developer tier

PIA is built and tested on Groq's free tier, which allows about 8,000 tokens a minute and 200,000 tokens a day per
model. That is enough for casual text discussions (roughly 25 turns a day on the larger model, with the busy waits shown on the page; on the day of the M10 check the allowance ran out after about 25 turns and Groq said to try again in 15 minutes), but: web
search is rationed to a few a day; the small model's daily allowance is shared with the background worker (so
routing, titles and summaries sometimes simply do not happen on a busy day; replies still work); and Groq's voice
allows only about 100 requests a day. For daily use, the Developer tier is the proper fix: raise `input_token_budget`
and `max_reply_tokens` as above. PIA never upgrades an account and never exceeds the caps above.

**Voice (Groq).** Orpheus is a Preview model and its terms must be accepted once, by the account owner, in the Groq
console. Until then the server answers "terms not accepted" and the browser's voice reads. Speech input
(Whisper) needs no such step. Audio is never stored; only the transcript is.

### Where to look

Settings, System shows every Discussions job under Models and cost (replies, deciding whether to search, naming,
summaries, citation checks, learning, records, web search, transcription, speaking) with today's web-search count
and today's speech spend against their caps. Settings, Discussions has the voice and learning switches.

## Backups and recovery

- A consistent snapshot is written to `data/backups/` once a day (the 14 newest are kept). `pia backup` takes
  one on demand. Snapshots use SQLite's online backup API, so they are safe while PIA is running.
- Before any schema upgrade PIA copies the database file to `data/backups/` first.
- To restore: stop PIA, copy a snapshot over `data/platform.db`, start PIA.
- Everything personal lives in `data/` and three git-ignored files (`.env`, `config/personal.toml`,
  `config/interests.toml`). Back those up together.

## Windows notifications

See [companion/README.md](../../companion/README.md). In short: create a device token in PIA (Notifications,
Devices), then run `companion\install.ps1 -Url <address> -Token <token>` once.

## Running it in the cloud

The goal is that acquisition continues when the laptop is off. PIA is one process with one file of state, so
any host that runs a container with a persistent disk works. **Deployment is not done by the build: it costs
money and needs your accounts.**

What you need on any host:

1. Build the image from the `Dockerfile` in the repository root.
2. Mount a persistent volume at `/app/data`.
3. Set environment variables: `PIA_PASSWORD` (required: PIA refuses to listen publicly without one),
   `GROQ_API_KEY`, and `PIA_ALLOWED_HOSTS` set to your domain. No other model key is needed or used.
4. Put HTTPS in front (every option below does this for you) and expose port 8765.
5. Copy your `config/personal.toml` into the volume or image.

| Option | Rough monthly cost | Notes |
|---|---|---|
| A small VPS (Hetzner, DigitalOcean, Lightsail) with Docker and Caddy | $4 to $6 | Most control; you patch the machine |
| Fly.io: one shared-CPU machine and a 1 GB volume | about $3 to $5 | Good fit: persistent volume, automatic HTTPS, one command to deploy |
| Railway or Render with a disk | $5 to $10 | Simplest dashboards; check that the disk is persistent on your plan |
| A home server or Raspberry Pi behind Tailscale | hardware only | Private by default; the companion and your phone reach it over the tailnet |

Prices are indicative and change; check the provider. Recommendation: Fly.io or a small VPS. A serverless or
"scale to zero" platform is the wrong shape, because the agent is a long-running loop and the state is a file.

After deploying, point the companion at the HTTPS address and sign in to the web app with the password.

### Security checklist for a public deployment

- A long `PIA_PASSWORD`; HTTPS only; `PIA_ALLOWED_HOSTS` set.
- Keys only in the host's secret store, never in the image.
- The volume backed up by the host, or `data/backups/` copied off the machine on a schedule.
- Device tokens revoked for any computer you stop using.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| A discussion says Groq's free tier is busy | Wait the number of seconds shown, or press Try again; titles, summaries and routing are skipped while the small model is rate-limited |
| A source is missing from a discussion's search | Open the search line under the reply: it says which source did not answer (OpenAlex may be rationed; arXiv can take 15 s; the web has a daily cap) |
| Items appear but have no summaries | No `GROQ_API_KEY`, or the daily model budget was reached (System page) |
| "Sign in required" in the app | A password is set; sign in, or `pia set-password --clear` for local-only use |
| A source shows "Failing repeatedly" | Open Sources to see the error. Feeds move; remove it and add the new address |
| The agent seems stuck on "working" | A long first cycle under rate limits. The System page shows the run in progress |
| `database schema is newer than this code` | The code is older than the database. Update the code; do not delete the database |
| Nothing new for hours | Check System, Sources. If every source fails, the machine is offline |
