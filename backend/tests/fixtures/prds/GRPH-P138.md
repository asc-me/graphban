<!-- graphban-corpus GRPH-P138 baseline v1.0 -->

## Problem

A person can't see, in one place, which agent CLIs each machine has, which of them work, and which one a drain will actually start. Read from main on 2026-12-22:

- `gban`'s machine report (`cli/src/gban/machine.py`) detects five harnesses: claude, grok, codex, gbagent and qwen (`HARNESSES`). Fleet has more adapters than that: agy, cursor-agent and dsh are also adapters in `fleet/src/gbfleet/adapters/`, but no report mentions them.
- Only harnesses on PATH are reported. A supported harness that isn't installed is simply missing from the report, so "not installed" and "not supported" look the same.
- The web shows harnesses in one place only: the Local harnesses panel in AI settings (`LocalHarnessesPanel.tsx`). It lists what `GET /api/machines/harnesses` offers as a provider for the box's own AI, which is claude and grok. Codex, gbagent and qwen are reported and stored but never shown.
- Signed-in state is known only for claude and grok, through the bridge probe. Every other harness reports `not_probed`, so a harness that is installed but signed out (the 2026-12-02 qwen 403, the 2026-12-16 grok 401) is found only when a drain child dies.
- The tier map (`/api/fleet/tier-map`) says which adapter and model serve cheap, frontier and s. No screen puts it next to what each machine has installed, so a tier pointing at a harness a machine lacks is found the same way: a dead child.
- Nothing in the terminal lists harnesses either. `gban harness` has serve, install, uninstall and status for the bridge only.

Open Design's "Local CLI" settings page is the reference the owner liked: one row per installed CLI (icon, name, vendor line, version, model), a Test button that shows a real reply and its time, Rescan, and a collapsed list of supported CLIs that aren't installed.

## Goals

- For each machine, a person sees every harness fleet supports: installed or not, version, signed-in state, and which tier it serves on this project.
- A person can test one harness on one machine and see a real reply, its time, or the reason it failed.
- The same list is readable in the terminal on the machine itself.
- A tier pointing at a harness a machine doesn't have, or has signed out, is visible before a drain starts a child on it.

## Non-goals

- Installing or signing in to a harness for the user. The page shows the install or sign-in command; a person runs it.
- Changing the tier map from this page. It links to where the tier map is edited.
- Offering more harnesses as a provider for the box's own AI. Which harnesses are offered stays as P106 decided.
- API-key providers (the "API providers" tab in Open Design). That is BYOK settings, which already exist.
- Benchmarking. Test is one short round trip, not a bench run (P108 owns the bench).

## One harness roster

`gban` and fleet read the same list of supported harnesses: adapter name, binary, display name, vendor line, and the install and sign-in commands. It covers every fleet adapter (agy, claude, codex, cursor-agent, dsh, gbagent, grok, qwen-code). A new fleet adapter appears on the page once it is added to the roster, with no web change.

Owner accepted: gbfleet owns the roster: each adapter carries its display name, vendor line, and install and sign-in commands. `gban` reads it from `gbfleet harnesses --json`, and falls back to a copy it ships with only when gbfleet isn't installed. A new adapter then needs a fleet release but no web change, because the box renders whatever the report carries.

Owner accepted: when gban's shipped copy and gbfleet's roster disagree, gbfleet wins, because it is what starts the children. gban's copy is used only when gbfleet is missing, and the machine report says which roster it used (gbfleet with its version, or gban's shipped copy).

Owner accepted: on a machine without gbfleet, a harness missing from gban's shipped copy isn't shown; there is no guessing from binaries on PATH. The machine's card says "list from gban 0.8.x — install gbfleet for the full list", and the next report after gbfleet is installed uses gbfleet's roster.

The machine report carries every roster entry, not only those on PATH: `installed` true or false, version when installed, and state. A harness that isn't installed reports state `not_installed`.

## Signed-in state for every harness

A harness that is installed reports one of `available`, `not_signed_in`, `error` or `not_tested`, taken from the last Test on that machine (see Test), with the time of that test. A state is never guessed from the binary being present: until a Test has run, an installed harness reads `not_tested`, never `available`.

The bridge probe for claude and grok keeps working as it does today and counts as a Test.

Owner accepted: after 24 hours a result shows greyed out with its age ("tested 3 days ago"), and the tier warning treats that harness as "not tested recently" rather than trusting the old state. The warning sits on the row; there is no page banner.

Owner accepted: the latest test always wins, because the state means what the last test said. The row shows the error and keeps the previous good result next to it ("last available 2 h ago"), so a one-off failure is easy to tell from a broken harness. There is no automatic retry.

