---
name: graphban-ci-speed
description: >
  Make CI faster without weakening it: measure on the real runners, separate
  waiting from running, put fast checks first, time setup apart from tests,
  and change one thing at a time. Use when CI is slow, a Flow page finding
  names this skill, or the user runs /graphban-ci-speed.
user-invocable: true
---

# Make CI faster without weakening it

This skill is for a slow run. A failing run is `graphban-red-ci`. To learn where CI time goes before choosing a change, `graphban-ci-audit` reads and reports; `graphban-slowdowns` says first whether CI is the loss at all.

It assumes no language, test runner or CI host. Use the tools the project already has.

## What it never does

- Never skip or delete a test to save time.
- Never raise a timeout to save time.
- Never add a retry to save time.
- Never remove a required check to save time.

If the only way faster is one of these, stop and say so. That is a person's call.

## Steps, in this order

1. **Measure on the runners that do the work.** A laptop gives a different answer. Compare medians over several runs, because one run varies by about a fifth. One run is not a measurement.
2. **Separate waiting for a runner from running.** Queue time is the job's start minus its creation. More runners shorten only the wait. Cancelling superseded runs on a branch often shortens it more.
3. **Put checks that take seconds first.** Lint for undefined names and similar checks run first, and the test jobs wait for them. This saves the cost of broken changes. It does not make a passing run faster, and you must say so when you propose it.
4. **Time test setup apart from the tests.** Setup can be most of the work: password hashing at full cost, migrations run again for every test, databases copied per worker. Measure setup and tests separately before choosing what to cut.
5. **Split the suite by measured time per file, not by file count.** Keep the per-file timings with the split, and refresh the measurements when one part runs long.
6. **Look at the host when one machine is slow or fails alone.** Check disk commit time, free memory, disk space and free inodes. A database test timeout can be a slow disk commit, not too many workers.
7. **Before blaming a setting, read the value the running job has.** Print it from inside the job. A workflow can override what the runner sets.
8. **Run fewer tests only after the smaller set has run beside the full one and missed nothing.** Run both, log what the smaller set would have skipped, and count the failures it would have missed. The main branch keeps the full suite.
9. **Change one thing, measure again, and record both numbers on the item.** Before and after, as medians over the same number of runs. If the change did not help, say so and take it out.

## After a measured fix

Record the before and after numbers on the item. Propose the lesson with `add_memory`, naming what changed and by how much, so the next run starts from it. A change that did not help is a lesson too.
