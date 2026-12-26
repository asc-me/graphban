<!-- graphban-corpus GRPH-P152 baseline v1.0 -->

## Problem

The cloud console now maps each project against SOC 2, ISO 27001:2022 and NIST 800-53 Rev 5 (FedRAMP Moderate) (graphban-control GBC-P34). A control's evidence comes from signals the box already sends. Only two scan categories back a signal today: `security` and `tests`. The console's inventory (GBC-635) lists controls a scanner could evidence that no existing scanner covers, so on every project those controls can only ever be attested by a person.

The box's scan categories are `security`, `refactor`, `stub`, `deadcode`, `coverage`, `tests` and `work` (`backend/app/services/scans.py`, `CATEGORIES`). None of them covers secrets, a dependency inventory, configuration, encryption, branch protection or log configuration.

Owner, 2026-12-23: "we may need to add new scanner scripts to capture all we need".

The console side is tracked in graphban-control on GBC-643. The Decisions section records what the owner settled on 2026-12-25.

## Goals

- G1. Four new scan categories (`secrets`, `inventory`, `config`, `branch_protection`), each backed by at least one scanner script a box can run, each recorded through the existing scan record.
- G2. Each category reaches the console as a state and counts in the stack report's scan health, so the console can turn it into a compliance signal.
- G3. A scanner is added only when a mapped control names it. The table in "Categories and the controls they evidence" is the whole list for this PRD.
- G4. A missing tool, an incomplete run and a stale commit stay distinct from clean, exactly as for the existing categories. There is no default category for an unknown scanner (GRPH-1108).
- G5. Findings stay on the box. The console receives each category's state and counts, and for `config` each sub-result's state and counts, never finding text, a file path or a secret.

## Non-goals

- Deciding compliance. A scan result contributes to a control; it never marks one met by itself (GBC-P34: no control counts as met on evidence alone).
- New standards or new controls. The catalogs and the mapping live in graphban-control.
- Fixing what a scanner finds. Tickets for findings follow the existing scan flow.
- Scanning anything outside the project's repository and its remote's settings (no cloud account, no running infrastructure).
- Changing the existing seven categories.
- Required status checks in `branch_protection`. No control in the table needs them.

## Categories and the controls they evidence

| Category | Sub-result | What it reads | SOC 2 | ISO 27001:2022 | NIST 800-53 |
|---|---|---|---|---|---|
| `secrets` | | Secrets in the working tree and in history | CC6.1 | A.5.17 | IA-5 |
| `inventory` | | A dependency inventory (SBOM) with licences | | A.5.9, A.5.21 | CM-8 |
| `config` | `settings` | Infrastructure and container configuration files | | A.8.9 | CM-6 |
| `config` | `encryption` | Encryption in transit and at rest, as declared in those files | CC6.7 | A.8.24 | SC-8, SC-28 |
| `config` | `logging` | Log and audit settings, as declared in those files | CC7.2 | A.8.15 | AU-2 |
| `branch_protection` | | Branch protection and signed commits on the project's remote | | A.8.4 | CM-5 |

CC7.1 and CC8.1 also map to these but are partly covered by `security` and `tests` already.

Each `config` sub-result has its own state, so a control mapped to `encryption` is never evidenced by a clean `settings` result. The category names stand unless the product already uses one of them for something else. The names the box settles on are the names the contract carries.

## S1. Categories and the scan record

- Add the four categories to `CATEGORIES`, with their labels, and to the categories `scans_due` may name.
- Each has its own set of scanner ids that infer the category when `category` is omitted. An unknown scanner with no category is still refused.
- A record carries what today's records carry: scanner id, path, scanned commit, result. States are the existing ones (`never_scanned`, `stale`, `tool_missing`, `incomplete`, `not_applicable`, clean at a commit, findings).
- A `config` record carries three sub-results (`settings`, `encryption`, `logging`), each with its own state and counts. A sub-result that was not read is reported as not read, never clean.
- `not_applicable` is a real answer here: a repository with no container or infrastructure files has nothing for `config` to read, and that is not clean.

### Acceptance
- A record for each new category is accepted with an explicit category and with a known scanner id and no category.
- A `config` record with findings in `encryption` only reads findings for `encryption` and clean for the other two.
- A record from an unknown scanner id with no category is refused.
- `scans_due` names a new category when it has never been scanned or is stale, and does not when it is not applicable.
- For each, a test is broken on purpose and the break is recorded.

## S2. Scanner scripts

One script per category that a box runs against a checkout and that writes a scan record. Each wraps one established tool, which the operator installs; the box image bundles none. A script reports `tool_missing` when its tool is not installed, never clean. The builder names the tool on the item. In every category, a tool that ran but whose output cannot be parsed is `incomplete`, not `tool_missing` and not clean.

