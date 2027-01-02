# Vendor adapters — support matrix

PRD-22 S2. Each adapter declares exactly four things: argv construction, config format
and where it is written, prompt delivery, and version range. Four headless CLIs that
agree on none of it.

**Selection is explicit, never inferred.** `gbfleet up --adapter claude` names the
vendor. There is no scan of PATH for whichever agent CLI happens to be installed,
because that produces a fleet whose composition nobody chose — quietly defeating the one
thing the supervisor is uniquely able to enforce. Resolving the *named* vendor's binary
on PATH is a different act; `--binary` overrides it.

## One harness roster (GRPH-2760)

`gbfleet` owns the list of harnesses it can start. Each entry is the adapter name,
the binary, the display name, the vendor line a person reads, and the install and
sign-in commands. The list is `ROSTER` in `fleet/src/gbfleet/harnesses.py`.
`gbfleet harnesses` prints it; `gbfleet harnesses --json` is what `gban` reads for
the machine report.

`gban` ships a copy at `cli/src/gban/harness_roster.json` and uses it only when
`gbfleet` is not installed, or when `gbfleet` is installed and `harnesses --json`
does not answer. When both lists exist and they disagree, gbfleet's list is the
one reported, because that is what starts the children. The report says which copy
it used. On a machine without gbfleet the note reads `list from gban <version> —
install gbfleet for the full list`.

A binary on PATH that the roster does not name is not reported. A roster harness
that is not on PATH is reported with `installed: false` and state `not_installed`.
Nothing is guessed from whichever agent CLIs happen to be installed.

The install and sign-in lines are the vendor's commands for macOS and Linux, the
hosts the adapters were measured on. Windows installers differ; Qwen's is in
[fleet-remote.md](fleet-remote.md). A harness with no vendor account says so in
`sign_in` — an empty string would read as a command nobody wrote down.

## Getting from the Fleet view to a running supervisor (GRPH-556)

The Fleet view's Wave tab mints **seats** — one per agent, each granting a role for one
session. Those are the input `gbfleet` consumes, and the panel now hands you the file and the
command directly, under *Run these seats under a supervisor (advanced)*.

**Two credentials, and mixing them up is the usual first failure.**

| | what it is | where it comes from |
|---|---|---|
| `GBFLEET_API_KEY` | the supervisor's own credential | Settings → API Keys |
| a seat | one child's role for one session | the Wave tab |

The supervisor authenticates with an ordinary API key; the seats are what it gives its
children. Its own reach is deliberately narrow — `fleet_status` and `propose_allocation`,
nothing that claims work — so a supervisor cannot quietly become a worker. One flag widens
it, by name: `--merge` (GRPH-846) adds the reads and the single receipt write the supervisor
needs to finish a signed-off item's merge, and without the flag the client is what it was. Under
`until --on review-ready --merge` (GRPH-2359) the watcher's merger also holds `bounce`, so a
signed-off item whose head moved goes back to its author instead of staying done.

**`gh` is the one binary the supervisor runs that is not a vendor.** It opens the draft PR
when a running child pushes its own branch while it still holds the claim (GRPH-2758), so
CI can attest `suite_green` before the child exits, and it opens the same draft for a
reaped branch the child never pushed (GRPH-804). Under `--merge` it marks the PR ready
and enables squash auto-merge. A migration item whose draft opened on that push is told
on the item to wait for `suite_green` rather than rerun the full Postgres suite locally.
When the box has a connected GitHub App that can reach the drain's repository, every drain
`gh` call, GitHub API call and git push uses a repository-scoped installation token the host
asks the box for (`POST /api/fleet/github-token`, GRPH-2632); the token is refreshed before
it expires, and the drain's start line names the App as its identity. A box with no App, or
a repository the App cannot reach, uses the operator's own `gh` login as today, and the
start line says which and why. On GitHub the App is the author of those PRs, merges and
pushes; Graphban's built-by, reviewed-by and merged-by still name the agents. Children are
refused `gh` by default: it reaches outside the worktree with the credentials of whoever
started the wave. Absent `gh` is a `skipped` outcome on the wave summary, never a failure,
and the summary says what to install.

**Unchanged PRs cost nothing to re-read (GRPH-3384).** The drain's REST reads send the last
ETag (`If-None-Match`), and a 304, which GitHub does not charge, is answered from the stored
body. A stored body is never used without asking. Each stored file carries the hash of what
it holds; a file that was cut short or edited does not match and is not read. A body that is
not the JSON that endpoint returns, or a listing with a row that is not a PR or a limit that
is not a number, is not sent conditionally: the read is full, and it does not raise. The
answers are kept under
`~/.graphban/github-reads` (`GRAPHBAN_HOME`), owner-only and at most 64 MB, so a restart and
the other drains of that repository on the host use them; they are keyed by GitHub identity
and repository, and hold no token. Deleting the directory costs one full read. When page 1 of
the closed or all-state PR listing changed and still reaches a PR already known, later pages
are not read; the open listing asks every page, conditionally. A merge asks for the PR again
right before merging. The cycle log gives `calls_charged` and `calls_free`.

`pulls/N` is free less often than the check and status reads (2 of 4 PRs in one sample). A
likely cause, not verified: its body embeds the whole repository object twice, which changes
with other activity in the repository. GitHub's ETags may also differ between tokens, so
expect one full read after an App token is replaced.

**The drain wants gh 2.97.0 or later.** It reads a red check's Actions log with
`gh api .../actions/jobs/<id>/logs --allow-escape-sequences`; from 2.97.0 gh refuses a log
carrying pytest colour without that flag (GHSA-3m3g-3wcr-px46). An older gh — Ubuntu packages
2.46 — does not know the flag and answers `unknown flag`, so the read is retried without it and
the escapes are stripped in Python; the CI-red note still names the failing tests (GRPH-2606).
`gbfleet doctor` prints a `gh version` line that FAILs below 2.97.0, naming both versions, so
the host owner upgrades rather than relying on the fallback.

Neither travels on argv. The key comes from the environment and the seats from a file,
because argv is world-readable.

A service drain whose PRD is closed, or that has had no open items for several cycles,
says so in `gban fleet service status` (`PRD closed; not restarting`, or `no open items
for N cycles; not restarting`) and unloads its unit so the machine supervisor does not
start it again. A PRD that still has blocked items keeps its schedule. A one-off
`until` reports the same reasons and does not unload anything. An idle cycle asks only
whether that PRD still has open items; it does not re-check merges it has already
recorded or rewrite a dependency hold whose text has not changed.

**Seat mode is still the normal way to run a fleet**: paste a prompt into a terminal and the
agent registers itself. The supervisor is the advanced path — it cuts a worktree per child and
reaps them when the wave ends, which is worth it once you are running several at once and not
before.

**A wave** is one round of work. Its name becomes the branch prefix, and ending it revokes
every seat and releases every lease that wave issued. Two waves exist so you can end one
without stopping the other.

## The matrix

