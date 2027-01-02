# Stability contract (graphban-fleet and graphban-cli 1.0)

This is what the 1.0 releases of `graphban-fleet` (`gbfleet`) and `graphban-cli` (`gban`)
promise not to break until 2.0 (GRPH-P128, section *Stability contract*). The product keeps
its CalVer. This promise covers the two client packages and the server surfaces they depend on.

A surface is **frozen** only if it is listed below. Each frozen surface names the tests that
guard it. A change that fails one of those tests is a change to the contract. Don't edit the
test to make it pass. Follow [Breaking changes](#breaking-changes).

## Frozen surfaces

### 1. The `gban` and `gbfleet` command trees

Frozen:

- **Subcommands.** Each `gbfleet` and `gban` subcommand, at every depth, as `--help` lists it
  at the 1.0 tag. For example, `gbfleet until`, `gbfleet service install|uninstall|status`,
  `gbfleet drain create|remove|rekey`, `gbfleet check-touchpoints`, `gban login`,
  `gban doctor` and `gban fleet …`.
- **Flags.** Each flag's name, whether it is required, and whether it takes a value.
  `--server` and `--project` keep their meaning on every command that accepts them.
- **Exit codes for the documented outcomes:**

  | Program | Code | Meaning | Defined in |
  |---|---|---|---|
  | `gban` | 0 | success | |
  | `gban` | 1 | refused by the server (`EXIT_REFUSED`) | `cli/src/gban/client.py` |
  | `gban` | 2 | server unreachable (`EXIT_UNREACHABLE`) | `cli/src/gban/client.py` |
  | `gban` | 3 | no session, or the session expired (`EXIT_NO_SESSION`) | `cli/src/gban/client.py` |
  | `gban` | 4 | `gbfleet` not installed (`EXIT_NO_SUPERVISOR`) | `cli/src/gban/client.py` |
  | `gban fleet …` | *any* | `gbfleet`'s own exit code, returned unchanged, including 0 (PRD-40 D5) | `cli/src/gban/` |
  | `gbfleet until` | 0 / 1 | the `exit` field of the pass summary (see §3): 0 for a clean exit, 1 for an exit that needs attention (`stalled`, `stuck`, …) | `fleet/src/gbfleet/until.py` |
  | `gbfleet drain` | 2 | refused (`EXIT_REFUSED`) | `fleet/src/gbfleet/drain.py` |
  | `gbfleet drain` | 3 | no `gban` session (`EXIT_NO_SESSION`, the same code as `gban`'s) | `fleet/src/gbfleet/drain.py` |
  | `gbfleet drain remove\|rekey` | 4 | done, but an old key must be revoked by hand. The `manual_revoke_needed:` line names the key (`EXIT_MANUAL_REVOKE`) | `fleet/src/gbfleet/drain.py` |
  | child (`gbagent`) | 75 | stuck: evidence written, item released (`EXIT_STUCK`) | `fleet/src/gbagent/loop.py` |
  | child (`gbagent`) | 70 | handoff failed (`EXIT_HANDOFF_FAILED`) | `fleet/src/gbagent/loop.py` |

Guarded by:

- The contract check (GRPH-2517). It compares the full subcommand and flag tree of both
  programs with a snapshot committed at 1.0, and fails CI when the tree changes but the
  major version does not. Until GRPH-2517 lands, the tests below guard the parts they cover.
- `cli/tests/test_fleet_passthrough.py`: `gban fleet` passes `--server` and `--project` to
  `gbfleet` and adds no arguments of its own.
- `cli/tests/test_acts.py` and `cli/tests/test_adopt_guided.py`: `EXIT_REFUSED` and
  `EXIT_UNREACHABLE`.
- `cli/tests/test_doctor.py`: `EXIT_NO_SUPERVISOR`, and `gbfleet`'s code 75 passed up.
- `fleet/tests/test_drain_create.py`, `fleet/tests/test_drain_preflight.py` and
  `fleet/tests/test_drain_remove_rekey.py`: `EXIT_REFUSED`, `EXIT_NO_SESSION`,
  `EXIT_MANUAL_REVOKE` and the `manual_revoke_needed:` line.
- `fleet/tests/test_gbagent_loop.py`: `EXIT_STUCK` (75) and `EXIT_HANDOFF_FAILED`.
- `fleet/tests/test_cli_scripting.py`: the scripting subcommands (`prd-coverage`,
  `fleet-status`, `decompose --preview`) and the request each one sends.

### 2. The drain service unit and its env file

`gbfleet service install` and `gbfleet drain create` write a user-domain unit. That is a
LaunchAgent `dev.graphban.fleet.<name>.plist`, a `systemd --user` unit
`gbfleet-<name>.service`, or a Task Scheduler task `gbfleet-<name>.xml`. Beside it they write
an owner-only env file, `<name>.env`. Frozen:

- **Unit names.** The three patterns above. The default `<name>` is `drain`.
- **The env file.** It holds exactly one key, `GBFLEET_API_KEY`, which is the drain's
  credential. It is owner-only and is never written into the unit itself. On systemd the unit
  reads it with `EnvironmentFile=`. On launchd and Task Scheduler a shell sources it.
- **Server and project.** These are not env file keys. They are the `--server` and
  `--project` arguments of the `gbfleet until` command line that the unit runs. A unit
  installed by 1.x keeps them there.
- **Variables the unit sets:** `GBFLEET_SERVICE_NAME` and `GBFLEET_SERVICE_EVERY`. On launchd, a unit
  that borrows another service's key names that service in `GBFLEET_SERVICE_CREDENTIAL`.
- **Logs.** `until` writes its JSON summaries to `<name>.log` and crashes to `<name>.err.log`,
  both in the fleet config directory's `logs/`. These are what `service status` reads (§3).

A unit written by any 1.x release keeps running under any later 1.x, and
`gbfleet service install --name <name>` reloads it without the operator retyping its
arguments.

Guarded by:

- `fleet/tests/test_service.py`. It checks that no rendering of the unit carries the key, that
  the key file holds the key and only its owner can read it, the unit names, the reload of an
  existing unit, and that uninstall removes the key file.
- `fleet/tests/test_drain_create.py`, `fleet/tests/test_drain_remove_rekey.py` and
  `fleet/tests/test_child_env_service.py`. They check the env file a drain writes, rewrites
  and removes, and the environment a child inherits.

### 3. The `until` pass summary keys

Each `gbfleet until` run ends by printing one JSON object, the pass summary
(`until_notices.Report.as_json`). `gbfleet service status` and the standing watchers
(`gbfleet until --on …`) read it. The run's progress lines are separate:
each is an object that carries an `event` key. Frozen keys:

| Key | Type | Read by |
|---|---|---|
| `ok` | bool | scripts |
| `reason` | string: why the run exited. Includes `idle`, `idle-with-waits`, `stalled`, `stuck`, `unready`, `review-unsigned`, `adapter-dead` and `handoff-failed` | `service status` (`last_run`, `exit_reason`), watchers (`run_reason == "stuck"`) |
| `exit` | int: the process exit code | scripts |
| `detail` | string: optional prose after `reason` | `service status` (`exit_reason`) |
| `waits` | list of item ids | scripts |
| `review` | list of item ids | scripts |
| `refused` | list of `{item, reason}`. Always present | `service status` (the stall phrase on `stalled`) |
| `stuck` | list of `{item, reason}`. Present only on a `stuck` exit | `service status`, watchers |
| `unready` | list. Present only on a `--line` run | `service status` (the unready count) |
| `spend` | object. Always present | scripts |

Other keys may be added. A reader must ignore keys it does not know. A reader that finds an
`{"event": …}` line after the newest summary must treat that summary as belonging to an
earlier run (GRPH-2335).

Guarded by:

- `fleet/tests/test_service.py`: `last_run`, `exit_reason` and the stall phrase read from a
  logged summary.
- `fleet/tests/test_until_stuck.py`: the `stuck` exit and its `{item, reason}` rows.
- `fleet/tests/test_watcher_stuck.py`: a watcher acting on a drain whose last run was `stuck`.
- `fleet/tests/test_until.py`: `test_the_terminal_json_says_what_the_machine_had` and
  `test_review_waits_and_lapsed_live_reach_the_summary_json` (the always-present keys).
- `fleet/tests/test_drain_outcome.py`: how the outcome is classified from the summary.

### 4. The MCP tools a fleet agent uses

These are the `tools/list` names and their required parameters, as the server at the
matching CalVer serves them to a fleet key:

| Tool | Required parameters |
|---|---|
| `register_agent` | none |
| `heartbeat` | none |
| `get_context` | none |
| `get_item_details` | `id` |
| `search_items` | none |
| `update_item` | `id` |
| `create_item` | `title` |
| `claim_cluster` | none |
| `claim_next` | none |
| `claim_review` | none |
| `release_item` | `id` |
| `bounce` | `id`, `reason` |
| `sign_off` | `id` |
| `fleet_status` | none |
| `collision_clusters` | none |
| `get_prd` | `prd_id` |
| `delegate` | `id`, `lane`, `tier` |
| `mint_enrolment` | `agent_id`, `role` |
| `retire_wave` | `agent_id` |

Frozen means the name stays, its required parameters stay the same, and a field an agent
reads from the response keeps its meaning. Making a required parameter optional is an
addition. Making an optional parameter required is a breaking change.

Guarded by:

- `backend/tests/test_acceptance_mcp_surface.py`: the agent-facing surface, round-tripped
  through a real JSON-RPC `tools/call` with an `X-API-Key`.
- `backend/tests/test_mcp_role_manifest.py` and `backend/tests/test_fleet_role_gate.py`: which
  of these tools each role's `tools/list` carries, and that the gate refuses the rest.
- `backend/tests/test_wire_name_compat.py`: old tool names and credential prefixes still work.
- The contract check (GRPH-2517). It compares these names and required parameters with the
  1.0 snapshot.

### 5. The box↔console wire contract

This is the wire between a self-hosted box and the console. It is specified in
[`project-sync.md`](project-sync.md), version 1, sent as `X-Sync-Contract: 1`. Frozen:

- the calls under `/api/sync/` that a box makes: `contract`, `projects`, `project-entities`,
  `proposals` and `proposals/outcomes`. Also the console's triage-decision calls,
  `triage-decisions` and `triage-decisions/applied`
- their request and response shapes, and the three result states `ok`, `refused` and
  `unknown`
- the credential headers: `Authorization: Bearer`, `X-API-Key` and `X-Cloud-Project`
- the org-view push the box sends (`box_push`), which carries counts and rates and no prose.

Guarded by:

- `backend/tests/test_project_sync_client.py`: the box client against the in-process
  contract fake, `backend/tests/project_sync_fake.py`.
- `backend/tests/test_project_sync_payload.py`: what the payload may carry.
- `backend/tests/test_triage_console_wire.py`: the triage wire, against a fake that refuses
  what the console refuses.
- `backend/tests/test_box_push.py`: the org-view push.
- `backend/tests/test_sync_credential.py` and `backend/tests/test_wire_name_compat.py`: the
  credentials both sides accept.

## Not frozen

Anything not listed above can change in a minor version. This includes:

- internal Python modules and functions, including everything under `gbfleet.*` and
  `gban.*` that the sections above do not name
- the database schema and migrations
- the web UI and its layout
- human-readable output: help text, progress lines, warnings, and the `{"event": …}` lines
- MCP tools a fleet agent does not use, and optional parameters of the frozen ones
- server REST routes outside the sync wire

## Breaking changes

A **breaking change** does one of these to a frozen item:

- removes it
- renames it
- changes its meaning, for example a different exit code for the same outcome, a summary key
  with a different type, or a required parameter that now means something else.

**Additions are not breaking.** Examples are a new subcommand, flag, summary key, MCP tool,
optional parameter or exit code for a new outcome. A minor version can add them.

A breaking change needs a major version (2.0). The contract check (GRPH-2517) fails CI when a
frozen surface changes and the major version does not.

## Deprecation

To retire a frozen item without a major version, deprecate it first:

1. **It keeps working for at least one minor version** after the release that deprecates it.
   An item deprecated in 1.4 still works in 1.5 and may be removed in 2.0 at the earliest.
2. **Each use prints a warning that names its replacement.** For example: `--foo is
   deprecated and will be removed in 2.0; use --bar`. A warning that does not name the
   replacement does not count as a deprecation.
3. The removal is still a breaking change. It ships in the next major version, together with
   the snapshot update the contract check requires.
