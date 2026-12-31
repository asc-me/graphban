# Rules

## Using the Rules page

**Rules** shows how work moves through the project and what holds each step. The seven stages
are fixed and always drawn whole: Spec, Plan, Build, Review, Merge, Release, Learn. Each rule hangs
off the stage it governs. A rule your gitops model does not use stays drawn, dimmed and marked
NOT USED.

**A stage is only as strong as its weakest rule.** Levels are shown by icon and word, never
colour alone: ENFORCED (the server refuses), CHECKED (CI or a scan reports), EXTERNAL (held
outside Graphban, not verified), ADVISORY (agents are told, nothing refuses) and UNMEASURED (no value).
The legend counts every registered rule.

Main actions:

- **Click a stage** to open the inspector: its rules, weakest first, what enforces each, where
  its truth lives, and the effective gitops value with its source.
- **Quick configure** applies a strictness level in one step; **Set up rules** is the wizard that
  asks about your repo. Both show the changes for one reason before applying, and leaving
  mid-way asks before discarding your answers. They need a role that can change rules.
- **Change a rule value** (for example the memory write mode or test scope) with a reason; the
  change appears in the rule's history.

Reading what you see: a checked rule with no result says "Nothing has reported yet. That is not
a pass." "No rules registered for this stage yet" means none are registered, not that the stage
is safe. If the org's gitops cannot be reached, no values are shown rather than guessed.

The sections below are implementer notes.

## Installing a rule pack takes effect on every worker (GRPH-1418)

