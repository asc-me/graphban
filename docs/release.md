# Cutting a Graphban release

The proven loop: stamp a CalVer on `main`, publish a GitHub Release whose
asset is the packed tarball, then apply from Settings → Updates → Install.
Walked end to end on ubuntu-srv for `2026.09.4` (`3991116`) — api and web
agreed, db ok.

```bash
python3 scripts/graphban_release.py stamp      # writes the three version files
# commit, PR, merge to main
python3 scripts/graphban_release.py publish    # pack + GitHub Release
```

Then on the box: **Settings → This box → Updates → Check → Install**. Confirm
names the tag. This script does not apply.

Point Gitops **Release defined in** at `docs/release.md` so agents find this
file from `get_context`. Unmeasured is not this path.

## What a release is

Product cuts are **CalVer `YYYY.MM.N` + `git_sha`**. `/health.version` is the
CalVer; `git_sha` is the exact build. `0.1.0` is not a release. `main` is not
a version. FSL licenses each named version we make available.

A git tag is not a release. GitHub's **source zip is not a release** — no
prebuilt `web/dist`, maybe a `.env`, no `GIT_SHA`. Native Install fetches
`graphban-<tag>.tar.gz`. A Release with only the zip looks published and
cannot be applied. That was `2026.09.1`.

### Record earlier releases

A release record holds the commits since the tag before it, so work that shipped before the
first recorded release is in no record and the roadmap says its release is not known. From a
checkout with the tags (`git fetch --tags`), with the agent key and project set as for
`record`, run once:

```bash
python3 scripts/graphban_release.py record-earlier
```

It records every box, fleet and CLI tag, oldest first, each published when its commit was
made, so a task in two ranges is credited to the release published first. Running it again
changes nothing: the server keeps a version it already has.

Fleet (`fleet/pyproject.toml`) stays `0.1.0` until that distribution has its
own cut. Do not stamp it here.

## Stamp

Writes, and only these:

- `backend/app/version.py`
- `backend/pyproject.toml`
- `backend/uv.lock`
- `web/package.json`

`backend/uv.lock` carries its own copy of the `[project].version` scalar. Stamping
pyproject without it leaves `uv lock --check` red on main and `uv sync` dirtying whatever
branch an agent happens to be standing in (GRPH-1933).

```bash
python3 scripts/graphban_release.py next       # 2026.09.5
python3 scripts/graphban_release.py stamp      # or stamp 2026.09.5
```

`stamp` then asks Graphban to draft the release story (GRPH-3779): it prints how many
tickets are done, shows progress, and ends with the draft's state (`ready`, `partial`,
`stopped`, `timed_out` or `failed`). If the server cannot be reached it says so and the
release goes on with plain notes. The first step stops after the draft: it never waits
for a person to approve, and it does not package. The draft runs on the server with the
project's chat model; it can be stopped at any time and keeps the cards it has. Drafting
the whole release again and stopping it part-way replaces only the cards written in that
run; the others keep their earlier text. If the server restarts during a draft, the step
ends with `failed` about a minute later and the cards written so far are kept.

`publish` is the second step. It packages only an approved page
(`GET .../draft/package`, which calls `release_story_approval.package`). When the draft
failed, was not approved, there is no draft, or the server gives no answer, publish goes
on without a story and says which. After the GitHub Release is up it marks the draft as
out, so a later edit leaves the approved page unchanged.

Commit on a branch from `origin/main`, open a PR, merge. Do not tag from the
stamp commit if more work should ride on the cut — `publish` tags
`origin/main` after merge.

No `v` prefix. Tags are `2026.09.5`, not `v2026.09.5`.

CI knows a stamp when it sees one. `What changed` runs `scripts/stamp_only.py` over the
diff; when the change is precisely the four version lines, agreeing and CalVer, the suites
are skipped and only the non-editable wheel install runs — the one job a stamp can break. A
stamp PR clears in about a minute instead of fifteen. Anything more than the four lines —
a dependency bump riding in `pyproject.toml`, a re-lock that moved a package in `uv.lock`,
a fifth file — runs everything, because the decision is made from the diff, not the branch
name.


## Publish

After the stamp is on `origin/main`:

```bash
python3 scripts/graphban_release.py publish
python3 scripts/graphban_release.py publish --dry-run
python3 scripts/graphban_release.py notes          # the body, without packing
```

