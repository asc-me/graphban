<!-- graphban-corpus GRPH-P143 baseline v1.0 -->

## Problem

A drain lets two items that touch the same files build at the same time: a soft-lease overlap spawns anyway, and the later branch rebases at merge. Once an item moves to `review`, though, it holds its files (`_occupy_review_globs`), and the drain refuses to start any sibling that shares them: "Not spawning into work that cannot be claimed".

Measured on 2026-12-23 from the GRPH-L1 drain log (last ~20 MB):

- 211 soft-lease overlaps spawned anyway. Building in parallel already works.
- 66 cycles refused to spawn because a cluster was held by review.
- In 137 review-hold reports, the hold named no live reviewer. The item was waiting for CI's `suite_green` behind a 30+ minute queue. GRPH-2818 fixes that case.
- Holds with a live reviewer still last up to an hour (one read "lapses in 3363s"), and every sibling of the item waits that long.

When one agent builds directly, nothing waits on review: it keeps committing, and conflicts are resolved when they come. The governed loop keeps independent review and green CI on the exact head, but it does not need to stop other building while a review runs.

## Goals

- An item in review, with or without a live reviewer, does not stop a sibling that shares its files from being built.
- When the reviewed item merges first, the sibling rebases onto main. A clean rebase changes nothing about the sibling's review state.
- A rebase that conflicts is resolved by a child, and the sibling's reviewer rechecks only the hunks the resolution touched, not the whole item.
- The paths where git cannot see a conflict stay serialized.

## Non-goals

- Changing who may review or merge, or what sign-off requires. CI's `suite_green` and an independent sign-off still attest the exact head that merges.
- A merge queue that batches PRs into one CI run. That is a follow-up if rebase CI load becomes the bottleneck.
- Cross-repository holds.

## Spawning through a review hold

1. A review member's areas no longer hold its siblings for spawning. The cluster read reports the overlap the same way a soft-lease overlap is reported today: who is in review, which files are shared, and whether a reviewer is live.
2. `until` spawns the sibling and logs a contention event that names the overlap. It does not log "Not spawning into work that cannot be claimed" for a review hold.
3. Hard holds stay hard while their item is in review: Alembic migrations (`backend/alembic/versions/*`, which collide with no conflict markers) and generated files the repo regenerates (for example `backend/tests/shard_weights.json`, docs indexes, agent READMEs). The list is configured per project, with these as the default for this repository.

## Rebase after the reviewed item merges

1. When an item merges, every open sibling branch that shares a file with it is rebased onto the new main by the drain that owns it, before its next CI run.
2. A clean rebase keeps the sibling's state. If it was in review, its reviewer's claim and any recorded evidence stay, and CI runs on the new head as it does after any push.
3. A conflicted rebase is handed to a child at the sibling's tier, with the conflicting hunks and both sides' intent (the two items' acceptance). The child resolves it and pushes.
4. A sibling whose rebase cannot be resolved goes back to `next` with the conflict named in its evidence, not into a retry loop.
5. Owner decision (2026-12-23), a sibling with a live child: The drain never stashes or forces over a live worktree. It rebases a sibling only when the sibling has no live child, between builds or while in review. A child that is building rebases its own branch before its next push.
6. Owner decision (2026-12-23), a failed resolution: If the child resolving a conflicted rebase fails or times out, the branch stays at its last good head, unrebased. The item goes back to `next` with the conflict named, and the next build starts from that head and rebases first.
7. Owner decision (2026-12-23), what "the conflict named" holds: The evidence names the conflicting files and hunks and the child's reason, and keeps its partial attempt on a salvage branch that the evidence links to. The next build may read it but starts from the last good head.
8. A sibling that shares a hard-held path (Spawning through a review hold, item 3) with an item in review is never spawned in the first place, so it is never spawned and then stopped.
9. Owner decision (2026-12-23), pushing a rebase: The drain rebases only in its own worktree and pushes with `--force-with-lease` against the head it last recorded. If the remote branch moved, it does not push; it names the branch as moved by someone else and leaves it. A separate clone never loses work.
10. Owner decision (2026-12-23), clean versus conflicted: Clean means git replayed every commit with no conflict. Any logical breakage is caught by `suite_green` on the new head, which merging already requires. There is no extra semantic diff check.

## Re-review of conflicted hunks

1. After a conflicted rebase, the sibling's review evidence records which hunks the resolution changed (file and line ranges on the new head).
2. If the sibling was already signed off, the sign-off no longer attests the new head. The sibling returns to review with only those hunks marked for recheck.
3. A reviewer's sign-off on a rebased head names the rechecked hunks. The existing gate still requires `suite_green` on that head.
4. A clean rebase of a signed-off item needs a new `suite_green` on its head and no new review.
5. Owner decision (2026-12-23), how the reviewer sees the hunks: The file and line ranges and the resolution diff go in the item's evidence and in the reviewer's brief, and the drain posts a PR comment that lists them. This PRD adds no new UI for it.
6. Owner decision (2026-12-23), the record: A `recheck` evidence entry on the item carries the new head commit and a list of {path, start_line, end_line}. The reviewer's brief carries the same list. That entry is the contract.
7. Owner decision (2026-12-23), which PR: A rebase is a push to the sibling's existing branch, so the comment goes on that branch's open PR. The merged item's PR gets nothing.
8. Owner decision (2026-12-23), the diff: The brief and the PR comment also carry the resolution as a unified diff, from the pre-rebase head to the resolved head, limited to those hunks. Reviewers are agents reading the brief, so nothing depends on special tooling.
9. The line ranges are read against the commit the `recheck` entry records, not against a moving head, so they do not drift. If the branch moves again before review, the next rebase writes a new `recheck` entry for its own head.
10. Owner decision (2026-12-23), a reviewer that ignores the list: The review never stalls. A reviewer that does not name the rechecked hunks in its sign-off is treated as doing a full review of the new head, and the gate (sign-off and `suite_green` on that head) is unchanged.

## Telemetry

1. The drain log records, per merge, how many siblings were rebased, how many were clean, how many conflicted, and how many a child resolved.
2. The fleet status view shows items building on files another item holds in review, and items waiting for a conflicted-hunk recheck.

## Acceptance

### Spawning through a review hold
- A sibling sharing a file with an item in review, whose reviewer is live, is spawned. The drain logs the overlap and does not log "Not spawning into work that cannot be claimed".
- A sibling sharing a migration under `backend/alembic/versions/` with an item in review is not spawned until that item leaves review.
- The hard-hold list is configurable per project, and the default for this repository holds Alembic migrations and `backend/tests/shard_weights.json`.

### Rebase after the reviewed item merges
- When an item merges, an open sibling branch that shares a file with it is rebased onto the new main before its next CI run.
- A clean rebase keeps the sibling's review claim and evidence.
- A conflicted rebase is handed to a child with the conflicting hunks. A conflict the child cannot resolve returns the sibling to `next` with the conflict named.

### Re-review of conflicted hunks
- After a conflicted rebase of a signed-off item, the item returns to review with only the changed hunks marked for recheck.
- A clean rebase of a signed-off item merges after `suite_green` on the new head, without a new review.

### Telemetry
- The drain log records rebased, clean, conflicted and resolved counts for each merge.
- The fleet status view lists items building on files held by an item in review.