A server can run several uvicorn workers, each with its own copy of the rule library. The
installed pack in the database is the source of truth: at the start of every request, before
anything reads the library (a gate's guard included), the worker compares the installed pack's
sha with the one it loaded (a read at most every two seconds) and reloads its library when they
differ. A pack install, or a replaced rule, therefore takes effect on every worker within a few
seconds without a restart: a rule the new pack adds is offered and enforced everywhere, and a
rule it drops stops being offered and enforced on all of them. The library never changes in the
middle of a request.

## `memory.write_mode` — how a project publishes memory (GRPH-1497)

A Learn-stage rule backed by `Project.memory_write_mode` (truth `db`, no migration). The Rules
page shows the project's mode and what it means:

| `mode` | A candidate shard |
| --- | --- |
| `review` (default) | waits for a person or an independent judge |
| `auto` | is published when the judge scores it high enough; the rest wait |
| `trusted` | is published with no judge and no person assessing it |

A person changes it from the Rules page with a reason (`PUT /api/projects/{id}/memory-write-mode`;
no reason is a 422). The change is recorded in the rule's history — a `set_rule_toggle` event on
`memory.write_mode` with who, when, the old and new values and the reason. A change through the
project settings update (`PATCH /api/projects/{id}`, optional `memory_write_mode_reason`) records
the same event with the reason optional, so the history is never missing a change. An agent API
key cannot change it (`rules.person_adopts`).

`memory.independent_adjudication` is drawn per project: under `review` and `auto` as before;
under `trusted` it is drawn NOT USED with the reason "this project publishes agent memory
without adjudication (memory.write_mode = trusted)", because a trusted project publishes agent
memory with no judge. The registry carries that reason as `not_used_reason`.

## `build.test_scope` — where the test suites run (GRPH-1405)

A per-project library rule with one param, `mode`. Set it on the Rules page (Build stage); a
person sets it with a reason, and the change is recorded in the rule's history like any toggle.
A project that never set it reads `agent_and_pr`, so nothing changes on upgrade.

| `mode` | Builder runs | The PR's CI runs |
| --- | --- | --- |
| `agent_full` — the agent runs CI | the full suites | not required |
| `agent_and_pr` — the agent and the PR run CI (default) | the full suites | the full suites |
| `agent_targeted` — the agent runs partial CI, only what changed | the tests it wrote or changed, the module's existing tests, the sabotage check | the full suites |

The API refuses any other value (422). The delegation brief carries one `Test scope:` line
(and a `test_scope` field) naming the mode and what it asks of the builder or reviewer.

This item only adds the rule and exposes it; the operating loop and skills (GRPH-1403) and the
evidence and merge gates (GRPH-1404) adopt the mode. The rule reaches a box through the signed
rule-pack feed (primitive `test_scope`, template `build.test_scope`, stage Build, default `on`,
`mode = "agent_and_pr"`); the feed lives outside this repo and needs that template added.

### `engines` (GRPH-1429)

A second param, `engines`: a list of engine names, default `["postgres", "sqlite"]`, so nothing
changes on upgrade. It applies only in `agent_full`: a merge with no CI attestation counts the
builder's runs only when the item carries a full passing `test` receipt for each listed engine
(e.g. `["mysql"]` is met by one full passing `engine: mysql` run; a SQLite-only run is not).
The supervisor reads the resolved list in place of its fixed pair, and the brief's `Test scope:`
line names the engines under `agent_full`. A value that is not a non-empty list of strings is
refused (422). The rule-pack template carries `engines` in its default params, which the
`test_scope` primitive declares from primitive API 1.8.0 (GRPH-1494). Before that, a template
with `engines` was refused whole, and one without it refused every write of `engines`.

## `build.undeclared_files` — undeclared files hold the PR or only warn (GRPH-1425)

A per-project library rule (stage Build, level `checked`) with one param, `mode`. A project that
never set it reads `hold`, so nothing changes on upgrade.

| `mode` | A branch with a file outside every declared touchpoint |
| --- | --- |
| `hold` (default) | is held back from a PR; a wait names the files until the touchpoints are widened |
| `warn` | gets its PR; the files are recorded as a wait and as a note on each item |

The API refuses any other value (422). This rule moves only *when* undeclared files are caught.
The merge-time check is unchanged and applies in both modes: every changed file must sit inside
a touchpoint of an item signed off at that commit (`propose.merge` `covering`, GRPH-1408).

The supervisor reads the mode through `get_rule_toggles`; anything unreadable is `hold`. The
note is the `undeclared_warned` kind on `POST /api/fleet/observations`. The rule reaches a box
through the signed rule-pack feed (primitive `undeclared_files`, template `build.undeclared_files`,
stage Build, default `on`, `mode = "hold"`); the feed lives outside this repo and needs that
template added.

## `plan.exclusive_areas` — which file areas are exclusive (GRPH-1423)

A per-project library rule with one param, `paths`, a list of globs. A lease over a path in the
list is exclusive: a second drain cannot take it. Every other overlap is a soft lease, because
git reports a real conflict at merge time (GRPH-1389). The default is `[]` (GRPH-2607).
Migrations used to be the one default path, because two new files merge cleanly and leave two
Alembic heads. The merger now renumbers a migration onto the base head before merge, so two
items that each add a migration are seated at the same time in one drain. A project whose
single-writer files live somewhere (`db/migrations/**`, `prisma/migrations/**`) sets its own
list on the Rules page (Plan stage), with a reason; the change is recorded in the rule's
history like any toggle. A trailing glob is ignored: `db/migrations/**` covers
`db/migrations/0001.sql`.

The API refuses a `paths` value that is not a list of strings (422).

The merge check reads the same migrations directory. When the merged tree has no
`backend/alembic/versions`, it records `alembic-heads=none` rather than `alembic-heads=1`, so a
check that looked at nothing does not read as a pass. The merge-time single-head check stays.

The rule reaches a box through the signed rule-pack feed (primitive `exclusive_areas`,
template `plan.exclusive_areas`, stage Plan, default `on`, `paths = []`); the feed lives
outside this repo and needs that template's `paths` to be empty. A pack that still ships
exactly `["backend/alembic/versions"]` is the retired default and reads as none. A project
that sets that path itself still holds it. The primitive API is 1.7.0 (a `list` param type).

## `build.generated_files` — files the undeclared-file hold ignores (GRPH-1424)

A per-project library rule (stage Build, level `checked`: only the supervisor honours it) with
one param, `paths`: exact paths, `/`-ending prefixes, or globs (`client/generated/**`). A change
outside an item's touchpoints that matches one of them is logged as `generated_files_allowed`
and does not hold the PR; any other undeclared file does. The platform default is empty
(GRPH-2086): the pack template still ships the list the supervisor always had (`AGENTS.md`,
`.claude/agents/`, `.agents/skills/`, `backend/tests/shard_weights.json`, …), but those are
Graphban's own files, so a project that has not set `paths` reads `[]`, and Graphban's own project
(`agentledger`) carries that list as a project value (migration 0244). The supervisor reads the resolved rule at reap time; when it cannot
(server down, rule absent from the pack, a client not allowed `get_rule_toggles`) it uses that list and emits `generated_files_rule_unread`
with the reason. The rule reaches a box through the signed rule-pack feed (primitive
`generated_files`, level `checked`, enforcer the supervisor; template `build.generated_files`,
stage Build, default `on`, `paths` = the list above). The primitive exists from primitive API
1.8.0 (GRPH-1494).

## `plan.shared_files` — docs, generated files and lockfiles never chain (GRPH-2610)

A per-project library rule (stage Plan, level `checked`) with two params. `paths` is the list of
files that never put two items in one cluster: exact paths, a `/`-ending prefix, or a glob.
`docs/**` matches `docs` and everything under it; `**/uv.lock` matches `uv.lock` at the repo root
and in any directory. The defaults are `docs/**`, `AGENTS.md`, `README.md`, `**/uv.lock` and
`**/pnpm-lock.yaml`. The project's `build.generated_files` list is always unioned in, so a
generated path does not chain even when `paths` does not name it.

Those paths stay on the item. They are still declared touchpoints and they still gate the pull
request. Clustering only stops comparing them, so two items whose only shared touchpoint is one
of these files are in different clusters. An item that also touches the same code file still
clusters with the other on that file. Switching the rule off, or leaving it observing, makes the
docs and lockfiles chain again; generated files from their own rule still do not.

`generator` is the command that rewrites generated files when a branch is merged or rebased onto
its base. Empty means today's hand-resolve: a conflict is left for the child and is not rewritten.
When it is set and every conflicted path is a generated file, the supervisor runs the command
(no shell), stages those paths and commits. A non-zero exit, a path left unmerged, or a conflict
marker left in the file aborts the merge or rebase and sends the item back with the reason. A
conflict in any other file is still resolved by hand (GRPH-1389); the generator is not run.

A box whose pack does not carry the rule reads the defaults, so the split holds before the
template arrives. The rule reaches a box through the signed rule-pack feed (primitive
`shared_files`, level `checked`, enforcer `app/services/collision.py`; template `plan.shared_files`,
stage Plan, default `on`, `paths` = the list above, `generator` = `""`); the feed lives outside
this repo and needs that template added. The primitive exists from primitive API 1.14.0.

## `plan.review_holds` — what an item in review keeps from its siblings (GRPH-2841)

An item in `review` does not stop another item that shares its files from being built, whether or
not a reviewer is on it. The overlap is reported on the sibling's cluster (`soft_overlap`, with
`review: true` and the `live_holder`), and the drain logs it and spawns. The exception is a path
git cannot merge. A sibling that shares one is not claimable until the item leaves review, and the
review cluster names it under `held`.