Packs **that commit** from a detached worktree (same trap as `deploy.sh` —
cwd is not the cut), attaches `dist-release/graphban-<tag>.tar.gz` to a
GitHub **pre-release** (`--prerelease --latest=false`), and refuses if the
tarball is missing or the release is not a pre-release. Nothing from
`publish` is marked latest, so `/releases/latest` stays on the previous
Stable cut. A pre-release that already exists without the tarball gets
`gh release upload`. A release that is not a pre-release is left alone.

Notes list every **first-parent** commit since the previous CalVer tag — one
entry per landing, whichever way it landed — titled by its PR title
(`#576 live: …`). The stamp PR for this cut is omitted. No previous tag, a
missing tag, or an empty interval are named — they are not a quiet empty
changelog.

**Not `--merges`, and that is GRPH-891.** This repo landed work as merge
commits until 2026-09-10 and has squashed since, so a merges-only filter
found nothing and six consecutive cuts — `2026.09.21` through `2026.09.26` —
published *"No merges on first-parent between X and this cut."* True, useless,
and identical to what a genuinely quiet release would say. Both shapes are
read now: a merge takes its title from the merge body, a squash from its
subject (`… (#801)`), because on a squash the body is the PR description.
That blank changelog is not only a GitHub page — `UpdatesPanel.tsx` renders
the same body in Settings → Updates, which is what an operator reads before
clicking Install.

Does not merge, does not push `main`, does not apply to a box.

### Release rules: `scripts/release_rules.json`

`publish` obeys four rules. The same file also names how long a cut soaks on
Beta before `promote` (below). This repo ships every publish rule **on**; the
checked-in `scripts/release_rules.json` is:

```json
{
  "release.requires_scans_clean": true,
  "release.requires_items_done": true,
  "release.requires_tag_free": true,
  "release.requires_lock": true,
  "release.beta_soak_hours": 24,
  "release.patch_soak_hours": 2
}
```

Each prints its state on every run (`rule <name>: on (…)` or `rule <name>: off (…)`). The
file is read **at the commit being cut**, not from cwd (below). With **no file**,
`release.requires_items_done`, `release.requires_tag_free` and `release.requires_lock` are
**on** and `release.requires_scans_clean` is **off** — the defaults in `RULE_DEFAULTS`; the
line says `no scripts/release_rules.json at <sha>, defaults`. Turning any rule off is a
reviewed PR that sets its value to `false` in that file.

### Rule: `release.requires_items_done` (on by default)

Refuses while a merged PR in the range — the previous CalVer tag to the commit being cut —
belongs to an item the ledger marks **partial** or **not done**, or an item the ledger does
not have. Fleet 0.18.71 shipped a fix marked "partial, untested" and stalled every drain on
the machine; this is that refusal.

**Marked partial means the item carries the tag `partial`.** Set it on the item
(`update_item tags=[…, "partial"]`, or the board) when a change lands that is not the whole
fix; the release refuses until the tag is removed or the item is out of the range. Nothing
else marks an item partial — a "(partial)" in a PR title does not.

The rule reads the items in the range with the project **agent key** over MCP
`search_items` (`POST /api/mcp`, header `X-API-Key`). Status is a lean call — id, title
and status, no `fields=full`. The partial mark is a second lean call,
`tags=["partial"]`: an id in that result carries the tag. A lean status row has no tags,
and that is not "not partial". `fields=full` builds the full dict for every project item
and only then slices the page, so each page took about 22s on the live ledger, over the
10s timeout; this rule does not ask for it. `get_item_details` per item is the same
refusal: it builds the whole brief, and one slow read refuses the release. Kind is not on
a lean row. Notes and the hotfix check read it with one `fields=full` call whose limit
covers the project and whose timeout is 60s — one call, not a page of 100. A read that
times out once is retried; a read that keeps failing still refuses, and the message says
why. It also needs the Graphban server gban uses. `GET /api/items/{id}` accepts only a
user JWT, so this rule does not call it — an agent key is answered 401 there (GRPH-2603).

