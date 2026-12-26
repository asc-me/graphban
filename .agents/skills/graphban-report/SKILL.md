---
name: graphban-report
description: >
  File a bug or feature request upstream about Graphban, Graphban Control, or
  the rules pack. Use when Graphban itself misbehaves or lacks something, when
  you would call report_graphban_issue, or when the user runs /graphban-report.
user-invocable: true
---

# Report upstream

Use `report_graphban_issue` for a defect or a missing feature in the product, not in the project you are building. A bug in the project you are building stays on that project's board.

1. Name the `component`. It is one of three; a missing or unknown one is refused before anything is sent:
   - `grph`: Graphban.
   - `gbc`: Graphban Control.
   - `gbr`: the rules pack.
2. Send a `title`, and a `detail` that says what happened or is wanted. For a bug, give the repro. Set `type` for a bug or a feature request; it defaults to `feedback`.
3. Read the reply's `duplicates` before filing again. The intake dedupes on arrival.

Filing is a choice you make. A failed tool, a crash, or a hook firing does not file a report.

Send no customer project text, ticket bodies, secrets, or deployment identity. A blank `UPSTREAM_FEEDBACK_URL` sends nothing.

A report is not a tracker item. It does not assign work or accept it onto a maintenance line.
