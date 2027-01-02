# PRDs

A dedicated PRD (Product Requirements Doc) tracker with a **markdown editor**, **live
preview**, **version history + diff**, **AI drafting commands**, and **item links**.

## PRD list (`/prds`)

Each PRD row shows its id, title, linked-item chips, current version, status, and updated
date. **New PRD** opens the editor on a blank PRD. (A dialog to create one from a template or
import a `.md` file exists in `PrdListView.tsx`, but no page uses it. Importing would make the whole markdown the PRD body
(no template applied). The title would default to the file's first `# heading`, falling
back to the file name; the initial version snapshot is noted "Imported from markdown.") This is
the same path a future Google Drive sync uses for files dropped into the `PRDs/` subfolder
(see [Settings → Google Drive](settings.md#google-drive)).

| Field | Notes |
| --- | --- |
| `id` | e.g. `PRD-1` |
| `status` | `draft` · `review` · `approved` · `closed` — the first two are SETTABLE, the last two are EARNED (see below) |
| `version` | e.g. `v1.0` |
| `body` | Markdown |
| `linked` | List of tracker item ids |

### Templates

- **Standard** — a full skeleton (Overview / Goals / Non-Goals / Key Features / Success
  Metrics / Risks & Open Questions).
- **Blank** — just the title heading.

## PRD page: Read and Edit (`/prds/:id`)

The page has a header (Back to Specs, the id, the title, the status menu, the version, a
**Read / Edit** switch) over one of two views, both showing the same title and body. Edit
is the editor below. Read shows the rendered text in one column.

- **Which opens:** a draft opens in Edit for someone who can write to the project; every
  other PRD opens in Read. While access is not yet known the page shows Loading and does
  not jump from one view to the other.
- **The address:** `?view=read` and `?view=edit` choose the view; `?tab=` opens Edit on that
  tab; a heading in the address (`#heading`) opens Read at it. Switching replaces the
  address, so Back leaves the page.
- **No Edit:** a closed PRD and a person who cannot write have no Edit; `?view=edit` opens
  Read. **Snapshot** shows in Edit; **Save** shows in Edit, and in Read when there is
  unsaved text.
- **Unsaved text** lives in the open page only (no browser storage, nothing on the server)
  and survives any number of Read / Edit switches. Read shows it under "Not saved yet"
  with a **Save** button. Leaving with it asks first: a link inside the app or Back opens
  a "Stay" / "Leave without saving" dialog; closing or reloading gets the browser's own
  question. `BrowserRouter` is not a data router, so `useBlocker` is not used: the guard
  is `lib/useLeaveGuard.ts`. While text is unsaved it keeps a history entry on the same
  address, so Back asks without leaving the page. If the PRD changes on the server
  meanwhile, the text is kept and the page says so.
- **A newer draft:** an edited approved PRD is a draft row. Read says "You are reading a
  draft of the next version. Version N is the approved one." with a link to that
  version's text (from the versions the page loads) and a way back.

### Read layout

At 1100 px and wider: the outline (about 220 px), the text (at most about 75 characters a
line) and a facts column (`PrdSide` in `PrdFacts.tsx`, about 288 px). Below 768 px the
column sits under the text. A closed PRD and a person who cannot write have only Read, so
the column is where they see the facts. Edit keeps the status line, specs and design set above
the text and its Linked and History tabs, and shares the same components. The title wraps and
is never cut.

**Facts column.** Each block reads its own data (`useSpecPrd`, `usePrdVersions`,
`usePrdRequests`, `useItems`, the Specs library; no new server call) and shows only when it has
something: *Reference* (the approved version, its short hash and when it was approved, or "no
baseline" for a PRD that never froze one, so it is present whenever the facts are read; under
it, "Request a rebaseline" for people who can write to an approved PRD. The form opens in a
dialog and is no longer a bar above the text in either view. Edit shows the baseline in its
facts band, so there the button stands alone under that band), the status lines a reader used to see in the facts band
(the live hash when the PRD is not approved, the draft line, the approved line), *Design set*,
*Specs* (changed, relied on, ideas mentioned in the text being read), *Linked items* (open
ones listed; finished ones behind "N finished"), *Linked requests*, *Documents* (reference
documents and what cites the PRD), *Number changes*, and *History* (versions newest first;
selecting one opens the comparison). A closed PRD also shows its closed line and the live
question. A block that is loading says so; one that failed says it could not be read and has
Retry, which calls only that block's query. It is never shown as empty and never left out,
and a failure never hides the text or the outline.

- **Outline** (`PrdOutline.tsx`): every `##` heading in order, staying in view while the
  text scrolls. The heading being read has `aria-current`. Choosing one scrolls to it,
  moves focus there and puts it in the address (reduced motion: it jumps). A `##` inside a
  code block is not a heading. A section with open work shows how many, from the coverage
  call. Below 768 px the outline is a menu at the top that closes after a choice.
- **Anchors:** two headings with the same words: the first keeps `sectionAnchor`'s id, the
  second and later get `-2`, `-3` (`uniqueAnchors` in `lib/markdown.tsx`).
- **Comments:** an HTML comment in the body is not shown, except inside code (a fence or an
  inline code span), where it is part of the text.

## PRD editor (`/prds/:id`, Edit)

- **Scroll together** (`useScrollTogether.ts`): with the Preview tab open, scrolling the
  source brings the same section into view in the preview, and the reverse. Headings are
  matched by order, not text; a `#` line inside a code fence or comment is not a heading; with
  a different number on each side the unmatched ones move nothing. Heading positions in the
  wrapped textarea are measured on a hidden copy with the same width and font, again when the
  text or width changes (not per scroll); the scroll our own code causes is ignored. The
  "Scroll together" switch beside the tabs is on at the start and remembered in the browser
  (`gb.prd.scrollTogether`). On a phone, one pane shows at a time: the switch is hidden and
  nothing follows.
- **Assist menu:** Expand, Generate risks and Summarize are one **Assist** menu button (the
  shared dropdown menu, so arrows and Escape work). The result is added to the text and is
  not saved; the button names the one running. On a closed PRD it is disabled and says why.
  Grill stays a button of its own.

**`approved` is reached, never set.** It is earned by finishing the grill; a PATCH that
tries to set it directly is refused (`services/prds.py` — "approved is reached by
finishing the grill, not set directly"). `closed` is reached by closing the PRD out.
That is why the status dropdown offers two states and the table above lists four.

A split view: a raw **markdown editor** on the left, a **live rendered preview** on the
right (a dependency-free renderer handling headings, lists, code, bold/italic/inline-code,
rules). The header has the editable title, a **status** dropdown, the version badge, and
**Save** / **Snapshot** buttons.

### What the body must say before the grill completes

Two holds are read from the body, not the transcript. An answer in words does not
clear them. Only an edit to the body does.

- **An acceptance list** (GRPH-2219): an `## Acceptance` section whose list items
  name the sections they accept, so `decompose_prd` can file them.
- **Per-cycle drain scope and cost** (GRPH-2616). A section adds work the fleet does
  on every drain cycle when it names `fleet/src/gbfleet/until*.py`, `supervisor.py`
  or the drain loop, or says "each pass", "every cycle" or "per cycle". That section
  must state which items the work reads on a `--prd`, a `--line` and a `--drain` run,
  and how many calls each costs per cycle. A `--line` or `--drain` run has no single
  PRD, so say what bounds the items read there. GRPH-P130 left this out, and its
  builder walked every open item in the project on every cycle (GRPH-2614). Until the
  section names all three run modes and a call count, the grill asks
  `DRAIN_COST_QUESTION` and stays incomplete. A section with no per-cycle drain work
  is never asked.

### Version history & diff

Toggle the right pane to **History**: a list of every version (number, note, date, "current"
marker). Click a version to render a **line-level diff** (LCS-based) between that version's
snapshot and the current draft — added lines in green, removed in red.

- **Snapshot** cuts a new version: it saves the current body, appends a `PrdVersion`
  snapshot with your note, and **bumps the minor version** (e.g. `v0.4 → v0.5`).
- Seeded PRDs carry their design history; only the latest snapshot stores the full body.

### AI commands

The toolbar has three provider-backed commands that **append** generated markdown to the
body:

- **Expand** — expand the section under discussion into prose.
- **Generate risks** — produce a "## Risks & Open Questions" section.
- **Summarize** — an executive summary.

The offline **stub** returns deterministic, insertable snippets per command (and tells you to
configure a provider for real drafting); with Ollama/Claude configured, they're generated.
See [AI providers](ai-providers.md).

### Readiness to approve (GRPH-80)

The grill tab shows a **Readiness to approve** panel next to grill progress. It is
advisory — finishing the grill still approves the PRD; a low score warns, it does
not block.

- **Mechanical (GET `/evaluate`, always):** are Problem / Scope / Non-goals /
  Acceptance present and substantive (the standard template's italic placeholders
  count as thin, not present), plus coverage gaps from `prd_coverage`. A PRD with
  no buildable sections says so rather than reading as fully covered.
- **LLM (POST `/evaluate`, on demand):** ambiguity and testability. Stub, split, or
  an unasked judge is **ungraded**, not a fail. A judged `ready` cannot paper over
  missing sections.

Ungraded is named on the panel (`not judged — …`). If the grill has already
approved and nobody asked the judge, the panel says so rather than looking clean.

### Linking items

The **Linked** dropdown lists tracker items with a checkbox to link/unlink; linked ids show
as chips on the list view.

## Diagrams, citations and links

A diagram is a fenced block in any body: a PRD, the preamble, a reference document, a
contract or an item description.

- A ```` ```mermaid ```` fence holds Mermaid. Its first line names the diagram type
  (`flowchart`, `sequenceDiagram`, ...). The server checks for an empty body, an unclosed
  fence and an unknown diagram type; it does not parse the full Mermaid grammar.
- A ```` ```sketch ```` fence holds a scene as JSON with two lists, `shapes` and `arrows`.
  A shape has `id`, `kind` (`rectangle`, `ellipse`, `diamond`, `text` or `freehand`),
  numeric `x`, `y`, `w`, `h`, a `label` and a `style`. An arrow has `from` and `to`, each a
  shape id, and an optional `label`. The server checks a sketch by the same scene rules the
  renderer uses.

Worked sketch example:

```sketch
{"shapes":[{"id":"api","kind":"rectangle","x":0,"y":0,"w":120,"h":48,"label":"API","style":{}},{"id":"db","kind":"ellipse","x":200,"y":0,"w":120,"h":48,"label":"Database","style":{}}],"arrows":[{"from":"api","to":"db","label":"reads"}]}
```

A citation is a token in prose, a list item, a heading or a diagram node label. It is drawn
as a link in one of four states: checking, resolved, unresolved with its reason, or could not
check. Text in a code span or a non-diagram code fence is not read for tokens, and one request
resolves every citation in a document.

| Token | Example | Cites |
| --- | --- | --- |
| `@code:` | `@code:backend/app/services/prds.py` | A code-graph path |
| `@item:` | `@item:GRPH-12` | An item here, or in a project reached by a live project link (else `no link to that project`) |
| `@prd:<id>` | `@prd:GRPH-P1` | A whole PRD |
| `@prd:<id>#<section>` | `@prd:GRPH-P1#Goals` | One section, checked against the approved baseline |
| `@stack:` | `@stack:api` | A stack component |
| `@doc:<id>` | `@doc:DOC-7` | A reference document, the preamble, a contract, or a system-spec idea, at its newest version. An idea's citation is labeled as an idea |

A web link is `[text](https://example.com)` and opens in a new tab. Only `http` and `https`
addresses are links; any other scheme is drawn as plain text.

Citations are stored per document version. `get_prd`, `get_document` and `get_item_details`
return `cited_by` (`cited_by_state` is `built`, or `not_built` with `cited_by: null` while the
table is rebuilt). A save that removes or renames a cited heading returns `broken_citations`;
the save is not refused.

### Write feedback

The replies to `create_prd`, `update_prd`, `put_document`, `put_contract`, and `create_item`
or `update_item` when they carry a description, have two fields:

- `diagram_problems` — one `{block, lang, reason}` for each Mermaid or sketch block that
  cannot be drawn; `block` is its position among the diagram blocks in the body.
- `unresolved_citations` — one `{token, reason}` for each citation that does not resolve.

Both are on every such reply. An empty list means the body was checked and nothing was found.
Neither refuses the write.

## Library, search and contracts

- **Library.** `GET /specs/library` lists PRDs, the preamble, design-set documents and, in
  `documents_other`, each reference document (newest version per title) and each contract on
  a live link this project is an end of (`kind` `reference` or `contract`). A reference row's
  `prd_id` is the key of the PRD it is filed against, or null. The Specs page shows both kinds
  under their own headings with counts, a PRD row shows how many references it has, the PRD
  editor lists them, and the Spec reader opens each.
- **First preamble.** On a project with no preamble, a person who may write the project gets
  "Write the preamble" on the Specs page. It opens an empty editor that saves version 1
  through `PUT /specs/preamble`; the cited PRD may be left empty. Anyone else is told there is
  no preamble. A read that fails for another reason shows the error, never the editor.
- **Search.** `GET /specs/search?project_id=&q=&kinds=&status=` is the REST form of
  `search_docs` and backs the Specs page search box. `kinds` defaults to PRD baselines and
  draft PRDs; `preamble`, `reference` and `contract` are searched only when named. Every hit
  names its kind, heading and matching text, and opens the reader at that heading. When
  `top_k` cuts matches, the reply says how many.
- **Contract reader.** `GET /project-links/{link_id}/contract` returns the contract to a
  person who can read either end. `PUT` from a person who can write the owning project stores
  a new version stamped `user:<id>`; from the linking side it files the proposed text as a fix
  on the owning project and names the filed item. The reader shows the editor to the owner
  and "Propose a change" to the linking side.

## Storage (`SPEC_STORE`)

Documents are kept through one storage port. `SPEC_STORE`, read once at start, picks the
adapter: `local` (the default, a local folder with today's paths) or `s3` (any S3-compatible
store; endpoint, bucket, prefix and credentials come from the environment). An unknown value stops the box at start. Under the
project's root the store holds `PRDs/<name>.md` (two-way), and export-only `preamble.md`,
`references/<title>.md`, `contracts/<link id>.md`, `specs/<slug>/<version>.md`,
`specs/<slug>/live.md` and `manifest.json`. Document blobs live
under `blobs/<sha256>`; changing the setting copies nothing by itself, and
`python -m app.spec_store copy --from <adapter> --to <adapter>` copies blobs between stores.

A PRD's file is named `<key> — <title>.md`, where the key is the one the app shows. The front
matter and the PRD's `manifest.json` entry carry it as `key`, next to the stored id
(`graphban_id` and `id`), which is what a sync matches on. When the key changes, or the file
was written under an older id such as `AL-P14` or `PRD-2`, the next sync takes in any edit
made in the old file, writes the file under the current key and deletes the old one. A PRD in
conflict keeps its file as it is until the conflict is settled. If an old file and a current
one both exist and the old one holds text the ledger does not, that is a conflict too, and
neither is deleted. A file whose name a person chose keeps that name. A file that is not moved
but lacks its current `key` line is rewritten at the next sync, as any stale front matter is.

The Specs storage panel names the adapter and, for `s3`, the endpoint and bucket.

## How it works

- Service: `backend/app/services/prds.py` — CRUD, templates, `create_version` (snapshot +
  minor bump), `link_item`, `ai_command`.
- Router: `backend/app/routers/prds.py`.
- Frontend: `web/src/features/prds/` plus the shared `lib/markdown.tsx` renderer and
  `lib/diff.ts` line-diff.
- Schema: the `prds` and `prd_versions` tables were added by Alembic migration `0002`.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/prds` | List (summaries) |
| POST | `/api/prds` | Create (`{title, template}`) |
| GET | `/api/prds/{id}` | Fetch one (with body) |
| PATCH | `/api/prds/{id}` | Update title / body, and status **to `draft` or `review` only** |
| GET | `/api/prds/{id}/versions` | Version history (newest first) |
| POST | `/api/prds/{id}/versions` | Snapshot + bump version (`{note}`) |
| POST | `/api/prds/{id}/link` | Link/unlink an item (`{item_id, add}`) |
| POST | `/api/prds/{id}/ai` | Run an AI command (`{command}`) |
| GET | `/api/prds/{id}/evaluate` | Mechanical pre-approval quality (no chat call) |
| POST | `/api/prds/{id}/evaluate` | Mechanical + LLM; advisory, never mutates status |

## Linking a design to the Stack map (GRPH-3460)

Two `%%` lines in an `architecture` diagram tie it to the project's Stack map. `%% stack web: web/` links the box `web` to a map id (a component's directory, or an `infra:` or `ext:` id); two boxes may link to one id, one box links to one id. `%% off-map courier: "a person carries the backup drive"` declares a box that is real and will never be in the map. A Stack component that is deliberately not drawn is declared `%% undrawn infra:db: "reason"`. Both declarations need a reason and are counted as exceptions, never as matched. A box with no `stack` line is unlinked even when its label equals a component's name. `GET /api/specs/match` reports the comparison (see the API reference); the diagram editor offers the project's Stack ids for a box the person picks.

## Security labels in a design (GRPH-3461)

Three more `%%` lines label an `architecture` diagram. `%% boundary edge` marks the existing group `edge` as a trust boundary. `%% data db: personal, credentials` says what a store holds (`public`, `internal`, `personal`, `credentials`, `payment`). `%% link browser > api: auth=session, transit=tls` labels a connection (`auth`: `none`, `session`, `token`, `key`, `mtls`, `sso`; `transit`: `tls`, `ssh`, `local`, `none`). A connection crosses a boundary when exactly one end is inside it; it is labelled when it has both values, and `none` is an answer. `transit=tls` on a connection the Stack map records as plain HTTP is contradicted; a map with no protocol is not compared. A store is a box with a `data` line, a database-shaped box, or a box linked to an infrastructure component. A bad line is reported with its line number and never refuses the save. `GET /api/specs/labels` reports the counts.

## Rules with a check (GRPH-3462)

A bullet in a spec's `## Rules` section may end with one `[check: ...]`:
`stack only <a>, … > <b>` (nothing else connects to `b` in the Stack map), `stack no <a> > <b>`,
`rule <id>` (on and at enforce; observe is `failing`, "at observe, not enforced") and
`scan <category>` (clean at the current commit). Each rule of a live spec is `passing`,
`failing`, `stale` (source behind head, missing or never run) or `unchecked` (no check, or one
that cannot be read). A missing source is never passing. `spec_evidence.rule_checks` reads what
the box holds, runs nothing and reports only.

### Work per section and Acceptance in Read (GRPH-3684)

On an approved or closed PRD each `##` heading that needs work has a chip at its right, from
the coverage call the Coverage tab uses (`prdCoverage`, matched by the section name the server
returns, and `implementable` decides framing, not the text): "3 of 5 done", or "no items yet"
when nothing was filed. A framing section and a draft or in-review PRD show nothing. While the
call runs, or after it fails, there are no chips and one line in the facts says coverage is
loading or could not be read, with Retry. `Markdown` takes an optional `headingAside(text)` for
this. Selecting a chip opens that section's items (id, title, status, a link to the tracker) at
the side over the facts, without moving the text. Escape or Close returns focus to the chip;
selecting another chip changes the panel. On a phone it covers the lower part of the screen and
the text behind it is `inert` until it closes (`PrdSectionWork.tsx`).

The facts carry an **Acceptance** link for an approved or closed PRD. It opens
`AcceptancePanel` at `prds/:id/acceptance` with a link back to the text; it only reads. The
Coverage and Acceptance tabs stay in Edit.

### Possible causes of a spec gap (GRPH-P176)

A gap on a live spec's Evidence tab can carry the tag **Possible PRD gap** or **Possible prompt issue**. Opening it shows the trail (the gap, the ticket, its PRD section, the instructions its agent received), each step linked and a missing step named. A person who can edit confirms the cause or says **That's not the cause** (the tag stays hidden until the trail changes); an agent is refused both. **File as a prompt issue** files a fix on the maintenance line with the trail, or offers a report to Graphban that the person reads before it is sent. Causes only report: no approval, sign-off or merge depends on one. `get_document` on a live spec returns them under `evidence.causes`.

The Evidence tab of a live spec shows what the security review level holds (GRPH-3795). At **enforce**, a row per hold comes first with the **Blocking** tag (`approval_held` from `approval_holds`, `signoff_held` from `signoff_holds` at the project's head commit), the line under the heading says what is held, and the security review shows **Enforced**. A required review that is missing, or that is not independent (GRPH-3796), is one Blocking row that keeps **Get the security review done**, the button and **Agent can do this**; the row says which. At advise and off nothing blocks and the page reads as before. `design_evidence` returns `review_level`, `holds`, `differing_rules` and `blocking`. Choosing enforce asks once, from `GET /api/specs/reviews/enforce-holds`: what enforce would hold for every live spec, worked out by the same code as `approval_holds` and `signoff_holds` with the level taken as enforce. Each line names the spec. While that read is loading or has failed, the question says it could not be worked out. Choosing enforce reads that list again. Setting the level or accepting a risk refreshes the Evidence tab, the Specs summary and that list. An open critical or high finding, or a required review that is missing or not independent, holds approval; a rule that differs holds a sign-off. The accept-a-risk form shows only when a rule differs, and lists those rules. When both approval and a sign-off are held, the line under the heading says they are held.

## A security review that is not independent (GRPH-3796)

At enforce a required security review counts only when it is independent. A review by the
spec's author or builder, or by an agent on the same access key, is shown as "not
independent" and leaves the approval held; an earlier independent review of the same version
still counts. A review that shares only the vendor and model is shown as not independent and
still counts. At advise nothing is refused. An accepted risk past its end date is open again,
still names who accepted it and why, and holds the next approval; an approved spec or closed
PRD is not reopened.

One answer decides whether a version has a review that counts (`review_standing` in
`spec_reviews.py`), and four places read it: the hold on approval, the list of specs waiting
for a review (`GET /api/specs/reviews/waiting`, which the watcher starts a reviewer from), the
`current` count sent to the console, and the Evidence tab. So a spec whose only reviews of its
newest version do not count is held at enforce, is still waiting for a review, is not counted
as current, and keeps its "Get the security review done" row, which says the review that
exists is not independent. An independent review clears all four. The waiting list and the
counts do not read the level: at advise nothing is refused and the review is still wanted. A
review a person records through the API counts when the person marks it independent.