- **URL:** `GRAPHBAN_URL`, else `url` in `~/.graphban/gban.json` (written by `gban login`).
- **Key:** `GRAPHBAN_API_KEY` (a `gb_sk_…` key), else the project key **`gban setup`** stored
  in `~/.graphban/supervisor.json` for the project named by `GRAPHBAN_PROJECT` or `project`
  in `gban.json`. `session.json` (the login's refresh token) is never used as a key.

So a machine that has run `gban login` and `gban setup` needs nothing passed by hand — no key
on the command line, none in shell history. `GRAPHBAN_API_KEY`, when set, still wins (and
`$GRAPHBAN_HOME` moves `~/.graphban`). With no URL or no key it refuses — an unread ledger is
not a done one — and names the sources it tried. A revoked or invalid key is refused as the
key, and the message says the key was refused:

```
release: rule release.requires_items_done: GRPH-2519 is marked partial; GRPH-2520 is review, not done — finish or drop them from the range
release: rule release.requires_items_done: the ledger could not be read (no API key to read items with: GRAPHBAN_API_KEY is not set, and no key for project 'agentledger' in /home/me/.graphban/supervisor.json (`gban setup`)) — not publishing
release: rule release.requires_items_done: the key was refused (https://<host> answered 401 for search_items) — not publishing
```

Off: `"release.requires_items_done": false`.

### Rule: `release.requires_tag_free` (on by default)

Refuses a CalVer tag that already exists on origin at another commit — two sessions cutting
one version, or a version reused. Checked under the release lock, so two sessions cannot both
see it free. A GitHub Release that exists without its tarball, on a tag at this same commit,
is the resume path and is allowed only when that release is already a
pre-release (`publish` uploads the tarball onto it). A release that is not a
pre-release is refused: uploading would put the cut on Stable.

```
release: rule release.requires_tag_free: tag 2026.12.5 already exists on origin at 1a2b3c4d5e6f, not 9f8e7d6 — pick the next version (`next`), or fetch and inspect that tag
```

A tag at **this same commit with no GitHub Release** is a cut that tagged and stopped. The
refusal says so and names the fix — create the Release on that tag, then rerun `publish`,
which uploads the tarball onto it:

```
release: rule release.requires_tag_free: tag 2026.12.5 is already on origin at this commit (9f8e7d6), with no GitHub Release — an earlier cut tagged and stopped. Create the Release on that tag as a pre-release (`gh release create 2026.12.5 --verify-tag --prerelease --latest=false --title 2026.12.5 --notes "$(python3 scripts/graphban_release.py notes 2026.12.5)"`), then rerun publish, which uploads graphban-2026.12.5.tar.gz onto it
```

Off: `"release.requires_tag_free": false`.

### Rule: `release.requires_lock` (on by default)

One session cuts at a time. `publish` pushes **`refs/graphban/release-lock`** to origin — an
empty-tree commit whose message names the holder and the expiry — with `--force-with-lease`,
so two sessions racing for a free lock cannot both win. It refuses while another holder's lock
is live, naming that holder:

```
release: rule release.requires_lock: alex@box:4242 holds the release lock until 2026-12-15 18:30:00Z — wait for it to finish, or ask alex@box:4242; a lock left by a dead session can be cleared with `git push origin :refs/graphban/release-lock`. Not publishing
```

- The lock **expires after 30 minutes**; an expired lock is taken over.
- The holder is **`GRAPHBAN_RELEASE_HOLDER`** when set, else `user@host:pid` — one session,
  not one machine.
- `publish` drops its lock when it finishes or refuses. A session that died mid-cut leaves it
  until it expires; **clear it with `git push origin :refs/graphban/release-lock`** once you
  know that session is gone.
- `--dry-run` takes no lock; it says whether publish would refuse.

Off: `"release.requires_lock": false`.

### Rule: `release.requires_scans_clean` (on for this repo, off by default)

`publish` and `publish --dry-run` print that on every run:

```
rule release.requires_scans_clean: on (scripts/release_rules.json at 1a2b3c4d5e6f) — scanning 1a2b3c4d5e6f
```

Turning it **off** is a reviewed PR to `scripts/release_rules.json` that sets the value to
`false`. A local edit before `publish` cannot switch it off. The file is read **at the
commit being cut**, not from cwd, for the same reason the version is: the rule a release
obeys is part of what was reviewed and merged. It is a checked-in file rather than a flag so
the rules view (GRPH-1115) has one place to read and change it. No file means every rule at
its default — this one off, the other three on — and the line says so. The soak hours, which
`promote` reads from the same file, default to 24 (`release.beta_soak_hours`) and 2
(`release.patch_soak_hours`). A file that does not parse, names an unknown rule, gives a
non-boolean to a bool rule, or gives anything but a positive whole number of hours to a soak
rule refuses the publish — that is somebody trying to set a rule, not "off".

When on, `publish` checks out the exact commit it is about to pack into a detached worktree
and runs the S3 scanner on it (`scan_ci.evaluate_tree`): every required tool on **every**
component — `backend/`, `fleet/`, `cli/` (pip-audit + bandit) and `web/` (`pnpm audit`) —
not a diff. It does not look up an attestation: the squash-merged stamp commit is no PR's
head, so no PR receipt names it. A fresh worktree is enough — pip-audit reads `uv.lock` and
`pnpm audit` reads `package.json` + `pnpm-lock.yaml`; no `node_modules` or `.venv` is needed.
The tools must be on `PATH` (`uv`, `pip-audit`, `bandit`, `pnpm`), and the audits need network.

Any tool that is a failed check, never-run (missing from `PATH`, crashed, timed out,
unparseable) or stale refuses the cut, printing the same `scans_clean` detail CI does —
state, tool and prefix per failure. The refusal comes before the pack and before
`gh release create`, which is what makes the tag, so nothing is pushed. `--dry-run` runs the
scan too and exits 1. A refusal looks like this (the scan detail on stdout, then stderr):

```
scans_clean FAILED at 1a2b3c4d5e6f. touched: backend/, fleet/, cli/, web/. ran: pip-audit backend/ clean, bandit backend/ failed check, … failures: failed check bandit backend/: 1 finding(s): B602 shell=True
release: rule release.requires_scans_clean: 1a2b3c4d5e6f does not pass scans_clean — publish would refuse
```

A real `publish` (no `--dry-run`) uses the same sentence with *not tagging, not creating the
GitHub Release*. Do not cut a release to see it.

`publish` does not move `/releases/latest`. The new cut is a Beta pre-release.
A Stable box keeps seeing the previous cut until that pre-release is promoted.
Seeing the previous tag after publish is that, not a lag.

## Cut a patch from stable

A patch is the next suffix of whatever `origin/stable` is already stamped with.
A box goes `2026.12.49`, then `2026.12.49.1`. Fleet and the CLI go `0.18.76`,
then `0.18.76.post1`. The next cut from `main` is still `2026.12.50` and
`0.18.77`. A patch does not take that number.

`origin/stable` has to be in this clone. A missing branch is a refusal. It is
not a cut from `main`, and it is not a cut from the working tree.

```bash
python3 scripts/graphban_release.py patch                 # 2026.12.49.1
python3 scripts/graphban_release.py patch --stamp         # write the four box files
python3 scripts/graphban_release.py patch fleet           # 0.18.76.post1
python3 scripts/graphban_release.py patch cli
python3 scripts/graphban_release.py patch fleet --stamp
```

`patch` prints the next suffix. `patch --stamp` writes it only when this
checkout already matches `origin/stable`. The box stamp is the four version
files, and the PR lands on `stable`, not `main`. A fleet or CLI stamp writes
that package's `pyproject.toml` and `uv.lock`, and the gbagent row in
`docs/fleet-adapters.md` when that row quotes the old version. It does not
move `RELEASED_WITH`.

Commit, open a PR into `stable`, and merge. Then publish the box from that
branch:

```bash
python3 scripts/graphban_release.py publish 2026.12.49.1 --ref origin/stable
```

That publish is a Beta pre-release, the same as a cut from `main`. Publishing
the patch with the default ref (`origin/main`) is refused. Fleet and the CLI
are a tag, not `publish`:

```bash
git tag fleet-v0.18.76.post1 && git push origin fleet-v0.18.76.post1
```

The tag's workflow builds `0.18.76.post1.dev1` and uploads that canary. The
commit keeps `0.18.76.post1`. After `release.patch_soak_hours`, a person runs
`promote 2026.12.49.1` or `promote fleet-v0.18.76.post1`, which publishes the
patch itself. A named patch takes that shorter soak even when the commit is
also on `main`, and promotion does not move `stable` — the patch was cut from
it. Once it is promoted, a box on Stable is offered the patch. A box on Beta
is offered whichever is newer, the patch or the latest Beta cut from `main`.

## Promote a soaked Beta cut

`promote` is a person's act. It refuses until the soak, a clean cycle on a Beta
host, and the blocker check all pass, and it names every check that failed. A
refusal changes nothing: the pre-release mark stays, and no final fleet or CLI
version is uploaded. A bad Beta cut is never promoted on its own. The next cut
replaces it.

```bash
python3 scripts/graphban_release.py promote 2026.12.50
python3 scripts/graphban_release.py promote fleet-v0.18.76
python3 scripts/graphban_release.py promote cli-v1.2.3
python3 scripts/graphban_release.py promote 2026.12.50 --override "the clock was wrong"
python3 scripts/graphban_release.py promote 2026.12.50 --dry-run
python3 scripts/graphban_release.py promote 2026.12.52 fleet-v0.18.78   # box first, then fleet
```

**Order: box first, then fleet and CLI.** A fleet or CLI cut carries
`RELEASED_WITH` (`fleet/src/gbfleet/server_compat.py` at the cut's commit), the
box CalVer a gbfleet refuses to run below. Promoting that fleet while its box
CalVer is still a Beta pre-release would put a fleet on Stable that refuses
every Stable box, so `promote` refuses it, names that CalVer, and says to
promote it first. Promote the box CalVer first, or name both in one call:
`promote` takes several versions and promotes every box cut before any fleet
or CLI cut, stopping at the first refusal. A box promoted earlier in the same
call counts as on Stable. An unreadable `RELEASED_WITH`, or a box release whose
channel GitHub does not report, refuses too. `--override` does not skip this
check (it covers the soak and the cycle check only, GRPH-P133). A fleet commit
with no `server_compat.py` is older than the check and names no box.

1. **Soak.** A cut from `main` has been on Beta at least `release.beta_soak_hours`
   (24 when the file does not say). A cut that is not an ancestor of `origin/main`
   is a patch and uses `release.patch_soak_hours` (2). A version that names the
   patch (`YYYY.MM.N.P`, or `fleet-vX.Y.Z.postN` / `cli-vX.Y.Z.postN`) uses that
   shorter soak even when the commit is also on `main`, and even when git cannot
   read the ancestry. A 3-part cut whose ancestry cannot be read still refuses,
   rather than taking the shorter clock. Soak time is the only difference a
   patch has: the clean cycle and the blocker check apply to it too. Promoting
   a named patch does not move `stable`. The clock starts at the GitHub Release
   `createdAt` for a box cut, and at the tag's creatordate for a fleet or CLI
   tag. An unreadable time refuses.

2. **A clean cycle on one of our Beta hosts.** Each finished drain pass is
   recorded (`POST /api/fleet/drain-cycle`) with the fleet, box and CLI versions
   it ran and whether that pass stalled. "Our Beta hosts" are not a separate
   list: they are the hosts that served drain cycles for the project this
   release is cut for, on a box whose channel is `beta`. The host reads that
   channel from the same `initialize` serverInfo as the box version
   (`release_channel`, the Updates page choice: `beta` or `stable`). Anything
   else, including a missing field, is stored empty and is not Beta. The cycle
   has to be of this exact cut — the box CalVer (including a patch suffix), or
   the fleet or CLI pre-release `X.Y.Zrc1`, or a patch canary `X.Y.Z.postN.dev1`.
   A stalled cycle is not clean. The cycle record's `stalled` flag is the
   no-progress record's `stall` key, so a pass that has been counted as
   no-progress, and has not stalled yet, is recorded as clean. A clean cycle
   is one that did not stall, which is what the soak gate asks for. No cycle
   of that version on a Beta host is a different refusal from "a Beta host
   ran it, and every cycle stalled". There is no timeout: no clean cycle
   means refuse. An unreadable ledger is not an empty list; promote says the
   cycles were not read.

3. **No open blocker for that cut.** An open item tagged `blocker:<version>`
   blocks promotion. The version is the CalVer, the package tag, the pre-release
   `X.Y.Zrc1`, or the final `X.Y.Z`. A closed item does not block. Closing one
   without a code change leaves this cut, and its earlier clean cycle, as they
   are. A fix that changed code is a new cut, with its own soak and its own cycle.

`--override "<reason>"` skips only the soak and the cycle check. A blank reason
is refused and does not skip them. The reason is written on the release. An
open blocker still refuses, and so does a fleet or CLI cut whose
`RELEASED_WITH` box is not on Stable.

When the checks pass, a box cut drops its pre-release mark and becomes
`/releases/latest`. That edit is the same one a box promotion has always made,
and it runs only after the three checks: the release is not a draft, the
tarball checksum exists before the edit and is the same after it (promotion
packs nothing and uploads nothing), and afterwards the release is not a
pre-release and is marked latest. A checksum that changes, or a tarball with
no checksum, refuses and does not move `stable`. `promote-box` does not do
this. It refuses and names `promote <version>`, because a second command with
no soak would skip the gate.

A fleet or CLI cut from `main` publishes the final `X.Y.Z` from that
same commit — not another `rc1`. A patch publishes `X.Y.Z.postN`, the number
the commit already carries, not the `.dev1` canary the tag built. Either way
the promotion is recorded on the GitHub Release for that tag. A cut from
`main` also moves `refs/heads/stable` to that commit. A named patch does not.
When `stable` does not exist yet, or it has no commits of its own, that
move is a fast-forward (the first one creates the branch). When `stable` has its
own commits, the move is a reset to the promoted commit, and only after each of
those patches is already in that commit (`git cherry` against the cut, not
against current `main`: a cherry-pick does not share main's commit id, and a
fix that landed on `main` after the cut is not in the commit `stable` would
move to). A commit that only re-stamps the release version is not one of those
patches. It counts when every path it changes is a file `stamp()` writes and
those files are exactly what `stamp()` would write for the patch version read
at that commit (a patch number, after the parent). `main` never contains that
commit, because its next cut stamps a different version. The `commit_message`
`cmd_patch --stamp` uses is not a reason to drop the commit: a dependency bump
edits the same files, and that message can sit on a commit that also carries a
fix. A remaining patch the cut does not
contain refuses, leaves `stable` where it is, and exits 1 — the cut can already
be promoted by then, and the message says the ref did not move. The reset uses `--force-with-lease` on the tip just
read, so a `stable` that moved in between is not overwritten. The notes record
who promoted it and when (`GRAPHBAN_RELEASE_HOLDER`, else `user@host:pid`), and
the override reason when one was used. If the Stable ref does not move after
the cut is promoted, the command says so and exits 1.

`stable` takes pull requests the way `main` does. CI runs on a PR into `stable`
and on a push that lands there, the same workflow as `main`. Protecting the
branch on GitHub — pull requests only, with the `ci` check required — is an
operator setting on the repository. `promote` updates the ref and does not
change that protection. Drains are not pointed at `stable`; they keep building
on the remote's default branch, which is `main`.

`--dry-run` prints the checks and what would change. It does not edit, publish,
or move `stable`.

## Apply (the operator gate)

Check may be a timer later. **Apply is a person clicking Install.** Hosted
never offers it. An agent must not call `POST /api/platform/update-apply`.

| Topology | What Install does | `apply` is true when |
|---|---|---|
| Compose | host helper runs `deploy.sh --local --dir <compose> <tag>` | unix socket at `/run/graphban-apply/apply.sock` |
| Native | fetch tarball, start `graphban_host.py upgrade` | `/opt/graphban/current/backend` exists |
| Hosted | — | never |

No helper and no native tree is a **disabled** Install, not a green one. The
API container does not get a Docker socket.

### Compose helper (once per box)

The rsync target (`~/agentledger` on ubuntu-srv) has no `.git`, so `deploy.sh`
cannot fetch from there. A **clone** is what the helper listens from.

```bash
git clone git@github.com:asc-me/graphban.git ~/graphban-src
mkdir -p ~/.graphban-apply ~/.config/systemd/user
cp ~/graphban-src/scripts/graphban-compose-host.service \
  ~/.config/systemd/user/
# Edit ExecStart paths if this box is not ~ / graphban-src / agentledger.
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now graphban-compose-host.service
```

In the compose project's `.env` (the **server's**, never rsynced):

```
GRAPHBAN_APPLY_DIR=/home/YOU/.graphban-apply
```

Recreate the API container so it mounts that directory at
`/run/graphban-apply`. `apply` is true only when `apply.sock` is a unix
socket.

To run without systemd, same binary:

```bash
python3 ~/graphban-src/scripts/graphban_compose_host.py listen \
  --repo ~/graphban-src --dir ~/agentledger \
  --socket ~/.graphban-apply/apply.sock
```

JWT in the API is the operator gate. The helper trusts whoever can write the
socket — keep it `0600`, do not put it on a TCP port.

`deploy.sh` runs detached and appends its output to `deploy.log` beside the
socket (`~/.graphban-apply/deploy.log` here). Install acks before the rebuild
finishes either way; when the box does not come back on the new cut, that log
is where the build says why.

### Native

`/opt/graphban/current` is enough; no helper. Unpack is what `publish`
already attached. [Native install](native-install.md).

## Verify

After Install, both facts, not one:

```bash
curl -s http://<api>/health
# version is the CalVer you published, git_sha matches the tag, db ok

curl -s http://<web>/version.txt
# same sha as /health.git_sha
```

A version bump with last week's sha is a cached image, not a cut. A sha
without the new CalVer is a deploy of `main` that nobody stamped. Unknown is
not current.

## Traps (each of these has shipped)

- **Packing cwd.** Uncommitted files ride along. `publish` packs the resolved
  `origin/main` sha. `graphban_pack.py <tag>` does the same for a lone pack.
- **Source zip.** GitHub always attaches one. Install does not use it.
- **Tag without an asset.** Updates shows *available*; Install has nothing to
  fetch. `publish` refuses to create that Release.
- **Stamping fleet.** Separate distribution, still `0.1.0`.
- **Applying from the script / MCP.** Authority gate, same family as
  `start.sh` refusing hosted seed.
- **Hosted Install.** Cloud never applies. Promote-from-tag is a different
  path and is not this document.
- **Comparing sha to HEAD.** Verify against the tag you published, then
  `/health`.
- **Silent apply.** Install acks and detaches `deploy.sh`; through 2026.09.6
  the output was discarded, so a box stuck on the old cut said nothing about
  why. The helper logs it to `deploy.log` beside the socket now.
- **Install dies on a slow fetch.** The API waited 3 s for the helper's reply, but
  the helper fetches before it answers; a 9 s fetch showed "refused: TimeoutError"
  and a helper crash killed `deploy.sh`. The API now waits 120 s for apply, the
  helper survives a client that hung up, and the unit has `KillMode=process`.
  An existing install picks up the unit by rerunning `gban server install`
  (or copy `scripts/graphban-compose-host.service` and run
  `systemctl --user daemon-reload && systemctl --user restart graphban-compose-host`).

Hand steps, if the script is the thing you do not trust yet:

```bash
TAG=$(python3 scripts/graphban_release.py next)  # or the version already on main
python3 scripts/graphban_pack.py "$TAG"
gh release create "$TAG" "dist-release/graphban-${TAG}.tar.gz" \
  --title "$TAG" --target "$(git rev-parse origin/main)" --prerelease --latest=false \
  --notes "$(python3 scripts/graphban_release.py notes --no-fetch)"
```

That is what `publish` runs. Prefer the script — the tarball argument is the
load-bearing one. The notes are merges since the previous CalVer, not a
boilerplate body.

Compose deploy without a named cut remains [deploy.md](deploy.md)
(`scripts/deploy.sh`). This document is the cut that Updates can see.

## The release story file

A release's story is one JSON file, `release-story.json` (`backend/app/services/release_story.py`,
GRPH-P177). It holds `format_version` (1), the release `version`, `totals` and one card per ticket in
the release. A card has a ticket, a group (New, Better, Fixed, Under the hood), a title, what changed,
how it helps, the PRD, the model, send-backs, a picture, an optional `try_it` and its `sources`, plus
`large` and `order`.