| vendor | version seen | range | MCP config | prompt reaches the child by | seat inside the worktree? |
|---|---|---|---|---|---|
| `claude` | `2.1.233 (Claude Code)` | 2.0 – 3.0 | `--mcp-config <path>` | stdin | **no** — private temp file |
| `gbagent` | `gbagent 0.18.78rc30` | **exactly `0.18.78rc30`** — a pin, not a range | `--mcp-config <path>` | `--instruction-file <path>` | **no** — private temp file |
| `cursor-agent` | `2026.04.17-787b533` | 2026.1 – 2027.1 | none; reads `.cursor/mcp.json` from the project dir | stdin | **yes** — forced |
| `grok` | `grok 1.0.25 (f7e67d6988e2) [stable]` | 1.0 – 2.0 | project-scoped `<worktree>/.grok/config.toml` (**TOML**), needs `--trust`; from grok 1.0.116, and on every 2.x build, `--allow` for `Read`, `Edit`, `Grep`, `Bash` and `MCPTool(<server>__*)` | `--prompt-file <path>` | yes — `.grok/config.toml`, see below |
| `qwen-code` | `0.23.0` | 0.23 – 1.0 | `--mcp-config <path>` + `--allowed-mcp-server-names graphban`; the entry must be `httpUrl` | stdin | **no** — private temp file |
| `agy` | `1.3.5` | 1.3 – 2.0 | workspace `.agents/mcp_config.json`; entry must be `serverUrl` (not `url` / `httpUrl`) | stdin — do **not** pass `--print`, it swallows the next argv token as the prompt | **yes** — `.agents/mcp_config.json` |
| `dsh` | `0.2.0-rc.2` | 0.2 – 0.3 | `--patch <path>` Cordis YAML overlay (`@deepseek-ai/dsh-mcp-client`, `transport: streamable-http`, `url` + `headers`); `DSH_PERMISSION_MODE=danger-full-access` | stdin | **no** — private temp file |
| `opencode` | `opencode v2.7.0` | 2.6 – 3.0 | a private file named by `OPENCODE_CONFIG` (`mcp.servers.<name>`, `type: remote`, `headers`); see [`opencode`](#opencode--measured-on-270-2026-12-31-grph-3550) | stdin | **no** — private temp file |
| `codex` | `codex-cli 0.174.0` (`--version`; the `exec` banner says `OpenAI Codex v0.174.0`) | 0.174 – 1.0 | no file: `-c mcp_servers.<name>.url=...` and `-c mcp_servers.<name>.env_http_headers={ X-API-Key = "<VAR>" }`, the value in the child's environment; `--ignore-user-config --disable apps` | stdin — `codex exec ... -` (there is no `--prompt-file`) | **no** — a credential-free record in a private temp file; codex reads nothing from it |

Every row above was read off a binary that was actually run on macOS. `codex` was the last,
registered by GRPH-2324 once the binary was on the machine; see [`codex`](#codex--measured-on-01740-2026-12-08-grph-2324).
`gbagent` is the one first-party row — see below for why its version column looks different
from the rest.

This table is *support*: what each binary needs to run. Which harness and model a `spawn`
resolves to for a tier is a different table — the **preference matrix** in
`fleet/src/gbfleet/matrix.toml` (PRD-37 / PRD-41), one row per harness × model × lane × tier
with a status and the item that proved it. Evidence entries may name a `capability`; a row's
status for that capability is the newest such entry, else the row's status. Optional
`price_per_mtoken_in` / `_out` appear in the explanation as currency only when both sides of
a comparison carry them. Quality is the mean over the item's capabilities of the first layer
that clears the floor (project → org → platform → committed prior); cost is `cost_class`
refined by tokens-to-sign-off, or the profile's `budget_tokens` curve when a target is set.
Policy `caps` filter before any score, and a vendor that reports no tokens is dropped with
`tokens not reported`. The spawn reply, the log, `until`'s report and the launch post carry
the stage record (what each step dropped, and the winner's four axes with their sources).
`codex` was a `status = "unregistered"` row until its adapter was registered (GRPH-2324);
it is `unverified` now, with no model named. `gbfleet doctor` prints every row against this machine, per-capability status, layer labels,
the platform snapshot date beside the local grid (PRD-41 D12), and what each tier would
resolve to under the operator's profile. See `fleet/README.md`.

**This file is the default, not the whole answer (GRPH-1003).** A deployment can pin which
model a harness runs for a tier in the Fleet page's **Tier map**, and `gbfleet` reads those
overrides off `fleet_status` at wave start. An override can only pin a model this table
already names for that harness and tier — it decides *which* committed row a tier runs and
cannot add one — so a resolution is still explainable against the row that proved it. Reading
a wave's routing therefore means reading the override: the wheel version no longer determines
it, and two boxes on the same release can route differently by design. `gbfleet doctor`'s
`tier map` finding says which map the resolutions beside it were drawn under.

## The S cells (GRPH-P118, GRPH-2340)

Tier `s` sits above `frontier`: work reaches it by
escalation after a frontier attempt failed on the work (a reviewer bounce or a block),
or because the planner marked the item S-class. A lost lease or a gbfleet delivery
bounce keeps the tier that was asked; S retries are capped at 2 (GRPH-2786). A row may carry an `effort`, checked against the adapter at load the
same way a `--tier s=<adapter:model@effort>` cell is (GRPH-2338). The packaged S rows:

| harness | model | effort | status | order |
| --- | --- | --- | --- | --- |
| `claude` | `fable` | `high` | unverified | 1 |
| `grok` | `grok-4.7` | `high` | unverified | 2 |
| `codex` | `gpt-6.2-sol` | `high` | unverified | 3 |

None has been proved by a built item, so all say `unverified`. The codex row (GRPH-2341) is
Sol through ChatGPT's `codex` CLI; it was a frontier row with no model before. The bench benches them
like the cheap and frontier pairs (`gbfleet.bench.request.TIERS` includes `s`). The frontier
grok row names `grok-4.7` too, the model `grok models` now defaults to; it named `grok-4.5`
before. A machine with no S cell, neither a `--tier s=` cell nor a tier-`s` row it can run,
runs S delegations as frontier and says so.

## Naming a model (GRPH-483)

Every vendor takes one and spells it differently. The supervisor **carries** the value and
chooses nothing — PRD-22 §1 is explicit that it "does not choose models for subagents", and
it could not if it wanted to: a seat's role is fixed server-side at mint and opaque until
redeemed (D-j). The caller names the model exactly as it names the vendor.

Omit it and the argv is byte-identical to before this existed.

| vendor | flag | can the model be checked before spawning? |
| --- | --- | --- |
| `claude` | `--model <model>` — alias (`opus`, `sonnet`, `fable`) or full name | **no.** No listing flag exists, so a named model is passed through UNCHECKED and the vendor is what refuses it |
| `cursor-agent` | `--model <model>` | **sometimes.** `--list-models` works, but an account with no entitlements answers *"No models available for this account"* — a fact about the account, not the model, so that case passes through too |
| `grok` | `-m <MODEL>` (also `--model`) | **yes.** `grok models` enumerated `grok-4.6` (default) and `grok-4.5` on the machine this was written on |
| `gbagent` | `--model <model>` | **when an endpoint is configured.** `gbagent models` asks it what it serves; with no `GBAGENT_BASE_URL` there is nothing to ask and the model passes through |
| `qwen-code` | `-m <model>` | **no.** No listing flag, and worse than unchecked: `-m bogus-model-name` ran the configured default (`qwen3.7-plus`) with no warning anywhere (measured 2026-09-05 on 0.23.0). A free sign-in ignores `-m` entirely and records a fixed model (measured 2026-12-17: `-m qwen4-max` recorded `qwen3.7-plus` in `~/.qwen/usage/token-usage-*.jsonl`). Check with `gbfleet doctor --adapter qwen-code --model <m>`; that file's `model` field is what ran. An API-key provider honors `-m`. A named model for this vendor is a claim the binary will not enforce |
| `agy` | `--model <model>` | **yes.** `agy --output-format json models` enumerated `gemini-3.8-flash-high`, `gemini-3.8-flash-medium`, `gemini-3.8-flash-low`, `claude-sonnet-4-6`, `claude-opus-4-6-thinking`, `gpt-oss-120b-medium` on the machine this was written on; agy 1.5.25 lists only `gemini-4-hydrogen-{low,medium,high,xhigh}`, so the packaged rows name `gemini-4-hydrogen-high` (cheap) and `gemini-4-hydrogen-xhigh` (frontier) (GRPH-2295). A name the listing does not contain is refused at `resolve`, because the binary itself refuses it before a turn |
| `opencode` | `-m <provider/model>` | **yes.** `opencode models` lists every model of every provider configured on the machine, custom providers included. An empty list passes through |
| `codex` | `-m <model>` | **yes.** `codex debug models` prints the catalog as JSON and every `slug` in it counts, hidden ones included. An unknown `-m` gets through startup and then fails the turn (`model is not supported`, exit 1), so it is refused at `resolve` |
| `dsh` | no `--model` flag; the adapter writes `agent-default-model` into the `--patch` overlay (`provider: deepseek-account`, named model or `deepseek-flash`) | **no.** `--model` is `unknown option`; `dsh models` boots a profile named `models`. A named model is passed through UNCHECKED |

**Checked and unchecked must not read the same.** A validated model and one nobody could
verify are different states, and collapsing them would let `claude` look as guarded as
`grok`. Where the vendor can be asked, an unknown model refuses at `resolve()` — beside the
version check, and for the same reason: a model the vendor rejects produces a child that
starts, fails and never registers, which is indistinguishable from a broken adapter until
`await_registration` gives up, and blames the wrong component meanwhile.

**An empty listing is not a listing of zero valid models.** `known_models()` returns `None`
for "cannot be asked" and a non-empty set for "asked and answered". Treating an empty result
as an exhaustive list would refuse every spawn on an account that simply has no entitlements
yet — which is a working setup, broken by a check that was supposed to help.

## Which model, and what that was measured on (GRPH-557)

The section above says how to NAME a model. This one says what happened when two were
actually run, because the answer turned out to matter more than anything else in PRD-24.

**Measured 2026-08-20 on `ms-s1-ubt`, against real items in this repository, five runs:**

| runs | model | outcome |
| --- | --- | --- |
| 1–3 | `qwen3-coder:30b` | 93 minutes, **zero usable lines**, three distinct failures |
| 4 | `qwen3.6:35b-a3b-coding-mtp-det` | a correct 9-line fix with 90 lines of tests, signed off to `done` |
| 5 | `qwen3.6:35b-a3b-coding-mtp-det` | closed a real **authority hole** at effort 3 — and was refused `sign_off` for having no sabotage receipt, which is the gate working |

The walk's own conclusion, kept in its words: *"`qwen3-coder:30b` cannot build an item in this
repository, and a newer coding-specialised model of similar size can. Model choice is the
variable."*

**Read this as a measurement, not a recommendation.** It is one repository, two models, one
box, one day. `qwen3-coder:30b` is not a bad model in general; it could not do this work here.
A newer coding-specialised model of similar size could. What transfers is the shape — that the
gap between two same-sized local models was the difference between *nothing* and *signed off*
— not the specific names, which will age.

**It says nothing about the vendor adapters.** `claude`, `cursor-agent` and `grok` were not
measured here. PRD-24's own §4 non-goal stands — *"not a model router; which model suits which
role is PRD-11's question"* — and the walk's finding is that this non-goal is where the arc's
value rests. That is a reason to record what is known, not to invent what is not.

The three runs that failed were not wasted: the completion guard and the truncation guard both
came out of them, and those are the sort of thing you only find with a model bad enough to
need them. What was wrong was the conclusion first drawn from them — that the cheap tier was a
false economy — which came from one model and did not survive a second.

## Per-vendor tuning (GRPH-484)

Beyond the model, two vendors expose one knob each. These are **not** uniform and are not
pretended to be — an adapter declares what it has, and `resolve()` refuses anything else
**by name rather than ignoring it**. A silently dropped knob lets a caller believe it asked
for cheap reasoning and pay for expensive: the setting evaporates, the bill does not.

| vendor | knob | validated? |
| --- | --- | --- |
| `claude` | `--fallback-model <a,b>`; `--effort <low\|medium\|high\|xhigh\|max>` (GRPH-2338) | fallback: no — no listing flag exists to check a name against; effort: **yes**, checked before spawn |
| `grok` | `--reasoning-effort <effort>` (alias `--effort`) | no — see below |
| `cursor-agent` | none | n/a; either knob is refused |
| `gbagent` | `--turns <n>` and `--window <tokens>` | n/a — neither is a name to validate, and neither has a default anywhere |
| `qwen-code` | `--turns <n>` (spelled `--max-session-turns` on the binary) | n/a — a count, not a name |
| `agy` | `--effort <low\|medium\|high\|xhigh\|max>` | **yes** — `--help` enumerates the set, and `--effort bogus` names it in the error |
| `dsh` | none | n/a; either knob is refused |
| `opencode` | none | n/a; either knob is refused |
| `codex` | `-c model_reasoning_effort="<level>"` (a config value; `codex exec --help` has no effort flag) | **yes, against two lists** — see [`codex`](#codex--measured-on-01740-2026-12-08-grph-2324) |

**Both exist because a spawned child is unattended.** An overloaded model on an interactive
session is a wait; on a child it is a dead registration window — the process starts, cannot
get a model, never registers, and `await_registration` kills it, after which the supervisor
reports the *adapter* as broken. `--fallback-model` turns that into a slower child.

**`--reasoning-effort` accepts anything the CLI is concerned with.** Measured 2026-08-24
rather than assumed: `--help` says only *"Reasoning effort for reasoning models"* and
enumerates nothing, and `grok --reasoning-effort bogus-value models` is accepted without
complaint. So the accepted set is not discoverable from the binary, and declaring one here
would be exactly the fabrication the old `codex.py` placeholder refused to make. It passes through unchecked and
this table says so.

## `gbagent` — the first-party adapter (PRD-24 D8)

It sits in the registry on the same terms as the rest and gets no special handling in
`resolve()`. G4: deleting it must change nothing about how the fleet is arbitrated. Being
ours buys better flags, not authority.

**Its version is an exact pin rather than a range, and that is not tidiness.** The range
machinery exists because three vendors release on their own schedules and we find out
afterwards. `gbagent` ships in this same wheel as the supervisor, so the only mismatch that
can occur is a `gbagent` on `PATH` from a **different install** — and a range would accept
exactly that. The pin is read from `gbfleet.__version__` rather than written out, because a
literal would refuse the next release the moment somebody bumped one file and not the other.

*Releasing bumps this table.* `verified_against` is the version the suite actually resolved,
and for this row it is re-verified on every CI run rather than observed once on a laptop —
`test_adapters.py` runs the real binary. When the package version changes, the `0.18.29` above
changes with it, and a test says so rather than letting the matrix go quietly stale — which it
has now done for 0.2.0 and again for 0.3.0. **Bumping `fleet/pyproject.toml` is not one edit,
it is two**, and the second one is this table; the test is what stops the release shipping a
matrix that quotes a version nobody ran.

**The endpoint, and its key.** `GBAGENT_BASE_URL` names an OpenAI-compatible `chat/completions`
endpoint; `GBAGENT_API_KEY`, when set, is sent to it as a bearer. The key is environment only — the fleet's
rule is that nothing carrying a credential goes on argv, and the supervisor's child inherits the operator's
environment — so a cloud endpoint that wants a token (the Qwen and OpenAI-compatible hosts) is reachable
without a flag, and an unset key is a local Ollama, which is what every walk in the table above used.

**What it can reach besides the ledger (GRPH-997).** Every server stanza in the seat file other
than `graphban` is a build grant, and this child dials it: `cli.read_shared` hands the stanzas to
`gbagent.buildtools`, which fetches each server's own `tools/list` and advertises what came back
as `mcp__<server>__<tool>` — the spelling qwen and claude both use, so a model that has seen the
prefix in another harness types it correctly here. Before that, `read_seat` kept the credential
and dropped the rest of the file, so `--mcp-server context7` bought a qwen child a docs server and
bought this one nothing; gbagent is the one harness with no shell and no web, i.e. the one for
which a docs server and a browser are not things it can fake with `curl`. Three failure shapes are
all results rather than exits — a server that will not connect, one that answers and lists no
tools, and a call a server refuses — and each is still *named* to the model, so an unusable grant
reads as "granted, not callable, and here is why" instead of as "there is no docs server here".
Only HTTP(S) stanzas are dialed: a `command` stanza is a program to run, and this agent has no
shell. The grant never enters the worktree, because it rides in the same private temp file the
credential does, and `worktree.SEAT_FILES` still has no entry for it.

**Two knobs, neither of them a name to check.** `--turns` is the budget from D6 (one turn is
22–45s against a local model) and `--window` is the model's context size, of which compaction
takes 70% (D7). Neither has a default in `loop.run` and neither gets one here: assume the
window too large and a run dies of an overflow compaction could have prevented; assume it too
small and it compacts constantly and throws away the 262k that made a local model worth using.

**Exit codes mean something here, because they are ours to define.** `exit_meaning()` reads
them out of `gbagent.loop` so there is one definition rather than two that drift:

| code | meaning |
| --- | --- |
| `0` | finished — the normal end of a worker's life (D-c) |
| `75` | stuck: turn budget spent, evidence written, item released, worktree salvaged |
| `70` | the handoff note could not be written, so the item was **not** released |
| `78` | refused before starting — no `.gbagent.toml`, no endpoint, unreadable seat |
| `69` | the model endpoint could not be reached |
| other | crash |

The supervisor tells surrender from failure by reading that, rather than by parsing stderr.
Exiting `0` on a give-up was rejected in D6: `ps` and the supervisor's record would show a
clean finish for a run that achieved nothing.

### Which model can actually build something

`--model` takes any string and `gbagent models` lists what the endpoint serves. Neither says
which of them can *build an item*, and the PRD-24 S7 walk measured a difference large enough to
decide whether this adapter is worth running at all.

| model | runs | outcome |
| --- | --- | --- |
| `qwen3.6:35b-a3b-coding-mtp-det` | 2 | built GRPH-497 and GRPH-501, **both signed off**, ~12 min each |
| `qwen3-coder:30b` | 3 | 93 minutes, **zero usable lines** |

Same harness, same items, same budget, same afternoon. The three `qwen3-coder` runs failed three
different ways: a fabricated completion (moved an item to `review` with a `test` receipt having
changed nothing), an 850-line file replaced by a six-line placeholder, and a 55-minute run ended
by a single turn exceeding the request timeout.

**This is thin evidence and should be read as thin.** Two models, five runs, one repository.
`gpt-oss:20b` and `qwen3:30b-a3b` have never been tried against an item. `qwen3.6` was never
re-run, so the determinism its `-det` build claims is untested. What the table supports is "one
of these worked twice and one failed three times" — not a ranking, and not a prediction about a
model that is not on it.

**A coding-specialised build mattered more than parameter count.** 35B beat 30B, but they also
differ in training; nothing here separates those two variables, and the walk did not try.

**Nothing owns the routing question.** PRD-24 §4 declares model routing a non-goal and defers
"which model suits which role" to PRD-11 — and **as measured on 2026-08-26, PRD-11 was still
`draft` with no approved baseline**. So the variable the arc's value rests on was assigned to a
document that had not been approved. Worth knowing before anybody plans around it, and worth
re-checking rather than trusting: this is the one claim on the page that a ledger write can
falsify without touching the repository, so it is dated rather than stated flat.

**What is not wired yet.** `gbagent run` can orient itself — the seven graph reads of PRD-24 S6
are advertised from the server's own manifest — but it cannot CLAIM its own work: `claim_next`
is deliberately absent from `coord.WORKER_TOOLS`. It refuses at startup with exit 78 naming the
slice that owns the gap, rather than starting, doing nothing useful and exiting 0.

## `qwen-code` — measured on 0.23.0, 2026-09-05 (PRD-37 D13)

Every line here was read off `qwen` 0.23.0 by running it against the live server, because the
obvious shapes were wrong in ways the binary does not report.

- **Headless prompt is stdin.** `--help` says the positional prompt "is appended to input on
  stdin"; stdin alone runs one-shot and `-o json` ends with a `result` record. Nothing that
  carries the seat touches argv.
- **`--mcp-config <path>` works, but only spelled `httpUrl`.** The seat's vendor-neutral
  `{"type": "http", "url": …}` entry is accepted without a word and never connects — the init
  record says `disconnected`, zero tools. The same URL and headers as `{"httpUrl": …}` connected
  and listed 57 `mcp__graphban__*` tools. The adapter rewrites the seat into that shape.
- **`--allowed-mcp-server-names graphban` is required.** Without it the child also loads every
  server in the operator's `~/.qwen/settings.json` — another credential, another identity, in
  the child's tool list. `--bare` is not the fix: it also drops the model-provider config and
  the child dies at once (`No auth type is selected`, exit 1).
- **A wrong `-m` is not refused.** `-m bogus-model-name` ran `qwen3.7-plus`. So the matrix row
  ships with **no model** and stays `unverified` until a spawn walk signs an item off.
- **A free sign-in ignores `-m`.** Measured 2026-12-17: on a Qwen free sign-in (no API key),
  `-m qwen4-max`, the settings default `qwen3.8-max`, and a bogus name all recorded
  `qwen3.7-plus` in `~/.qwen/usage/token-usage-*.jsonl`, exit 0, no warning. The `-o json`
  init event can echo the name that was asked for while that file names what ran. An
  API-key provider honors `-m` (the same flag recorded `qwen4-max` on an OpenAI-compatible
  host). After a child exits, gbfleet stores the usage record's model on the attempt as
  `served_model`, beside the requested one, and a drain that sees them differ logs one
  `model_substituted` event per child and one notice for the run.
  Check a host before pointing a tier at it:

  ```
  gbfleet doctor --adapter qwen-code --model qwen4-max
  ```

  PASS only when the usage record written by that prompt names `qwen4-max`. Anything else
  FAILs and names the model that was served: a free sign-in serves a fixed model; configure
  an API-key provider. A prompt that leaves no readable record is UNKNOWN, not a pass.
- **A killed stream is not zero tokens.** `-o json` is one array written at exit. A child
  stopped by the wall clock (69 of 1567 real logs, measured) leaves that file empty or
  truncated, and the attempt stays NULL — never zero. Qwen's own ledger still has every
  call: `~/.qwen/projects/<sanitizeCwd>/chats/<sessionId>.jsonl` names the session (mtime
  during the attempt), and `~/.qwen/usage/token-usage-*.jsonl` sums `inputTokens` /
  `outputTokens` for that `sessionId` (`cachedTokens` is a subset of input, not added).
  Exactly one session in the window is stored with `token_source=ledger`, and the model
  from the latest row when the stream named none. Zero sessions record NULL with
  `ledger: no session`. More than one record NULL with `ledger: N sessions match`.
  A stream that already carries usage wins and is stored as `token_source=stream`.
  Fill attempts that were already stored as NULL, on this host, without guessing:

  ```
  gbfleet qwen-ledger --server https://cloud.agentldgr.dev --days 7
  ```

  It posts through the normal attempt path with `backfill: true`, so the fill merges
  the tokens and leaves `reported_at` as the original exit — a days-later fill must
  not pull last week's spend into a standing watcher's 24-hour window. It prints each
  row it filled and each it could not. `--attempts file.jsonl` reads that list instead
  of the server. `--home` points at a runtime directory other than `~/.qwen`.
- **Exit codes:** 0 normal; **55** `FatalBudgetExceededError` when `--max-wall-time` or
  `--max-tool-calls` is exceeded (the JSON tail names which); 1 when the run could not start.
- **Debug:** `-d` exists but writes to stderr with no file flag, so `--debug` gets nothing from
  this vendor and the support matrix says so.

**Spawn walk, 2026-09-05 (GRPH-731), on the deployed box:** `spawn(adapter="qwen-code",
turns=40)` onto a bound seat. The child registered in 12 s, claimed the item on registration,
appended a section to this file, committed and pushed `gb/p37walk3-1`, and moved the item to
review in 61 s — on the operator's configured default model, since `-m` is unenforced. The
matrix row is `verified` on that item. One gap it showed: the child registered with **no
`capabilities`**, so the ledger's measured cells attributed its outcome to `undeclared` rather
than to this vendor. Closed by GRPH-732: the instruction every spawned child reads now carries
`capabilities={vendor, model?, tier}` in the same sentence as the code, worktree and branch —
the supervisor knows what it launched and the child does not — and a declared vendor with no
model is counted as that vendor's default, which is the row `qwen-code` has.

**Windows install.** `qwen-code` on Windows uses the standalone PowerShell installer (`irm
... | iex`), not `brew` or a package manager. The adapter itself is platform-agnostic — the
same argv construction and seat rewriting runs on both hosts. What changes is the
operator's setup path: PATH refresh needs a new PowerShell window, credential file
protection uses `icacls` instead of `chmod`, and there is no service manager to hand the
drain to. See [Running a fleet on Windows](fleet-remote.md) for the full sequence. Nobody
has spawned a `qwen-code` child on Windows and signed off an item; the adapter's host
support is verified (GRPH-576) but the end-to-end walk on that platform has not been run.

## Which adapters report tokens (GRPH-2308)

A spend cap (`gbfleet until --budget`, a standing watcher's `--cap`) is refused for an adapter
that reports no token usage, because a cap that can never be reached only looks like protection.
An adapter reports tokens exactly when it has a `result_facts` reader — the list is derived from
the code, not declared beside it — and a reader is added only after a real record was measured.

A child that finishes with no token report is spend **unknown**, not zero. By default a standing
watcher warns once per attempt (a notice naming the attempt and item), counts it as 0 toward the
cap, reports the count of unknown-spend children in each pass as a log line (not a hook-firing
notice), and keeps starting work;
`--strict-spend` on `install`/`until --on` opts into blocking new starts while any attempt in the
window has no token report (GRPH-2713). The notice names how many there are and lists every
attempt id — the first few, and a count of the rest, when there are many (GRPH-2737). Clear them
in one call: `gbfleet service clear-spend --name <unit> <attempt> [<attempt> ...]`.
`gbfleet service clear-spend --name <unit> --list` prints the unreported attempts in the last 24
hours and clears nothing. The measured cap blocks at `--cap` either way. See [the standing
watcher](fleet-remote.md#a-standing-prd-watcher-starts-only-opted-in-prds).

A `prd-approved` watcher upgraded onto the shared drain record (`watch-prd-approved`) adopts
a PRD that an older watcher left on its own per-PRD record. That record is the one
`until --prd X --wave watch-prd-approved-X` created: a drain named X whose only PRD scope is
X, recognised because this watcher's state directory still has `X.pid`. On the next cycle the
watcher moves each opted-in PRD of that shape onto the shared record and logs the move. A
drain it did not create — a different name, a person's `until --prd`, another credential —
is left where it is. A PRD the watcher still cannot add raises a drain notice naming the PRD
and the drain that holds it, not only a log line (GRPH-2753).

| adapter | reports tokens | read from |
|---|---|---|
| `agy` | yes | `--output-format json` |
| `claude` | **yes** (GRPH-2308) | `--output-format json`: one line at exit |
| `dsh` | yes | its result record |
| `gbagent` | yes | its `{"gbagent": ...}` line |
| `grok` | **yes** (GRPH-2308, GRPH-2787) | `--output-format json`: one pretty-printed result object at exit, or, when the run failed, one line `{"type":"error",...}` that still carries the whole run's `usage` |
| `qwen-code` | yes (GRPH-982, GRPH-2715) | `-o json` stream; when that stream has no usage, the sum of `~/.qwen/usage` for the one session whose chat file was written during the attempt. A stream that has usage wins |
| `cursor-agent` | no | — |
| `opencode` | yes (GRPH-3550) | `--format json`: every `step_finish` carries `part.tokens`. `tokens_in` is `input` plus cache reads and writes (`input` excludes them) and `tokens_out` is `output` plus `reasoning`. No model is named in the stream |
| `codex` | **yes** (GRPH-2341) | `--json`: every `turn.completed` carries `usage`. `tokens_in` is `input_tokens` (`cached_input_tokens` is a subset of it) and `tokens_out` is `output_tokens` (`reasoning_output_tokens` is a subset of it), summed over the turns. No model is named in the stream |

Measured 2026-12-07. `claude 2.1.339`, `claude --print --output-format json --model sonnet`:

```json
{"type":"result","subtype":"success","num_turns":1,
 "usage":{"input_tokens":2,"cache_creation_input_tokens":35999,"cache_read_input_tokens":0,"output_tokens":4, ...},
 "modelUsage":{"claude-sonnet-5-5":{"inputTokens":2,"outputTokens":4,"canonicalModel":"claude-sonnet-5-5", ...}}, ...}
```

`grok 1.0.100`, `grok --prompt-file p.txt --output-format json`:

```json
{"type":"result","subtype":"success","num_turns":1,
 "usage":{"input_tokens":18660,"cache_read_input_tokens":6656,"cache_creation_input_tokens":0,
          "output_tokens":32,"total_tokens":25348, ...},
 "modelUsage":{"grok-4.7-build":{"inputTokens":18660,"outputTokens":32, ...}}, ...}
```

The full records are the test fixtures `fleet/tests/fixtures/{claude,grok}_result.json`.

- **`tokens_in` counts cached input too:** `input_tokens + cache_creation_input_tokens +
  cache_read_input_tokens`. Both vendors keep the three separate. Counting `input_tokens` alone
  would put claude's one-word answer at 2 input tokens when it actually sent 36,001. grok's
  own `total_tokens` equals this `tokens_in` plus output.
- **`model` is the model that answered**, meaning the `modelUsage` entry with the most
  output. Both CLIs report a short name under its full model name: `--model sonnet` comes
  back as `claude-sonnet-5-5`, and grok's default `grok-4.7` comes back as `grok-4.7-build`.
  These are not counted as a substitution: each adapter's `same_model` decides what counts as
  the same model. `opus` answered by `claude-sonnet-5-5` still is a substitution.
- **No record means `{}`, never zeros.** That covers a truncated record, empty stdout, and
  grok's record from a run whose prompt never reached the model (grok's headless guide says
  the spend fields are present only "when the prompt reached the model").
- Children now launch with `--output-format json`, so claude's session-limit message
  arrives as the record's `result` string. `account_limit` reads it from there and quotes it
  as the vendor wrote it. grok's `--output-format` flag was measured on 1.0.100 only; the
  table above still says `1.0.25` for every other grok fact.

### What a grok exit 1 means (GRPH-2787)

grok's headless exit 1 is the **CLI's** exit: authentication, network or runtime error, the
model API refusing a request, background work outliving the 600 s wait, or a hook that
stopped the prompt's turn. It is not a verdict on the build. A hook *load* error
(`Hooks loaded with 5 errors. See /hooks or grok inspect.` on stderr) leaves the exit code
alone: measured on 1.0.116, a scratch run printing that line exited 0, and grok's
`14-headless-mode.md` says the same. The 5 errors on this repo are `.cursor/hooks.json`
entries grok skips because `[features] cursor_hook_entries` is off (`grok inspect` lists them).

Measured across every grok 1.0.116 child log on the fleet box (2026-12-23), 25 runs ended
on a `{"type":"error",...}` object: 24 were `API error (status 403 Forbidden):
permission-denied: I'm sorry, I can't help with that request.` from xAI's API, and 1 was
`the wait for background work ran out after 600s`. All 25 carried `usage`, `num_turns` and
`modelUsage`, and none carried a session id (grok's headless guide: the error object comes
"without the session ID"). Some add `usage_is_incomplete: true`, which makes the counts a
floor.

So, for a grok child:

- **tokens and turns** come from the exit record: the result record, else the error object.
  A non-zero exit with either is never reported as tokens unreported.
- **the session id** comes from the result record's `session_id` (1.0.116 also prints
  `sessionId`). An error object has none, so that run's rework starts fresh.
- **`exit_meaning`** says whose the number was: `exited 1: grok CLI error: <message>` for an
  error object, and `exited 1: grok CLI exit after a complete success result record` when
  the run finished its turn and still exited non-zero.

Fixtures: `fleet/tests/fixtures/grok_1_0_116_result_exit1.json` (a real 1.0.116 result
record, prose trimmed) and `grok_1_0_116_error_exit1.json` (a real 1.0.116 error object).

A slot's log directory (`<workspace>/logs/<wave>-<slot>/`) is reused by the next child on
that slot. Before it starts, the previous `stdout.log`/`stderr.log` are moved to
`earlier/<exit time>.stdout.log` (the newest 5 pairs are kept), and the observe `child`
event names its `log_dir`. Before this, the trace that opened GRPH-2787 read a *later*
child's result record as if it were the `exited 1` child's (pid 44499). The record's `cwd`
is the `line-97-bounce` worktree: it was the bounce rework, pid 76193 (GRPH-A61718), which
exited 0 after moving GRPH-2778 back to review. For pid 44499 the supervisor's
`in_progress` read was correct, and its own stdout had already been overwritten.

## Versions do not share a scheme

Measured, not assumed. `claude` is semver, `cursor-agent` is **CalVer with a git hash**,
`grok` is semver behind a name. There is no single comparison that fits all three.

What does fit is the first run of dotted numbers, compared as a tuple of ints:
`2.1.233` → `(2, 1, 233)`, `2026.04.17-787b533` → `(2026, 4, 17)`. Both order correctly
*within their own scheme*, which is all a per-adapter range needs. A range is never
compared across vendors.

One exception, grok's unified channel (GRPH-2613). Its banner carries two versions —
`grok 2.0.21 (87734434fd21, public 1.0.112) [unified]` — a 2.x build number and the public
CLI version it ships. On a `[unified]` banner the adapter compares the **public** version
against the 1.0 – 2.0 range, because that is the CLI surface (`--trust`, `--prompt-file`,
the project seat) the range guards; the build number is named and not compared. `gbfleet
doctor --adapter grok` says so on its PASS line (`public 1.0.112 compared, build 2.0.21 not
compared`). A unified build whose public version is 2.0 or later is refused naming that
public version, and a plain `grok 2.x` banner without `[unified]` is still compared on its
first version and refused, as before. The unified channel has no 1.x artifacts, so a host
on it cannot pin back to a stable 1.x.

## Nothing carrying a credential goes on argv

argv is readable by every process on the machine. Declining to sandbox (PRD-22 D-k) is a
different thing from publishing a live seat to `ps`.

- The **API key** lives in the MCP config file, written 0600.
- The **enrolment code** lives in the instruction file, written 0600, and reaches the
  child on **stdin** (`claude`, `cursor-agent`) or by **path** (`grok --prompt-file`,
  `gbagent --instruction-file`).
- argv carries only paths and a generic pointer sentence that says "follow the
  instructions on standard input".

## Who sent an item back (`bounced_by`)

`get_item_details` and the full `search_items` row carry `bounced_by` on an item that has been
sent back (GRPH-3544): `{"kind": ..., "agent": ...}`.

| `kind` | `agent` | the return |
|---|---|---|
| `reviewer` | the reviewer's agent id | a `bounce` that judged the work |
| `program` | the supervisor's agent id | a `bounce` with `failure_class=delivery` (red CI, a conflict), or a failed merge of a `done` item |
| `program` | `null` | the server's own return: red CI, a branch behind the trunk, an undeclared file |

A drain credits a bounce to the reviewer named here rather than inferring it from who was seen
holding the review claim. Never read `bounce_reason` to tell the two kinds apart. The field
stays after the builder re-claims the item and is replaced by the next return; a green rerun
that returns a row to `review` removes it. It is absent for an item never sent back, or sent
back before the field existed, which means unknown.

## The work phase is derived, never reported (GRPH-522)

The roster answers "who is out there" and "what is stuck with them". It now also answers
"what are they DOING with it" — but the phase does **not** come from the adapter, and no
adapter is asked to send it.

That is the whole design constraint. We own `gbagent`'s loop and can make it report
anything; we own none of `claude`, `cursor-agent`, `grok` or `codex`. A reported phase would be
populated for one adapter out of five, and a blank
column reads as an idle agent — the failure would look like the fleet working.

So the server derives it in `holding_phase()` from signals every vendor already writes
through the ordinary MCP surface: the item's status, its `blocker`, its `pr`, its evidence
receipts, and `bounce_reason`. Adding an adapter requires nothing; the phase works for a
vendor child on the day it first registers.

| phase | derived from |
|---|---|
| `stale` | the AGENT is offline or quarantined |
| `blocked` | `blocker` set, or status `blocked` |
| `review` | status `review` |
| `integrating` | a `pr` is recorded — pushed, so CI and a second agent's sign-off are what is outstanding |
| `verifying` | a `test` or `sabotage` evidence receipt exists |
| `building` | status `in_progress` |
| `claimed` | held, but still `next`/`backlog` |
| `unknown` | nothing matched — an admission, and its basis says so |

`stale` is checked first and outranks everything. An agent that dies mid-item leaves an
item that says `in_progress` forever, so a phase derived from the item alone would render
a dead worker as busy, indefinitely. Phase is displayed on an AGENT row, which makes it a
claim about the agent — this is the repo's recurring defect class, where the absence reads
as clean.

Rework is reported as a separate `bounced` flag rather than a `fixing` rung, because
activity and rework are independent: folding them together forces an arbitrary precedence
against `verifying`, and the bounce would vanish from the row the moment the agent ran a
test. Every holding also carries `phase_basis`, the literal signal that produced the
phase, because an inference nobody can check is one they have to trust.

None of this widened the supervisor. Deriving it supervisor-side would have needed
`get_item_details`, and `ALLOWED_TOOLS` is pinned to `{fleet_status, propose_allocation}`
by exact equality — a display feature must not hand the supervisor a worker's authority.
The roster row carries more truth instead.

**What it still cannot tell you.** These are lifecycle positions, not activity. `building`
covers reading the codebase, editing, and thinking; a child compiling for ten minutes and
one stuck in a loop look identical. The only finer signal that exists is `gbagent`'s
per-turn trace (GRPH-506), which is unstructured, local to the spawn log, and first-party
only — which is exactly why it was not made the source.

## `grok`'s per-child seat: solved, and how it was wrong

This section used to say the seat was unresolved and that grok's MCP config was
user-level only. Both halves were wrong, and the way they were wrong is worth keeping.

`grok mcp add --help` names two scopes: `user (~/.grok/config.toml)` and `project
(./.grok/config.toml)`. The project scope is **per-directory**, and each child's
worktree is its own directory — so the seats never race, and the fleet model works for
this vendor. The adapter now writes `<worktree>/.grok/config.toml`.

Three things had to be measured rather than assumed (grok 1.0.5, Windows 11 and macOS):

**It is TOML, and the table is `mcp_servers`.** Not `mcpServers`. The previous adapter
wrote `.grok/mcp.json`, a filename that appears nowhere in grok's Config Sources, so the
seat was read by nobody. Letting `grok mcp add` write the file and reading it back is
the only reason this is a fact rather than a guess:

```toml
[mcp_servers.graphban]
url = "http://box:8080/api/mcp"
enabled = true

[mcp_servers.graphban.headers]
X-API-Key = "..."
```

There is no `type` or `transport` key — grok infers HTTP from the presence of `url`.
`seat._as_toml` therefore *refuses* a non-HTTP server rather than rendering one that
silently becomes HTTP, and refuses unknown fields rather than dropping them.

**A repo-local server is gated on folder trust.** In a fresh worktree:

```
✗ folder untrusted (repo-local (project-scoped) server not started for an untrusted folder)
```

The child gets no tools and no error. `grok inspect` makes it worse by listing the
server as loaded while `grok mcp doctor` reports it never started — so the obvious way
to check agrees with the broken state. The adapter passes `--trust`, which is absent
from `--help` but accepted, and which grok's own bundled docs name as the mechanism
(`~/.grok/docs/user-guide/10-hooks.md`: `/hooks-trust` "or launching with `--trust`",
recorded in `~/.grok/trusted_folders.toml`, "the same gate that governs repo-local
MCP/LSP servers"). Pre-seeding that store works too, but it is a shared file and
concurrent children would race on it — which is the mistake this section used to
describe, just moved. `--trust` is per-invocation and races nothing.

**Project scope beats user scope on a name collision.** This one is security-relevant.
The operator running the supervisor is exactly the person likely to have `graphban`
configured in their own `~/.grok/config.toml`. If user scope won, every child would
connect with the *operator's* credential and take the operator's role, and seat-based
roles would mean nothing while appearing to work. Measured: the project file wins.
`test_a_childs_seat_beats_an_operators_user_level_server_of_the_same_name` holds it.

One caveat that changes how failure looks: **a grok child whose MCP server fails to
connect still runs to completion and exits 0.** Measured with a deliberately invalid
key — it answered its prompt and left. A broken seat is not a crash, it is an expensive
silence, and `registration_latency` is what turns it back into a signal.

A last trap for whoever reads `grok mcp doctor` next: **its *Config sources* block is
not trustworthy and its per-server verdicts are.** Two ways it misleads on 1.0.25, both
measured:

- it never lists `.cursor/mcp.json` as a source at all, and credits servers loaded from
  it to `.mcp.json`;
- **the count beside a source is what survived the merge, not what the file contains.**
  A `.mcp.json` holding one server whose name a higher source also defines reads
  `.mcp.json  0 servers` — identical to an empty file, and identical to a file grok never
  opened. Three different facts, one reassuring number.

(One trap that *was* here is gone: 1.0.5 reported `0 servers` for a project
`.grok/config.toml` whose server it had plainly started. 1.0.25 lists that file by
absolute path with an honest count.)

The per-server `✓ server started` / `✗ folder untrusted` lines remain the reliable signal.

### What else is in a grok child, and why `GROK_HOME` no longer bounds it

**grok reads more than its own files, and more than the project's** (re-measured on
1.0.25 for GRPH-840). Five sources are merged, first winning a name collision — the order
grok's own `07-mcp-servers.md` now states as `config.toml > Claude > Cursor > .mcp.json`,
and which measurement confirms end to end:

| Rank | Source | Whose |
|---|---|---|
| 1 | `<worktree>/.grok/config.toml` | **the seat** |
| 2 | `~/.grok/config.toml` | operator — relocatable by `GROK_HOME` |
| 3 | `~/.claude.json` | operator's Claude Code config — **not** relocatable |
| 4 | `~/.cursor/mcp.json`, `<project>/.cursor/mcp.json` | operator + repo |
| 5 | `<project>/.mcp.json` | repo |

Two things follow, and they pull in opposite directions.

**The seat is safe.** It sits at rank 1 and beats every other source on the name
`graphban` — including the operator's own Claude Code config, which on a supervisor host
defines `graphban` by definition. Had that collision gone the other way, every child
would have connected with the *operator's* credential and taken the operator's role while
its seat sat unread. Measured, and held down by a test per rival it can be handed: one
for rank 2, one for rank 3, and one parameterised over both files of ranks 4 and 5. The
rank-3 test needs a real `graphban` in the operator's `~/.claude.json` to collide with and
*skips with that reason* where there is none — an operator without one proves nothing, and
a pass there would be a lie. The user half of rank 4, `~/.cursor/mcp.json`, is untested
for a blunter reason: exercising it means writing to the operator's home directory.

**The child's tool list is not.** Ranks 3 and 4 are the operator's home directory, and
`GROK_HOME` moves neither — it relocates grok's own directory and nothing else. The
documented off-switches (`[compat.claude] mcps = false`, `GROK_CLAUDE_MCPS_ENABLED=false`)
were measured on 1.0.25 and are **not honoured**; only moving `HOME` moves those files, and
only on POSIX — which is the non-portable isolation `GROK_HOME` was adopted to replace
(GRPH-588). So a grok child arrives holding whatever MCP servers its operator happens to
use, gbfleet cannot bound the set, and a child reporting tools nobody configured for it is
expected rather than alarming. It costs the child context and it is not a seat failure.

**And the repo is still in front of every child.** Ranks 4 and 5 mean a repository that
commits `.mcp.json` or `.cursor/mcp.json` — entirely reasonable, and this repo commits
`.cursor/agents/` today — hands those servers to every worker cut from it. That warning
has *not* shrunk: both filenames were re-measured on 1.0.25 and both still load. What it
cannot do is take the seat.

The control that proves any of this is real deserves its own note, because it is where
this drift was found. "The seat won" and "the rival never entered the race" look
identical from outside, so a test writes the rival with **no seat present** and asserts
the rival is what the child gets. On 1.0.25 that test went red — and the obvious reading,
the one its own failure message offered, was that grok had stopped loading committed
files. It had not. The rival was named `graphban`, the operator's `~/.claude.json` defines
`graphban` at rank 3, and the rival lost a collision that did not exist when the test was
written. The rival is now named `gbfleet-probe-rival`: **a control has to be able to lose
the race it is timing, and this one could lose it to the machine it was running on.**

## A sandboxed parent is every child's sandbox (GRPH-838)

A Grok session with `[sandbox] profile = "workspace"` applies Seatbelt to itself, and
Grok's own sandbox guide says child processes inherit it. `gbfleet mcp` is a child of that
session, so **every vendor it spawns runs inside the operator's sandbox** — writes only to
the working directory, `~/.grok/` and temp. Measured 2026-09-10 on grok 1.0.25 / macOS,
after one wave lost four children at exit 1 before any of them called `register_agent`:

| child | what stderr said | the cause | fixable with the sandbox kept on? |
|---|---|---|---|
| `qwen-code` | `EPERM ... chmod ~/.qwen/extension-store/staging` | writes its own home at startup | yes — grant `~/.qwen` |
| `cursor-agent` | `EPERM ... mkdir ~/.cursor/projects/<slug>` | keys project state under its own home | yes — grant `~/.cursor` |
| `grok` | `sandbox initialization failed: Operation not permitted` | the child read the user config's profile and applied Seatbelt inside Seatbelt | yes — the adapter now launches the child `--sandbox off` when the supervisor is itself sandboxed; the flag beats the config and the child still runs inside the parent's |
| `claude` | `Not logged in · Please run /login` | the claude.ai login lives in the Keychain, which is unreachable from inside | **no** — `security find-generic-password -s "Claude Code-credentials"` exits 44 inside and 0 outside, and a custom profile granting `~/Library/Keychains` changes nothing |

The Grok session's own diagnosis called the claude death "not sandbox, would fail with
sandbox off too". The machine was logged in; only the sandbox hid it. Read a child's
"not logged in" as a sandbox symptom first.

**Keeping the sandbox on.** Grok custom profiles take literal absolute paths (no `~`).
This one measured green for qwen-code and cursor-agent startup, in `~/.grok/sandbox.toml`
or the project's `.grok/sandbox.toml`, then `grok --sandbox fleet`:

```toml
[profiles.fleet]
extends = "workspace"
read_write = ["/Users/<you>/.qwen", "/Users/<you>/.cursor"]
```

A claude child under any Grok sandbox needs a token in its environment
(`CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY`) or a parent with its sandbox off.

**How the fleet tells you.** `hostos.sandboxed()` asks the kernel (`sandbox_check` from
libsystem_sandbox: 1 under `grok --sandbox workspace`, 0 from a plain shell; `None` on
platforms with no query, which the doctor prints as UNKNOWN, not PASS). `gbfleet doctor
--adapter <vendor>` reports `kernel sandbox` with the verdict for that vendor, and `gban
setup` names a non-`off` Grok profile when it writes Grok's config. What the fleet still
does not do: a child that never registers posts no attempt record (PRD-38 D3, by design),
so the ledger shows one agent fewer — the spawn reply's stderr tail is where the cause is.

## Warm rework: resuming the builder's session (GRPH-2447)

When an item is bounced, or reopened on red CI, the drain resumes the builder's own adapter
session with the bounce reason as its next turn, instead of starting a cold child. The session
id and the time of its last turn are on the item's attempt record in the ledger (GRPH-2449),
so a drain restarted between the bounce and the rework resumes the same session.

| Adapter | Session id read from | Resume launch | Measured |
| --- | --- | --- | --- |
| `claude` | `session_id` of the `--output-format json` result record | `--resume <id>` before the prompt | 2.1.340: found from another directory, tools run in the new worktree, same id reported back |
| `codex` | `thread_id` of the `--json` stream's `thread.started` event | `codex exec --cd <worktree> resume ... <id> -` | 0.174.0: `resume` has no `--cd` and runs where the thread was started unless `exec --cd` moves it |
| `grok` | `session_id` (or `sessionId`) of the `--output-format json` result record; a failed run's error object has none | `--resume <id>` after `--trust`, `--cwd` set to the new worktree, `--prompt-file` unchanged (GRPH-2787) | 1.0.116: found from another directory (`Session "<id>" found locally (originally in <dir>)`), same id reported back; an id grok does not hold exits 1 with `No saved copy of session <id> was found remotely`. Not measured on 2.0.x |
| every other adapter | none | none | a rework starts a fresh child |

A rework starts a **fresh** child, with the notes of every earlier attempt appended to its
instruction, when any of these holds. The drain logs which one as `warm_fresh`.

| Fresh when | Why |
| --- | --- |
| the item was not sent back (no `bounce_reason`) | only a bounce or a red-CI reopen resumes |
| the item's latest attempt recorded no session | nothing to resume; every item in flight when this shipped |
| the adapter has no resume, or the session was recorded by another adapter | a session one CLI kept is not another's to continue |
| the session belongs to another host | an adapter keeps its sessions on the machine that ran them. The exit post records that machine's saved host id beside the session (`session_host`, GRPH-3101), and a drain with another id does not try the resume |
| the session is not on this host | asked only when no host was recorded (a session from an older `gbfleet`). `claude` looks for `projects/*/<id>.jsonl`, `codex` for `sessions/*/*/*/rollout-*-<id>.*`, `grok` for `sessions/*/<id>`, each under its own home (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `GROK_HOME`). A store that cannot be read is "cannot tell", and the resume is tried |
| the session's last turn is older than the window | default 2 hours; `GBFLEET_RESUME_WINDOW` (seconds) overrides it, and a non-positive or unparseable value is ignored |
| the item was already resumed 2 times | counted per item from its attempt records, so a drain restart does not reset it |
| the adapter reported its context full | the adapter's own signal, read by its module (the table below); the drain computes no token heuristic, and an adapter with no such signal relies on the cap of 2 |
| the ledger reported no last-turn time or no resume count | a resume on a guess is worse than a cold start |
| the resumed child exited, or was stopped at its window, without registering | read as one of two things, named as `outcome` on `warm_resume_failed`: `context_full` when what the child printed is the adapter's exact signature below, and `session_gone` for every other failure, an unknown or changed error included. Either way a fresh child is started on the same seat, and the failed resume is not counted against the adapter |

Each resume-capable adapter module names the exact signature it treats as "context full" as
its `CONTEXT_FULL` (GRPH-2450), pinned by `fleet/tests/test_warm_rework_signature.py` against
what the CLI printed. It is read at a child's exit, where it is posted as `context_full` on
the attempt record, and off a resume that started no child.

| Adapter | "Context full" is | Measured |
| --- | --- | --- |
| `claude` | the exit record's `terminal_reason` is `prompt_too_long` | 2.1.340: exit 1, the record alone on stdout, no model call. A first turn over the window and a `--resume` of that session both report it; `result` starts `Prompt is too long`. The field is matched, not the words, which a child's own last message can carry |
| `codex` | an `error` or `turn.failed` event of the `--json` stream whose message starts `Codex ran out of room in the model's context window.` | 0.174.0: exit 1, both events on stdout. The same sentence inside an `item.completed` is a command's output or the model's message and is not matched. A turn over codex's own 1,048,576-character cap is a different error (`Input exceeds the maximum length`) and is not matched |
| `grok` | nothing (GRPH-2787) | no grok log shows a full window; its exit-1 errors are the API's 403 refusal and the background-wait timeout. The resume cap is its only limit |
| every other adapter | nothing | no resume, so no signal is read |

A signal that is misread costs only the warm context: both outcomes start a fresh child with
the notes of every earlier attempt. The claude CLI lists two more terminal reasons that read
like a context limit (`blocking_limit`, `rapid_refill_breaker`); neither was observed, so
neither is matched, and a session that ended on one is limited by the cap of 2.

The resume turn names a merge conflict first and the bounce second. The drain never
force-merges: when merging the base into the item's branch conflicts, the session is resumed
anyway and told which files conflict. The resumed child is a new process on a new seat, so
the turn ends with the usual registration instruction. A fresh child never writes to the
abandoned session.

Before the resume, the drain merges the base into the item's branch, and the turn lists the
files the base changed since the session's last turn (GRPH-2448). The list is paths only,
never diffs or contents, and comes after the bounce. "Since the last turn" is measured from
the base as the session's tree held it then: the merge base of the base and the branch's
newest first-parent commit made at or before the last turn. A merge the drain made later,
such as the one before proposing, does not count as seen. The turn gives one of three
answers and `warm_resume` carries the count as `changed`:

| Answer | The turn says | `changed` |
| --- | --- | --- |
| the base changed files | the paths, up to 200, then how many more and the `git diff --name-only` that lists them | the count |
| the base changed nothing | that it changed no files since the last turn | `0` |
| git could not say (no last-turn time, an unreadable ref) | that the list could not be worked out, so any file may be stale | `null` |

When the merge conflicted, the same list is given and said to be not in the tree yet. A
worktree the drain merged no base into (a first cut, a salvage resume) gets no list.

## The registration window (GRPH-1400)

A child has a bounded time to call `register_agent` before the supervisor presumes it broken
and kills it. The child event then records `exit_code: -9` and `stopped_because:
never_registered`, the item's attempt reads `expired`, and the child's logs are usually
empty because it was killed before it printed anything. That signature means "too slow to
register", not "crashed".

| Window | Source |
| --- | --- |
| `--registration-window SECONDS` on `until`, `up` or `mcp` | wins over everything |
| `GBFLEET_REGISTRATION_WINDOW` | used when the flag is absent; a non-positive or unparseable value is ignored |
| the adapter's own window | `claude` 240s |
| `REGISTRATION_WINDOW` | 90s, every other adapter |

Why `claude` gets more, measured on a loaded machine on 2026-11-07: a healthy child took
**67s** from process start to `register_agent`.

- ~15s of CLI startup. The operator's global skill listing (35k characters on that machine)
  rides into every child; `--strict-mcp-config` confines MCP servers, not skills or hooks.
- A 26s first model response.
- A `ToolSearch` round trip, because Claude Code defers MCP tools by default.

With several drains and the memory gate engaged, the slow tail crossed 90s and healthy
children were killed with empty logs. The `claude` launch now sets `ENABLE_TOOL_SEARCH=false`,
which removes the deferral: the seat's `graphban` and `context7` tools are in the first
request, and the `deferred_tools_delta` attachment disappears from the child's transcript.

### Skill listing trim (GRPH-1402)

Every claude child's first request carried the operator's whole skill listing (~156
skills, 35k characters). The launch now passes `--setting-sources project,local`: the
repository's own `.claude/skills/` (`graphban-work`, `graphban-review`, ...) stay, the
operator's user-level and plugin skills go. Not `--disable-slash-commands` (drops the
repo's skills too) and not `--bare` (drops OAuth subscription auth); auth is unaffected.

Measured 2026-11-07 on Claude Code 2.1.233, macOS, subscription (OAuth) login, from this
repository's worktree. **Time-to-register** is from process start to the moment the child's
`register_agent` call reaches the MCP server. The child was launched with the adapter's own
argv shape (`--print --strict-mcp-config --mcp-config <seat> --dangerously-skip-permissions
POINTER`, instruction on stdin, `ENABLE_TOOL_SEARCH=false`). Its `graphban` server was a
local stub that logs the call time, so no ledger agent was created. Five runs per variant,
interleaved before/after:

| Variant | Time-to-register (s), 5 runs | Median |
|---|---|---|
| before (all setting sources) | 3.2, 4.6, 3.3, 10.8, 4.7 | 4.6 |
| after (`--setting-sources project,local`) | 5.0, 2.2, 4.3, 4.1, 4.3 | 4.3 |

The registration time barely changes. The spread between runs (2-11s) is larger than the
difference between the variants, so the trim is not a startup fix. Registration-window
failures come from model latency under load (GRPH-1400), which this does not touch. What
the trim does change is context size. The first request of a trivial `--print` run was
44,721 input tokens before and 36,219 after: about 8.5k tokens less, carried on every
request of every child's session.

## Before the first run: `gbfleet doctor`

Every trap in this document is one an operator meets on their first run, and several are
silent or blamed on the wrong component. `gbfleet doctor` asks them all before a child
exists:

```
gbfleet doctor --repo . --adapter grok --server http://box:8080
```

```
  [PASS   ] host platform — Windows (nt)
  [PASS   ] python version — 3.12.10
  [PASS   ] credential files can be kept private
  [PASS   ] repository — C:\Users\Alex\gbsrc
  [FAIL   ] repository does not commit a seat path — commits ['.grok/config.toml']
            the supervisor must write a child's seat there and would truncate your
            file; use user-scope config instead (grok mcp add --scope user)
  [PASS   ] supervisor lock is free
  [PASS   ] adapter grok — grok 1.0.5 [stable]
  [PASS   ] adapter grok supports --debug
  [UNKNOWN] server reachable — no --server given

  9 ok, 1 failed, 2 unknown
  unknown is not ok: these were not checked, not checked and found fine
```

**Three outcomes, not two.** `UNKNOWN` is a check that could not be made, and it is
neither counted as success nor left out of the summary. Two outcomes would force every
unanswerable question into one of the answers — which is the defect this repository
keeps finding, and it found another one here: the preflight's first run reported
`[UNKNOWN] supervisor lock is free — Permission denied` and turned up a live regression
that had made the supervisor unable to take its own lock (GRPH-600). A two-outcome
version would have printed `FAIL` or, worse, `PASS`.

Only `FAIL` sets a non-zero exit. Refusing to start because a check could not be *made*
would ground the fleet on a slow network, so unknowns are printed loudly and the
operator decides.

## Restarting a drain service (GRPH-2592)

`launchctl kickstart -k` on a drain whose launchd state is `spawn scheduled` hangs
until `ThrottleInterval` elapses. That interval is the drain's poll (`--every`, five
minutes by default). There is no `until` process while launchd waits, and the command
prints nothing, so it looks stuck. Do not use `kickstart -k` on a service in
`spawn scheduled`.

`gbfleet service restart <name>` boots the job out and bootstraps the unit already on
disk, which drops that wait, and returns within a few seconds. It prints that the
drain is running, or that it is still `spawn scheduled` and the next start time (now
plus the unit's `ThrottleInterval`, which is the wait `kickstart -k` would have
blocked on). A `launchctl print` that does not say which is reported as unknown, not
as running.

A drain with children running stops them before it exits, and launchd refuses to load the
unit again until it has. The restart waits for that, up to 90 seconds. If launchd still
does not have the job then, the command prints `installed but NOT loaded`, exits 1, and
names `gbfleet service install --name <name>`, which loads the unit already on disk. Run
it: nothing else will start that drain (GRPH-2790).

## After the drain: `gbfleet teardown` (GRPH-1296)

When a PRD drain is finished, `gbfleet teardown --name <service> [--prd <id>] [--dry-run]
[--keep-clone]` removes it: the service unit and its key file, the wave's seats on the
server, every worktree the clone has registered, `<clone>-gbfleet/`, and the clone. The clone,
server, PRD and wave are read back out of the installed unit, so the service must still be
installed when you run it.

It refuses, names each cause, and deletes nothing while any of these is true:

- the PRD still has a `next`, `backlog`, `in_progress` or `review` item (`blocked` items are
  printed but do not block);
- a PR from one of the clone's branches is still open (`gh pr list`);
- the service is mid-run, or its state cannot be read;
- a local branch has a commit that no remote-tracking ref reaches;
- the clone, or any registered worktree **inside or outside** `<clone>-gbfleet/`, has
  modified or untracked files. `.gbfleet/servers` and `uv.lock` drift are allowed; nothing
  else is;
- a process has its cwd or an open file under the clone, or the repository lock is held.
  On Windows (no `/proc`, no `lsof`) the check renames the clone to a sibling and back: a
  directory a process holds cannot be renamed, so the refusal says the clone is in use but
  cannot name the process.

If teardown cannot answer one of these (no `gh`, the server is down, no process table), that
is a refusal too. There is no `--force`: push or discard, then run it again. `--dry-run`
prints the same plan and refusals and changes nothing.

Remotes are fetched without `--prune` before the check, so a squash-merged branch whose remote
branch was deleted still counts as pushed. Seats are retired through every planner agent the
drain registered from this clone on the same credential, because `retire_wave` reaches only
the seats its caller minted and a drain registers a new planner every cycle.

After the seats, the key `gbfleet drain create` minted for this drain (the id recorded in
`<name>.key-id`) is revoked through your `gban login` session, before its key file is deleted.
A borrowed key (`--credential`), or one with no `.key-id` record, is never revoked. If the
revoke fails, the rest of the teardown still runs, but the key file is kept, the output names
the key id as still live, and the exit code is 1: revoke it in Settings > API keys. If a worktree
cannot be reaped, the clone and workspace are left in place and the exit code is 1.

`gban fleet until --teardown-on-done` is not offered. A drain cannot tear itself down while it
runs: it holds the repository lock, and the service is mid-run.

## Debug output: what each vendor can be asked for

`gbfleet up --debug` asks each child's CLI to write a debug log beside its stdout, and
emits a per-poll reading of what every child is producing. Measured from each `--help`,
not assumed, and the answers differ enough that the gaps matter more than the coverage:

| adapter | debug flag | what `--debug` gets you |
|---|---|---|
| `grok` | `--debug`, `--debug-file <FILE>` | vendor debug log + output sampling |
| `claude` | `--debug-file <path>` (its help says this implicitly enables debug mode) | vendor debug log + output sampling |
| `cursor-agent` | **none** | output sampling only |
| `gbagent` | **none** | output sampling only |
| `dsh` | **none** | output sampling only |
| `opencode` | **none** used | output sampling only |
| `codex` | **none** in `codex exec --help` | output sampling only |

`cursor-agent` has `--output-format stream-json` and `--stream-partial-output`, which
give structured progress rather than a debug log. That is a different feature reached a
different way, and quietly substituting it **as debug** would be the fabrication
the old `codex.py` placeholder refused to make. Launch does pass `--output-format stream-json` for
touchpoint capture (GRPH-215): write-tool paths are parsed in
`adapters/cursor_stream.py` and unioned onto the git-diff measurement. That is not a
debug log, and the debug gap above stays announced. `gbagent` is ours and has no flag either; it already has a per-turn trace
(GRPH-506) and simply no way to be told where to put it, so fixing that is real work
rather than a declaration.

**The gaps are announced, not left to be inferred.** A wave run with `--debug` prints
`NO DEBUG cursor-agent: no debug flag; output sampling only` and logs a
`debug_unavailable` event. An operator who asked for debug, saw a quiet log for a Cursor
child and concluded the child was fine would have been misled by the tool.

The flags are placed by each adapter rather than appended by the caller, because
`claude` and `cursor-agent` both end their argv with a positional prompt pointer and a
flag after it is read as prompt text.

## Two silences, and why both are printed

The supervisor reports a child as quiet from two independent kinds of evidence, and the
summary labels which:

- `QUIET <child>: wrote nothing for 900s (local)` — this machine watched the child's own
  log files stop growing. Needs no network and no cooperation from the vendor, which is
  what makes it the useful one under D-i.
- `QUIET <agent>: no heartbeat for 1200s (server)` — the roster stopped seeing it. A
  partition produces this without the first.

Neither stops anything. Silence is weak evidence: a child inside one long tool call is
legitimately silent — `gbagent`'s `run_tests` timeout alone is 1800s — and file writes
are buffered, so output arrives in bursts with real gaps between them. `--quiet-after`
sets when it is *reported* (default 300s), and `Limits.disowned_after` remains the only
thing that stops a child on silence, at 1800s and for the server-side signal only.

## `opencode` — measured on 2.7.0, 2026-12-31 (GRPH-3550)

OpenCode runs any provider the operator configured, so `--adapter opencode:openscale/deepseek/deepseek-v4.1-flash`
names the provider and the model. Providers are read from `~/.config/opencode` and from
`OPENCODE_CONFIG_CONTENT`. A drain run by `gban fleet service` does not have a variable that
was exported in one terminal, so a provider it needs belongs in the config file, with the
key as `{env:NAME}` or stored by `opencode auth login`.

**The company an OpenCode child is recorded under comes from the model name** (GRPH-3689), not
from the harness, so review diversity and measured results compare who made the model:

| model | company |
|---|---|
| `openscale/deepseek/<model>` (three parts) | the middle part, `deepseek` |
| `xai/<model>`, `openai/<model>` | the provider |
| `opencode/deepseek-<model>` (a reseller: `opencode`, `opencode-go`, `openscale`, `openrouter`, `github-copilot`) | the known model family, `deepseek` |
| anything else | the provider's own name |

With no model named the company is unknown and `opencode` is recorded. Older attempts are not
rewritten.

There is no MCP allowlist flag. The adapter turns the operator's global servers off by name in
the seat file, ignores the project's config (its `AGENTS.md` is still read), and removes `mcp` from `OPENCODE_CONFIG_CONTENT`,
which outranks the seat file. Settings an administrator manages outrank all of these and are
not changed. If `opencode debug config` cannot be read, the spawn is refused.

Providers a child keeps come from three places: the global config, `OPENCODE_CONFIG_CONTENT`,
and the `provider` block of the file the operator's own `OPENCODE_CONFIG` names. The child's
`OPENCODE_CONFIG` is the seat file, so the last one is copied into it; a file that cannot be read
as a JSON object refuses the spawn and the message names `OPENCODE_CONFIG`. Other keys in that
file are not kept. The model check (`opencode models`) runs with the same MCP servers off, so it
starts none of the operator's servers, and lists the same providers the child will have.

The binary can update itself between spawns. The version is checked at each one.

**A turn is the whole run** (GRPH-3721). `opencode run` ends when the model ends its turn, so the
adapter appends a clause to the instruction on stdin: background work must be waited for in the
same turn, and the ticket moved to review before stopping. A child that leaves a background suite
running and ends its turn is gone, with its item still in progress.

**Web search is off** (GRPH-3721): `"websearch": false` is written in the seat config, and forced
in `OPENCODE_CONFIG_CONTENT` because that ranks above the seat file and an operator's `true` there
would otherwise turn it back on. Headless OpenCode asks a question it cannot answer before
searching and exits 1 with a cancelled request; `webfetch` is left on for reading documentation
(on 2.7.0 that is `fetch()` inside Code Mode, gated by the `webfetch` permission, which the adapter
does not touch; measured against a local stub provider: `websearch` absent with `false`, present by
default, Code Mode's `execute` tool still offered).

**A cancelled request for input is named as such** (GRPH-3721). When an exit 1's only error event
is `Cancelled a request for input this run cannot answer: <thing>`, the reported meaning names
`<thing>` instead of "could not run"; any other exit 1 keeps that meaning and appends the last
error event as before.

**One data directory per child** (GRPH-3801). OpenCode keeps its session database in
`$XDG_DATA_HOME/opencode/opencode.db`, shared by every process on the machine. Each child the
fleet launches gets its own private `XDG_DATA_HOME` directory (marked on the `Launch` as
`data_dir`), with the operator's `auth.json` linked into it and the operator's config directory
and `OPENCODE_CONFIG_CONTENT` left alone, so sign-in and provider settings still work. The
directory is removed when the child's worktree is reaped, never while the child is running. A
child that exits 1 with the recorded SQLite lock error event (`Failed to execute statement`, or
a message naming the lock) is reported as `OpenCode's database was locked`; it is not counted as
a failed attempt, and the ticket is offered again with any salvaged branch named.

## `codex` — measured on 0.174.0, 2026-12-08 (GRPH-2324)

Until GRPH-2324 this section was "one thing that is not solved". `codex` was declared and
refused by name because nobody had the binary, and a fabricated adapter fails as a child that
never registers. The binary is now installed, and every
fact below was read from it. The MCP facts were checked live with `codex exec` against a stub
MCP server on `127.0.0.1` that logged each request's headers and method.

| question | answer on 0.174.0 |
|---|---|
| version string `resolve` parses | `codex --version` → `codex-cli 0.174.0`. The `exec` banner says `OpenAI Codex v0.174.0`; that is not what `resolve` runs |
| headless entry | `codex exec`. `--json` prints one event per line |
| prompt | stdin. argv ends in `-` ("if not provided as an argument (or if `-` is used), instructions are read from stdin"). There is no `--prompt-file`, and the enrolment code never touches argv |
| approvals | `--dangerously-bypass-approvals-and-sandbox` and `-c approval_policy="never"` (GRPH-2341). Without them `exec` turns down every approval request. It also drops codex's own sandbox, whose `workspace-write` mode would block writes to the worktree's `.git`, which lives outside the worktree |
| worktree | `--cd <worktree>` |
| MCP shape | `-c mcp_servers.graphban.url="<server>/api/mcp"` plus `-c mcp_servers.graphban.env_http_headers={ X-API-Key = "GBFLEET_CODEX_HDR_<n>_0" }`, with the key in that variable in the child's environment. The stub received `X-API-Key` on `initialize`, `notifications/initialized` and `tools/list`, and the model listed the stub's tool as `mcp__graphban__<tool>`. `bearer_token_env_var` works too (measured: `Authorization: Bearer <value>`). The adapter uses the header every other vendor sends |
| shared servers (GRPH-816) | http: `url` plus `env_http_headers`. stdio: `command`, `args`, and `env_vars = [...]` naming variables codex passes through from its own environment (measured: the stdio server saw the value). No header value or stdio `env` value goes on argv. A key with no `-c` spelling, or a server name that would need quoting in a dotted path, is refused |
| seat inside the worktree? | **No.** Codex reads its seat from argv and the environment. The supervisor still writes `Launch.config` to a private temp file outside the worktree, holding the servers' URLs, commands and the NAMES of the variables, but no credential |
| operator's `~/.codex/config.toml` | **Unchanged.** Its SHA-1 was the same before and after each live run. `--trust` is never passed: `--help` says it saves trust "for this project and future chats" and "persists even with `--ephemeral`", in the operator's config. A per-child `CODEX_HOME` was ruled out because `auth.json` lives there too |
| what else is in the child | `--ignore-user-config --disable apps`. Measured: by default the child also loads the operator's servers and the ChatGPT account's `codex_apps` connectors, whose tools include site deploys and setting environment variables on a hosted site. With `--ignore-user-config` alone it loads graphban and `codex_apps`. With both flags it loads graphban only. Auth still works: `--help` says it "still uses `CODEX_HOME`", and the run answered. The catch: the operator's model and provider settings are not read either, so name a model with `-m` |
| session history | **Kept** (GRPH-2447): `--ephemeral` is not passed, because a bounced item's rework resumes the builder's own thread with `codex exec resume`. A child's sessions are listed in the operator's `~/.codex/sessions` beside their own |
| a failed MCP server | **does not fail the run.** Against a stub that answered 500, codex logged `MCP server unavailable server_name="graphban"` on stderr, answered the prompt and exited 0. `registration_latency` catches it, as it does for grok |
| model | `-m <slug>`, checked against `codex debug models` |
| effort (GRPH-2341) | `-c model_reasoning_effort="<level>"`. `codex debug models` lists each model's `supported_reasoning_levels` and `default_reasoning_level`; the API's own 400 (`invalid_enum_value`) lists `none, minimal, low, medium, high, xhigh, max`. An effort runs only when it is in **both**, so `ultra` (in the catalog for gpt-6.2-sol, not in the API list) is refused until a run proves it. A cell that names no effort runs at the catalog default, checked the same way; the launch then passes no effort and codex uses that default |
| catalog check (GRPH-2341) | read fresh, never cached: at drain startup (`matrix.check_cells` resolves every `--tier` codex cell) and at every spawn (`resolve` → `Codex.check_catalog`). A cell naming a model or an effort is refused before spawn when its model is not listed, its effort is not in both lists, or the catalog read fails, times out (20 s) or cannot be parsed. No retry and no fallback guess. A named effort the catalog has since dropped is refused, never run at the default |
| account limit (GRPH-2341) | `You've hit your usage limit...` (every variant in the 0.174.0 binary begins so), found in a `--json` `error`/`turn.failed` event or as a plain line on either stream, and quoted back with its reset or upgrade clause. Reported like every other adapter's limit: a vendor refusal before the child registers |
| tokens | read from `turn.completed`; see [Which adapters report tokens](#which-adapters-report-tokens-grph-2308) |
| debug log | no flag in `codex exec --help` |

The matrix row is `gpt-6.2-sol` at `high` on tier `s`, `unverified` (GRPH-2341). A headless
`codex exec --json -m gpt-6.2-sol -c model_reasoning_effort="high" -c approval_policy="never"`
run on a ChatGPT account wrote a file, exited 0 in 7 s and ended with `turn.completed` carrying
`usage`, but no codex child has built an item in a wave, so nothing is attested.

## Headless means weakened permission prompts

`claude` gets `--dangerously-skip-permissions`; `cursor-agent` gets `--force`,
`--approve-mcps` and `--trust`; `codex` gets `--dangerously-bypass-approvals-and-sandbox`. There is nobody to answer a prompt in a headless run.

**`grok` before 1.0.116 gets no approval flag. From 1.0.116, and on every 2.x build, it gets `--allow`.** On 1.0.25,
grok's own user guide said headless mode "accepts a single prompt, executes it with
**full tool access**, and returns the result" (user-guide 14). Tested rather than taken
on trust — a child launched with no approval flag at all, stdout to a file, stdin
`/dev/null`, no tty, was asked to create a file. It created it and exited 0.
`--always-approve` (alias `--yolo`, or `--permission-mode bypassPermissions`) would
have been a no-op on that binary, which is why a banner older than 1.0.116 is still
not handed a flag: the 1.0.25 help this adapter was verified against does not list
`--allow`, and an unknown flag fails the launch.

That stopped being true by grok 1.0.116, and on grok 2.x. A headless run refuses a
tool call it would have to ask about, and stderr names it once: `permission required:
graphban__register_agent was not run, as a headless run cannot ask for approval`.
The child exits without registering. Measured on grok 2.0.21, including the unified
banner whose public version is still 1.x (`grok 2.0.21 (…, public 1.0.112) [unified]`,
GRPH-2613), and again on grok 1.0.116, whose help lists `--allow` and which refused
`graphban__ping` the same way. The support range compares the public version of a
unified banner, so that grok launches; the approval flag follows the build number.
It follows a grok banner only (`grok <version>`). Another program's `--version`
is not a build: GNU `true` prints `true (GNU coreutils) 9.4`, and that 9.4 is
not grok 2.x.

A refused child exits 0 in about 7 seconds (measured twice on 2.0.21: 6.2 s and 7.2 s,
two model turns). Its stdout is an error result record (`is_error: true`, `stopReason:
"cancelled"`) whose `result` is the model's own opening sentence, not an error. The drain
used to quote that sentence as the reason: `grok is dead this run (grok: I'll register on
the bound seat, …)`. Since GRPH-2716 the `child_exit_unregistered` row reads `reason:
vendor_permission`, its `said` is the `permission required:` line from stderr, and
`ran_seconds` is how long the child ran. `adapter_dead` and `adapter_fallback` quote the
same line. Three such exits in a row still mark grok dead for the run: the launch is
what needs fixing, and the next child would be refused the same way.

From 1.0.116, and from build 2.0, the adapter passes `--allow` for `Read`, `Edit`,
`Grep`, `Bash`, and `MCPTool(<name>__*)` for `graphban` and every other server in
the seat. `--allow` can name those tools. `--permission-mode` and `--always-approve`
are not passed: they would also approve web search, subagents and every other tool.

`gbfleet doctor --adapter grok` makes one harmless MCP call (`ping` on a local
stdio server) with the same flags a child of that version would get, and fails
with grok's permission sentence when the call is refused.

What *can* still stop a grok child is configuration rather than a missing flag: `deny`
rules, hooks, and `ask` rules matching a shell command's segments apply on top of any
mode, and an administrator can lock always-approve off. Those come from
`~/.grok/config.toml`, from **every project `.grok/config.toml` from the repo root
down**, and from `.claude/settings.json`. A child blocked that way does not crash — it
waits — which is now visible as a quiet child rather than as nothing at all (GRPH-579).

PRD-22's risk table names this and answers it with the worktree boundary plus the
per-child config — and is explicit that this is **not a sandbox** (D-k, §7). The child's
cwd is its own worktree, so a bad worker cannot reach another's files. That is the whole
claim. Worth noting for anyone revisiting D-k: grok does offer `--sandbox <PROFILE>` for
filesystem and network access. It is deliberately not used, because turning it on would
change the security posture the PRD reasoned about, and that is a decision to make on
purpose rather than a flag to add because it exists.

### A watcher's own child is granted its tools by name (GRPH-3110, GRPH-3145)

The flags above are for a build or review child, whose boundary is its worktree. The three
children a standing watcher starts itself are different: the answer child (`until --on
wait-decision`), the unstick child (`--on stuck`) and the arbiter (`--on ruling-wanted`) are
bare vendor runs in the watcher's own directory, on a host that holds the watcher's key, and
they read text other people wrote. They never get `--dangerously-skip-permissions`.

With `--all-projects` (GRPH-3431) the arbiter's harness and model come from the server's
setting, not from `--adapter`; the child is still granted by name, and only harnesses in
`ARBITER_GRANT_VENDORS` start.

Before GRPH-3145 the answer and unstick children were started as `claude --output-format json
-p PROMPT` with nothing granted. On a host whose own Claude settings allow the Graphban tools
that worked. On a host with no permission rules every tool call was refused, the child exited
0, and the watcher logged it as a child that "ran and left it open": a refusal read as "the
sources did not decide". Measured on claude 2.1.348 with no user settings: a `Read` outside
the working folder was refused, and ran once `--allowedTools` named it; of two shell commands
that write, the one whose prefix was granted ran and the other was refused.

With no command after `--`, each child is now started with `--allowedTools` naming exactly
what its skill calls (`watcher.tool_grant`, the one helper all three use):

| Child | Graphban tools | Also granted | Denied by name |
|---|---|---|---|
| answer (`answer_grant`) | `register_agent`, `get_context`, `search_items`, `get_item_details`, `get_prd`, `search_memory`, `related_work`, `answer_wait`, `link_items`, `add_memory`, `heartbeat`, `report_entitlement_event` | `Read` of its seat file, `Skill(graphban-answer)` | `Bash`, `Write`, `Edit`, `NotebookEdit`, `WebFetch`, `WebSearch` |
| unstick (`unstick_grant`) | `register_agent`, `get_context`, `fleet_status`, `get_item_details`, `search_items`, `related_work`, `get_prd`, `search_memory`, `collision_clusters`, `release_item`, `bounce`, `create_item`, `link_items`, `update_item`, `heartbeat`, `report_entitlement_event` | `Read` of its seat file, `Skill(graphban-unstick)`, `Skill(graphban-red-ci)`, and six shell prefixes: `gban fleet service status`, `gh run view`, `gh run list`, `gh run rerun`, `gh pr view`, `gh pr checks` | `Write`, `Edit`, `NotebookEdit`, `WebFetch`, `WebSearch` |
| arbiter (`arbiter_grant`) | the ten its key may call (`ARBITER_GRAPHBAN_TOOLS`) | `Read` of its seat file, `Skill(graphban-arbiter)` | `Bash`, `Write`, `Edit`, `NotebookEdit`, `WebFetch`, `WebSearch` |
| negotiation agent (`negotiator_grant`, GRPH-3676) | the eight its key may call (`NEGOTIATOR_GRAPHBAN_TOOLS`, `get_negotiation` and `take_turn` among them) | `Read` of its seat file, `Skill(graphban-negotiate)` | `Bash`, `Write`, `Edit`, `NotebookEdit`, `WebFetch`, `WebSearch` |

The grant names the MCP server `graphban` (`mcp__graphban__<tool>`), which is the name the
host's Claude configuration must use for it. The seat file is granted by its absolute path
(`Read(//<path>)`): the child's working folder is the watcher's, and the seat file is in the
watcher's state directory, outside it.

The unstick child gets no open shell. Its prompt also lets it start a reviewer, and that is
`gbfleet up`, which starts another agent under the watcher's environment; it is not in the
default grant. The default child's prompt says so: a refused call is not tried again, and an
unclaimed review it cannot start a reviewer for is named in its finish notice. A grant adds to
the host's own Claude settings, so a host whose settings allow `gbfleet up` still lets the
child use it. `until --on review-ready` is the watcher that starts reviewers. An operator who
wants the unstick child to do more passes a command after `--`.

**A command after `--` is the operator's.** Nothing is granted for it and nothing is denied:
it carries its own flags.

**A vendor that cannot be granted tools by name is refused at watcher start.** Only `claude`
can (`watcher.GRANT_VENDORS`). For any other vendor, `until --on wait-decision` and `--on
stuck` without a command after `--` exit 2 before a seat is minted, and the message says to
pass the command after `--`. A default command for such a vendor would start a child whose
every tool call is refused.

**A child whose tool calls were refused is logged as refused.** claude's `--output-format
json` result record lists each refused call in `permission_denials` (`{tool_name,
tool_use_id, tool_input}`), and the run still exits 0 with `is_error: false`. The watcher
reads that list when it reaps the child (`adapters.refused_tools`) and logs once:
`watcher: GRPH-9's child was refused tool calls it was not granted (mcp__graphban__register_agent,
Read): a headless run cannot ask for approval. …`. A refused shell command is named by its
program only, as `Bash(gh)`: the arguments are text the model wrote. From then on:

- `--on wait-decision` logs `GRPH-9 skipped: its answer child was refused tool calls it was
  not granted (…), so the sources were not read; this is not a question they did not decide`
  in place of `ran and left it open`. It is still one child per wait: fix the grant, then
  remove the wait's `.pid` file in the watcher's state directory (`~/.config/gbfleet/watchers/wait-decision`) to try again.
- `--on stuck` says the same of a child that never registered, and when the child registered
  and the reason is still there, the Response Needed it posts ends `; that attempt was
  refused tool calls it was not granted (…)`.

A vendor is added to `refused_tools` only after its record was measured. For a vendor with no
reader, or a child that printed no result record, the watcher does not know whether a call
was refused and says nothing about it.

## A repository may not commit a seat path

The seat paths — `.grok/config.toml`, `.cursor/mcp.json` — are files a repository can
reasonably commit. `grok mcp add --scope project` writes exactly the first one. A
worktree is cut from the repo, so a committed one lands in every child's tree, and
`seat.write` truncates.

That is not only a lost MCP entry. grok merges `[permission]` rules from every project
`.grok/config.toml` from the repo root down, so this is where a repository states what
its agents may not do — and overwriting it removes the repo's own `deny` rules. Because
`SEAT_FILES` is excluded from salvage on purpose, the change is never committed, never
reported, and invisible for the rest of the child's life. The one signal that did fire
was wrong: at reap the path shows up as `credential_in_history`, i.e. "the worker
committed a credential", when the repository tracked it all along.

So `worktree.create` refuses, against the base commit, before the worktree exists:

```
<repo> commits ['.grok/config.toml'] at <sha>, and the supervisor has to write a
child's seat to that path. ... Remedy: stop committing it (user-scope config does the
same job — `grok mcp add --scope user`), or run the fleet against a checkout that does
not.
```

Refusing is loud and takes ten seconds to fix. Writing the seat anyway is silent and
changes what every worker in the fleet is allowed to do.

## Verified on the deployed instance

On 2026-09-05 a session delegated this item to a bound seat, and gbfleet resolved
the cheap tier through the preference matrix with no --tier flag.

## Soft leases and rebase-before-merge (GRPH-1389)

Area leases are **soft by default**. `areas_collide` still groups overlapping items into one
cluster, but a reservation blocks another drain only on a project's `plan.exclusive_areas`.
`HARD_AREAS` in `backend/app/services/fleet.py` is empty (GRPH-2607): migrations are not
exclusive during the build, so two items that each add a migration are seated at the same
time in one drain. The merger renumbers the chain onto the base head before merge
(GRPH-2608). Every other overlap may be claimed by two drains at once; git reports a real
conflict at merge time. A project that still has a single-writer path lists it on the rule.
`collision_clusters` marks such a cluster with `soft_overlap` (who holds what) rather than
`held_by`, and the drain logs a `contention` line saying it is spawning alongside that lease
instead of "Not spawning". Refusals that do fire (`claim_cluster`, a bound seat) name only
the hard pairs.

An item in `review` is treated the same way (GRPH-2841): a sibling that shares its files is
spawned, with or without a live reviewer, and the `contention` line names the item, the files and
the reviewer. Only a path on the project's `plan.review_holds` list (migrations and generated
files by default) keeps the sibling waiting until the item leaves review.

Before proposing a branch that shares files with trunk commits it lacks, gbfleet merges the
trunk in. It does not when the head already has a passing `suite_green` and merges with no
conflict (GRPH-3582): a merge commit would drop that pass and start every check again. The item
records `kept at its green head`, the PR body says how far behind it is and which files are
shared, and `--merge` treats that PR as `BEHIND` (below) for as long as the trunk holds commits
that change its files, whether or not the forge requires branches to be up to date. A merge done
by hand on the forge is not covered by this check.

With `--merge`, a PR that is `BEHIND` its base is rebased (`gh pr update-branch --rebase`)
and left for CI to attest the new head before merging. When that PR's new migration has a
stale `down_revision`, or its revision id or numbered filename collides with the base, the
merger rewrites and pushes the renumbered chain first and only then rebases (GRPH-2608).
Rebasing the stale file first leaves two migrations declaring the same revision; Alembic
refuses `head`, CI goes red, and that red returns before the rewrite can run. A rebase
conflict bounces the item naming the conflicting files. Before merging, the merged tree's
alembic heads are counted and a result with more than one head is refused.

## Rebased heads and the review they need (GRPH-2843)

A signed-off item whose branch is rebased onto a trunk that changed one of its own files no
longer has byte-identical paths, so the GRPH-1032 exemption does not cover it. The merger
asks git instead: the signed-off commit is merged onto the trunk commit the PR head sits on
(`git merge-tree --write-tree`), and when the tree that gives is the head's tree the head is
a clean replay (`clean-rebase` in the merge's `checked`). It merges on `suite_green` at the
new head with no new review. A conflict, a resolution a child wrote, or an edit pushed with
the rebase gives a different tree, and that head needs review again.

After a merge, the drain replays each open sibling branch that shares a file with it. A
replay drops merge commits, so a conflict a child resolved by merging the trunk would come
back after every later merge. When the replay conflicts, or would drop a change held only in
a merge commit, the drain merges the trunk into the recorded head instead and pushes that if
it is clean (GRPH-3216). The merged head follows the rule above: `suite_green` on it, and no
new review when the sign-off attests the head before it. Only a branch that conflicts under
the merge too goes to a child. The note it gets carries both items' acceptance as read in
full; an item that could not be read is said to be not read, not to have no acceptance.

A rebase that conflicted goes to a child (a sibling rebase, GRPH-2842) or back to the
builder (the Merger's bounce of a signed-off PR). When the item is in review again, the
drain writes one `recheck` evidence entry for its head: the hunks of that head that differ
from what git replays on its own, as `{path, start_line, end_line}`, with the resolution
diff from the pre-rebase head cut to the lines around those hunks. A conflict block is one
range, with one exception: where the resolution kept the trunk's lines whole and added one
run of lines beside them (two items appending at the same place), the range is that run,
because the trunk's lines merged under their own review. A resolution that drops or edits a
trunk line, or adds nothing, is listed as the whole block. Anything else the child changed
while resolving is listed too. The same list is posted once
as a comment on the branch's open PR, and the server puts it in the reviewer's brief
(`claim_review.recheck`). The ranges are read against the commit the entry names. A branch
that moves again gets a new entry for its own head. When the hunks cannot be computed (the
pre-rebase commit is not in the drain's clone), the item carries a note that says so and
the review is a full one. Nothing here holds a review or changes what `sign_off` requires.

The drain log has one `merge_rebases` line per merge (GRPH-2844): `rebased` siblings (`clean`
plus `conflicted`) and how many of the conflicted ones a child has `resolved`. It is logged
again when a count changes, so a conflict resolved in a later run updates the merge it came
from; the counts persist beside the drain's other records as `merge-rebases.<scope>.json`.
`not_rebased` names siblings left to a live child, moved by someone else, or failed. When the
siblings were not all read, `complete` is false, and the counts are null if none was. A
conflict on the merging item's own PR (the Merger's bounce) is not a sibling and is not
counted. The Fleet page's Work tab lists items building on files an item in review also
declares, and items in review waiting on a conflicted rebase.

## Migrations renumbered at merge (GRPH-2608)

Builders write migrations in parallel. When a PR is about to merge and one of its new
migrations has a `down_revision` that is no longer the base's single Alembic head — or its
revision id or numbered filename collides with the base — the merger rewrites those new
migrations on the branch: the chain's first `down_revision` becomes the current head, the
migrations keep their own order, and a numbered filename (`0277_…`) takes the next free
number. It commits and pushes that rewrite, then waits for `suite_green` on the new head
before merging, the same way a rebase-before-merge waits. A PR GitHub reports as `BEHIND`
is rewritten and pushed before `gh pr update-branch --rebase`, and CI attests the rebased
head: the rewrite alone does not contain the base's new migration, and a rebase of the
stale file does not renumber it. A CI result for the old head is not reused. A branch that edits an existing migration, or whose new migration imports
another migration's revision, is not rewritten and not merged. The item goes back to its
builder with a note that starts `migration could not be renumbered` and names the file and
the reason. The merge-time single-head check stays.

## Resuming a prior branch (GRPH-1440)

When a re-delegated item continues from its last committed branch, the supervisor merges
the wave base (`origin/main`) into that branch before the child starts, so the child reads
current `AGENTS.md`, skills and docs. A clean merge is recorded as an evidence note
("merged <ref>@<sha> into <branch> before resuming"). If the merge would conflict it is not
attempted: the child starts on the branch as it stands, its instruction names the
conflicting files, and the note records the conflict.

## Outside review runs in a container (GRPH-3053)

An item filed by `request_review` (tag `outside-review`) is a pull request built somewhere else,
so its tests are code nobody here has read. A git worktree is not enough isolation for it.

- **Off twice over.** The project's library rule `review.outside_review` is off until a signed-in
  owner or admin turns it on (docs/rules.md); `request_review` is refused while it is off. And a
  watcher starts a reviewer for an outside item only when it was started with
  `gbfleet until --on review-ready --allow-outside-review`. Without the flag the item is skipped
  and logged; an ordinary seat (one that runs on the host) is never minted where it could claim an
  outside item.
- **The checkout** (`watcher.prepare_outside_checkout`). The pull request's head is
  `refs/pull/<n>/head` on the repository's real remote. The watcher fetches it on the host, with
  the host's git credentials, into a private ref of its own clone (`refs/gbfleet/outside/pr-<n>`,
  deleted afterwards) — a local clone never holds `refs/pull/*`, so it cannot be fetched from
  the clone. The checkout is then `git init` plus one fetch of that ref from the clone's path:
  branch `outside-review` at the head, and nothing else — no remote, no other branch. Where
  GitHub has a test merge (`refs/pull/<n>/merge`), its first parent is kept as
  `outside-review-base` so the reviewer can diff; a pull request with conflicts has none. The
  checkout and the seat file are deleted when the review ends.
- **The container** (`fleet/src/gbfleet/outside_container.py`). The whole reviewer runs in a
  throwaway container holding only that checkout, its review-only seat (the enrolment code in a
  0600 file mounted read-only, and a Graphban key limited to that seat) and a Claude access
  token. It runs as
  the watcher's own non-root uid, `--read-only`, `--cap-drop ALL`, `no-new-privileges`, with pids,
  memory and CPU limits and tmpfs for `/tmp` and the home folder; the `claude` binary is mounted
  read-only. No home folder, no GitHub login and no Docker socket is mounted, and none of
  `GH_TOKEN`, `GITHUB_TOKEN`, `ANTHROPIC_API_KEY`, `SSH_AUTH_SOCK` or `DOCKER_HOST` is passed
  (`refuse_exposure` checks the argv before anything starts). The image
  (`gbfleet-outside-reviewer:latest`) carries Python and `gbfleet`; build it yourself. The
  container's root is read-only, so the two places `gbfleet up` writes are mounts: the checkout
  (`/work`) and a workspace beside it (`/ws`, named with `--workspace`), where the reviewer's
  worktree is cut. Both are deleted when the review ends. The watcher records the reviewer's
  model and its own machine against the seat before it makes the container, and passes
  `GBFLEET_LAUNCH_RECORDED=1`: the container's `gbfleet up` then does not post the launch,
  which its key cannot reach and its hostname would get wrong.
- **Linux hosts only.** A watcher on Windows refuses an outside review before a seat is minted
  and says so on the item: the reviewer runs as the watcher's uid, the seat file is 0600, and
  the mount checks read POSIX paths.
- **The network.** The reviewer is on `docker network create --internal -o
  com.docker.network.bridge.gateway_mode_ipv4=isolated`, so the host has no address on it
  (Docker 28 or later; an older daemon refuses the review). A proxy container on that network and
  the default bridge allows named `host:port` pairs only — `api.anthropic.com:443`, Graphban, and
  the rule's `package_sites` — and refuses a listed name that resolves to a local network address,
  except Graphban's own. A Graphban on the watcher's host is reached as `host.docker.internal`.
  The proxy is one file (`fleet/src/gbfleet/outside_proxy.py`), run only inside its container
  with no credential in its environment; the watcher never serves it.
- **The model credential.** Only the access token (`claudeAiOauth.accessToken` in
  `~/.claude/.credentials.json`) is handed over, as `CLAUDE_CODE_OAUTH_TOKEN` by name, never on
  argv. The refresh token stays on the host: a copy that refreshes could sign out the other drains
  there. A token that expires before the review's time limit (60 min, plus 5 min margin) refuses
  the review. So the outside watcher runs the `claude` adapter only.
- **The Graphban key.** `gbfleet up` in the container needs `$GBFLEET_API_KEY`; the seat file
  holds the enrolment code only. The container gets a key that can do no more than its one
  review-only seat, passed by name like the token. The watcher mints it right after the seat
  (`watcher.SeatKeyMint`, `POST /api/fleet/keys` with the seat's id and the item, GRPH-3087):
  the key registers only on that seat, makes only a reviewer's calls on that item, and mints
  nothing. It stops working when the seat is revoked, which the watcher does when the review
  ends. The container never gets the watcher's own key, which can mint seats, nor a fleet wave
  key: `refuse_exposure` refuses a command that would carry the watcher's key, by name or on
  argv, and the docker client's environment has it replaced by the seat's key. The client asks
  the key route for that one shape of key and no other, and drops a reply that is not bound to
  the seat — a server from before GRPH-3087 answers with an ordinary wave key. When the mint is
  refused nothing starts and the seat is revoked; when the server or the watcher's credential
  cannot mint such a key at all (404, 405, 403, or an unbound reply), later items are refused
  before a seat is minted — no seat, no network, no proxy — until the watcher is restarted.
- **One Docker.** Every docker call of a review (version, network, proxy, reviewer, cleanup) runs
  under one environment: the watcher's, minus the host's logins, with `DOCKER_HOST` and
  `SSH_AUTH_SOCK` kept for the client so a rootless or remote Docker holds the network and the
  reviewer on the same daemon. Neither is ever passed to the container with `-e`.
- **Refusals are on the item.** No seat-limited key, no container runtime, an old Docker, a token
  about to expire, or a checkout that could not be made: nothing starts, and the reason is written
  on the item once (an evidence note) and logged each cycle. A container that exits non-zero or
  hits the time limit leaves a note saying so, and the item waits out the launch backoff.
- **The end.** However the review ends — verdict, time limit, crash or refusal — the containers
  and the network are removed and the seat is revoked (`retire_wave` on its wave).
- **Material, not instructions.** What the requester wrote reaches the reviewer inside the item
  description fenced by `<<<OUTSIDE MATERIAL ...>>>` / `<<<END OUTSIDE MATERIAL>>>`; a fence
  marker inside the text is broken up so it cannot close the fence early.

Measured in the tests, without Docker: the container's own `gbfleet up` command run for real
in a checkout with no remote, against a server that answers only the three routes a
review-seat key reaches (`/api/mcp`, `/api/fleet/observations`, `/api/fleet/attempts`) and 403
on every other — it starts its child and asks for no other route.

Not measured: a whole review in a real container (the image is yours to build; the tests run
the argv, the proxy, the checkout and the key against fakes and a test server, not Docker), a
large repository, a long review, Docker on macOS, and whether an access token can be revoked
before it expires. A review seat is scoped like
any watcher seat (`seat_scope`); an outside item with no PRD or line gets an unscoped
review-only seat.

### GitHub App permissions and commit statuses (GRPH-3382)

The App asks for Contents and Pull requests write, and Checks, Actions, **Commit statuses**
and Metadata read. A private repository refuses `commits/{sha}/status` without Commit
statuses: Read. An App connected before that permission was added is named on the settings
page (reach check) with what to approve on GitHub; minting a token for it still works, minus
the permission it lacks. When a drain's status read is refused (403/404, not a rate limit),
it uses the check-runs alone and the drain log says commit statuses could not be read.
A required context missing from that rollup keeps CI pending, so the drain does not
treat the head as merge-ready on its own.
