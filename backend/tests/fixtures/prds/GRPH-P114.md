<!-- graphban-corpus GRPH-P114 baseline v1.1 -->

# gban setup lets Claude set up and run drains through gban fleet

## Problem

A planner agent in Claude Code cannot set up or run a drain by itself, though `graphban-wave` tells it to.

- The skills send the agent to bare `gbfleet until` and `gbfleet service install`. `gbfleet` reads its key only from `$GBFLEET_API_KEY` (fleet/src/gbfleet/cli.py, `API_KEY_ENV`), so the agent runs `set -a; . ~/.config/gbfleet/<name>.env; set +a` first. Claude Code's auto-mode classifier blocks this as unauthorized access. On the maintainer's machine it works only because of a hand-written `autoMode.allow` prose rule, and that rule covers only `GRPH-*.env`. On 2026-12-04 (P111), sourcing `drain.env` and borrowing another PRD's key file were both denied, and the person had to `cp` a key by hand.
- The fix for the key already exists and is unused by agents. `gban fleet <gbfleet args>` resolves the key `gban setup` stored (doctor.resolve_supervisor_key: `$GRAPHBAN_API_KEY`, then the stored project key, then the harness dest). It hands the key to `gbfleet` in its environment (doctor.child_environment), never in argv, and never over a `$GBFLEET_API_KEY` the caller set. `gban fleet service install` writes the drain's `<name>.env` from that key itself, so the agent never touches the secret.
- `gban setup` writes no Claude Code permission rules, so `gban fleet` still prompts or is blocked in a fresh session.

## Goal

After one `gban setup` in a repository, a Claude Code session there can dry-run, install, check, reload and uninstall drains with `gban fleet`. It never sources, prints or copies a key, and it is not blocked by auto mode.

## Decisions

Rebaseline record (correction, 2026-12-06). Settled by the PRD as approved, re-recorded for this correction rebaseline (no decision changed). 1. Scope edge: `.claude/settings.local.json` is never committed. D3 gitignores it, and D8 FAILs on a tracked file. Claude Code reads it at session start, so the grant takes effect in the next session in that repo; a session already open restarts, as it does for MCP servers. A person can run `gban fleet` straight after setup in their own shell, because the grant governs only the agent. 2. Key drift: reload is manual. D6 says running drains keep their key until reloaded, setup lists each stale drain with its reload command, and a drain on a revoked key fails registration with a named 401. There is no automatic retry with the new key, because swapping a running drain's credential behind it is the silent behaviour D6 avoids. 3. Contract: setup keeps its existing exit rule, 1 if any line is FAIL and 0 otherwise. Scripts tell a failed grant from a failed key step by the line's section label, since each step has its own line (D8, no rollback). `gban fleet` never reads `.claude/settings.local.json`; the file is Claude Code's permission config only. A missing or unreadable file changes nothing for `gban fleet`; it only means Claude Code prompts for the command. There is no deadlock. Removing the grant by hand is the person's choice, and `gban fleet` does not check for it: the grant governs only whether Claude Code prompts, so the result is a prompt, not silent breakage. `~/.config/gbfleet` is trusted host-level storage, as it is today for the stored key and every drain's env file, and this PRD adds no encryption. An installed drain whose `<name>.env` is missing is listed as a stale drain with its reload command, because a reload rewrites the file. The fingerprint is a short hash of the key for a person to compare by eye, not a contract for scripts.

### gban fleet names its key source and rewrites a drain key on reload

- D1. `gban fleet` is the agent's drain entry point. Bare `gbfleet` keeps reading only `$GBFLEET_API_KEY`, which is unchanged.
- D2. The tool writes per-drain key files, never the agent. `gban fleet service install --name X` writes `~/.config/gbfleet/X.env` (0600) from the resolved key, as today. Uninstall may still delete it, because a reinstall through `gban fleet` rewrites it with no person step. A reload (`gban fleet service install --name X` with no until args) also rewrites it from the currently resolved key.
- D7. Key source is said, never shown (owner, 2026-12-06). A caller-set `$GBFLEET_API_KEY` wins, and an empty value counts as unset. `gban fleet` prints one line naming the source it used (caller env, `$GRAPHBAN_API_KEY`, stored project key or harness dest) and its fingerprint, never the key.
- D10. Key errors. `gban fleet` keeps doctor's existing distinction. No key in any source is a named refusal before gbfleet starts. A key that resolves but is rejected is gbfleet's named 401 at registration. The source line says which source the rejected key came from, and that is all an agent needs: no key means run `gban setup`, a rejected key means the stored key is revoked, so run `gban setup` to mint a new one. `gban fleet` never reads `.claude/settings.local.json`; the file is Claude Code's permission config only. A missing or unreadable file changes nothing for `gban fleet`; it only means Claude Code prompts for the command.