- Model, send-backs, PRD and totals come from Graphban's records; a draft's values are dropped.
- "How it helps" is optional, but where present it needs a `how_it_helps` source (a ticket in the
  release, its evidence, or its PRD section), in any group.
- `order` is one sequence for the file and may not repeat. The page shows large cards, then smaller
  ones, then under the hood; `order` sets the order inside each. Under the hood is never large.
- A picture is `{template, values}` with a template of `before_after_bars`, `before_after_screens`,
  `steps`, `allowed_refused`, `list_with_states` or `page_outline`. A card may have none; one under
  the hood has none.
- Every ticket has exactly one card. An unknown format version, template, ticket, or a missing or
  repeated ticket is refused with the reason.

### Reading a story

The server reads a story more kindly than it makes one (`read_story`). A card with a picture
template the server does not know is shown without the picture; the rest of the page is shown and the
release can still be installed. A file with an unknown format version, or one that fails validation
for any other reason, is no story: the page shows today's grouped notes. Making a story still refuses
an unknown template.

### Try it out

A card's `try_it` is a page of the app (`page:rules`, or the bare path) or `command: <text>`. The
pages a story may name are `backend/app/services/app_pages.py`, with an equal copy in `web/src/features/settings/appPages.json` (with the roles a page needs and whether it
exists only hosted or only self-hosted); making a story refuses a page not on that list
(`release_story._try_it`, checked there, never skipped). A model card keeps an unknown place
so `draft_cards` can mark it; the batch is not retried for that. Reading keeps the card and
drops an unknown place. On the page the button shows only when the running version is the story's release or
later; before that the card says "Available after installing". It opens the page in the project the
reader is in; a reader without the role, or a page switched off on this server, sees the reason in
its place; a command is shown to copy. A picture's values may carry `measured_by` and
`measured_on`; an opened card shows them when present. Each card also shows a "How it helps" link.

