# Releasing `gban` and `gbfleet`

Two packages, two lifecycles, two tags. `graphban-cli` installs on a laptop and pulls
nothing; `graphban-fleet` runs waves and brings httpx. One shared version number would mean a
`gban` release every time an adapter changed.

```bash
git tag cli-v0.2.0rc1   && git push origin cli-v0.2.0rc1    # publishes graphban-cli 0.2.0rc1
git tag cli-v0.2.0      && git push origin cli-v0.2.0       # same commit: publishes 0.2.0
git tag fleet-v0.3.1rc1 <bump-head> && git push origin fleet-v0.3.1rc1  # publishes graphban-fleet 0.3.1rc1
git tag fleet-v0.3.1    <bump-head> && git push origin fleet-v0.3.1     # same commit: publishes 0.3.1
```

After the tag is on origin, record the release with Graphban. The fleet and CLI
workflows publish to PyPI and cannot reach the Graphban server (they have no
Graphban key; adding one is a person's decision), so **this step is manual**:

```bash
python3 scripts/graphban_release.py record cli-v0.2.0rc1
python3 scripts/graphban_release.py record fleet-v0.3.1rc1
```

`fleet-bump` and `cli-bump` print that command. `record` takes the previous tag of
the same family (box, fleet, or CLI) and refuses a tag of no known family.
A later `record` uses the tagged commit's date as `published_at`.

A Beta cut is the tag `cli-vX.Y.ZrcN` or `fleet-vX.Y.ZrcN`, and pyproject carries that
rc version. Bump to the rc with the script, never by hand (GRPH-2663):

```bash
python3 scripts/graphban_release.py fleet-bump 0.3.1rc1   # fleet: pyproject, uv.lock, gbagent row, RELEASED_WITH
python3 scripts/graphban_release.py cli-bump 0.2.0rc1     # cli: cli/pyproject.toml and cli/uv.lock
```

Merge that change, then push the rc tag **on the reviewed bump head — the PR head commit
(`<bump-head>` above) — not the squash-merge commit** (GRPH-2667). `fleet-bump` prints this
step. With drains merging continuously, the merge commit almost always carries backend
changes newer than the published CalVer, and `check-fleet-tag` refuses a fleet tag on it;
the bump head was cut from main right after the CalVer published, so it passes. When the
refusal knows the bump PR head (`check-fleet-tag <tag> --pr <number-or-branch>`), it names
that head and suggests tagging it instead of cutting another CalVer. An rc sorts before its
final, so `fleet-bump 0.3.1rc1` is refused once the tree says `0.3.1`, and a later `rc2` or
the final is accepted.

A fleet and CLI bump can share one PR after the box stamp (GRPH-2699). The CLI bump
writes the `"version"` field of `backend/scripts/gban_skills.json`, which the image pack
reads, and that field is not a backend change: `check-fleet-tag` does not refuse the fleet
tag for it, and it does not move `RELEASED_WITH`. A change to that file beyond `"version"`,
or any other file under `backend/`, is still a backend change and is still refused until a
CalVer carries it.

Do not tag the final first to let `beta-pypi` upload `rc1`: that spends the final tag's name,
and the release can never be promoted. The workflow publishes the rc tag. `check-major-bump` accepts the rc tag. The rc
and the final of the same `X.Y.Z` are not a major bump: the notes were required when
the rc was tagged, and the promotion is not compared with the older line again.

Promotion is the final tag on **that same commit** — the reviewed bump head the rc tag sits
on, not a later merge. pyproject still says `X.Y.ZrcN`.
`check-tag-version` accepts that, and `beta-pypi` sets the built version from the tag
(`X.Y.Z`) before `uv build`. The wheel is the final. The commit is the pre-release's
commit. A second commit that only bumps the version is a different commit and is refused.

A final tag with no Beta pre-release is not a promotion. The workflow still rewrites it
to `X.Y.Zrc1` (`beta-pypi`) and does not upload the final, so pip's default install stays
on the last final version. The tag and the committed pyproject still have to agree
before that rewrite.

`.github/workflows/release-cli.yml` and `release-fleet.yml` each build one package, **refuse
when the tag and the pyproject version disagree**, run `twine check`, and upload through PyPI
trusted publishing. Bump the version first — `cli-bump` for `cli/pyproject.toml` and
`cli/uv.lock`, `fleet-bump` for fleet — the tag does not set it, it asserts it.

**For fleet, bump with the script, not by hand** (GRPH-2526):

```bash
python3 scripts/graphban_release.py fleet-bump 0.3.1rc1   # a Beta cut
python3 scripts/graphban_release.py fleet-bump 0.3.1      # a final with no Beta
```

One change writes `fleet/pyproject.toml`, `fleet/uv.lock`, gbagent's row in
[fleet-adapters.md](fleet-adapters.md), and `RELEASED_WITH` in
`fleet/src/gbfleet/server_compat.py` — the box CalVer a gbfleet refuses to run below
([upgrading.md](upgrading.md)). `RELEASED_WITH` becomes the first published CalVer that
carries the backend changes since the previous fleet tag, and never moves back. The command
refuses while those changes are in no published CalVer; publish that CalVer first
([release.md](release.md)). `release-fleet.yml` runs `check-fleet-tag`, which refuses a
`fleet-v*` tag whose `RELEASED_WITH` is older than that CalVer and names both versions — a
version bumped by hand is caught there, and running `fleet-bump` with the same version fixes
it.

**Two workflow files, and that is a PyPI constraint before it is a preference.** Warehouse's
`PendingGitHubPublisher` has a unique constraint on `(repository_owner, repository_name,
workflow_filename, environment)` — and **not** on the project name. So one repository
publishing two projects through one `release.yml` and one environment cannot register the
second publisher at all; the tuple is already taken. It is also what PyPI's security model
asks for: *"isolate responsibility to the smallest (and least-privileged) possible separate
workflow"*. The environments are separate too (`pypi-cli`, `pypi-fleet`), so approving one
release is not approving the other.

The refusal is not fussiness. A version number on PyPI **can never be reused**: a wrong one
published once is published forever, and the only remedy is another number. Everything the
workflow does before uploading exists to make that impossible.

## A release needs a full CI pass (GRPH-3613)

`publish` refuses a CalVer cut unless CI passed in full on the commit it packs, or on the commit
below it when this one differs only by the version stamp (the four files `stamp` writes, nothing
else). Required, from the commit's check runs: every Backend SQLite shard (3) and Postgres shard
(4), the web tests + build, the CLI tests, the fleet supervisor tests, the Windows fleet shards (3)
and Windows CLI tests, and the `CI` gate. A suite that is missing, failed or skipped makes the
refusal list it by name. This runs under `--dry-run` too, before anything is tagged.

CI skips an area when nothing in it changed. A skipped suite counts only if you name an earlier
commit whose green run of it covers it. That commit must be an ancestor of the commit whose run
counts, and no file in that suite's area (the `changes` filters in `.github/workflows/ci.yml`)
may have changed between the two. A named pass is refused for a suite that did not run unless
GitHub reported the job as skipped. It is also refused when that suite's filter cannot be read
from `ci.yml` (renamed, empty, or written in a form the script does not parse): an area that
cannot be compared is not treated as unchanged. The refusal has one entry for each skipped suite,
with a ready `--prior-pass` argument for the newest earlier commit that qualifies, or a statement
that none does:

```bash
python3 scripts/graphban_release.py publish --prior-pass 'CLI tests=<commit>' --prior-pass 'Windows CLI tests=<commit>'
```

The suite is one of the labels printed in the refusal. Named passes are printed and written into
the release notes. To publish without a full pass, an owner passes `--override-by <name>
--override-reason "<why>"`. Both are required; the release notes end with
`Full CI pass overridden by <name>: <why>`. Uploading onto an existing release appends that
line to the notes already on GitHub. Those notes are read first; if `gh` cannot read them,
`publish` stops before uploading anything, because editing would replace them with the one line.

## A release needs its tasks done

`publish` reads the status of the tasks in the release from Graphban and refuses if one is
not `done` or is marked `partial`. Each read waits up to 60 seconds and is tried twice. If
the server still does not answer, the release is refused and the message says how long it
waited. That run tagged nothing, so run `publish` again.

## Recording a release with Graphban

`publish` records each box release it publishes (GRPH-3489): after the GitHub Release exists it sends
the version, tag, commit, publish time and the commits in the release (`git rev-list <previous
tag>..<tag>`) to Graphban. Fleet and CLI releases are published by pushing `fleet-v*` / `cli-v*`
tags; those workflows cannot reach Graphban, so recording them is the manual `record` step above.
The previous tag is the previous tag of the same family. A tag of no known family is refused
rather than recorded as the whole history. "Released" means published; it does not mean an install
runs it. A task is in a release when its merge commit is in that list. A merged task with no merge
commit on record reads `unknown`, never unreleased or released by a guess.

If recording fails the release stays published. The command prints a warning and
`python3 scripts/graphban_release.py record <version>` to run it again; repeating a record for the
same version never makes a second release. A later `record` uses the tagged commit's date as
`published_at`.

Another project's release tool uses the same call. The caller sends the commit list, so a private
repository or a Graphban server with no access to it still records correctly:

```bash
curl -X POST "$GRAPHBAN_URL/api/projects/$PROJECT_ID/releases" \
  -H "X-API-Key: $GRAPHBAN_API_KEY" -H "Content-Type: application/json" \
  -d "{\"version\": \"1.4.0\", \"tag\": \"v1.4.0\", \"commit\": \"$(git rev-parse v1.4.0^{commit})\",
       \"published_at\": \"$(date -u +%FT%TZ)\",
       \"commits\": $(git rev-list v1.3.0..v1.4.0 | jq -R . | jq -s .)}"
```

The key needs the `write` scope on that project. Read the result with
`GET /api/projects/$PROJECT_ID/releases/1.4.0` and `GET /api/projects/$PROJECT_ID/release-tasks`.

## Roll out a new gbfleet: one canary host first

Publishing is not the end of a fleet release. After the PyPI check — `pip index versions
graphban-fleet` (or the project page) shows the new version — roll it out to **one drain
host first**, never to every host at once (GRPH-2618). `fleet-bump` prints this step as its
last line.

1. **Upgrade the canary.** Pick one drain host — the canary — and upgrade gbfleet there
   only. Every other host stays on the previous version.
2. **Watch one full `--line` cycle.** Run, or wait for the service to run, one complete cycle
   of a `--line` drain on the canary: the run kind with no single PRD, which reads every
   scope a line holds (cross-project waits included). A `--prd` wave does not exercise those
   passes and does not count. A cycle takes about two minutes.
3. **Read its exit.** It passes on `idle`, `idle-with-waits`, or a cycle that seated a child
   on work. It fails on `stall` (the watchdog's `no progress … last action: …`), `stalled`,
   `server_error`, `config`, or a traceback.
4. **Only then upgrade the other hosts.** They wait until the canary passes. A failed canary
   is one host to pin back to the previous version (`pip install graphban-fleet==<previous>`)
   and a fix to tag, not a fleet to recover.

Why: gbfleet 0.18.75 was tagged and installed on every drain host on both machines in one
step. Its new cross-project wait pass killed every `--line` and `--drain` run for hours
(GRPH-2614). One `--line` cycle on one host would have shown `stall … last action: start`
in two minutes, before the rest were upgraded.

## Downgrading: let running children finish first

Before going back to an older fleet version, let every running child finish (or stop it
yourself). A supervisor records each child's start time in the roster, and the format of
that token changed: since 0.18.78rc24 it is a `utc:`-tagged reading taken under `TZ=UTC`
and `LC_ALL=C`, where 0.18.78rc23 and earlier wrote the untagged `ps lstart` text in the
reader's own timezone and locale. The newer fleet reads both forms (GRPH-3302), but rc23
and earlier cannot read the new tagged token — they compare the two as different strings
and conclude the pid was reused. The child is then treated as exited: its work present at
that moment is committed once as a salvage, its worktree folder is removed while the child
is still running in it, and it is dropped from the roster (GRPH-3317). The process is not
killed, but nothing supervises it afterwards — no time limit, no lease renewal — and
whatever it does after that one commit can be lost with the folder. A child that has
already finished is salvaged correctly.

A downgrade with no child running is safe. Drain first, then downgrade.

## Major versions and their release notes

Both workflows also run `scripts/graphban_release.py check-major-bump <tag>` before they
build, and a refusal publishes nothing (GRPH-2524). It compares the tag with the highest
earlier `fleet-v*` / `cli-v*` tag:

| The tag is | What it is held to |
| --- | --- |
| not a major bump (`1.4.2` → `1.5.0`) | nothing — no notes file is needed |
| the 1.0 cut (`0.x` → `1.0.0`) | notes that link [stability.md](stability.md), which says what 1.0 freezes |
| a later major (`1.x` → `2.0.0`) | notes with a `## Breaking` section that lists each breaking change |
| a major bump to anything else (`0.18.74` → `2.0.0`, `1.4.2` → `2.1.0`) | refused: a major lands on the next `N.0.0` |

**The notes are a file: `docs/release-notes/<tag>.md`**, for example
`docs/release-notes/fleet-v2.0.0.md`, read from the tagged commit — so they are merged before
the tag is pushed, in the PR that bumps the version or one beside it. Not the annotated tag's
message: `git tag -a -F notes.md` deletes every line that starts with `#`, the `## Breaking`
heading included.

[stability.md](stability.md#breaking-changes) says what counts as a breaking change. A
`## Breaking` heading with nothing under it is refused like a missing one. Each refusal names
the file to add or the tag to push instead. To try notes before they are merged:

```bash
python3 scripts/graphban_release.py check-major-bump fleet-v2.0.0 --notes draft.md
```

No earlier tag in sight for a `1.x`-or-later tag is refused as unmeasured rather than passed
as a first release; `git fetch --tags origin` and run it again.

## The one-time setup, which cannot be automated from here

Trusted publishing is an act on a PyPI account, so a workflow cannot arrange it. For **each**
project — `graphban-cli` and `graphban-fleet`:

1. **<https://pypi.org/manage/account/publishing/>** — the ACCOUNT-level form, not the
   project one. A project's *Publishing* tab only exists once the project does, and neither
   of these has been uploaded yet; the account form is where a publisher for a project that
   does not exist is called *pending*.
2. For **`graphban-cli`**: owner `asc-me`, repository `graphban`, workflow
   **`release-cli.yml`**, environment **`pypi-cli`**.
3. For **`graphban-fleet`**: the same owner and repository, workflow **`release-fleet.yml`**,
   environment **`pypi-fleet`**.

   The workflow field wants the FILENAME, not the workflow's `name:`. And the two must differ
   in at least one of workflow-or-environment: PyPI's uniqueness constraint ignores the
   project name, so identical tuples are refused with the second project unable to register
   at all. Both differ here, deliberately.
4. In this repository, Settings → Environments → New environment, twice: `pypi-cli` and
   `pypi-fleet`. The names are matched exactly, by the workflow AND by PyPI.

   On each, set **Deployment branches and tags** → *Selected branches and tags* → *Add
   deployment branch or tag rule* → ref type **Tag** → `cli-v*` (or `fleet-v*`).

   **Choose Tag, not Branch.** Branch rules do not apply to a workflow triggered by a tag
   push, and the patterns are configured for each ref type separately — so a rule that looks
   right but was entered as a Branch leaves the environment unreachable and the release
   waiting on a rule that can never match. Nothing here runs on a branch push, so no branch
   rule is wanted at all.

   Optionally add yourself as a **required reviewer** (with *Prevent self-review* off, since
   you are the only reviewer) to make every publish a deliberate click.

   **Add no secrets.** Trusted publishing is OIDC: the token is minted per run and expires in
   minutes. A `PYPI_API_TOKEN` added out of habit is a long-lived credential this repository
   does not need and would have to rotate.

PyPI requires two-factor authentication on any account that uploads. If yours does not have
it, that is the first blocker rather than anything here.

Until step 1 exists for a project, its first tag fails at the upload with an authentication
error — and nothing has been published, which is the safe direction to fail in.

**"Pending" is the correct state and stays that way until the first successful upload.** It
is not a step that is still running or a configuration that has not taken: PyPI calls a
publisher pending while the project it names does not exist, and converts it to an ordinary
publisher the moment a release lands. Nothing has gone wrong if it reads pending for weeks.

## Then Homebrew

A tap, not homebrew-core: core requires notability this project does not have yet, and a tap
has no such bar. `brew install asc-me/tap/gban` once
[`asc-me/homebrew-tap`](https://github.com/asc-me/homebrew-tap) exists.

`gban` is unusually cheap to package this way. A Homebrew formula for a Python CLI normally
carries one `resource` stanza per transitive dependency, regenerated at every bump —
`graphban-cli` has **none**, so the formula is a few lines that cannot rot. `gbfleet` needs
five (httpx, httpcore, h11, anyio, sniffio + certifi/idna), which `brew update-python-resources`
generates.

Neither formula can be written until the packages are on PyPI: a formula's `url` is a release
artifact, and there is nothing to point at yet. That ordering is the reason this file has the
sections in this order.

`release-cli.yml` does not bump the formula. Its `homebrew-channel` step only prints
`homebrew_follows=true` for a Stable `cli-vX.Y.Z` tag, and `homebrew_follows=false` for a
Beta tag. The bump is a commit of `Formula/gban.rb` in
[`asc-me/homebrew-tap`](https://github.com/asc-me/homebrew-tap), after that Stable publish.
A Beta publish leaves the tap where it is.

## Release notes format (GRPH-3490)

`graphban_release.py notes` and `publish` build the CalVer release body from the **tasks**
(`GRPH-n` in each landing's title), not from GitHub labels. The Updates page reads this
format. Under `**Since <previous>**`, in this order, each block present only when it has lines:

```
**Highlights**
* fleet 0.18.12 released (#1359)
* PRD GRPH-P9: Attached boxes (completes this PRD's tasks)

**Since 2026.10.3**
**PRD GRPH-P9: Attached boxes** (completes this PRD's tasks)
- #1347 [feature] [ui] Attached box fetches its own notes (GRPH-1344)
**Fixes**
- #1348 Fix the summary pill (GRPH-1345)
**Performance**
**Other changes**
- #1359 [fleet 0.18.12] Bump graphban-fleet
**Security**
```

- **PRD heading**: one per PRD, with its title, then its changes whatever their type. The
  parenthesis is `completes this PRD's tasks` when no task of the PRD is left unfinished, else
  `adds to this PRD's tasks`. A task with a PRD and no type has no type tag.
- **Fixes**, **Performance**: tasks with no PRD, by type. **Other changes**: every other
  change with no PRD (features, chores, unknown type, no task, or a task the server does not
  know). Nothing is dropped and no tag is guessed.
- A change line is `- #<pr> [<package>] [<type>] [<area>] <title>`; tags are omitted when
  unknown. Area never decides the group. A pull request with several tasks is listed under
  each task's own heading.
- **Highlights** are `* ` lines: package releases (`fleet`, `cli`) and one line per PRD, not
  one per pull request.
- If the tasks cannot be read the notes publish as the plain `- ` list, and the command
  prints `could not read the tasks — <why>` on stderr.
- **Security**: the command asks the person publishing, on the terminal, whether to list the
  tasks marked `severity: security` under `**Security**`. Anything but yes, or no terminal to
  ask (CI), leaves the heading out; those fixes then appear as ordinary changes, unmarked,
  and the command says on stderr that they were not listed, without naming them.
