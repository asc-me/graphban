---
name: graphban-review
description: >
  Review a Graphban item you did not build: claim_review, sign_off, or bounce.
  Use when reviewing, signing off, or bouncing an item, or when the user runs
  /graphban-review.
user-invocable: true
---

# Review

Review is a second person. `claim_review` refuses the builder.

1. `claim_review`. `claimed: false` means the item is yours, or it needs `gh` or `human-only` you did not declare. Stop on that item.
2. The diff is the `branch` on the claim. Read that branch. A review does not orient the whole repo.
3. `sign_off` needs `evidence` and the `commit` SHA you reviewed. It refuses the builder, and it refuses the delegation's `delegated_by`. Above the effort bar it also refuses without a `sabotage` receipt: something broken on purpose and caught by a test. `tests_failed` of zero means the test cannot fail.
4. `waive` is `{predicate: reason}` for a check that could not run. A check that ran and failed stays failed. The field does not clear it.
5. `bounce(id, reason, kind)` sends it to `next`. The author keeps the worktree for one lease, then the fleet can take it. The person who delegated the item may bounce it. They may not sign it off. Set `kind`: `defect` when the work is wrong or unproven (red suite, unmet acceptance point, a test that cannot fail, base conflict, undeclared file, broken migration, secret in a commit); `record` when only the record is incomplete (missing evidence, PR link or attestation, naming or format). A bounce without `kind` counts in no review gate row.
   Set `failure_class="delivery"` when the only defect is a conflict with the base, a red CI job unrelated to the diff, or a scan finding that is a false positive. That bounce keeps the tier and spends no capped S attempt. Omitted, a bounce is stored as `work`.
6. When the item cites a PRD, call `prd_acceptance` with one `view`. Those views describe what happened. They do not report complete. `get_prd` for the whole body is an edit, not a review. Authoring is `graphban-prd`.

Test scope follows the project's mode, which the delegation brief states. `agent_targeted`: read CI's `suite_green` for the head, rerun the targeted tests and do your own sabotage, without rerunning full suites. `agent_and_pr`: rerun the full suites per `AGENTS.md`'s operating loop. `agent_full`: rerun the full suites; receipts are the proof. In every mode, a full local run is still right when reproducing a CI failure.

Read the test changes before the code. A diff that deletes, skips or loosens an existing test, raises a timeout or a budget, adds a retry, or edits CI configuration needs its reason on the item. Without one, bounce it as a `defect`. For a bug fix, run the new test against the base: a test that passes there proves nothing. A test that mocks the thing it claims to check is a test that cannot fail.

`release_item` on a review claim leaves the item in `review`. A bounce is `bounce`.
