# Fitting a tier scorer (GRPH-P107 S2)

A **tier scorer** is a logistic regression over an item's own stored fields that answers the
`delegation.tier` question ("will a cheap-tier child's first attempt be signed off?"). It is
fitted by a person running one script, stored as data, and pointed at by hand. Nothing fits,
replaces or wires a scorer automatically.

## 1. Fit and measure

From the box, with a frozen tier holdout file (attempt ids, one per line, or a JSON list /
`{"holdout_ids": [...]}`):

```bash
cd backend && python ../scripts/decider_calibrate.py --job tier --fit \
    --shard-ids-file tier-holdout.json --cheap-model claude:sonnet
```

- `--fit` needs `--job tier` and `--shard-ids-file`; it needs no decider endpoint.
- `--cheap-model <adapter:model>` names the tier map cell (`harness:effective_model`, e.g.
  `claude:sonnet`) the scorer is pinned to. The scorer scores every item as if that one model
  builds it. So **the pinned model must be the one the drain's `--tier cheap=` launches**.
  If `--cheap-model` is omitted and the tier map holds more than one `cheap` cell, the fit
  refuses, names the cells and stores nothing. With exactly one cheap cell, that cell is used.
- It fits (pure Python and numpy, L2-regularised, deterministic) on **every labelled first
  attempt outside the holdout file**. A first delegation the decider routed to `frontier`
  is never a cheap label, and a row in the holdout file is never in the fit.
- The cheap model of each fitted row comes from that attempt's own `attempt_telemetry` row,
  not from the tier map's current entry. It is keyed `adapter_launched:model` (e.g.
  `claude:sonnet`, not `anthropic:sonnet`), the way the tier map keys a cell and the way
  serving sends it. A row with no `adapter_launched` carries no cheap-model feature.
- It then runs the tier measure (P105 D6) on the holdout and prints the **scorer name**, the
  held-out-month **AUC**, the accept/reject **thresholds**, the **abstain band** and the
  largest coefficients. `--json` prints the same as JSON.

The scorer is named `tier-scorer-<yyyymmdd>-<8 hex of the coefficients' hash>`, so the name
pins the numbers. A scorer whose measure did not pass is still stored, with `s0.pass` false and
the reasons; it must not be gated as passed.

## 2. Where it is stored

In the `tier_scorers` table (see [data model](data-model.md)): feature names, means, scales,
coefficients, intercept, the cheap `adapter:model` it was measured against, the `corpus` (fit
row count, holdout row count, date range, hash of the holdout ids file) and the `s0` result.

## 3. Pointing the role at it

Fitting does not wire anything. A person switches a passing scorer on.

**In Settings** (This box → AI providers → Decider pointers): the `delegation.tier` row lists
every stored scorer with its AUC and gate. A scorer whose gate passed has **Use this scorer**.
It creates a `tier_scorer` credential in the scope if there is none, and it points the
project's `delegation.tier` role at the scorer. The head, `calibrated_head`, thresholds,
abstain band, `gate_passed` and `cheap_model` all come from the scorer's stored `s0`, so nobody
types a number. A scorer whose gate did not pass has no such action. The row then marks the
scorer **in use** and offers **Turn off**, which clears the project's `delegation.tier` pointer.
If the scorer's `cheap_model` is not a cheap cell in the project's tier map, the row says the
scorer is **inert** and names both models. Delegation then falls back to today's rule, as
`_decider_tier` already does.

The same action over the API is
`PUT /api/platform/credentials/decider-roles/tier-scorer?project_id=<p>` with
`{"name": "<scorer name>"}`. `DELETE` on the same path turns the pointer off.

**By hand, as an alternative:**

1. Create a credential of kind `tier_scorer` (it is accepted on `delegation.tier` only).
2. `PUT /api/platform/credentials/decider-roles` with
   `{"roles": {"delegation.tier": {"credential_id": "<that credential>", "head": "<scorer name>",
   "thresholds": {"accept": <accept>, "reject": <reject>}, "abstain_band": [<low>, <high>],
   "gate_passed": true, "calibrated_head": "<scorer name>", "cheap_model": "<cheap adapter:model>"}}}`,
   copying the numbers the script printed. See the [API reference](api-reference.md).

Replacing a scorer means fitting a new one and pointing the role at its new name; the gate
re-opens whenever `head` and `calibrated_head` differ.

## 4. What leaves the box (cross-install contribution)

When the operator has turned on capability contribution (Settings → Sync, the same
`telemetry_share` toggle as the capability rollups — there is no second toggle), the nightly
contribution also carries a **weekly savings rollup** (GRPH-2304). With the toggle off nothing
is sent.

Each row is one week, one scorer and one cheap/frontier model pair, and carries exactly:

- `week` (ISO week of the routed attempt's finish);
- `scorer_hash`, the sha256 of the scorer name. The name pins the coefficients, so a refit is
  a new hash; the holdout share is not part of the scorer and does not change it. Attempts
  recorded before scorer heads were kept carry no scorer and are not sent;
- `cheap_model`, `cheap_binary_version`, `frontier_model`, `frontier_binary_version`: the
  `adapter:model` string and binary version each tier ran on. A change to either starts a new
  row, so a cheap model swapped mid-week splits that week in two;
- per group, routed (`routed_*`, `tier_source = decider`) and holdout (`holdout_*`): `n` first
  attempts, `signed_off` items, and `wall_seconds` and `tokens` summed over every attempt on
  those items. Raw sums only; an unreported figure adds 0.

No item, path, project or scorer name leaves. The sync page lists the rows the last post sent.

The hosted platform pools the rows across contributors and serves one savings figure in
`GET /api/platform/snapshot` under `savings`. Each box is one independent contributor, and no
cross-box dedup is attempted (the figure says so). PRD-38 D13's floors are checked per week:
a week enters the figure only with at least three contributors that have n ≥ 5 of their own
that week (a contributor with no attempts that week does not count), week n ≥ 20, and no
contributor above 60% of it (exactly 60% passes). The figure pools the weeks that pass and
counts the rest as `weeks_withheld`; with none passing it is null. `n` leaves as a band.
A box's rows are unique on week, scorer hash and model pair (a walk back to an earlier pair
folds into that row), and an accept that repeats a key is refused with 422.