Files: cli/src/gban/cli.py (cmd_fleet), cli/src/gban/doctor.py, fleet/src/gbfleet/service.py only if the reload rewrite needs it, cli/tests/test_fleet_command.py.

Acceptance:
- In a repo after `gban setup`, with no `$GBFLEET_API_KEY` or `$GRAPHBAN_API_KEY` set, `gban fleet until --dry-run --prd <id> …` plans, printing a source line with the stored-key fingerprint and no key. A set `$GBFLEET_API_KEY` is used and named as the source; an empty one falls through to the stored key. Sabotage: print the key in the source line and the no-secret test fails.
- `gban fleet service install --name <new-prd> -- …` with no key in the environment installs a drain whose `<new-prd>.env` holds the stored key, at 0600. `gban fleet service uninstall --name <new-prd>`, then the same install, works again with no person step. A reload rewrites that file to the current key.

### gban setup grants Claude Code `gban fleet`

- D3. Default-on permission grant (decided by the owner, 2026-12-06). `gban setup` writes the Claude Code `permissions.allow` entry `Bash(gban fleet:*)` to the repository's `.claude/settings.local.json`, and gitignores that file if needed. Uninstall is included (owner, 2026-12-06): under D2 it is reversible by a reinstall. `--no-permissions` skips the grant. Typing `gban setup` is the consent, as with the supervisor install. The entry gets its own PASS/FAIL/UNKNOWN line.
- D4. No secret-handling grant. Setup writes no `autoMode.allow` prose, and no rule that allows sourcing, reading or copying `~/.config/gbfleet/*`.
- D5. Person-only boundaries stay: `gban login`, minting a key by hand, and reading key files are outside the grant.
- D8. Settings-file handling. Setup parses `.claude/settings.local.json` as JSON and merges. It adds only its own string to `permissions.allow` (exact-string dedupe), never removes or reorders other entries, and leaves every other key untouched. It backs the file up first with the backup() helper in cli/src/gban/setup.py. Each of these is a FAIL with no write: unparseable JSON, a file git tracks, and a path whose symlink resolves outside the repository. A `permissions.deny` entry matching `gban fleet` is UNKNOWN, naming the entry, and is left in place, because deny wins in Claude Code. Setup has no rollback: each step reports its own line, the stored key is usable even if the permission write fails, and a re-run completes the missing step.
- D9. After setup, and exit codes. `.claude/settings.local.json` is never committed. Claude Code reads it at session start, so the grant takes effect in the next session in that repo; a session already open restarts, as it does for MCP servers. The permission line tells the person to restart the Claude Code session, as setup already does for new MCP servers. Until the restart, the agent is prompted or blocked, which is the state before setup; nothing breaks. A person can run `gban fleet` straight after setup in their own shell, because the grant governs only the agent. Setup keeps its existing exit rule, 1 if any line is FAIL and 0 otherwise. Scripts tell a failed grant from a failed key step by the line's section label. A failed gitignore write does not make a file tracked; only `git add` does. A re-run finds the file untracked, writes the gitignore line and reports PASS. A file that really is tracked is the person's choice, so setup FAILs and names `git rm --cached .claude/settings.local.json` as the fix, and does not untrack it itself.
- D11. Merge shapes and the deny line. A settings file with no `permissions` key gets one created as an object holding `allow: ["Bash(gban fleet:*)"]`, and a `permissions` object with no `allow` list gets that list added. Every other key is left as it was. A `permissions` that is not an object, or an `allow` that is not a list, is a FAIL with no write, because merging into a shape setup does not understand would be a guess. Setup does not interpret permission patterns. A broad grant such as `Bash(*:*)` is just another string, so exact-string dedupe still appends `Bash(gban fleet:*)`, which is redundant and harmless. The deny case uses setup's existing line format: section, status, check and detail. The detail names the deny entry and says Claude Code will keep blocking `gban fleet` until the person removes it. UNKNOWN does not change the exit code, and a failed write is a FAIL line, so the two never look alike.

Files: cli/src/gban/setup.py, cli/tests/test_setup_permissions.py.

Acceptance:
- `gban setup` writes `Bash(gban fleet:*)` to `.claude/settings.local.json` with a PASS line that tells the person to restart the session. `--no-permissions` writes nothing there. A re-run adds no duplicate and keeps the person's own entries and keys. The file is gitignored afterwards.
- Each of these is a FAIL with no write and exit 1: a git-tracked settings file (naming `git rm --cached`), unparseable JSON, and a symlink resolving outside the repo. A matching deny entry is UNKNOWN and is left untouched. Sabotage: drop the tracked-file check and the refusal test fails.

### gban setup lists drains left on an old key and flags a differing env key

