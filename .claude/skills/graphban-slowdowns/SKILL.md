---
name: graphban-slowdowns
description: >
  Find where a project's build time goes and name the cause of the largest
  loss, with evidence, before anyone changes anything. Use when work feels
  slow, a Flow page finding names this skill, someone asks what to speed up,
  or the user runs /graphban-slowdowns.
user-invocable: true
---

# Find where the time goes

Start from the numbers the ledger already holds, not from a guess. This skill reads and reports. It changes nothing itself: no setting, tier, workflow or test.

## Steps

1. **Read the flow summary first.** Call the `get_flow` tool (or run `gban flow`; `gban flow --json` prints the same payload) for the period in question. The default is the last 7 days. Note how many items merged, the median and the 90th percentile, and the share of hours in each stage.
2. **Check there is enough data.** If nothing merged, or `findings` is null and `findings_held` says too few items were measured, say so plainly and stop. Offer a longer period (`start`/`end`) or to come back when more items have merged. A stage shown as not measured (null) is unknown, not zero: never report it as fast.
3. **Take the largest loss.** Use the largest finding, or the stage with the largest share of hours if there are no findings. Name it in plain words with its hours and share.
4. **Open the items behind it.** Read the items the finding lists (`get_item_details`): their bounce reasons, blockers, review waits and evidence. Read enough of them to see a pattern, and say how many you read.
5. **Name a cause with its evidence.** One cause per loss, with the items and the lines that show it. If the evidence does not settle the cause, say it is not known and what would settle it.

## Where the loss is not CI

If the largest loss is rework after a bounce, waiting for a reviewer, being reviewed, or blocked items, say so and do not start on CI. A faster test barely moves a total that is mostly waiting.

- **Rework:** group the bounce reasons. A reason the builder could not act on, or a missing acceptance line, is a spec or review fix.
- **Review wait:** compare items waiting with reviewers working. Too few reviewers is a capacity fix; reviews that stall are a review fix.
- **Blocked:** a blocker with no recorded reason cannot be cleared. Name the items.
- **Merge wait:** signed off but not merged is a merge or CI fix.

Only when CI or test time is the largest loss, hand over to `graphban-ci-speed`. A red run is `graphban-red-ci`.

## Report

End with a short ranked list, largest loss first: the loss, its hours and share, the cause, the evidence, and the fix to try. Then offer to file an item for each fix (`create_item`). Do not file without a yes.

When a fix has been made and measured, compare the period before with the period after (`get_flow` with `compare`), record both numbers on the item, and propose the lesson with `add_memory` so the next run starts from it.