A per-project library rule (stage Plan, level `checked`) with one param, `paths`: exact paths, a
`/`-ending prefix, or globs. A project that sets it gets exactly its list. One that has not gets
`**/alembic/versions`, `**/alembic/versions/*`, `**/migrations` and `**/migrations/*`, plus its own
`build.generated_files` list, which on Graphban's own project includes
`backend/tests/shard_weights.json`. The hold is on the overlap: two items that each add a
*different* migration file still build together, and the merger renumbers them (GRPH-2608). Switched
off or observing, the rule holds nothing; `plan.exclusive_areas` still holds its own paths.

The hold is computed over the work a read covers, so a `--prd` or `--line` drain sees the review
items of that scope only.

A box whose pack does not carry the rule reads the default. Until the pack does, a project changes
the list through `build.generated_files` (what else is held) and `plan.exclusive_areas`. The rule
reaches a box through the signed rule-pack feed (primitive `review_holds`, level `checked`,
enforcer `app/services/collision.py`; template `plan.review_holds`, stage Plan, default `on`,
`paths` = the four globs above); the feed lives outside this repo and needs that template added.
The primitive exists from primitive API 1.15.0.

## `merge.done_predicates` — predicates `done` requires (GRPH-1426)

Stage Merge, primitive `done_predicates` (enforced), one param, `predicates` (a list of names).
The done gate — `update_item` to `done` and `sign_off` alike — requires a passing attestation
at the item's head for each name in the project's effective list. Items already `done` are not
re-checked. A predicate that did not run is not a pass, and it must be attested by a
`gate`-scope key.