- D6. Rotation (owner, 2026-12-06). A re-run of `gban setup` that replaces the stored key writes it atomically (temp file and rename). It then lists each installed drain whose `<name>.env` fingerprint differs from the stored key, with the reload command for it. The stale-drain list uses setup's existing line format, with no new structured output: one UNKNOWN line per stale drain under the check `stale drain`, naming the drain, both fingerprints and its reload command. When no drain is stale there is one PASS line for that check. A script tells the two apart by that check's status. The stale-drain list reflects the drains installed when setup runs. A reload of a drain uninstalled since is a named refusal that says no drain by that name is installed, so setup does not re-check later. Running drains keep the key they started with until reloaded. Reload is manual: there is no automatic retry with the new key, because swapping a running drain's credential behind it is the silent behaviour this avoids. Revocation stays on the box's API-keys page. A drain on a revoked key fails registration with a named 401, not a silent idle. Setup keeps its existing rule: reuse a stored key that verifies, and mint a new one when it does not.
- D7 (setup half). `gban setup` prints UNKNOWN when a set `$GBFLEET_API_KEY` has a different fingerprint from the stored key, naming both. It does not refuse. Setup treats an empty `$GBFLEET_API_KEY` as unset, as `gban fleet` does, so it prints no differing-fingerprint line for it.

Files: cli/src/gban/setup.py, cli/src/gban/config.py, cli/tests/test_setup_rotation.py.

Acceptance:
- A re-run that replaces the stored key lists every installed drain whose key file fingerprint differs, with its reload command.
- A set `$GBFLEET_API_KEY` that differs from the stored key gives an UNKNOWN setup line with both fingerprints, and no command output, log line or written file other than the 0600 key files contains the key value. A test greps for it.

### Skills and docs run drains through gban fleet

- D1 (docs half). The graphban-wave, graphban-delegation, graphban-unstick and watch-wave skills, the generated agent READMEs and docs/fleet-adapters.md use `gban fleet until …` and `gban fleet service install|status|uninstall …`. No sourcing step remains in any of them.

Files: cli/src/gban/skills/, .claude/skills/, .agents/skills/, docs/fleet-adapters.md, cli/tests/test_skills_no_sourcing.py.

Acceptance:
- The graphban-wave, graphban-delegation, graphban-unstick and watch-wave skills contain no `. ~/.config/gbfleet` or `set -a` sourcing step and no bare `gbfleet until` or `gbfleet service install`. A test greps the packaged skills for these.
- Sabotage: put back a bare `gbfleet until` in graphban-wave and the skills grep fails.

## Scope

In: gban setup (cli/src/gban/setup.py) for the grant, the rotation listing and the env-key check; gban fleet (cli/src/gban/cli.py, cmd_fleet) for the source line and the reload rewrite; fleet/src/gbfleet/service.py only if the reload rewrite needs it; the skills in cli/src/gban/skills and their generated copies; docs/fleet-adapters.md and docs/cli docs. A settings file setup creates gets the default file mode, since it holds no secret, and setup creates `.claude/` when it is missing; a directory setup cannot write to is a FAIL with no write.
Out: Grok and other harness permission formats; org-level policy on who may run drains; any change to bare `gbfleet` key resolution; removing the maintainer's existing `autoMode.allow` rule, which is the person's own settings.

## Acceptance

- In a repo after `gban setup`, with no `$GBFLEET_API_KEY` or `$GRAPHBAN_API_KEY` set, `gban fleet until --dry-run --prd <id> …` plans, printing a source line with the stored-key fingerprint and no key.
- `gban fleet service install --name <new-prd> -- …` with no key in the environment installs a drain whose `<new-prd>.env` holds the stored key, at 0600. `gban fleet service uninstall --name <new-prd>`, then the same install, works again with no person step.
- `gban setup` writes `Bash(gban fleet:*)` to `.claude/settings.local.json` with a PASS line. `--no-permissions` writes nothing there. A re-run adds no duplicate and keeps the person's own entries and keys. The file is gitignored afterwards.
- Each of these is a FAIL with no write: a git-tracked settings file, unparseable JSON, and a symlink resolving outside the repo. A matching deny entry is UNKNOWN and is left untouched.
- A re-run that replaces the stored key lists every installed drain whose key file fingerprint differs, with its reload command. A reload rewrites that file to the new key.
- A set `$GBFLEET_API_KEY` that differs from the stored key gives an UNKNOWN setup line with both fingerprints. `gban fleet` uses the env key and names it as the source. An empty `$GBFLEET_API_KEY` falls through to the stored key.
- The graphban-wave, graphban-delegation, graphban-unstick and watch-wave skills contain no `. ~/.config/gbfleet` or `set -a` sourcing step and no bare `gbfleet until` or `gbfleet service install`. A test greps the packaged skills for these.
- No command output, log line or written file other than the 0600 key files contains the key value. A test greps for it.
- Sabotage: drop the tracked-file check and the refusal test fails. Print the key in the source line and the no-secret test fails. Put back a bare `gbfleet until` in graphban-wave and the skills grep fails.
