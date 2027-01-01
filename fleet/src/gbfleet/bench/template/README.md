# gbfleet template suite

Version 2.0.0 (its own semver; bump it whenever `suite.toml`, `fixture.py` or this file changes,
then refresh `hash.toml`). The tasks run against a small fixture repo that `fixture.py` builds
deterministically at run time, so a bench run never needs your code.

31 tasks: 21 build tasks (`build-*`, base `root`) and 10 review tasks
(5 planted-defect `rN-defect` expecting `bounce`, 5 clean `rN-clean` expecting `sign_off`).

Build tasks come in two families. The 6 v1 stub tasks (`mN-ref`) implement one function in
`pkg/`. The 15 v2 tasks (GRPH-3698) work on a small program, `app/` (ten modules), and come
5 per skill: a local fix (A1), a feature across files (A2) and a change with a test that can
fail (C1). Each skill has two small tasks (one source file), two medium (2 to 4) and one large
(5 or more; the large references change 5 to 6 source files). A v2 task claims one skill and
names every file its reference changes as touchpoints. The v1 tasks go when the other three
skills are added.

## Leaves covered

- A1, C2 — the check goes green (A1: 11 build tasks, C2: 6).
- A2 — the check goes green (5 v2 tasks; no predicate scores A2 yet, so it is reported unscored).
- C1 — the child's own test fails when its non-test change is reverted (5 v2 tasks).
- F1 — planted-defect review tasks (5).
- F2 — clean review tasks (5).

## Leaves not covered

A3, A4, A5, B1–B8, H1–H4, C3, E3 and F3. These need the repo suite (`gbfleet bench harvest`).

`gbfleet bench validate` refuses this template if it claims a leaf with fewer than 5 tasks.