- **Unset (empty list):** the project follows the deployment's `REQUIRED_PREDICATES` live, plus
  `suite_green` for an item with code (the PR cooldown gate). An item whose work is on a branch or
  at a commit needs a linked PR, and the PR needs `suite_green`; a missing PR is refused, not
  read as "no CI needed" (GRPH-1633). Work that landed elsewhere is closed by an owner.
- **Set:** the deployment's entries and `suite_green` are a floor. The list must contain all of
  them; a person may only add predicates, with a `reason`. A list that drops one is refused 422
  naming the predicate and its source.
- **Audit:** `GET /api/rules/toggles` returns `effective_predicates` for this rule — each name
  with its source (`deployment` or `project`). The rule history records who set the list and why.

## `review.outside_review` — reviewing pull requests built somewhere else (GRPH-3053)

Stage Review, enforced in `outside_review.request_review`; primitive `outside_review`
(`enforced`, `on_direction` loosen), param `package_sites` (a list of `host[:port]`,
`superset_loosens`). **Off until a person turns it on:** a box whose pack carries no template for
it reads off, the opposite of the review gates, because what it allows is code nobody here wrote
run on this deployment's machines. While it is off, `request_review` is refused naming who can
turn it on — a signed-in owner or admin of the project (or an org admin, for every project); an
API key or an agent cannot (`rules.person_adopts`). On a box whose pack does not carry the rule,
the refusal says that instead: the rule is not listed under Settings → Rules until an operator
installs a pack that carries it. `package_sites` are the package hosts the
outside reviewer's container may reach besides the model provider and Graphban; the item
`request_review` files carries them in `pr.package_sites`, and the watcher reads them from there
(docs/fleet-adapters.md, "Outside review runs in a container"). Risk mark: high.

## `review.sign_off_before_done` — `done` needs an independent sign-off (GRPH-1940)

Stage Review, enforced in `items.update_item`; primitive `sign_off_before_done` (`enforced`,
no params, primitive API 1.12.0, GRPH-1954), so a pack template binds to it. On means `update_item` (MCP or REST `PATCH`) to
`done` is refused `409` / `conflict` unless the item carries a passing `fleet.sign_off` receipt
at its head — however many done predicates are attested, and whichever key calls. Attested is
not reviewed: before this rule a planner key with no fleet on it could close an item nobody
reviewed, while the same call on a fleet key was refused.

- **Default: on.** A project that never set it is refused, and a box whose pack carries no
  template for the rule reads it as on.
- **Always open:** `sign_off` itself, `owner-close` by a person (`POST /api/items/{id}/owner-close`,
  verified or hand-merged), a `resolution` close (duplicate / superseded), and a typed wait
  cleared by the operator.
- **Loosening it is a person's act.** The refusal names the rule and recommends it: "a person
  can switch this project to the exploratory level on the Rules page". An agent can relay that
  recommendation; it cannot flip the switch (agents only tighten, GRPH-P91). A person turns it
  off per project or org, or applies a strictness profile that pins it off (`exploratory`).

## `review.no_ci_run_recorded` and `review.not_checked_settled` — a repository with no CI (GRPH-3052)

Stage Review, enforced in `fleet.sign_off` (`_no_ci_gate`). Not pack templates: the setting
names a command that runs on the reviewer's machine, so it lives on the project
(`Project.no_ci`) and only a signed-in project owner or admin sets it
(`PUT /api/projects/{id}/no-ci`). An API key is refused naming `rules.person_adopts`.

- **`review.no_ci_run_recorded`.** With the setting on, a sign-off is refused `409` unless its
  evidence records the reviewer's run of the named command at the attested commit: a
  `{kind: test}` receipt whose `detail` holds the command verbatim and whose `failed` is `0`.
  A run with failures is refused as a bounce. The run is stored as the reviewer's own
  `fleet.no_ci_run` attestation, never as `suite_green`, and the CI cooldown accepts it only
  while the setting is on. With the setting off, `suite_green` is required exactly as before.
