# Provider-neutral model layer: plan

Status: **APPROVED by the owner on 2026-12-05.** Owner decisions on section 7:
- **Verified providers from day one: Groq, OpenAI, Anthropic and Ollama.** All ten presets ship in
  `models.example.toml`; the other six are labelled "should work; not verified by the maintainer".
- **No default provider for a new user**: every block in `models.example.toml` is commented out.

Goal: the public repository works with any chat-model provider (Groq, OpenAI, Anthropic, Gemini, Mistral, DeepSeek,
OpenRouter, Together, and local models through Ollama or LM Studio). The owner's own setup stays on Groq; only the
repository's design and defaults become neutral.

---

## 1. Findings: where PIA is tied to Groq

Line numbers are for `main` at `ebce9d8`.

### 1.1 The model client

| Where | What |
|---|---|
| `src/pia/llm/client.py:20` | `BASE_URL = "https://api.groq.com/openai/v1"`, a module constant (also imported by the doctor). |
| `src/pia/llm/client.py:51-113` | `GroqClient`, the only `LLM` implementation. The request shape is OpenAI chat-completions: `response_format.json_schema` with `strict: True` (`:85-88`), `max_completion_tokens` (`:89`), `temperature: 0` (`:90`), `reasoning_effort` passed straight through (`:92-93`). Each of these is a capability that some providers lack or reject. |
| `src/pia/llm/client.py:106-107` | **Every** HTTP failure becomes `LLMUnavailable`, so a 400 (schema refusal) or 413 (request too large) counts as an outage. The Curiosity trial found both (section 1.4). |
| `src/pia/llm/client.py:108-112` | Usage parsing assumes OpenAI field names (`prompt_tokens`, `completion_tokens`). Anthropic uses `input_tokens`/`output_tokens`. |
| `src/pia/llm/client.py:1-9, 107, 122` | Docstring and error messages say "Groq". |
| `src/pia/http.py:69-71` | `request_with_retry` raises on non-retryable statuses and **drops the response body**, so the client cannot tell `json_validate_failed` from any other 400. (The Curiosity branch adds `SourceError.body` for this reason.) |

### 1.2 Keys, wiring and checks

