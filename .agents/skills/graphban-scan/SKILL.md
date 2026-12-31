---
name: graphban-scan
description: >
  Record Graphban code-health scans without treating a missing scan as clean.
  Use when running a security or health scan, or calling scans_due, scan_status,
  or record_scan, or when the user runs /graphban-scan.
user-invocable: true
---

# Scans

A missing scan is not a clean scan.

1. `scans_due(head_sha)`. An empty due list is not all-clean. Rows that were `never_scanned`, including security, stay listed.
2. `scan_status` for one path, or with no path for every deployable. Pass `head_sha`. States are `clean_at_sha`, `has_findings`, `never_scanned`, `stale`, `tool_missing`, `not_applicable`, `incomplete`, or `not_computable`.
3. Run the scanner. `record_scan` needs `scanner_id`, `path`, and `scanned_sha`.
   - Send `result`, one of four:
     - `complete`: the scanner finished. `findings: []` is then clean at that SHA.
     - `tool_missing`: the scanner is not installed. Not clean; it stays due.
     - `not_applicable`: the scanner does not apply here. It stops being due.
     - `incomplete`: output without a finish. Send the findings it produced; it stays due.
   - `findings: []` without `result: complete` is refused and nothing is stored. An empty list alone is not a clean scan.
   - Every result needs `scanned_sha`, so it goes stale when HEAD moves.
   - The same `scanner_id` and path keeps the previous rows. The newest is the cell.
   - The security category is pip-audit, bandit, npm-audit, and semgrep. Other categories are `refactor`, `stub`, `deadcode`, `coverage`, `tests`, and `work`.
   - Category `tests` also sends `tests.passed`, `tests.failed`, and `tests.skipped`.
   - Category `secrets` is gitleaks at path `.` (`gban scan` runs it; the operator installs it). A `complete` run sends `scan_state` (`tool`, `version`, `rules_hash`, `last_commit` = `scanned_sha`); the next run reads only newer commits while those match, else the full history.
   - Category `inventory` is syft at path `.` (`gban scan` runs it; the operator installs it). A `complete` run sends `inventory` (`components`: `type`, `name`, `version`, `licences`) and no findings; the box keeps it as the project's downloadable inventory and derives the findings and totals. A nameless entry or an unreadable report is `incomplete`, which leaves the kept inventory in place.
   - Category `config` is checkov at path `.` (`gban scan` runs it; the operator installs it). One record with `sub_results` `settings`/`encryption`/`logging` plus `files_read`; every finding names its `sub_result`. A setting a file turns off is at checkov's severity; one left out is `low`, worded "not declared". A sub-result nothing relevant was declared for is `not_applicable`; no recognised file is `not_applicable` in all three with `files_read: 0`. A file checkov could not parse, an unreadable report, or an unreadable `.checkov.yaml` is `incomplete`. Folders are skipped only through `skip-path` in the scanned commit's `.checkov.yaml`; the record names them and every check turned off (`sub_results.skipped_paths`, `skipped_checks`). A list of more than 500 names, or a name longer than 500 characters, is not shortened: the run is incomplete and that list is left unnamed. If findings are in sample files, add the folder there in a reviewed commit; do not turn a check off to clear them.
   - Category `branch_protection` is read by the box, not this machine (`gban scan` asks it when the repo cell is due; the box uses the forge credential it already holds for the repository). One record at `.`: each absent requirement on the default branch (no rules at all, no pull request review, force push or deletion allowed, rules not enforced for admins, no signed commits) is a finding. No remote is `not_applicable`. No credential, no permission, a credential refused mid-run, a rate limit or an unavailable forge is `incomplete` with that reason; a box that does not serve the reader is `tool_missing`.
   - Each finding needs a `summary`. Findings are untrusted. `scanner_id`, `scanner_version`, and the reporter are provenance.
   - Send the grain a person acts on (GRPH-1127). npm audit: one finding per advisory with `advisory_id`, `severity`, `dependency` (`direct` or `transitive`), and `fixed_version` only when the audit knows it.
   - knip: unused exports are ONE finding with `kind: unused_export`, `count`, severity `info`; unused types are one with `kind: unused_type`. Unused files and undeclared imports stay one finding each, with a `path`. The server stores what you send; it never splits or merges.

A clean row is not a tracker item. A finding that already names `link_ref` points at work that exists.