### The rules a draft must pass: sources and numbers

`backend/app/services/release_story_rules.py`. Graphban checks these itself; the model never
judges its own draft. `draft_cards` runs the checks on each model card: a card that fails is
kept and marked with the reasons, and the batch is not retried for a broken rule. `save_story`
keeps a marked card; it does not refuse the draft. Approving a page with a marked card is
GRPH-3760. Reading an approved page checks the file's shape only.

- Every claim (what changed, how it helps) names a source of that claim, and the source exists: a
  ticket in this release, its evidence, or its PRD section (the section text at the version the
  ticket was built from).
- A card's own ticket is always a source for its title. A plain card never fails a rule.
- Every number in the title, the text or a picture's values appears in the card's sources (as digits
  or a word such as "twice") or comes from Graphban's records (ticket count, send-backs). "one"
  and "once" count only in a comparison or with a unit.
- A comparison such as "over five times faster" passes when the sources hold two numbers whose ratio
  reaches it, and fails when they hold one. Graphban does the maths, never the AI.
- A measurement says who measured it and on what: "measured by ... on ..." in the text, or
  `measured_by` and `measured_on` in the picture's values.
- A before/after picture needs a `before` and an `after` value that carry numbers from a source.
- "Try it out" points to a page in this release's list of pages, or is a command.
- Whether a sentence is a fair reading of its source is the approver's judgment, not a rule.