- **`review.not_checked_settled`.** A point the reviewer marks `{"not_checked": "<point>"}` in
  its sign-off evidence is stored on the item, and the sign-off is refused `409` until a
  signed-in person settles each marked point (`POST /api/items/{id}/settle-not-checked`). A mark names the sign-off's commit (a mark without one is refused), and a settlement counts only for a mark at the commit it settled, so a new head needs a new settlement. No
  caller's evidence can carry a settlement. This holds with or without CI.

## `gitops.merge_method` — how the supervisor merges (GRPH-1428)

`squash` (default when unset), `merge` or `rebase`. Set it on the gitops PATCH like the other
`gitops.*` fields; any other value is a 422. It rides `get_context` under `gitops` as
`merge_method` (`{value, source}`), read where `base_branch` is, so a linked box gets the
cloud's rule; the supervisor passes the matching `gh pr merge` flag. A branch that
is behind is updated with `gh pr update-branch --rebase` under `squash` or `rebase`, and with a
plain merge update under `merge`. The PR head must still be the reviewed commit, whatever the
method. A server that predates the field, or an unreadable value, reads as `squash`.

## `plan.path_classes` — which paths the delegation brief calls frontend, migration, MCP tool or docs (GRPH-1496)

A per-project library rule (stage Plan, level `checked`: the brief reads it, nothing is refused)
with four optional list params, one glob list per class: `frontend`, `migration`, `mcp_tool`,
`docs`. `*` and `**` both match across `/`. The defaults are Graphban's own layout and reproduce
the old matching exactly (`frontend` = `web`, `web/**`; `migration` = `*alembic/versions*`,
`*models/__init__*`, `*app/models/*`; `mcp_tool` = `*mcp_server.py`; `docs` = `*.md`, `docs/**`), so nothing
changes on upgrade. An empty list means that class never matches.

`frontend` drives the brief's `lane` (an item touching only `client/**` reads `frontend`), and
all four drive the `Task class:` line, which now names the glob that matched, for example
`Task class: migration (matched db/migrations/**; follow that checklist in AGENTS.md)`. The rule
reaches a box through the signed rule-pack feed (primitive `path_classes`, level `checked`,
template `plan.path_classes`, stage Plan, default `on`, the four lists above); the feed lives
outside this repo and needs that template added. Primitive API 1.9.0.

## `memory.write_mode` — who must review agent-written memory (GRPH-1603)

A per-project library rule (stage Learn, primitive `memory_write_mode`, level `enforced`: the
memory gate publishes or holds a candidate by it) with one param, `mode`: `review`, `auto` or
`trusted` (`memory.WRITE_MODES`). Any other value is refused 422 and nothing is stored. The rule
is always in force; `on: false` is refused, because there is no "off" write mode.

The project's value **is** `Project.memory_write_mode`. The rule keeps no copy in
`rule_toggles`: a write through the rules view (`PUT /api/rules/toggles/memory.write_mode`, or a
profile apply) sets the column through `memory.set_write_mode`, and a write through the project
endpoint (`PUT /api/projects/{id}/memory-write-mode`, or the settings `PATCH`) shows up in the
rules view at once. Both record a `set_rule_toggle` event on `memory.write_mode` with the reason.
An org may set and lock the mode like any library rule; while it is locked the gate reads the
org's mode, and a project change on either path is refused 409 naming `rules.org_lock_holds`.
Unlocking gives the project back the mode its column holds. A box whose pack does not carry the
template reads the column, as before. The primitive exists from primitive API 1.10.0.

## Which pack version carries each rule (GRPH-1430)

A rule absent from a box's pack reads as its default, never as off (`backend/tests/test_rule_pack_p74.py`).

A project can only *change* a rule once the box's pack carries it.

