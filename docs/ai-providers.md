# AI providers

Every AI capability in Graphban sits behind a small **provider abstraction** so the app
runs fully offline by default and swaps in real models without touching call sites.

## Three capabilities

`backend/app/providers/base.py` defines three protocols:

| Protocol | Used by |
| --- | --- |
| `Embedder` | Memory embedding + semantic search, duplicate detection |
| `ChatModel` | Agent chat (with a `stream()` method for SSE) |
| `Extractor` | Auto-extraction on `done`, PRD AI commands, the `extract_lessons` MCP tool |

## Implementations

| Provider | Chat / extraction | Embeddings | Extra deps |
| --- | --- | --- | --- |
| **stub** (default) | deterministic composed reply | hashed bag-of-tokens → L2-normalized vector | none |
| **ollama** | `POST {base}/api/chat` (+ streaming ndjson, `think: false`) | `POST {base}/api/embeddings` | httpx |
| **anthropic** | Claude Messages API (`claude-opus-4-8`) | — (no embeddings endpoint) | `anthropic` (optional `cloud` extra) |
| **openai** | — | `POST {base}/v1/embeddings` | httpx |

The **stub** is deterministic (same text → same vector/reply), which keeps the stack offline
and makes tests reproducible. It's honest: the stub chat reply grounds itself in real project
data and tells you how to enable a real model. Because Anthropic has no embeddings endpoint,
**cloud embeddings** go through any OpenAI-compatible `/v1/embeddings` API.

The Ollama chat request sends `think: false` explicitly. Reasoning models such as qwen3.x
default thinking on, and the adapter returns a plain string, so the thinking stream would be
generated and then dropped — on a live grill that was 9× the latency for the same answer. A
server that predates the field ignores it.

A blank answer is an error, never a result. Every chat adapter passes its assembled text
through `require_answer`, which raises `EmptyAnswer` (retryable, so a fallback credential is
tried) when nothing came back; the span records `error_class=EmptyAnswer` rather than a
successful call with zero output tokens. For OpenAI-compatible streams the message says
whether `[DONE]` ever arrived, which separates "the model said nothing" from "the stream was
cut upstream".

## Choosing providers

Two independent selectors:

