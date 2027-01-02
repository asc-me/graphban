# Harness

**Harness** shows how each model has turned out on this project, per function and effort band.
It is history for people and for gbfleet's guidance, not a chooser: nothing here auto-routes.

> **Superseded by GRPH-P98.** The probe panel is retired: `GET /api/harness/probe/candidates` and `POST /api/harness/probe/runs` return 410, and `gbfleet bench run` replaces them. Existing probe rows stay as history under their `probe` label.

## Tabs

- **Performance**: each cell is vendor × model × capability × size band. Under the floor of
  finished attempts a rate is grey: not yet a measurement, and gbfleet is told the same. Toggle
  current-only or every version. Verdict quality counts review competence on checked verdicts,
  not builds. "Unattributed" holds finished attempts whose agent declared no vendor or model.
- **Guidance for gbfleet**: the routing guidance served to gbfleet and the grading rules
  (decided on the server; this page does not grade). It can say confidence was not served, or
  that the server sent no verdict rules.
- **Changes**: recommendation cards that suggest promoting, demoting or reweighting.
  Accepting one writes through the same profile or matrix commit a person would make. Also what
  each harness loads (skills and MCP server names posted by `gbfleet surface` or `gban doctor`;
  a harness that was not checked is said so, and a difference list is shown only once two
  lists were complete). No URLs or credentials.
- **Capacity**: Overview, Entitlements and Routing. Entitlements are needs-attention first, with
  budget left; routing decisions show what the router did with the headroom over 7 days; the
  review reserve is kept back so review is not starved by build.

## Review misses

A sign-off counts as a missed bug only when a later bug is tied to the work signed off: it names
the ticket as its cause (a `found_during` / `fixes` link, or title or description saying "caused
by", "broken by", "regressed by", "introduced by/in" the id, "<id> broke", "regression from <id>")
whether or not a file is shared, or its fix changes the same function (a shared `file::symbol`
touchpoint). A bug that only shares a file, or only mentions the id ("GRPH-1 depends on GRPH-2"),
is shown as "not known". The F2 miss rate leaves "not known" out of both the rate and `n`, and the cell
shows its count separately. The server runs the nightly pass once a day on the background
leader, and once at startup so an upgrade re-works stored checks under the current rule at
once. Each pass reads a project's items once, skips bugs outside the 14-day window before
matching their text, and logs one project's failure without stopping the others. Running it
twice changes nothing.

## Preferences

Your profile (excluded harnesses) saves as your default; a project override or policy (per-item,
per-attempt and per-period token caps) can be set or removed.

## Reading an empty result

If the catalog was not served, that is not an empty matrix. A grey cell is unmeasured, not bad.
"Never measured" ranks below available. A burn-down with no reported spend shows "nothing to
forecast", and spawns with no spend report mean the real figure is lower than shown.
Until `gban` reports a harness on this server's computer, the setup Model steps (New project, Quick start) show "No locally installed harness detected" with `gban harness install` then `gban harness serve`; a failed check reads "Couldn't check for a locally installed harness" instead.

## Related

[fleet.md](fleet.md), [prd-38-harness-telemetry.md](prd-38-harness-telemetry.md).
