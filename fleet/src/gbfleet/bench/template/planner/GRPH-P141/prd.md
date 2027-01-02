<!-- graphban-corpus GRPH-P141 baseline v1.0 -->

## Problem

Decompose turns each PRD section into one item, and a drain hands each item to one child at the tier the scorer picks. When a section spans a migration, backend services and routers, fleet, CLI and web, that one item is too big for the cheap and frontier tiers, and too small to be worth its overhead.

What that cost on 2026-12-22, read from the box drain log and the ledger:

- GRPH-2632 (P134 "Tokens for drain hosts", about 1,400 lines across 38 files) took 8 attempts and about 15½ hours from first delegation to merge. Children were building for about 5 of those hours. qwen4-max at tier frontier hit the 90-minute wall clock twice. grok at tier s finished it.
- GRPH-2719 (P137 "Sessions", about 1,000 lines across 20 files, from migration to web panel) hit the wall clock on its first attempt at tier frontier.
- Most of the time went to per-item overhead that scales with the number of items, not with the work: a CI run per push behind a 30–60 minute queue, a merge from main and a conflict each time main moved, touchpoint holds, and a review round trip per bounce.
- Inside one big item, most of the edits are small and mechanical: a test file, a schema field, `api.ts`/`queries.ts`/`types.ts` plumbing, regenerated docs and agent READMEs. A frontier model spends its budget on them, and a cheap model fails the item because it cannot hold the cross-cutting part.

The code graph already knows the work at the right grain. Touchpoints are `file::symbol` paths (`backend/app/routers/apikeys.py::revoke_key`), reservations and collision clusters work at that grain (PRD-132), and `get_code_map`/`code_neighbors` say what each symbol touches. Decompose does not use that structure to shape the work: it stops at one item per section.

## Goals

- Decompose maps each PRD section onto the code-graph symbols it will touch, and groups them into blocks: a block is the smallest set of symbols that has to change together to deliver an acceptance clause.
- One frontier child, the block parent, owns each block: it plans, makes the cross-cutting changes (migration, service contract, wiring), and hands each small piece to a cheap subagent with a few `file::symbol` touchpoints.
- A block ships as one branch, one PR, one CI run and one independent review, so per-item overhead is paid once per block, not once per piece.
- Each piece is recorded in the ledger as a child item of its block, so the tier scorer keeps learning which model does which kind of work.

## Non-goals

- Changing who may review or merge. Review independence, sign-off and the merge gate stay as they are; a block is reviewed like any item.
- Removing the one-item-per-section path. A section that fits one child stays one item.
- A new model or vendor. Tiers keep their current adapters; this changes what each tier is handed.
- Cross-repository blocks. A block lives in one repository.

## Blocks from the code graph

1. For each section, decompose lists the code-graph symbols the section's acceptance clauses need: existing symbols it changes and new ones it names (a new module, migration or route), each as a `file::symbol` path.
2. It groups those symbols into blocks by acceptance clause and by the graph's edges. A clause and the symbols it needs form one block, and two blocks that share a symbol become one.
3. Each block records its acceptance clauses, its full touchpoint set (the union of its pieces), and its pieces. Each piece is a few symbols with one stated job ("add `DrainToken` model and migration 0297", "test `rotate_key` revokes outstanding tokens").
4. A section whose block is one piece stays a plain item, as today.
5. When the graph cannot place a symbol the section needs, decompose says so on the proposal and does not guess a path. The block still goes out, with that piece marked unplaced.
6. Owner decision (2026-12-22), unplaced pieces: The frontier block parent keeps any unplaced piece for itself, names the path in the piece's child item, and never hands it to a cheap subagent. The planner is asked only if the parent can't place it either. The rest of the block keeps going.
7. Owner decision (2026-12-22), piece size: A piece has one job and is checked by one test or one generated-file check. It stays in one layer, at most 3 files including its test. Its brief lists the code-graph neighbours it needs. The parent raises a piece's tier when the scorer's record for that kind of piece on cheap is below the floor. Anything bigger is the parent's own work.
8. Owner decision (2026-12-22), layers: Layers are: migration+model, service, router/schema, fleet module, CLI, web data (api/queries/types), web component, docs/generated. A model plus its migration is one layer; a model plus a router is two pieces. The 3-file cap is a hard limit on top.
9. Owner decision (2026-12-22), the check: Each piece names its check. A test, which counts in its 3 files or is an existing test the piece names. Or a generator run, which passes when regenerating from the piece's commit gives an empty diff, like the existing generator tests. A piece without a named check isn't handed out.

