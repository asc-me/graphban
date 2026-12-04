# Runs

A run is one supervisor's drain (GRPH-P112). The server opens it at the supervisor's first
seat mint and closes it from that drain's `drained` / `stalled` alert (`services/runs.py`).

**Runs page.** Observe → Runs lists every run in this box's ledger, newest first, whichever
machine's supervisor ran it: name, scope (PRD or line), machine, started, ended, outcome,
items built / reviewed / bounced / merged, PR count, tokens and the exit reason. Filter by
outcome, scope and machine. `GET /api/runs` is project-scoped and read-only.

**Outcome.** `drained`, `stalled`, `stopped` or `expired` once closed. An open run reads
`running` only while one of its agents is inside presence; otherwise `ended, no exit
recorded`. A fact with no record reads `not recorded`, never a zero.

**Counts.** Built and reviewed count items whose `built_by` / `reviewed_by` is one of the run's
seat agents; bounced and tokens come from the seats' attempt telemetry; merged is built items
now `done`; PR count is built items with a recorded PR.

**Retention.** Runs are kept 90 days after they end (`LLM_SPAN_RETENTION_DAYS`), then deleted
by the boot-time pass and hidden from the list in the meantime. Agent call detail expires after
7 days (`AGENT_CALL_RETENTION_DAYS`), so an older run's timeline reads "call detail expired".
