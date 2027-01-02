<!-- graphban-corpus GRPH-P155 baseline v1.0 -->

## Problem

The cloud console has accepted a stack report since GBC-275 (`POST /api/sync/stack`), and its compliance signals read scan health from the last report a box pushed. No code on the box sends one. The console's contract says so: "The publisher — the code on the box that builds this document and sends it — is a product (GRPH) item and is not built in this service."

So on every project the console says "The box has not sent a stack report", and the `security` and `tests` signals can never be evidenced. GRPH-P152 adds four more scan categories, and its section S3 assumes this report already goes out. S3 is blocked until it does.

Two facts about the console as it is today shape this work:

- It accepts four scan states: `has_findings`, `clean_at_sha`, `never_scanned` and `stale`. The box has four more: `tool_missing`, `incomplete`, `not_applicable` and `not_computable`. One unknown state refuses the whole report with `422`.
- It keeps whatever a category carries, finding text included. What stays private is therefore decided by what the box sends.

Owner, 2026-12-26: yes to a small PRD for sending the stack report to the cloud console, with scan states and counts only and no finding details.

## Goals

- G1. A linked box sends each synced project's scan health to the console on its normal sync, and the console's `security` and `tests` signals read it.
- G2. Only states, counts, scanned commits, times and component names and directories leave the box. Finding text, a finding's path, rule ids, notes and reporter names never do. Component names and folder paths may be sent, a lockfile's own path included, because the console requires an id and a path for each component. The path of an individual finding is never sent.
- G3. A scan that is missing, stale, incomplete or blocked is never shown to the console as clean.
- G4. GRPH-P152 S3 can add its categories to this report without changing how it is sent.

## Non-goals

- The four new scan categories in the report, and the capabilities that advertise them (GRPH-P152 S3).
- The full stack map: hosts, services, versions, providers, agents and the edges between them. The report carries the scanned components only.
- Changes to the console. The report fits the contract as it is.
- Running scans. The report says what the box already recorded.
- Pushing to a console that has not shipped `POST /api/sync/stack`.

## S1. Build the report

The box builds one document per project, `{topology, health}`, from the scan health it already computes (`backend/app/services/scans.py`, `component_health`).

- `health.components` has one entry per component of the project's posted app topology: `id`, `path` (the component's directory), `head_sha` and `categories`. The box's separate rows for one component (its lockfiles, its coverage) are folded into that component's entry, and the worst state wins. A lockfile outside every component's directory keeps its own entry.
- Worst first, the order is findings, then a state the console does not accept, then stale, then never scanned, then clean. A category whose worst row is in a state the console does not accept is left out, so a clean row never hides a blocked one.
- Each category carries `state`, `scanned_sha`, `scanned_at` and `counts` by severity, and nothing else. A category with no findings carries counts of zero.
- The document is built from a fixed list of allowed fields. A field added to the box's scan health later is not sent until it is added to that list.
- A category in a state the console does not accept (`tool_missing`, `incomplete`, `not_applicable`, `not_computable`) is left out. The console then reads it as having no scanner, which is not clean.
- `topology.nodes` lists the same components, each with `id`, `label` and kind `deployable`. `hosts`, `edges` and `empties` are empty arrays.
- A project with no posted app topology, or one that cannot be read, sends no report. An empty report would read as a project with nothing to scan.
- The categories sent are the ones the console's signals read today: `security` and `tests`, plus `refactor`, `stub`, `deadcode` and `coverage`. `work` is left out, because it lists tracker items and is not a scan.

What the console does with it, read from its code and contract on 2026-12-26:

- One category in an unknown state makes the console refuse the whole report for that project with `422`, and nothing from it is stored. The box therefore sends only the four accepted states and leaves the other categories out. The console stores other keys inside a category as they were sent, so `counts` is accepted today.
- The console keeps one report per project, and each push replaces the previous report whole. A category that was `has_findings` and is now `clean_at_sha` reads clean after the next push, and no separate resolution event exists or is needed.
- A component's `id` and directory come from the project's latest posted app topology, and a scan belongs to the component whose directory contains the scanned path. When a component is renamed or moved, the old one leaves the report, and the new one reads `never_scanned` until a scan is recorded under its new directory.

## S2. Send it on the normal sync

The sender lives beside the builder in a new `backend/app/services/stack_publish.py`. It is called from the two places a sync already runs in `backend/app/services/code_sync.py`: `push_mapped`, for a box linked with a deployment token, and `_sync_tail`, for a box linked with a sync key. The switch is one more entry in `PUBLISH_FLAGS` in `backend/app/services/projects.py`, read through `publish_enabled` in `backend/app/services/box_push.py`. It is a new column on the project in `backend/app/models/__init__.py`, added by a migration in `backend/alembic/versions/`, and it shows in `web/src/features/settings/PublishToOrgPanel.tsx`.

- The report is sent after the other per-project pushes in each sync, once per mapped project, with the same credential and project header they use.
- It is sent on every sync, changed or not, so the console's time says when the box last reported.
- A project that keeps its code graph local still sends its report, because that switch is about the graph only.
- A failed push never fails the rest of the sync. The sync result names the project and the reason, and the next sync sends again.
- A `404` for the route means the console does not serve it. The box records that as not served, not as an error.
- A report over the console's 1 MiB limit is not sent and is reported as too large. It is never cut to fit.
- Each project has a switch for sending scan health, beside its other publish switches. Sending scan health is on by default for each project, like the other publish switches, and only a linked project sends anything. Turning it off stops new reports, and the console keeps the last report it received, with its time.
- The new switch is not added to the `publishing` object of the box push, because the console refuses a whole box push that carries a key it does not know there.

## Acceptance

### S1. Build the report
- For a project whose scans have findings, the built document contains each category's state and counts, and contains none of the findings' text, paths, rule ids, notes or reporter names. The test plants a unique marker in each of those fields and searches the whole document for it.
- A field added to a category in the scan health does not appear in the document unless it is on the allowed list.
- For each of `tool_missing`, `incomplete`, `not_applicable` and `not_computable`, the category is absent from the document, and no other category's state changes.
- A component with a clean directory scan and a lockfile scan with findings reads `has_findings` for `security`.
- A component with a clean directory scan and an `incomplete` lockfile scan has no `security` entry.
- A project with no posted app topology produces no document.
- A document with every accepted state passes a copy of the console's own validation rules.

### S2. Send it on the normal sync
- A sync of two mapped projects sends one report for each, each with its own project header.
- A second sync with nothing changed sends again.
- When the stack push fails, the other pushes in that sync still complete, and the result names the project and the reason.
- A `404` is recorded as not served, and the sync reads as successful.
- A document over 1 MiB is not sent, and the result says it was too large.
- A project whose switch was never touched sends its report, and with the switch off no report is sent for it.
- A project with its code graph kept local still sends its report.