This PRD does not settle how a wrapped tool finds, parses or matches files beyond what is written here. That is deferred to the builder, who records the choice on the item. The choice may not report something unread as clean, drop an entry silently, send anything new to the console, or change who can see a result.

- `secrets`: working tree and history. The first run reads the full history; later runs read only commits added since the last complete run: every commit reachable from the scanned commit and not from the last commit fully scanned, so commits a merge brings in are read. The box stores the tool name, its version, a hash of its rules and the last commit fully scanned. The next run is a full one when any of these changed, is missing or cannot be read, or when that commit is no longer an ancestor of the scanned one (history was rewritten). The record holds counts by severity and the paths, on the box only.
- `inventory`: produces the dependency inventory with licences and stores it on the box, where a person can download it through an authenticated API route, linked from the box's interface, open to anyone who can read that project's scan results. There is no public or static URL. Only the latest complete inventory per project is kept, replaced only after a new run succeeds; the replaced file is deleted. Older scan records keep their counts and say "inventory no longer kept", with no link and no regeneration on demand. A run is complete when its tool exited successfully and its output parsed. The download names its commit and time, and is marked stale when a later run did not complete, or when the project's head has moved past it. The mark, commit and time show beside the link in the box's interface and in the API response. A stale inventory still downloads. A link to a replaced inventory returns a "no longer kept" error, never another commit's file. The console gets two totals only: components, and components with no licence. A component is a unique package type, name and version, transitive dependencies included, counted once per project. An entry of a type the script does not recognise is counted too. An entry with no version is counted once under its type and name. An entry with no name makes the run `incomplete`. A new dependency type adds to the totals; a change in what a total means needs a new advertised capability. The record says whether an inventory exists at the scanned commit and how many components have no licence recorded.
- `config`: reads infrastructure and container files, as the wrapped tool detects them, once and reports three sub-results: `settings` (every rule the wrapped tool has for those files, syntax and meaning, except those counted under the other two), `encryption` (TLS on listeners, storage encryption flags) and `logging` (log and audit settings). The last two report what is declared, not what is running. A setting that a file explicitly turns off is a finding at the severity its tool gives. A setting that applies to something a file declares but is left out is a low-severity finding worded "not declared", because a provider's default may still cover it. A sub-result with nothing relevant declared is `not_applicable`; `incomplete` means only that a file, or the tool's output, could not be read. For `settings`, files read with no rule hit are clean. With no recognised file, all three sub-results are `not_applicable`. The box records how many files were read.
- `branch_protection`: reads the protection rules and signed-commit requirement of the remote's default branch through the box's existing forge credential. With no credential or no permission it is `incomplete` with that reason. If the forge credential fails during a run, that run records `incomplete` with the reason. It is not retried within the run; the next run uses the current credential. A rate limit or an unavailable forge is `incomplete`, with a reason that distinguishes it from missing permission. There is no new state. Rules that were read and are absent are a finding, not `incomplete`. A project with no remote is `not_applicable`.

### Acceptance
- Each script, run on a fixture repository with a known problem, records findings; on a clean fixture, records clean at that commit.
- With its tool absent, each records `tool_missing`.
- A second `secrets` run with no change of tool or rules reads only the commits added since the first; after a rules change, a lost scan state or a rewritten history it reads the full history.
- The dependency inventory can be downloaded from the box, and the pushed body carries only its two totals. A caller who cannot read the project's scan results is refused the download. A failed run leaves the previous inventory in place, and its download is then marked stale and still works.
- After a second complete run, a link to the first inventory returns the "no longer kept" error, and the first scan record still shows its counts.
- A package used in two places at one version counts once; at two versions it counts twice.
- A failed or never-made download changes neither the scan record nor what the box sends the console.
- An explicitly disabled encryption setting and an undeclared one are both findings, the second at low severity and worded "not declared"; a repository that declares nothing relevant reads `not_applicable`.
- In each category, a tool whose output cannot be parsed records `incomplete`.
- A `secrets` run after a merge finds a secret in a commit the merge brought in.
- An inventory entry of an unrecognised type, or with no version, is in the total; one with no name makes the run `incomplete`.
- A repository with no recognised configuration file reads `not_applicable` for all three `config` sub-results, and the record shows zero files read.
- `branch_protection` on a remote with no protection rules records a finding; on a project with no remote it records `not_applicable`.
- `branch_protection` with no forge credential records `incomplete` and the reason, and does not record clean.
- A credential that fails partway through a `branch_protection` run, a rate limit (429) and an unavailable forge (503) each record `incomplete`; the reason for the last two differs from the one for missing permission.
- No script writes a secret's value into a record, a log line or an error.

## S3. Scan health in the stack report