| Rule | First pack | Needs primitive API | Needs server |
| --- | --- | --- | --- |
| `build.test_scope` (`mode`) | 0.2.0 | 1.6.0 | 2026.11.11 |
| `plan.exclusive_areas` | 0.3.0 | 1.7.0 | 2026.11.12 |
| `build.undeclared_files` | 0.3.0 | 1.7.0 | 2026.11.12 |
| `merge.done_predicates` | 0.3.0 | 1.7.0 | 2026.11.12 |
| `build.generated_files` | 0.4.0 | 1.8.0 | the first release carrying GRPH-1494 |
| `build.test_scope` `engines` | 0.4.0 | 1.8.0 | the first release carrying GRPH-1494 |
| `plan.path_classes` | 0.5.0 | 1.9.0 | the first release carrying GRPH-1496 |
| `memory.write_mode` (`mode`) | 0.6.0 | 1.10.0 | 2026.11.35 |
| `plan.shared_files` | not in a pack yet | 1.14.0 | the first release carrying GRPH-2610 |
| `plan.review_holds` | not in a pack yet | 1.15.0 | the first release carrying GRPH-2841 |
| `review.outside_review` | not in a pack yet | 1.16.0 | the first release carrying GRPH-3053 |

`gitops.merge_method` is a gitops field, not a library rule, and needs no template.

## Primitive stage and direction (P91 S1)

Every primitive in the contract (`docs/rule-primitive-contract.json`, primitive API 1.16.0)
declares a `stage` (one of the seven) and an `on_direction`: whether switching the rule on
`tighten`s or `loosen`s what agents may do (`generated_files`, `shared_files` and `outside_review` loosen;
the rest tighten). A param
may declare a `comparator` (`greater_tightens`, `greater_loosens`, `superset_tightens`,
`superset_loosens`); a param with none can only be proposed as an `unranked` `change`. `rule_pack.direction()`
computes `tighten` | `loosen` | `not_proposable` from the contract alone. `rule_pack.validate_draft()`
is the one validator for pack templates and custom rules: it refuses an unknown primitive, a
primitive-API major mismatch, a missing required param, a claim stronger than the primitive, and a
stage other than the contract's (the refusal names the contract's stage; it is never corrected).

## Custom rules — a template the project writes (GRPH-1774, P91 D1)

A person can save a rule built from one library primitive: `POST /api/projects/{id}/rules/custom`
with a `slug`, `primitive`, `title`, `why`, `params` and a `reason`. The rule id is
`custom.<slug>`, unique per project. The draft goes through the same `rule_pack.validate_draft`
the pack loader uses; the stage is the primitive's, from the contract. A person's write is
`active` at once. `rules.person_adopts` holds: an agent API key is refused, and no MCP tool
writes one.

`rule_toggles.resolve()` and `effective()` return it with `source: custom`, and the Rules read
lists it with author, why and state. The primitive API it was written for is stored, so when a
primitive no longer loads (a major API break, or the primitive is gone) the rule is drawn
UNMEASURED with the reason and resolves off — never half-enforced, the same as a pack template
that fails to load. Custom rules are a project's own: another project cannot read or write them.

## Org-scope custom rules — premium (GRPH-1779, P91 D7)

An org admin authors or adopts a rule at org scope through the org path (`custom_rules.create_org`, `rule_proposals.adopt_org`, `rule_toggles.set_org_toggle`), gated by `quotas.require_org_rules` (team / enterprise, self-host too). Proposals are still filed on a project only; an org admin may adopt one a project dismissed, with their own reason, and both acts stay in history (the project's `dismiss_rule_proposal` event and the org's `adopt_rule_proposal` event with `scope: org`).