| Where | What |
|---|---|
| `src/pia/config.py:60-70` | `find_groq_api_key` / `get_groq_api_key`: the only model key PIA looks for is `GROQ_API_KEY`. |
| `src/pia/worker.py:21, 30` | Imports `get_groq_api_key` and `GroqClient`. |
| `src/pia/worker.py:53-57` | `Services.groq_key`, and `new_meter()` always builds a `GroqClient`. |
| `src/pia/worker.py:69-73` | Reads the Groq key; the note says "No GROQ_API_KEY". |
| `src/pia/cli.py:17, 25, 127-128` | The v1 `pia` command's `make_llm` builds a `GroqClient`. |
| `src/pia/cli.py:64, 87, 142-153, 267` | Help text and notes name Groq and `gpt-oss-20b`/`gpt-oss-120b`. |
| `src/pia/doctor.py:4-6, 20, 26` | Docstring; imports `find_groq_api_key` and `BASE_URL`. |
| `src/pia/doctor.py:46-53` | `_check_key` checks that the key starts with `gsk_` (Groq's key prefix). |
| `src/pia/doctor.py:92-102, 185` | `_check_groq`: `GET {BASE_URL}/models`, hint text "console.groq.com". |
| `src/pia/server/app.py:232, 258` | `services.groq_key is not None` decides whether models (and briefs) are available. |
| `src/pia/server/app.py:557-559` | The usage endpoint reports `jev` only; the UI infers "Groq only" from it. |

### 1.3 Routing, cost meter and stored data

| Where | What |
|---|---|
| `config/models.toml` (tracked) | `[tasks]` hold **bare** model names (`openai/gpt-oss-20b`); `[prices."<model>"]` carry `provider = "groq"`. The file is the owner's own configuration and is also what a new user gets. |
| `src/pia/intel/usage.py:24` | `DEFAULT_TASKS` are Groq model ids. |
| `src/pia/intel/usage.py:25` | Comment: "Groq is the only external model provider". |
| `src/pia/intel/usage.py:58-62` | `cost()` returns **0.0** when a model has no price: an unknown model looks free, and the daily cap (`spent_today`, `:142`) never trips. |
| `src/pia/intel/usage.py:64-66` | `provider()` defaults to `"groq"` for any model it does not know. |
| `src/pia/intel/assess.py:206` | The judgement row writes the literal `'groq'` as the provider. |
| `src/pia/store/legacy.py:71` | Importing v1 data labels old triage rows `"groq"`. **Correct as it is**: those rows really came from Groq. Keep. |
| `src/pia/intel/score.py:159` | Docstring: "Groq only". |
| `src/pia/llm/prompts.py:9, 70` | `STAGE1_MODEL` / `STAGE2_MODEL` (v1 pipeline) are Groq model ids. |
| `src/pia/store/schema.py:266-279` | `llm_usage.cost_usd REAL NOT NULL DEFAULT 0`: no way to record "price unknown" as distinct from free. |

### 1.4 What the Curiosity trial found (branch `claude/curiosity-539741`, read only)

- `338f5e1` maps **HTTP 413** (request over the per-request or per-minute token limit) and **HTTP 400 with
  `json_validate_failed`** (strict-mode output failed the schema) to `LLMBadOutput`, so a batch is split instead of
  retried. It adds `SourceError.body` (`src/pia/http.py`) to make the 400 readable.
- `338f5e1` shrinks `curiosity/write.py` inputs (`TEXT_CHARS 14000 -> 9000`, `MAX_TOKENS 4200 -> 3200`) because the
  free tier allows about **8,000 tokens per request, counting the output allowance**. That is a Groq free-tier
  number, hard-coded in a feature module.
- The free tier's limits during the trial: **8K tokens per minute, 200K tokens per day**.
- `b644e39` adds `tools/curiosity_trial.py`, which builds a `GroqClient` directly (`:24, :29, :152-153`) and filters
  refusals by `api.groq.com` (`:141-142`).
- `src/pia/curiosity/api.py:89` uses `services.groq_key is not None`.
- The Curiosity schemas, like main's, use only `type`, `properties`, `required`, `items`, `enum` and
  `additionalProperties`. Every provider in scope can handle that subset (section 2.4).

All three of these (request size, schema refusal, rate limits) should be per-provider settings, not code.

### 1.5 User-facing text, docs and tools

| Where | What |
|---|---|
| `src/pia/server/static/js/item.js:305` | "Add a Groq key to get full briefs." |
| `src/pia/server/static/js/manage.js:423` | "Model provider: Groq only" / "Groq, plus Jev for personal fit". |
| `.env.example` | Only `GROQ_API_KEY`; "Groq is the only external model provider". |
| `Dockerfile:5` | Example run passes `GROQ_API_KEY`. |
| `README.md:48-49, 93, 119, 123, 140, 184, 189` | Setup, files table, model routing, privacy ("Sent to Groq"), v1 commands. |
| `docs/platform/ARCHITECTURE.md` (A15), `ROADMAP.md:27-29, 102, 174-175`, `OPERATIONS.md`, `PRD.md` | "Groq is the only external model provider." |
| `benchmarks/cli.py:23-26, 64-65`, `benchmark_v2/evaluate.py:509-525` | Build `GroqClient` directly. **Keep them pinned to Groq**: their recorded results belong to that exact model, and the benchmark corpus must not be re-run for tuning. Only the import path changes. |
| `tests/test_llm_client.py`, `test_doctor.py`, `test_config.py`, `test_cli.py`, `test_platform_api.py`, `test_platform_misc.py`, `test_docs.py` | Assert Groq names or behaviour; they change with the code they test. |

---

## 2. Design

### 2.1 Shape

```
callers (assess, brief, opportunities, discovery, curiosity...)
   |  llm.complete_json(model="provider:model", system, user, schema_name, schema, max_tokens, reasoning_effort)
   v
Meter  (unchanged contract; prices by provider:model; flags unpriced calls)
   v
ModelRouter  (an LLM: splits "provider:model", picks the adapter, applies the structured-output ladder,
              local validation and the repair retry, the request-size preflight and the rate limiter)
   v
adapters:  OpenAICompatAdapter (httpx)  |  AnthropicAdapter (official SDK, optional extra)  |  FakeAdapter
```

The `LLM` Protocol (`complete_json(...)`) and the three error types stay exactly as they are. Callers do not change,
except that the model name they get from `config.model_for(task)` may now carry a provider prefix. This keeps the
Curiosity branch's call sites working unchanged (section 4).

### 2.2 Provider registry in config

`config/models.toml` gets one table per provider. Built-in **presets** in code supply the defaults for each known
provider, so a user's file only needs what differs; everything a preset says can be overridden.

```toml
[providers]
jev = false                    # unchanged: the dormant Jev switch. "jev" is a reserved name (2.9)

[providers.groq]
type = "openai"                # adapter: "openai" (OpenAI-compatible) | "anthropic" | "fake"
base_url = "https://api.groq.com/openai/v1"
key_env = "GROQ_API_KEY"       # NAME of the environment variable (or .env line); never the key itself
structured = "strict"          # strict | schema | json | prompt   (2.4)
tools = true                   # recorded for later; PIA does not use tool calling today
reasoning_effort = true        # send reasoning_effort when a caller asks; otherwise it is dropped
temperature = true             # send temperature 0; some reasoning models reject it
max_tokens_param = "max_completion_tokens"   # or "max_tokens"
max_request_tokens = 8000      # input estimate + max_tokens must fit; over it -> LLMBadOutput before any call
rpm = 30                       # requests per minute     (0 or absent = no local limit)
tpm = 8000                     # tokens per minute
tpd = 200000                   # tokens per day; once reached, calls fail fast as LLMUnavailable
schema_error_markers = ["json_validate_failed"]   # 400 bodies that mean "the answer broke the schema"
extra_body = {}                # merged into every request (OpenRouter routing flags, local-server options)
local = false                  # true: no key needed, calls cost nothing, privacy text says "stays on this machine"
```

Rules:

- **Name resolution.** A task value is `"provider:model"`, split on the **first** colon only, because model names
  contain colons and slashes (`ollama:gpt-oss:20b`, `openrouter:openai/gpt-oss-120b`). Provider names may not
  contain `:`.
- **Bare names stay valid** for backward compatibility: a bare `openai/gpt-oss-20b` resolves to
  `[providers] default` if set, else `groq`. This is what lets the Curiosity branch merge with its
  `DEFAULT_TASKS` as they are.
- **Per-model overrides** live in `[models."provider:model"]`: price (`input`, `output` in USD per million tokens)
  and any capability that differs by model (e.g. `structured = "schema"` for a Groq model without strict support,
  `reasoning_effort = false`). The old `[prices."<model>"]` table is still read (its `provider` field gives the
  prefix), so the owner's current file keeps working untouched.
- **Validation at load.** Unknown adapter type, a task naming an undefined provider, or a bad `structured` value is
  a `ConfigError` with a message naming the line. The worker then runs without models and says why, as it does
  today when the key is missing.
- **Keys** are read through the existing `_find_key` (environment first, then `.env`), generalised to any
  `key_env` name. Local providers have no `key_env`. `GROQ_API_KEY`, `TYPESAFE_API_KEY` and `JEV_API_KEY` keep
  working with no change to the owner's `.env`.

Starting presets (base URLs and capabilities as their public docs describe them at the time of writing; each is
re-checked when its preset is written, and `pia doctor --online` confirms them against the live API):

| Preset | base_url | key_env | structured | Notes for the preset |
|---|---|---|---|---|
| groq | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` | strict (gpt-oss models); `schema` for others | 413 = too large; `json_validate_failed` 400; free-tier rpm/tpm/tpd |
| openai | `https://api.openai.com/v1` | `OPENAI_API_KEY` | strict | reasoning models reject a non-default `temperature`; `max_completion_tokens` |
| anthropic | (SDK default) | `ANTHROPIC_API_KEY` | strict (`output_config.format`) | own adapter (2.3) |
| gemini | `https://generativelanguage.googleapis.com/v1beta/openai/` | `GEMINI_API_KEY` | schema | OpenAI-compatible endpoint |
| mistral | `https://api.mistral.ai/v1` | `MISTRAL_API_KEY` | schema | `max_tokens`; no `reasoning_effort` |
| deepseek | `https://api.deepseek.com/v1` | `DEEPSEEK_API_KEY` | json | JSON mode only; the prompt must mention JSON (the ladder adds the schema, which does) |
| openrouter | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` | schema | support depends on the routed model; `extra_body` can require providers that honour the parameters |
| together | `https://api.together.xyz/v1` | `TOGETHER_API_KEY` | schema | per-model support varies |
| ollama | `http://localhost:11434/v1` | none (`local = true`) | schema | **context window defaults are small and long prompts are cut silently**; the doctor warns and the README says how to raise it |
| lmstudio | `http://localhost:1234/v1` | none (`local = true`) | schema | |

### 2.3 Adapters

**OpenAI-compatible adapter** (`src/pia/llm/openai_compat.py`): today's `GroqClient`, generalised. It builds the body
from capabilities (which max-tokens parameter, whether to send `temperature` and `reasoning_effort`, which
`response_format`), merges `extra_body`, keeps `request_with_retry` (one HTTP stack, the existing key-safe error
messages), and parses `usage` defensively. This one class covers Groq, OpenAI, Gemini, Mistral, DeepSeek,
OpenRouter, Together, Ollama and LM Studio. `GroqClient` stays importable as a thin alias for one release, so
`benchmarks/`, `benchmark_v2/` and the Curiosity branch keep importing it.

**Anthropic adapter** (`src/pia/llm/anthropic_adapter.py`), on the official `anthropic` Python SDK:

- `system` goes in the top-level `system` field; the schema goes in `output_config={"format": {"type":
  "json_schema", "schema": ...}}` (the older `output_format` parameter is deprecated).
- `reasoning_effort` maps to `output_config.effort` (`low`/`medium`/`high`). No `temperature` is sent, because the
  newest models and API version reject sampling parameters. Thinking is left at the model's default.
- `stop_reason == "max_tokens"` is `LLMBadOutput` (cut off). `stop_reason == "refusal"` is `LLMBadOutput` (it is
  about the input).
- Usage comes from `response.usage.input_tokens` / `output_tokens`.
- The SDK does its own retries (`max_retries`). Its typed errors map as in 2.5.
- Packaging: an **optional extra**, `pip install -e .[anthropic]`. The module imports the SDK lazily, so users who
  don't configure Anthropic never load it. Trade-off, stated plainly: the 1.x SDK runs on its own HTTP library
  (`httpx2`), so an Anthropic setup has a second HTTP stack. Using raw httpx instead would avoid that, but the SDK
  tracks API changes (parameter names have already moved once) and its typed errors are clearer than string
  matching. The brief asks for the SDK, and I agree.

**Does Gemini need its own adapter? Not on day one.** Google's OpenAI-compatible endpoint accepts `response_format`
with a JSON schema and reports usage in the OpenAI shape, which is all PIA needs. A native adapter becomes worth
writing only if the compatibility layer turns out to reject PIA's schemas or under-report usage. The contract tests
(2.8) and the doctor probe (3.4) would show either problem.

**Why not LiteLLM or LangChain.** PIA uses exactly one operation: one system and one user message in, one JSON
object out. Two small adapters (roughly 150 and 120 lines) plus the router cover every provider in scope. A
framework would add a large, fast-moving dependency tree to a deliberately small project. It would not give the one
thing PIA's error handling needs: the difference between "this input caused it" (`LLMBadOutput`, split the batch)
and "the service is down" (`LLMUnavailable`, never blame the item). Its built-in price tables would compete with the
explicit prices the cost meter depends on. Local validation would still be ours to write. The case for one would
be a need for many APIs that are *not* OpenAI-compatible. If a third such API is ever needed, reconsider then.

### 2.4 Structured output: a ladder, always locally validated

Each provider (or model) declares the strongest mode it supports. The router uses that mode, and **every** answer is
validated locally whatever the mode:

| Mode | Request | Who enforces the schema |
|---|---|---|
| `strict` | `json_schema` with `strict: true` (Anthropic: `output_config.format`) | the provider (constrained decoding), then us |
| `schema` | `json_schema`, non-strict | best effort by the provider, then us |
| `json` | `response_format: {"type": "json_object"}`; the schema is appended to the system prompt | us |
| `prompt` | no `response_format`; the schema is in the system prompt; the reply is parsed from the first `{` to the last `}` | us |

- **Local validation** uses a small in-house validator (about 60 lines) for the subset PIA's schemas use: `type`,
  `properties`, `required`, `items`, `enum`, `additionalProperties`. A unit test walks every schema in `src/pia`
  and fails on any other keyword, so a new schema cannot silently rely on something the validator ignores. No
  `jsonschema` dependency is needed. (Anthropic's structured outputs also do not support numeric or string-length
  constraints, so keeping to this subset is required anyway.)
- **Repair retry.** If validation fails, one retry sends the same request plus the previous answer and a short
  message naming the error ("field `items[3].significance` must be one of ..."). A second failure raises
  `LLMBadOutput`, which callers already handle (batch split, attempt count). The retry is metered like any call.
- **No silent automatic downgrade.** If a provider rejects the configured mode itself (for example a 400 saying
  `json_schema` is unsupported for this model), that is a **configuration** error (2.5), and the doctor says which
  lower mode to set. Silently switching modes at runtime would hide the change in quality.
- `strict` needs `additionalProperties: false` and every property listed in `required`. PIA's schemas already do
  this. A test keeps it that way.

### 2.5 Error mapping into the existing types

The two existing types keep their meaning. One new subclass is added, so existing `except LLMUnavailable` handlers
still catch it:

```
LLMError
├── LLMUnavailable          not about this input: never held against an item
│   └── LLMMisconfigured    NEW: bad key, unknown model, unsupported parameter. Retrying is pointless;
│                           the worker's circuit breaker stops at once and the UI says "check model settings"
└── LLMBadOutput            possibly about this input: callers may split the batch
```

| Condition | OpenAI-compatible | Anthropic SDK | Maps to |
|---|---|---|---|
| network error, timeout | `httpx.TransportError` | `APIConnectionError`, `APITimeoutError` | Unavailable |
| rate limited after retries | 429 | `RateLimitError` | Unavailable |
| server error / overloaded | 5xx | `InternalServerError`, 529 `OverloadedError` | Unavailable |
| local daily token limit reached (`tpd`) | (no call made) | (no call made) | Unavailable |
| bad or missing key, no permission | 401, 403 | `AuthenticationError`, `PermissionDeniedError` | **Misconfigured** |
| unknown model | 404 | `NotFoundError` | **Misconfigured** |
| request too large | 413; or the preflight says input + `max_tokens` > `max_request_tokens` | `ContentTooLargeError` (413) | BadOutput |
| strict answer failed the schema | 400 whose body contains a `schema_error_markers` string | n/a | BadOutput |
| any other 400 / 422 | 400, 422 | `BadRequestError`, `UnprocessableEntityError` | **Misconfigured** |
| cut off | `finish_reason == "length"` | `stop_reason == "max_tokens"` | BadOutput |
| refused | (content empty) | `stop_reason == "refusal"` | BadOutput |
| not JSON / fails local validation after the repair retry | | | BadOutput |

Treating an unrecognised 400 as Misconfigured rather than BadOutput matters. A request PIA built wrongly fails for
*every* item, and as BadOutput it would split every batch down to single items and mark all of them as failed. Error
messages keep the current rule: URL and status only, never headers. The response body is kept on the exception for
matching and is never logged.

**Request size and rate limits.** Before a call, the router estimates the tokens (characters / 3, plus
`max_tokens`, the estimate the Curiosity trial runner already uses). It refuses requests over
`max_request_tokens` without calling, as BadOutput, so the caller splits the batch. It waits locally when `rpm` or
`tpm` would be exceeded, and fails fast when `tpd` is spent. The limiter is in-process and per provider, shared by
the worker and request threads through the `Services` object. This replaces Curiosity's hard-coded "8,000 tokens"
sizing with a setting: `write.py` can read `max_request_tokens` for the model it uses (section 4).

### 2.6 Cost meter

- Prices are looked up by `provider:model`, then by the bare model name (old `[prices]` table), then nothing.
  `provider()` comes from the resolved name, never a `"groq"` default.
- `local = true` providers cost **0, and are shown as "local"**, not as unpriced.
- **No price for a remote model:**
  - at config load, the System page and `pia doctor` show a warning: "No price for `mistral:mistral-small-latest`:
    spend for it is not counted, and the daily cap does not cover it";
  - each such call still records its tokens; `cost_usd` stays 0, but usage summaries work out "unpriced" at read
    time by checking each row's `provider`/`model` against the current price list. So the System page shows
    "Today **$0.42** + 37 calls without a price (95K tokens)", never a bare $0. This needs **no schema change**
    (the Curiosity branch adds migrations, and a migration here would collide in numbering);
  - `[budget] unpriced = "warn"` (default) lets calls run with the warning above. `"stop"` makes the worker refuse
    models without a price. A new user who sets `daily_usd` and wants it enforced can choose `"stop"`; the example
    file explains the choice.
- `judgements.provider` (`assess.py:206`) records the resolved provider name.

### 2.7 Where this touches the rest of the app

- `Services` (`worker.py`): `groq_key` is replaced by `router: ModelRouter | None` and `models_available: bool`.
  `groq_key` stays as a **read-only compatibility property** (true when the router exists) until the Curiosity branch
  is merged and updated, then it is removed.
- `server/app.py:232, 258`: use `services.models_available`. `:559` also returns the list of configured providers,
  so `manage.js:423` can say "Model providers: Groq" or "Anthropic, Ollama (local)". `item.js:305` changes to "No
  model is configured ... see Bring your own model in the README."
- v1 pipeline (`cli.py`, `llm/prompts.py`): `make_llm` returns the router. `STAGE1_MODEL`/`STAGE2_MODEL` become task
  lookups (`v1_triage`, `v1_editor`) that default to today's Groq models. The notes print the resolved
  `provider:model`.
- Privacy text (README "Sent to Groq") becomes "Sent to the provider(s) you configure; nothing leaves the machine
  for `local` providers."

### 2.8 Fake provider for tests

- `type = "fake"` adapter. It answers from a script (dicts or exceptions, like today's `tests/fakes.py::FakeLLM`)
  or, with no script, **generates the smallest valid object for the schema** (first `enum` value, `""`, `0`,
  `false`, empty arrays), and it records every request it would have sent.
- `PIA_FAKE_MODELS=1` routes every task to the fake, so the UI can be demonstrated and smoke-tested with no key and
  no network.
- **Contract tests**, parametrised over adapters, check the request that would go out and the mapping of every row
  of 2.5:
  - OpenAI-compatible: `httpx.MockTransport` with canned responses, once per preset (body shape per capability,
    413, `json_validate_failed`, 401, 404, an unknown 400, `finish_reason: length`, missing usage);
  - Anthropic: the adapter takes an injected client object, so tests pass a stub whose `messages.create` returns or
    raises SDK-shaped objects. The SDK itself is not needed to run the default test suite; these tests are skipped
    when the extra isn't installed, and one CI job installs it.
- The existing network guard (`tests/conftest.py`) stays: no test can reach a real provider.

### 2.9 Jev / TypeSafe

Jev is not a chat model: it answers typed questions about a state (`JevClient.system_one`), so it does not fit
`complete_json` and does **not** join the chat registry. It stays exactly as it is:

- `[providers] jev = false` keeps its meaning and its place. `jev` becomes a reserved provider name, so the boolean
  and the provider tables never clash.
- Its key names, the "key is not even read when off" guarantee, and the ranking rule that ignores stored Jev
  judgements while it is off are unchanged and keep their tests.
- Pricing: `[prices.jev]` keeps working. Its canonical form becomes `[models."typesafe:jev"]`, read the same way
  as chat models.
- Errors: `JevClient` already raises `LLMUnavailable`/`LLMBadOutput`. It gains `LLMMisconfigured` for 401/403 to
  match.

---

## 3. Config and docs for the public repository

### 3.1 Files

- **`config/models.example.toml` (new, tracked):** the commented reference. One block per preset (Groq, OpenAI,
  Anthropic, Gemini, Mistral, DeepSeek, OpenRouter, Together, Ollama, LM Studio), each with its `key_env`, a
  suggested cheap model for `assess` and a stronger one for `brief`/`extract`/`source_eval`, and a price line with
  a "check the provider's pricing page" date comment. Which block is active by default is an owner question (7).
- **`config/models.toml` becomes local and git-ignored**, like `interests.toml` and `personal.toml`. The owner's
  copy stays on Groq exactly as it is now; untracking it does not touch the file on disk.
  - Risk: any other clone that pulls this change (a server, the Docker image) **loses its tracked
    `models.toml`**. So the same change adds a **legacy fallback**: if there is no `models.toml` and `GROQ_API_KEY`
    is set, PIA uses today's Groq defaults and the doctor suggests copying the example. Existing setups keep
    working with no action.
  - With no `models.toml` and no known key, PIA runs deterministically, as it does today without a key, and says
    so.
- **`.env.example`:** one commented line per provider key, the local providers noted as needing none, Jev
  unchanged.
- **`Dockerfile`:** the example run says `-e <YOUR_PROVIDER>_API_KEY=...` and mounts `config/models.toml`.

### 3.2 README: "Bring your own model"

A short section: choose a provider; copy `config/models.example.toml` to `config/models.toml`; uncomment one block;
put the key in `.env`; run `pia doctor --online`. It also covers:

- the quality note (7 / section 6): prompts were tuned on gpt-oss, so other models may be stricter or looser
  judges;
- the cost note: prices you don't list aren't counted (section 2.6);
- the privacy note (section 2.7);
- local models: the context-window setting for Ollama, and an honest line that batched assessment on a laptop is
  slow.

### 3.3 Docs to update

`ARCHITECTURE.md` (A15 becomes "providers are configuration; the owner's instance uses Groq"), `ROADMAP.md` (the
rows and the line 174-175 rule: "Do not switch Jev on, or add a provider" becomes "Do not switch Jev on; providers
are user configuration"), `OPERATIONS.md`, and `tests/test_docs.py` where it pins wording.

### 3.4 `pia doctor`

- **Offline (default):** for each provider used by any task: the config parses; the key is found (name and where,
  never the value; the `gsk_` shape check applies only to Groq); prices are present or flagged; for `local`
  providers, a note that the server must be running.
- **`--online`:** per configured provider, **one tiny call** through the real path (router, adapter, ladder,
  validation): system "Reply with JSON.", schema `{"ok": boolean}`, `max_tokens` 64 (more for reasoning models,
  which spend output tokens thinking). It reports ok/latency, or the mapped error with a hint:
  - Misconfigured 404: "model name not found at this provider";
  - schema mode rejected: "set `structured = \"json\"` for this model".

  For Ollama and LM Studio it first lists models (free) and checks the configured one is there. The help text says
  plainly that `--online` makes one billed call per remote provider, typically a small fraction of a cent.

---

## 4. Merge order with Curiosity

**Recommendation: land this on `main` first; Curiosity adopts it when it is resumed.**

- Curiosity is paused until a paid Groq tier is bought, with no date. The public repository needs this now.
- Curiosity's model use is narrow: `complete_json` calls and `model_for(...)`, which this plan keeps unchanged.
- Its Groq fixes (413, `json_validate_failed`, request sizing) are exactly what this plan generalises. Landing
  providers first means Curiosity's trial findings become settings instead of being merged as Groq-only code and
  then rewritten.

How to keep the two from conflicting:

1. **Copy, don't diverge.** P0 brings in Curiosity's `SourceError.body` change from `338f5e1` byte for byte (same
   lines in `src/pia/http.py`). Git then sees identical hunks on both sides and merges them without a conflict.
2. **Keep the surfaces Curiosity uses:** the `LLM` Protocol and errors, `GroqClient` (alias),
   `config.model_for`, bare model names (resolved to the default provider), and `services.groq_key` (compatibility
   property). Curiosity then merges with **no required code change**.
3. **No schema migration** in this work (2.6). Curiosity adds migrations to `src/pia/store/schema.py`; two branches
   appending to `MIGRATIONS` would collide.
4. **Expected textual conflicts are small and known:** `src/pia/llm/client.py` (take main's; Curiosity's 413/400
   lines are superseded by 2.5), `src/pia/intel/usage.py` `DEFAULT_TASKS`/`DEFAULT_BUDGET` (keep both sets of
   keys), `src/pia/worker.py` imports, `server/app.py`, `static/js/manage.js`, `README.md`, `config/models.toml`
   (now untracked on main: re-add Curiosity's task lines to `models.example.toml`). `tests/test_llm_client.py`:
   Curiosity's 13 new lines move into the OpenAI-compatible contract tests.
5. Nothing on the Curiosity branch or its worktree is touched by this work. The merge, and the follow-up below,
   happen when the owner resumes Curiosity.

What the Curiosity branch should change after the merge (a short follow-up, not a blocker):

- `curiosity/write.py:20-24`: size `TEXT_CHARS`/`MAX_TOKENS` from the writer model's `max_request_tokens` (falling
  back to today's numbers) instead of a Groq free-tier comment;
- `curiosity/api.py:89`: `services.models_available`;
- `tools/curiosity_trial.py`: build the client through the registry, and record refusals for any provider's host,
  not only `api.groq.com`;
- the Curiosity task defaults may gain an explicit `groq:` prefix (optional, since bare names keep resolving);
- remove the `groq_key` compatibility property once nothing uses it.

`feature/discussions` is not affected: it was only read.

---

## 5. Milestones

Each milestone is one Sonnet session and one commit (or a few) on a feature branch from `main`. **Every milestone's
tests run with no API key and with the network guard on.** The full suite must stay green at every step.

**P0: Safety net and groundwork (no behaviour change)**
- Golden test: capture the exact JSON body, URL and headers (key redacted) `GroqClient` sends today for one
  `assess` call and one `brief` call. After P1 the same inputs must produce the same request.
- `SourceError.body`, identical to `338f5e1`'s hunk.
- `parse_model_ref("provider:model")` (first-colon split, bare-name fallback) and the registry data model with
  presets, loaded from TOML and validated. The old `models.toml` format still loads.
- Accept: golden tests pass; parser tests cover `ollama:gpt-oss:20b`, `openrouter:openai/gpt-oss-120b`, bare names,
  an unknown provider (ConfigError), and `jev` reserved.

**P1: OpenAI-compatible adapter**
- `OpenAICompatAdapter` with capability-driven bodies; `GroqClient` alias; the error mapping of 2.5 including
  `LLMMisconfigured`; the request-size preflight; the rpm/tpm/tpd limiter (with an injected clock and sleep).
- Accept: the golden tests are unchanged; `httpx.MockTransport` tests for every row of 2.5; limiter tests (waits
  for tpm, fails fast on tpd, preflight refuses without sending); messages never contain the key.

**P2: Structured-output ladder**
- The four modes, the subset validator, the repair retry, and the schema-keyword audit test over `src/pia`.
- Accept: per-mode request-shape tests; invalid then valid replies yield one repair and success; invalid twice
  raises `LLMBadOutput`; prose around JSON is parsed in `prompt` mode; the audit test fails on a planted `minLength`.

**P3: Router and wiring**
- `ModelRouter`; `Meter` priced by `provider:model` with local/unpriced handling and `[budget] unpriced`;
  `Services`, `cli.make_llm`, `app.py`, `assess.py:206`, the v1 task names; `models_available` and the
  `groq_key` compatibility property; UI strings in `item.js`/`manage.js`.
- Accept: a whole `run_cycle` against fake providers routes two tasks to two different providers and records both
  in `llm_usage` with the right provider names; an unpriced model shows as unpriced in `usage_summary`, never as
  $0; `unpriced = "stop"` skips it; with only `GROQ_API_KEY` and no `models.toml`, behaviour matches today (legacy
  fallback); all existing Jev-off tests still pass unchanged.

**P4: Anthropic adapter**
- Optional extra `anthropic`; lazy import; mapping per 2.3/2.5 against an injected stub client.
- Accept: request-shape test (`system`, `output_config.format`, effort mapping, no `temperature`); every SDK error
  class maps per 2.5; `max_tokens` and `refusal` stop reasons give `LLMBadOutput`; the suite passes with the extra
  **not** installed (those tests skip) and with it installed.

**P5: Fake provider and contract suite**
- `type = "fake"`, a schema-driven minimal answer, `PIA_FAKE_MODELS=1`; contract tests parametrised over all presets
  and adapters.
- Accept: `PIA_FAKE_MODELS=1 pia run-once` on a scratch database completes a cycle with summaries filled, makes no
  network call, and never opens `data/platform.db`.

**P6: Public config and docs**
- `models.example.toml`; untrack `config/models.toml` (owner's copy kept on disk, verified before and after);
  `.gitignore`; `.env.example`; `Dockerfile`; README "Bring your own model"; ARCHITECTURE/ROADMAP/OPERATIONS;
  `test_docs.py`.
- Accept: a test loads `models.example.toml` and resolves every task in every uncommented-able block (a test
  uncomments each block in memory); `git grep -i groq` outside the presets, the example, the benchmarks, `legacy.py`
  and history/docs prose returns nothing in `src/`.

**P7: Doctor**
- Per-provider offline checks; the `--online` tiny call through the real path; local-server checks; hints.
- Accept: `test_doctor.py` covers ok, missing key, unknown model (404), schema mode rejected, local server down,
  and unpriced, all through `MockTransport`; output never contains a key.

**P8: Live verification (owner-run, optional, not CI)**
- `pia doctor --online` with the owner's Groq key (a few tiny billed calls; owner's go-ahead first), then one real
  cycle with every outgoing host recorded, as was done for the Groq-only change. Ollama can be checked for free if
  installed. Other providers only if the owner chooses to supply keys.

---

## 6. Risks

| Risk | Mitigation |
|---|---|
| **Prompt quality varies across models.** Prompts, batch sizes and the poison-isolation logic were tuned on gpt-oss-20b/120b. Another model may judge significance differently, write thinner briefs, or fail schemas more often. | Judgements already store provider, model and prompt version, so mixed history stays traceable. The README says results were tuned on gpt-oss. The repair retry and local validation catch format drift. No cross-model quality claims. The benchmark corpus stays untouched (it is spent), so any comparison needs a new corpus. |
| **Providers differ in limits** (request size, rpm/tpm/tpd, output caps, context windows). | Per-provider settings plus the preflight and limiter (2.5). The doctor shows the effective limits. Callers already split batches on `LLMBadOutput`. |
| **Silent truncation on local servers** (small default context windows). | Preset warning, a doctor check, a README note; `max_request_tokens` set conservatively in the Ollama preset. |
| **Capability claims go stale** as providers change. | Presets are only defaults; every value can be overridden in config; `doctor --online` checks the real behaviour; each preset carries a "last checked" date comment. |
| **Unpriced models defeat the daily cap.** | Loud warnings, the unpriced count on the System page, and `[budget] unpriced = "stop"` (2.6). |
| **A wrongly built request blames every item.** | Unrecognised 400s are `LLMMisconfigured`, never `LLMBadOutput` (2.5). |
| **Untracking `models.toml` breaks other clones.** | The legacy fallback (3.1). |
| **Regressing the owner's Groq setup.** | Golden request tests (P0), the legacy-format loader, and a P8 live check before anything is called done. |
| **Privacy expectations change** when users route data to new providers. | The privacy text names "the providers you configure"; local providers are marked as staying on the machine. |
| **Second HTTP stack with the Anthropic SDK.** | It is an optional extra and lazily imported (2.3). |
| **Merge friction with Curiosity.** | Section 4: identical hunks, compatibility surfaces, no migration. |

---

## 7. Questions for the owner

Engineering choices (adapters, the ladder, error mapping, merge order, untracking `models.toml`, the unpriced
policy) are decided above and can be changed on review. These two are preferences:

1. **Which providers are supported from day one?**
   - Recommended: list all ten presets in `models.example.toml`, since an OpenAI-compatible preset is a few lines
     each. Mark only these as **verified**:
     - Groq: the owner's own setup, live-checked in P8;
     - Ollama: free to check locally if you have it installed;
     - Anthropic: covered by contract tests, but not live-checked unless you supply a key.
   - The others are labelled "should work; not verified by the maintainer".
   - The alternative is to ship fewer presets.
2. **What is the default for a new user** (the uncommented block in `models.example.toml`)?
   - **No default (recommended):** every block is commented. Until the user picks one, PIA runs without models and
     the doctor says how to choose. This is the most neutral option, with one extra step for the user.
   - **Groq:** a free tier exists, and the prompts are tuned for its gpt-oss models. Setup is easiest, but the
     repository then leans toward one vendor.
   - **Ollama with `gpt-oss:20b`:** the same model family as the tuned prompts, free, private, no key. But it needs
     a capable machine and is slow for batched assessment.