Decided by the owner's earlier answers (the page shows the last result the box has and when that test ran; after 24 hours a result shows greyed out): a local test result the box never received does not exist for the page: the page knows only results the box holds, ages each by when its test ran, and greys it after 24 hours like any other, so a result that never synced shows the older result going grey, never a fresh one.

## Test

`gban harness test <name>` on a machine runs one short prompt through that harness the way a fleet child starts it (same adapter, same isolated home), and prints the state, the reply's first line, and the time taken, or the error.

Owner accepted: each test runs in its own fresh temporary home, set up the way a fleet child's is, so it never shares state with the bridge or a running child. If the test itself can't start (no home, spawn refused), it reports `error` with the reason "test could not start: …", which keeps it apart from a harness that started and failed.

Owner accepted: `gban harness test` sends its result to the box as soon as the test finishes. If the box can't be reached, it prints an UNKNOWN line naming the server and the reason, keeps the result, and sends it with the next machine report. The web page refetches when it regains focus and after Test or Rescan, with no live push.

Owner accepted: the box stores the time each test ran and the time it was received, and the page always shows when the test ran ("tested 5 min ago"). A result that was held back appears on the next refetch (on focus, Test or Rescan) once the machine has reported. If the page itself fails to load, it shows a load-error banner and never presents old data as current. The page doesn't try to show "not yet sent": it shows the last result the box has, and when that test ran.

The web Test button runs the same test on that machine through the harness bridge when the bridge is running there. When it isn't, the button is replaced by the `gban harness test <name>` command to run on that machine, and the row shows the last result and when it ran.

A test has a time limit (the bridge already gives up at 30 seconds). Running out of time is an `error` with the reason "no reply in 30 s", never `available`.

Owner accepted: while a web Test waits, the row shows "Testing…" with the seconds elapsed and that row's Test button is disabled; the other rows stay usable. A refused bridge connection shows the error at once. Otherwise the box gives up at 35 seconds (the 30-second test plus a margin) and records `error` with the reason "no reply from the machine".

Owner accepted: tests on different harnesses of the same machine run side by side, since each runs in its own temporary home; nothing is queued or killed. A second Test on the same harness while one is running joins the running test instead of starting another.

## Terminal list

`gban harness list` prints one line per roster harness on this machine: name, installed version or "not installed", state with the time of its last test, and the tier it serves on the current project. `--rescan` re-detects and sends a fresh report. Not-installed harnesses come last with their install command.

## The web page

A Harnesses section in Settings → Machines, one card per machine that has reported:

- Installed harnesses (N): icon, name, vendor line, version, state, the tier it serves on this project (for example "frontier · claude:opus"), and Test.
- Not installed (N), collapsed: each with its install command.
- Rescan, which asks for a fresh report. A machine that can't be reached says so and shows `gban harness list --rescan` to run there.
- A warning on the machine's card when a tier in the tier map names a harness this machine doesn't have installed, or has signed out.

The page reads the machine reports and the tier map. A machine that has never reported isn't listed; an empty page says what to run (`gban setup` or `gban doctor`).

Owner accepted: the tier column follows the project that's open; the tier map is per project, and switching project refetches that project's tier map, like the rest of the project-scoped settings.

## Acceptance

### One harness roster
- `gban` and gbfleet read the same roster, and a test fails if any fleet adapter is missing from it.
- A machine report lists every roster harness; one not on PATH reports `installed: false` and state `not_installed`. A test pins it with a fixture PATH holding two of the eight binaries.

### Signed-in state for every harness
- An installed harness with no test on record reports `not_tested`, never `available`. A test pins it. Sabotage: report `available` when the binary is found; the test fails.
- The state and time of the last test are stored and returned by the machines API. A backend test pins it on SQLite and Postgres.

### Test
- `gban harness test <name>` against a fake adapter that replies prints the state `available`, the reply and the time; against one that never replies, after the time limit, it prints `error` and "no reply". A test pins both.
- `gban harness test` for a harness that isn't installed exits non-zero, names the install command, and runs nothing. A test pins it.
- The web Test button calls the bridge when the machine's bridge is reachable and shows the reply and time; when it isn't, the row shows the CLI command and the last result. A frontend test pins both.

### Terminal list
- `gban harness list` prints installed harnesses first, then not-installed ones with their install command, and the tier each serves on the current project from the tier map. A test pins it with a fake server.

### The web page
- The page shows, per machine, installed and not-installed harnesses with version, state and served tier. A frontend test pins it.
- A tier that names a harness the machine doesn't have installed, or has signed out, shows a warning on that machine's card naming the tier. A frontend test pins it.
- An empty page names `gban setup` and `gban doctor`. A frontend test pins it.