- **One org-owned rule** `custom.<slug>`, unique within the org (a `custom_rules` row with `org_id`). It resolves into each project through project -> org; it is never copied onto a project, and reads say `source: org`.
- **Project adopted first, then the org adopts:** the org rule is created and the project's row stays as a kept *override* (`override: true`, `source: custom`).
- **Locking** the org rule (`set_org_toggle(..., {"locked": true})`; the lock is the org's `rule_toggles` row for the id) retires every project override, each with a `retire_rule_override` history event naming `rules.org_lock_holds`. A project write against a locked rule (authoring it, adopting a proposal for it) is refused naming `rules.org_lock_holds`.
- **Observing applies at org scope:** an org adoption starts `observing`; each project's read carries its own would-have summary. An org admin promotes it (`custom_rules.promote_org`); a project cannot promote an org's rule.
- **Audit:** an org change is one event naming `projects_changed` (and `overrides_kept` / `retired_overrides`). Nothing is re-evaluated in bulk.
- No MCP tool does any of this (`rules.person_adopts`).


## Rule proposals — cited suggestions (GRPH-1775, P91 D2, D3)

A proposal suggests a rule change; it never makes one. `propose_rule` (MCP, any agent on the
project) and `POST /api/projects/{id}/rules/proposals` (a person or an import run) file one;
adopting or dismissing is a person's act (`rules.person_adopts`) and no MCP tool does either.

- **Kinds:** `new_rule` (a draft), `turn_on` (a rule that is off), `tighten` (a param change that
  must be stricter), `change` (a param change in any direction; needs a `why`). Turning a rule off
  or removing it is refused for every proposer.
- **`why`:** the proposer's reason, at most 600 characters, shown on the card as theirs.
- **Cited:** at least one citation, each resolving: an `item`, `observation` or `lesson` of this
  project, a `file` (`path`, `lines`, `commit`) that exists at that commit on the project's repo,
  or a `url`. A forge that cannot be read is "could not verify", which is a refusal, never a pass.
- **Direction is computed**, by `rule_pack.direction` against the rule's current resolved value,
  never from the proposer's claim. Anyone may recommend a loosening (removing a path from
  `exclusive_areas`, proposing `generated_files`). It is stored with `loosens: true`, left out of
  batches, and adopted alone with its own reason. An agent files a looser value as a `change`: its
  `tighten` that would loosen is refused, because the claim and the verdict disagree. (P91 D3 first
  refused an agent's loosening outright. That left the agent telling the user which fields to
  retype by hand, so the owner reversed it on 2026-12-27. `rules.person_adopts` is unchanged.)
- **`unranked`:** a param with no comparator (`build.test_scope` `mode`) has no computable
  direction. As a `change` it is filed with direction `unranked` and `loosens: true`, because it
  may be one, and the card says Graphban cannot tell. A `change` tighter than today's value is
  stored as a `tighten`. A value adoption would refuse (an unknown mode or param) is refused at
  filing.
- **An observing rule** keeps observing when a change to it is adopted. The card says so.
- **`review_at`:** the MCP reply carries the address of the open proposals,
  `/p/<tag>/rules?proposals=open`, as a full url when `APP_BASE_URL` is set.
- **Never an invariant** of `docs/rule-candidates.md` "The line".
- **Folded:** the same primitive and params as an open proposal appends the citations to it and
  returns its id.
- **Refusals name their rule:** an uncited, unresolvable, invalid or direction-less proposal is
  refused under `rules.proposal_cited`; an agent's `tighten` that loosens, turning a rule off and an
  invariant under `rules.person_adopts`.

### Adopting a proposal (GRPH-1776)

A person (project owner or admin) adopts one proposal or a batch under one reason (all-or-nothing: every proposal is checked before any is applied, so a batch refused at any member, including two that create the same slug, changes nothing), or dismisses one with a reason, over REST only: `POST /api/projects/{id}/rules/proposals/adopt` and `.../{proposal_id}/dismiss`. No MCP tool does either; an agent key is refused naming `rules.person_adopts`. A custom rule adopted from a proposal (a `new_rule`, or a `turn_on` of a custom rule) starts `observing`; a `tighten` changes params and keeps the rule's state. A `turn_on` of a library rule switches it on `observing` (S5, below); a `tighten` of an observing library rule changes its params and keeps it observing from when it began, since promotion is a separate person act. The adoption event records the rule's resulting state. Its history records "proposed by X (cited …), adopted by Y" and the reason, and a batch writes one more event. A `loosens` proposal is refused in a batch and is adopted alone with its own reason. A dismissed proposal re-filed with the same citations is refused; a new citation reopens it.

### An adopted rule observes before it enforces (GRPH-1777, P91 D5, D6)

An observing rule is on and measured but not enforced. Where a primitive the **server** enforces would hold or refuse (`exclusive_areas` in `claim_cluster`, `evidence_required` and `done_predicates` in `items.py`, `sabotage_receipt` in `fleet.py`), an observing rule does neither: it records a would-have row (`would_hold` or `would_refuse`, with the rule id, item and commit) and lets the call through. Supervisor-enforced primitives (S6, GRPH-1778): while observing, `gbfleet` applies the pre-rule behaviour and posts the would-have to `POST /api/fleet/observations` (`kind=rule_would_have`) with item and commit — `build.generated_files` posts `would_allow` (the file the configured paths would have let through stays held) and `build.undeclared_files` in `hold` mode posts `would_hold` (nothing is held). Brief/doc-read primitives (`build.test_scope`, `plan.path_classes`) and `review.staff_every_row` are stated "observing, not applied" and measure nothing: `observation.unmeasured` is true and every would-have count is `null`, never 0. `GET /api/rules/toggles` and each rule's `resolve` expose `state` (`observing` | `active`) and, while observing, `observation: {since, would_hold, would_refuse, would_have, decision_due, decision_due_reason}`.

