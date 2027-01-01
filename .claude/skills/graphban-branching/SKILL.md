---
name: graphban-branching
description: >
  Choose how a repo branches and merges: measure it, compare the models,
  recommend one with its costs, and plan a trial. Use when merges conflict or
  queue, the base branch keeps breaking, someone proposes feature branches, a
  merge queue or stacked pull requests, old branches pile up, or the user runs
  /graphban-branching.
user-invocable: true
---

# Choose a branching model

A branching model fixes a few problems and causes others. Measure first. This skill reads and reports. It changes no merge rule, required check or branch without a person's yes. Opening one pull request is `graphban-ship`.

## Measure

Read the last 200 merged pull requests, or say how many there were. Read every open one. A number you could not read is unknown, not zero.

1. **Life of a change.** Hours from open to merge and lines changed: the median and the 90th percentile.
2. **Collisions.** Open pull requests that conflict now, and pairs that touch the same file. Name the files that recur. GitHub works out conflicts on request, so read an `UNKNOWN` again before you count it.
3. **Tested tree against landed tree.** For the last 40 merges, compare the git tree the last passing pull request run checked out with the tree that landed, and report how many differ. The run's checkout log names the commit; if you cannot read it, that merge is unknown. A difference does not prove the landed tree was never tested before it landed: an earlier run or a merge queue may have tested it. Call it untested only when you have checked those runs too. A head behind the base does not prove this either, because a GitHub `pull_request` run checks out a temporary merge with the base by default. Report how far heads were behind as its own number.
4. **Why the base breaks.** For each of the last 20 failed runs on the base branch: did the pull request pass, was it behind, and which step failed? A failed scan, lint or host on a pull request that was up to date is not a branching problem.
5. **Repeats.** CI runs per pull request, and how many were cancelled because the branch or the base moved.
6. **Releases.** How often, from which branch, and whether an older version still gets fixes.
7. **Rules in force.** Required checks, whether a branch must be up to date, allowed merge methods, and who owns the repo. Some hosts offer a merge queue only on some plans. Check the host's current documentation.

If waiting for CI is the largest loss, run `graphban-ci-audit` to find where the time goes and `graphban-ci-speed` to cut it, then come back. A model cannot fix a slow suite.

## Compare

| Model | Choose it when | What it costs |
|---|---|---|
| Short branches to the base | changes are small and merge within a day or so | when the base moves after the last run, the tree that lands may not be tested until after it lands |
| Require up-to-date branches | few merges a day, and the base breaks on combinations | every merge makes the other branches run CI again |
| Merge queue | many are ready at once, and the base breaks on combinations | a wait before landing. A queue that tests each entry protects the base and saves no CI time |
| Group merging: one full run for several changes | many are ready at once, and a full run is expensive | a failed group must be split to find the cause |
| Stacked pull requests | each change needs the one before it | a change low in the stack makes the ones above rebase |
| Short-lived feature branch | a few linked changes cannot land apart, even switched off | it drifts from the base. Give it an end date and merge the base into it daily |
| Release branches | an older version still gets fixes, or a release must settle while work goes on | every fix is made twice. Fix the base first, then copy it across |

Prefer landing unfinished work switched off over a long branch. Models combine: release branches sit beside any of the others.

## Recommend

Recommend one model, or keep what is there. "Keep what you have" is a full answer when the numbers show no loss a model would remove.

Give the measurements that decide it, what it costs here, and the result that would change your mind. Say which problems it will not fix, and name the skill or fix that would. If two models fit, take the one that is easier to undo.

## Trial and switch

1. Write down one measure and its value today, and what must not get worse: failures on the base, reverts, time to merge.
2. Try it beside the current rules, or on one area, for a fixed period. A check that only reports must not block a merge.
3. Compare the same measures over a similar load. If it did not help, undo it and say so.
4. Write the way back before the switch: the setting, its old value, and who can change it.

Changing merge rules, required checks or who can merge is a person's decision. Ask, naming each setting and its new value.

## Old branches

Sort every remote branch before you suggest removing any:

- **Safe to suggest:** its tip is exactly the commit its merged pull request ended on.
- **Ask about each group:** commits after the merge, a pull request closed without merging, or no pull request at all. It may be the only copy of the work.
- **Never:** the default branch, a release branch, or one with an open pull request, an open item or a live worktree.

"Merged" alone is not enough, because a squash merge leaves nothing in the base that proves the last commits landed. Give the counts and a list, then ask before you delete. Suggest that the host delete a branch when it merges, so the pile does not return.

## Report

One table of measurements with the period and sample size, then the recommendation, its cost, the trial and the way back. Label a cause as likely until a change proves it. Offer to file the work with `create_item`. Do not file without a yes.
