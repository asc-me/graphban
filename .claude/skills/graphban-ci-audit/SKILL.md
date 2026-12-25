---
name: graphban-ci-audit
description: >
  Measure where a repo's CI time goes and what its red runs were about, before
  anyone cuts a test. Use when CI is slow, queues are long, red runs feel like
  noise, someone proposes running fewer tests, or the user runs
  /graphban-ci-audit.
user-invocable: true
---

# Audit CI before cutting tests

Slow CI is often waiting, a bad host or a check that reports late. Measure first. This skill reads and reports. It does not change the workflow, the runners or the tests. One red run is `graphban-red-ci`.

## Measure

Take at least 100 finished runs, or say how many there were. Use `gh run list` and the jobs API (`gh api repos/<owner>/<repo>/actions/runs/<id>/jobs`).

1. **Time.** For each run: wall time, the longest job, the longest queue wait (`started_at` minus `created_at`), and total job-minutes. Give the median and the 90th percentile. A wall time far above the longest job is waiting, not testing.
2. **Hosts.** Group each job by `runner_name`. A job that times out on one host and never on the others is a host fault.
3. **Red runs.** Read the log of every failed job. Put each run in one class from `graphban-red-ci`, and count the classes. A log you could not read is `unread`. It is not a pass and not a guess.
4. **Repeats.** Count runs per PR branch. Compare the tree of each merge commit with the tree of the PR head that CI tested. Where they differ, the run on the base branch is testing something new.

An empty result can mean the read failed. Check one raw log before you report a zero.

## Recommend, in this order

1. **Nothing lost:** fix the host, run committed-file checks before the push and beside the tests in CI, cut queueing, split serial jobs.
2. **Coverage traded for speed:** affected tests only, or a second engine only on some PRs. For each, name what could slip through and the later full run that catches it. Trial it first: run everything, log what would have been skipped, and count the failures it would have missed.

Never recommend dropping the full run on the base branch while merges differ from what PRs tested. Never recommend deleting a test because it has not failed.

## Report

One table of red runs by class, then the timings, then the ordered list. State the period, the sample size and everything left unread. Label a cause as likely until a change proves it. A change to runners, release paths or which suites a PR runs is a person's decision: ask, and file the work once they answer.