- Nothing is re-evaluated in bulk on adopt, promote or lock; the value is read at the next check. Any direct toggle write from the Rules page is immediate and ends observing.
- **Promote** is a person's REST act with a reason (`POST /api/projects/{id}/rules/{rule_id}/promote`): the rule becomes `active` at the primitive's real level. An agent key is refused naming `rules.person_adopts`. Would-have rows are the rule's history, kept for the life of the project; promotion or removal never purges them, and they are attributed to the rule, never to its proposer.
- **Remove** (GRPH-1939) is the nudge's other answer, and the same kind of act: a project owner/admin removes the project's own custom rule, observing or active, with a reason (`POST /api/projects/{id}/rules/custom/{rule_id}/remove`), from **Remove** beside Promote on an observing rule or in an active custom rule's dock. An agent key is refused naming `rules.person_adopts`. The rule's row goes, so it is no longer evaluated: it holds and records nothing, and it leaves the Custom rules lists. Its would-have rows and its history stay readable — a `remove_custom_rule` event keeps the reason and what was removed. An org-owned rule is an org admin's to remove, and a locked one is refused naming `rules.org_lock_holds`.
- **Nudge**: `decision_due` is reported once 14 days have passed or 10 would-have outcomes exist, whichever comes first. It never promotes itself; the rule stays observing until a person acts.
- **D6**: evaluation never reads the proposer or the adopter; the agent that proposed a rule is held and recorded like any other.

## Guidance for requirements no primitive expresses (GRPH-1780, P91 D8)

When no primitive can say a requirement, file it as **guidance**: `propose_rule` with `kind: guidance`
(or `POST /api/projects/{id}/rules/proposals` with `stage`, `label`, `text`, `citations`). It needs a
citation like any proposal. A person adopts or dismisses it (`.../rules/guidance/{id}/adopt|dismiss`);
adopted guidance is **advisory** text, shown in the delegation brief of an item in that stage (at most
three entries). Each filing increments a primitive-gap count by stage and short label, never the text.
Gap counts stay on the box; they are in the box push (`counts.primitive_gaps`) only under the existing
`box_push_counts` opt-in.

## Rescan and drift — `gban rules import` (GRPH-1953, P92 D5)

`gban rules import` reads the structured sources at HEAD (`CODEOWNERS`, `.github/workflows`,
`.gitattributes`, lockfiles, DO-NOT-EDIT headers) and the server's parsers file what they say.
On a project that already holds adopted rules it files only differences: a new requirement, or
a tighter value of one already held. A finding matches a rule on what the rule says (primitive
and params), not on where it is cited, so:

- the same rule cited from another file is a **source moved** notice;
- an adopted rule no finding at the new commit supports is a **source gone** notice.

Notices are shown in the run's report on the Rules page and never acted on: no rule changes and
nothing is filed. Loosening or removing a rule stays a person's act. A source the run could not
read is not called gone, and it makes the run unclean, so the command exits non-zero.

`build.engine_evidence` and `build.generated_files` ship pack-template params that name
Graphban's own paths (`alembic/versions/`, `.agents/skills/`, ...). Their platform default blanks
those params (`paths: []`; `path: ""`, `engine: ""`; GRPH-2086), so no project inherits them as
its value. On a project that has not set either itself, an import neither compares against nor merges with that default: it files the
project's first value, measured as turning the rule on with the source's params (a tighten for
engine evidence, a flagged loosening for generated files). A project that set its own engine path
still gets the gap: only a person changes it.

To rescan from CI when a cited source changes on the default branch, print the GitHub Actions
workflow with `gban rules import --ci-template` (it is versioned with the CLI that printed it).
It files proposals and adopts nothing.