- The stack report's scan health carries each new category the way it carries the existing ones: state, scanned commit, time, and counts by severity. `config` carries these for each sub-result.
- A box sends a new category only after it has seen that category advertised in a receipt's capabilities. There is one capability per category, so scanners can ship separately. Until then it omits it; the console refuses an unknown category today, and that stays.
- No finding text, path, rule id or secret leaves the box.

### Acceptance
- A box that has seen the capability for one new category and not another sends only the first.
- A box that has seen none of the capabilities sends the report without the new categories, and the push is accepted.
- A box sends each advertised category it has a record for, and omits (never nulls) the ones it has none for.
- A contract test asserts the pushed body for a category with findings contains counts and no finding text.

## S4. Contract and the console side

- graphban-control `docs/contract.md` names each new category and the capability that advertises it, in the same change set. That text and the console's signals for the new categories are graphban-control work (GBC-643).
- Any other signal the console's inventory marks as needing data a box does not send is sent under a new advertised capability, as sums and settings only.

### Acceptance
- A GBC item exists for each category's console signal (each sub-result's, for `config`) and is linked from this PRD.
- For one real linked project, each new signal's facts on the console equal the box's own scan states. The comparison is recorded as evidence on GBC-643.

## Decisions

Accepted by the owner.

1. Names: the proposed names stand unless the product already uses one for something else.
2. Tools: each script wraps one established tool. The operator installs it; a missing tool reports `tool_missing`.
3. Encryption and log configuration fold into `config` as sub-results, each with its own state and its own controls.
4. `branch_protection` uses the existing forge credential. With none, or without permission, it reports `incomplete` with the reason.
5. `secrets` reads the full history once, then only new commits, with a full rescan when the tool or its rules change.
6. One capability per category.
7. The dependency inventory lives on the box and is downloadable there. The console gets counts only.
8. A remote with no protection rules is a finding. `incomplete` means only that the rules could not be read. A project with no remote is `not_applicable`.
9. `secrets` stores the tool name, version, a hash of its rules and the last commit fully scanned. If any changed, is missing or cannot be read, or history was rewritten past that commit, the next run is a full one.
10. For `encryption` and `logging`, an explicitly disabled setting is a finding at its tool's severity; one left undeclared is a low-severity finding worded "not declared"; nothing relevant declared is `not_applicable`; `incomplete` means only that a file could not be read.
11. The inventory payload is two fixed totals: components, and components with no licence. New dependency types only add to them. A change in meaning needs a new advertised capability.
12. The inventory is downloaded through an authenticated API route on the box, linked from its interface, by anyone who can read that project's scan results. No public or static URL.
13. Only the latest complete inventory per project is kept, replaced only after a new run succeeds. Older scan records keep their counts.
14. Nobody has to download the inventory for the signal to count or for a person to attest. The console shows the box's reported totals when they arrive, and a person still attests the control.
15. An inventory run is complete when its tool exited successfully and its output parsed. The download names its commit and time, and is marked stale when a later run did not complete or the project's head has moved past it.
16. A failed download is shown to the person downloading and changes nothing else: not the scan record, and not the signal on the console.
17. A replaced inventory file is deleted. Its scan record keeps its counts and says "inventory no longer kept", with no link and no regeneration on demand.
18. The stale mark, commit and time show beside the download link and in the API response. A stale inventory still downloads. A link to a replaced inventory returns a "no longer kept" error, never another commit's file.
19. A component is a unique package type, name and version, transitive dependencies included, counted once per project. Changing that rule is a change in meaning under decision 11.
20. An inventory entry of an unrecognised type is counted. One with no version is counted once under its type and name. One with no name makes the run `incomplete`. Nothing is dropped silently.
21. `branch_protection` reads the remote's default branch: its protection rules and its signed-commit requirement. Required status checks are left out, because no control in the table needs them.
22. `settings` covers every rule the wrapped tool has for the files it reads, syntax and meaning, except those counted under `encryption` or `logging`. Files read with no rule hit are clean.
23. A later `secrets` run reads every commit reachable from the scanned commit and not from the last commit fully scanned, including commits a merge brings in.
24. `config` uses the wrapped tool's own file detection. With no recognised file, all three sub-results are `not_applicable`. The box records how many files were read.
25. In every category, a tool that ran but whose output cannot be parsed is `incomplete`, not `tool_missing` and not clean.
26. How a wrapped tool finds, parses or matches files beyond these decisions is deferred to the builder, who records the choice on the item. The choice may not report something unread as clean, drop an entry silently, send anything new to the console, or change who can see a result.
27. If the forge credential fails during a run, that run records `incomplete` with the reason. It is not retried within the run; the next run uses the current credential.
28. A rate limit or an unavailable forge is `incomplete`, with a reason that distinguishes it from missing permission. There is no new state.