### The rules a draft must pass: security cards

A card for a security fix says what is better now. It never says what was wrong or how it could
be used. Graphban does not try to catch a card that describes the problem in other words: the
person confirms every security card before approving the page, with a reminder to check that it
does not reveal the weakness. The one thing Graphban does catch is text copied from the ticket's
problem description (six words in a row); such a card is marked.

- The rule applies to a card whose ticket is marked security, or that the AI or a person flags
  (`security` on the card). A ticket is marked when it has severity `security`, the tag
  `security` in any letter case, or was filed from a security finding of a spec review
  (`ticket_marked_security`). The AI can add the flag, never remove it. Only an owner or admin
  can remove it (`security_removed_by` records who), and removing it clears the confirmation.
  A recorded removal wins over the ticket's mark until a person or the AI flags the card again;
  flagging again clears the removal record. The copied-text check still runs on a card whose
  ticket is marked, including after a removal.
- Confirmation (`security_confirmed`) and the removal record are set only by a person
  (`confirm_security` / `set_security`). A draft parsed from the model drops those fields even
  if the answer includes them.
- A page with an unconfirmed security card (`security_confirmed`) can't be approved.
- If nothing is flagged, the approval screen lists each unflagged card whose ticket mentions
  access, keys or permissions, and the person confirms each before approving.
- `release_story_rules.approval_blockers` returns what still blocks; wiring it into the approve
  action is GRPH-3760: `approval_check` re-runs every rule on the cards as they are (stored reasons
  never decide) and adds these blockers; `require_approvable` raises on any. A marked card is
  cleared by editing it (`edit_card`), removing the claim, or moving it under the hood.
  Moving it there makes it plain: `edit_card` drops the claims, picture, sources and
  try-it place and restores the ticket title. A card that still carries claims under the hood is not plain,
  and the source and number rules still run on it. Confirmation stores a digest of the
  title, text and picture; changing any, or drafting the card again, means it must be
  confirmed again. Wiring `require_approvable` into the approve action is GRPH-3762.