## The block parent

1. A drain delegates a block to one child at tier frontier or higher. The child is the block parent: it holds the block's branch and worktree, its reservation and its claim.
2. The parent builds the cross-cutting pieces itself and delegates the rest. It decides the order, and it may take back a piece a subagent failed.
3. The parent's wall clock is longer than an item child's and is set per block from its size. A block parent that stops (wall clock, crash) is salvaged like any child, and the next parent resumes from the branch with the record of which pieces are done.

## Subagents

1. A subagent gets one piece: its job, its few `file::symbol` touchpoints, the block's relevant acceptance clauses, and the parent's notes. It works in the block's worktree and commits to the block's branch.
2. Pieces that run at the same time have disjoint touchpoints, using the same collision check that keeps items apart (`collision_clusters`). Pieces that share a symbol run one after another.
3. A subagent runs at tier cheap unless the parent marks the piece for a higher tier.
4. A subagent that edits outside its piece's touchpoints is stopped and its piece goes back to the parent. That is the same gate that holds a PR today, applied inside the block.
5. The code-graph neighbours in a piece's brief are read-only context. A subagent that finds a neighbour must change for its piece to work does not edit it: it stops, and the piece goes back to the parent under item 4. The parent then widens the piece or makes that change itself. The block branch is not gated between pieces. Only the block's final head is, by CI and review (Review and merge, item 4).

## Review and merge

1. A block opens one PR when every piece is done and the parent hands it to review.
2. The reviewer reviews the block against the block's acceptance clauses, and each piece's child item names the commits that delivered it, so the reviewer can read piece by piece.
3. A bounce names the pieces it applies to. The parent reworks those pieces or hands them back to subagents; finished pieces are not redone.
4. Consistency after a bounce comes from the existing merge gate, not from re-running finished pieces. CI's `suite_green` and the reviewer's sign-off attest the block's final head, so a reworked piece that breaks a finished one fails CI or review on that head and is bounced again. Finished pieces are re-run only when a bounce names them.

## Ledger and telemetry

1. Each piece is a child item of its block: its own touchpoints, tier, model, attempts, tokens and outcome. A block item is done when its review signs off; its pieces close with it.
2. The tier scorer's measured cells keep coming from pieces, so a cheap model's record on "add a schema field" is measured on that work, not on the whole block.
3. The drain log and the item page show a block's pieces and which are done, running or waiting.

## Acceptance

### Blocks from the code graph
- Decompose on a PRD whose section spans a migration, backend, CLI and web proposes one block with that section's clauses, its pieces, and `file::symbol` touchpoints for each piece.
- Two candidate blocks that share a symbol are merged into one block.
- A section whose work is one piece is proposed as a plain item, as today.
- A symbol the graph cannot place is listed on the proposal as unplaced, and no path is guessed for it.

### The block parent
- A drain delegates a block to one child at tier frontier or above, which holds the block's branch, claim and reservation.
- A block parent that is stopped by its wall clock is salvaged, and the next parent resumes from the branch with finished pieces left done.

### Subagents
- Two pieces with disjoint touchpoints run at the same time in one block; two that share a symbol run one after another.
- A subagent runs at tier cheap unless its piece is marked for a higher tier.
- A subagent that edits a file outside its piece's touchpoints is stopped, and the piece returns to the parent.

### Review and merge
- A block opens one PR when all its pieces are done, and its review is against the block's acceptance clauses.
- A bounce names its pieces, and only those pieces are reworked.

### Ledger and telemetry
- Each piece is recorded as a child item with its own tier, model, attempts, tokens and outcome, and closes when its block is signed off.
- The tier scorer records measured cells for pieces, not for the block as a whole.
- The item page and the drain log show each block's pieces as done, running or waiting.