- **`CHAT_PROVIDER`** — `stub | ollama | anthropic`. Drives chat, auto-extraction, and PRD AI
  commands. **Switchable live** from [Settings → AI Providers](settings.md#ai-providers-tab)
  (or env). Changing it updates the in-memory settings and resets the provider cache.
- The Settings editor is a list of **credentials** — one row per provider key. The shipped
  catalogue lives in `backend/app/providers/registry.py`; every OpenAI-compat entry carries
  an editable endpoint, so a gateway or local server (vLLM, LM Studio, an internal proxy)
  is configuration rather than a code change (GRPH-625). Defaults named in the catalogue
  are best-known-at-filing; on save, a provider that answers is asked for its live model
  list, and a wrong default comes back as a refusal naming what it actually offers (a
  provider that cannot be asked saves as `pending_validation` and is retried in the
  background).
- **Set default** on a credential makes it the scope's default: a project with no credential
  of its own resolves to it. If the default is missing or unreachable, resolution uses a
  usable marked fallback (GRPH-3326). With no usable fallback, an unreachable default
  stays visible. The New
  project wizard and Quick start Model steps read it through
  `GET /api/platform/credentials/scope-default` and offer it FIRST, preselected, as
  "Deployment default · <label>" for a new project. Quick start shows the project's current
  model when it has one. With no model set, Offline is preselected as before (GRPH-2119).
- **`EMBED_PROVIDER`** — `stub | ollama | openai`. Drives memory embedding + search and
  duplicate detection. This is a **deploy-time** setting.

### Offline as a project choice (GRPH-3320)

Choosing **Offline** for a project (New project wizard or Quick start) means **no AI model
is used for that project**: chat — including assistant threads created earlier — the grill,
the PRD judge and spec critique, the memory judge, and lesson extraction all resolve to the
offline stub. The scope's default credential and the failover fallback are never consulted —
an Offline project does not enter the failover order below — and a per-task model pointer
set before Offline was chosen is not called either.

Choosing a credential later — through Quick start, Settings, or `set_project_credential`
(`PUT /api/platform/credentials/project`) — turns Offline off, and the project uses that
credential. Choosing **Deployment default** in Quick start sends
`{decision: model, use_default: true}` to `POST /api/projects/{id}/setup/confirm`. This clears
Offline, the project's credential pointer and its model override together. Choosing the
saved harness sends `{decision: model}` and keeps the pointer. Removing a rule in Settings
leaves an existing Offline choice in effect.

**Projects marked Offline before this release need to choose it again.** The old
`setup_decisions.offline` flag was set once and never cleared, so projects that clicked
through the preselected Offline and later took a credential or inherited a default still
carry it. A bare flag is ignored: those projects keep the model they use today (their own
credential, else the scope default) until someone chooses Offline again. A choice made under
the new semantics records `offline_chosen_at` beside the flag, and only a stamped choice is
in effect. Quick start and Settings show Offline only when it is in effect, and otherwise
show the primary chat model from `GET /api/projects/{id}/setup`. This includes the project's
model override when its credential is usable. When the default is missing or unreachable
and the marked fallback answers, both panels label it **fallback** (GRPH-3326). In Quick
start, Next keeps a saved provider such as OpenAI or an active fallback unless you choose
another option.

Offline stops the decider models too (GRPH-3336). With a deployment default decider or a
project decider pointer set, `memory.decide`, `grill.classify` and `delegation.tier` (when it
points at a model) resolve to **no decider**, and each job takes the path it takes with no
decider configured — similarity, the chat judge, or today's tier rule. Turning Offline off
restores the same deciders. Setting a per-task model while Offline is in effect is refused
with a message naming Offline, not silently ignored.

Offline does **not** cover embeddings or the in-server tier scorer: embedding stays the
deploy-time `EMBED_PROVIDER` setting (its dimension is fixed in the schema), and a
`delegation.tier` pointer at a `tier_scorer` credential keeps working for an Offline project —
that scorer is arithmetic inside the server and sends no text anywhere.

### Failover order (GRPH-3326)

When a chat call fails **retryably** (throttling, upstream faults, timeouts, blank answers),
the next credential in the chain answers, in this order:

1. the chosen model — the project's credential, or a role's pointer,
2. the scope's **default** credential,
3. the scope's marked **fallback**.

A credential that appears twice in the chain is called once; an unusable default or fallback
is skipped without a call. The chain has a time budget of two waits of `LLM_TIMEOUT_SECONDS`
(GRPH-3791): once the credentials tried have used it, the next one is not called and the
failures so far are returned. Two credentials that each send nothing for the whole limit
therefore end the chain, and the third is not tried. A credential that fails quickly, such as
a throttled one, uses almost none of the budget. A terminal failure (a bad key, an unknown status) surfaces
unchanged and tries nothing else. `answered_by` and `failed_over` name the credential that
really answered. A role pointing at an unreachable credential walks the same chain and
reports `fell_back_from`; a role pointing at a credential that does not exist in scope is a
configuration mistake and stays `role_unusable`.

A project with Offline in effect (above) is outside this chain: nothing in it is called.

### Why embeddings are deploy-time

The pgvector column dimension is fixed when the schema is created. Different embedders have
different dimensions (stub 384, `nomic-embed-text` 768, OpenAI `text-embedding-3-small`
1536). To switch: set `EMBED_PROVIDER` **and** `EMBED_DIM` to match, reprovision the database
(so the `vector` column has the right width), then re-embed everything:

```bash
curl -s -X POST http://localhost:8000/api/memory/backfill -H "Authorization: Bearer <jwt>"
```

## Configuration

Set in `.env` / the environment (see [Configuration](configuration.md)):

```bash
CHAT_PROVIDER=stub                 # stub | ollama | anthropic
EMBED_PROVIDER=stub                # stub | ollama | openai
EMBED_DIM=384                      # must match EMBED_PROVIDER

# local (Ollama) — from Docker, the host is host.docker.internal
OLLAMA_BASE_URL=http://host.docker.internal:11434
OLLAMA_CHAT_MODEL=llama3.1:8b
OLLAMA_EMBED_MODEL=nomic-embed-text

# cloud
OPENAI_API_KEY=...                 # for OpenAI-compatible embeddings
OPENAI_EMBED_MODEL=text-embedding-3-small
ANTHROPIC_API_KEY=...              # read by the anthropic SDK
ANTHROPIC_MODEL=claude-opus-4-8
```

The `anthropic` SDK is only imported when `CHAT_PROVIDER=anthropic`; install it with the
`cloud` extra (`pip install -e ".[cloud]"`) or add it to the backend image.

## How it works

- `backend/app/providers/__init__.py` is the registry (`get_embedder`, `get_chat_model`,
  `get_extractor`, `iter_reply`, `reset`), cached per process.
- `backend/app/services/platform.py::apply_llm` maps the platform `llm_mode` to the chat
  provider and resets the cache — this is what makes the Settings switch take effect live.
- `backend/app/embeddings.py` is a thin back-compat shim over the registry.

## Eval harness (GRPH-224)

Deterministic tests cover code. They do not cover what an extractor *says*. Golden-set
fixtures live in `backend/app/evals/cases/<surface>/` and run through the real service
(`extract_lessons`, `grill_prd`, `assistant`, `prd_eval`).

```bash
# Mechanical checks only — the stub cannot judge substance, and that is ungraded, not a pass.
graphban eval --surface extract_lessons
graphban eval --surface grill_prd
graphban eval --surface assistant
graphban eval --surface prd_eval

# Ask the project's chat model (three samples, unanimity on groundedness). Stub stays ungraded.
graphban eval --surface extract_lessons --judge
```

The report status is `ok`, `failed`, or `absent`. `absent` is a missing or empty cases
directory — an empty tree must not look like a green run. `graded: false` means the judge
was not asked or could not decide; it is not a quality pass.

The judge reuses the project's chat provider. A dedicated judge model is GRPH-316, not a
new setting. The rubric is groundedness against the fixture (forbidden claims as settled
fact), not "is this a good lesson?" — that question is how a fluent false extraction
scores well.

Human labels in v1 *are* the golden JSON. Live sampling reuses Memory review; there is
no second queue. `generate_digest` is a template, not a model call, so it is not a surface.

Judge calls are tagged `evals.judge` on `llm_call_spans` (GRPH-225).

Live human-eval (GRPH-644) samples those spans into Memory review as **candidates**
(`origin: agent:eval-sample`). Unlabelled candidates are `ungraded`, not a pass.
Promote prints JSON for a human to paste into `app/evals/cases/` — it does not write
the repo. Stub spans are skipped (labelling the offline heuristic is not a live eval).

```bash
graphban eval sample --limit 20
graphban eval labels
graphban eval promote --shard <id>
```

## Related

- [Memory & chat](memory-and-chat.md) · [PRDs](prds.md) · [Settings](settings.md)
