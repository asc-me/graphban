---
name: graphban-prd
description: >
  Author, grill, decompose, or close a Graphban PRD. Use when writing a spec,
  running a grill, answer_grill, update_prd, decompose_prd, request_rebaseline,
  close_prd, or submit_verdict, or when the user runs /graphban-prd.
user-invocable: true
---

# PRDs

Approval is the grill finishing. `update_prd` cannot set `approved`.

Read with one call. `get_prd` when you will edit. `prd_coverage` for gaps: `shaped: false` is not a clean pass, `gaps` means no tasks, `empty_sections` means no substance. `prd_acceptance` with one `view` for delivery. `completeness` is the view that lists baselined sections with nothing delivered.

## Grill

`grill_prd` returns the next questions and records nothing. Ask the author. `answer_grill` with their words. `graded: false` means the grader was not asked and this answer was not judged. Call `grill_prd` again while `outstanding` remains. `complete` is the grill finishing, which is what reaches approved.

Recording an answer with `update_prd` replaces markdown and leaves the PRD in `draft`, with no turns and no dimensions.

## Edit

`update_prd(section=<the ## heading>, body=<that section>)` rewrites one section. A whole-body replace needs `base_hash` from `get_prd`. A moved hash is a refusal. `status` on this call is `draft` or `review`.

## Decompose

`decompose_prd` with `create` false first. One proposed task per uncovered section. The task carries the section's framing, so the worker does not also read the PRD. Framing sections are tasks only when `include_prose` is true. `create` true files them once the grill has approved the PRD.

A decompose bug adds the PRD body to `backend/tests/fixtures/prds/` and a rule if none catches it. Do that in the same pull request as the fix, when you file the bug. `gban prd export GRPH-Pnnn --corpus` writes the approved baseline; a later revision of the PRD does not change the file. Add the rule in `backend/tests/decompose_rules.py` only when none of the existing rules catches the miss. A separate one-PRD decompose test file is refused in review. A reviewer bounces a decompose fix whose pull request does not add the corpus file. Adding the file is required, not a recommendation.

## Rebaseline

`request_rebaseline(reason_type, reason)` in your own words. `reason_type` is `learning`, `scope-change`, or `correction`. It reopens the grill. The current baseline governs until a new one is earned. Adding a section is a new PRD. A closed PRD is refused.

## Close

`close_prd` is terminal. Every section that `completeness` says has nothing delivered appears once in `dispositions`, as `promoted` (`promote_to` `item` or `prd`) or `deferred` with a reason. After close, further work is a new PRD.

## Verdict

`submit_verdict` citations are `{kind, ref}` and must resolve. `kind` is `code` (a code-graph path), `intent` (a baseline section — what an absence finding cites), or `evidence` (an item key). A citation that does not resolve is rejected. Signing work you claimed is flagged.

## Diagrams, citations and links

A diagram is a fenced block. A ```` ```mermaid ```` fence holds Mermaid; its first line names the diagram type (`flowchart`, `sequenceDiagram`, ...). A ```` ```sketch ```` fence holds a scene as JSON: `shapes` and `arrows`, both lists. A shape has `id`, `kind` (`rectangle`, `ellipse`, `diamond`, `text` or `freehand`), numeric `x`, `y`, `w`, `h`, a `label` and a `style`. An arrow has `from` and `to`, each a shape id, and an optional `label`. Worked example:

```sketch
{"shapes":[{"id":"api","kind":"rectangle","x":0,"y":0,"w":120,"h":48,"label":"API","style":{}},{"id":"db","kind":"ellipse","x":200,"y":0,"w":120,"h":48,"label":"Database","style":{}}],"arrows":[{"from":"api","to":"db","label":"reads"}]}
```

A citation is a token in prose, a list item, a heading or a diagram label. Text in a code span or a non-diagram code fence is not read.

- `@code:backend/app/services/prds.py` cites a code-graph path.
- `@item:GRPH-12` cites an item, here or in a project reached by a live project link.
- `@prd:GRPH-P1` cites a whole PRD.
- `@prd:GRPH-P1#Goals` cites one section of a PRD, checked against its approved baseline.
- `@stack:api` cites a stack component.
- `@doc:DOC-7` cites a reference document, the preamble or a contract by document id, at its newest version.

A web link is `[text](https://example.com)`. Only `http` and `https` are links; any other scheme is plain text.

The reply to `create_prd`, `update_prd`, `put_document`, `put_contract`, and `create_item` or `update_item` with a description carries `diagram_problems` (`{block, lang, reason}` per block that cannot be drawn) and `unresolved_citations` (`{token, reason}` per citation that does not resolve). An empty list means the body was checked and nothing was found. Neither refuses the write: read them and fix the body.
