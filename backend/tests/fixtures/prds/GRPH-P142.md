<!-- graphban-corpus GRPH-P142 baseline v1.0 -->

## Problem

Specs are the project's knowledge library, but the library is in pieces. A review on 2026-12-23 (code on `origin/main`, tools on the box) found:

- The Specs page lists PRDs, the preamble and design-set documents. Reference documents and link contracts are not listed and have no reader, so a person cannot open either. A contract can be read and written only by an agent over MCP. The one live project link (agentledger to graphban-control) carries no contract.
- The Specs page filter matches id and title only. Full-text search exists only as the `search_docs` MCP tool, and it covers PRD baselines and design documents, not the preamble, contracts or, by default, reference documents.
- Citations (`@code:`, `@item:`, `@prd:<id>#<section>`, `@stack:`) are read only inside diagram node labels. Prose cannot cite anything, and the renderer has no markdown links. A whole PRD, a reference document, a contract and an item in a linked project cannot be cited at all.
- A citation is checked when a page is drawn and nowhere else. Nothing stores it, so nothing can answer "what cites this section" or say which citations a renamed heading broke. The check is a signed-in REST call, so an agent cannot run it.
- `update_prd` and `put_document` accept a sketch or Mermaid block that cannot be drawn. The author learns of it only when a person opens the page. No skill, in-app help page or `docs/` page tells an agent the sketch format or the citation tokens exist.
- Storage is fixed to a local folder. `SyncBackend` is an interface, but `sync_storage.run` and `sync_storage.blob_backend` always build `LocalFolderBackend`, and no setting picks another. `list()` returns the full text of every file, which only a local disk can afford. Folder sync carries PRDs only.

## Goals

- A person or an agent can list, open and search every document of a project in one place: PRDs, the preamble, design-set documents, reference documents and contracts.
- Any body can cite a real thing, in prose or in a diagram, and can link to a web address.
- The box knows what cites what. A reader of a document sees what cites it, and an author who breaks a citation is told on the save that broke it.
- An agent that writes a body learns in the reply whether its diagrams draw and its citations resolve.
- A person can read a contract, and a person on the owning project can write one.
- A deployment can keep its documents in a store other than a local folder by setting one value, and every document kind reaches that store.

## Non-goals

- Merging the `prds` and `documents` tables. The library is one read over both.
- Merging PRD links, project links and item links into one kind of link.
- Changing console spec sync or the git publication tree. Both keep their own wire and their own coverage.
- A Google Drive API adapter. Drive is still reached through a Drive Desktop folder.
- Two-way sync for anything but PRDs.
- New MCP tools. Every agent-facing change here is a field on an existing reply or an argument on an existing call.
- Citations as a gate. An unresolved citation is reported; it never refuses a save, an approval or a sign-off.

## One library

`GET /specs/library` returns one more list, `documents_other`, with a row for each reference document (the newest version of each title) and each contract on a live link this project is an end of. A row carries `kind` (`reference` or `contract`), `id`, `title`, `version`, `content_hash`, and for a contract `link_id`, `from_project_id`, `to_project_id` and `owner` (true when this project owns the document). A project with none returns an empty list.

The Spec reader gains a read-only view for a reference document and a view for a contract. Both draw the body through the shared Markdown component and show the version list. A body that is pending or does not hash to its row is shown as that state, as the preamble reader does today, never as an empty document.

The Specs page lists both kinds under their own headings, with the count of each. A PRD row that has reference documents shows how many, and the PRD editor lists them with a link to the reader.

## Library search

`GET /specs/search?project_id=&q=&kinds=&status=` is the REST form of `search_docs`, read by the Specs page search box. `kinds` defaults to PRD baselines and draft PRDs. `preamble`, `reference` and `contract` are searched when named, matched by text, and every hit names its kind so a non-governing document is never read as the spec. `search_docs` gains the same `kinds` argument.

A hit carries the document id, the heading, the matching text and its kind, and opens the reader at that heading.

When some candidates have a vector and some do not, a text match is not ranked behind every vector match. Results interleave: a chunk whose text contains every query term ranks ahead of a vector match below a similarity floor. When `top_k` cuts matches from the reply, the reply says how many. This closes GRPH-2804 if that item has not already merged.

The Specs page also filters the PRD list by status.

## Citations in every body

The shared Markdown component reads citation tokens in prose, list items and headings as well as in diagram node labels, and draws each as a link with the same four states as today: checking, resolved, unresolved with its reason, and could not check. Text inside a code span or a non-diagram code fence is not read for tokens.

New tokens:

- `@prd:<id>` with no section cites the whole PRD.
- `@doc:<id>` cites a reference document, the preamble or a contract by its document id, and resolves to its newest version.
- `@item:<key>` and `@prd:<key>` whose key belongs to a project this project reaches through a live project link resolve in that project. A key in a project with no live link is unresolved with the reason `no link to that project`.

Cross-project resolution (GRPH-P142 grill, 2026-12-23). Owner accepted the recommendation. There is no link-down state. A project link is a row on the same box, so a cross-project citation is resolved by the same database read as a local one. The answers are resolved, `no such item` or `no such PRD`, and `no link to that project`. Could not check stays reserved for the resolve request itself failing, as today. A project on another box cannot be cited in this PRD.

`[text](https://…)` is drawn as a link that opens in a new tab. Only `http` and `https` addresses are links; any other scheme is drawn as plain text.

One request still resolves every citation in a document, diagrams and prose together.

## Stored citations

A new table holds one row per citation per document version: the source (kind, id, content hash), the token as written, the target kind and reference, and the status and reason from the last check. Rows are written when a body is saved: a PRD save, `put_document`, `put_contract`, the preamble editor and an item description. A migration fills the table from the bodies already stored.

Three reads come from it:

- Cited by. `get_prd`, `get_document` and `get_item_details` each return `cited_by`, a list of `{source_kind, source_id, title, token}` for citations that target this thing. The PRD editor and the Spec reader show the same list. An empty list means the table was read and nothing cites it.
- Broken by this save. When a save removes or renames a heading that other documents cite, the reply to that save carries `broken_citations`, a list of `{source_kind, source_id, token}`. The save is not refused.
- Unresolved in this body. See "Write feedback".

A citation into an approved baseline is checked against the baseline, not the live draft.

Failure of the table (GRPH-P142 grill, 2026-12-23; the rest of that answer is under "Storage port"). The citation table is derived from stored bodies. A failed migration leaves it empty and the box still starts. A rebuild re-reads every body, and until it finishes `cited_by` is reported as not built, never as an empty list. Not built is `cited_by: null` with `cited_by_state: "not_built"`; a built table answers `cited_by_state: "built"`.

## Write feedback

The replies to `update_prd`, `create_prd`, `put_document`, `put_contract` and to `create_item` and `update_item` when they carry a description gain two fields:

- `diagram_problems`: one `{block, lang, reason}` for each Mermaid or sketch block that cannot be drawn, where `block` is its position among the diagram blocks in the body. A sketch is checked by the scene rules the renderer uses. A Mermaid block is checked for an empty body, an unclosed fence and an unknown diagram type; the full Mermaid grammar is not parsed on the server.
- `unresolved_citations`: one `{token, reason}` for each citation in the body that does not resolve.

Both are present on every reply. An empty list means the body was checked and nothing was found. Neither refuses the write.

## Contracts for people

`GET /project-links/{link_id}/contract` returns what `get_contract` returns, to a signed-in person who can read either end. `PUT /project-links/{link_id}/contract` from a person who can write the owning project stores a new version stamped `user:<id>`. The same call from a person on the linking project files the proposed text as a fix on the owning project, as `put_contract` does for an agent, and the reply names the filed item.

Contract write semantics for the linking side (decided by the PRD's own "Contracts for people" section, which says the call "files the proposed text as a fix on the owning project, as `put_contract` does for an agent, and the reply names the filed item"): A proposal from the linking side is a tracker item of kind fix on the owning project, and its description carries the proposed text. No document version is stored for a proposal, pending or otherwise. The contract gains a version only when the owning project writes one.

The contract reader shows the body, the versions, which project owns it, and the items in this project that started against an older version. The owner sees an editor; the linking side sees "Propose a change". The project links panel in settings shows, per link, whether it carries a contract and links to the reader.

## Storage port

One port, `SpecStore`, replaces `SyncBackend`:

- `list(prefix)` returns `{path, hash, size}` for each object and never a body.
- `get(path)` returns bytes, or says the object is absent. Absent and unreadable are different answers.
- `put(path, data, if_hash=None)` writes, and with `if_hash` refuses when the stored object's hash is not that one.
- `delete(path)`.

Which adapter runs is one setting, `SPEC_STORE`, read once at start: `local` (the default, today's behavior with today's paths) or `s3` (any S3-compatible store, configured by endpoint, bucket, prefix and credentials in the environment). An unknown value stops the box at start with the value named. Document blobs go through the same port under `blobs/<sha256>`.

`drive_sync.sync`, `sync_storage.run`, `sync_storage.blob_backend` and `documents.default_backend` take the configured adapter. A sync run reads a body only for an object whose hash differs from the one recorded at the last sync.

A conformance suite states the port's behavior, and each adapter passes the same suite. An in-memory adapter ships with the suite for tests.

The Specs storage panel names the adapter in use, and for `s3` the endpoint and bucket, never a credential.

Failure and switching (GRPH-P142 grill, 2026-12-23; the citation-table part of that answer is under "Stored citations"). Owner accepted the recommendation. The manifest is derived from the ledger and rewritten whole on every sync, so a corrupt manifest is replaced on the next run and is never read back as truth. Changing `SPEC_STORE` copies nothing by itself: documents are exported to the new store on the next sync. Blobs exist only in the store, so the box ships a one-time copy command, and a blob missing from the configured store reads as not in this store, never as an empty file. Going back is the same setting change in reverse. There is no rollback step beyond that.

The copy command runs on the box as `python -m app.spec_store copy --from <adapter> --to <adapter>`, copies every object under `blobs/`, skips one the target already holds, and prints how many it copied and skipped.

## Stored layout

Under the project's root in the store:

- `PRDs/<name>.md`, unchanged, two-way as today.
- `preamble.md`, the governing preamble.
- `references/<title>.md`, the newest version of each reference document.
- `contracts/<link id>.md`, each contract this project owns.
- `manifest.json`, one entry per document: id, kind, title, version, content hash and path.

Everything but `PRDs/` is export-only. Each exported file starts with front matter naming its id, kind and version. A file under an export-only path whose content no longer hashes to the ledger row is reported on the storage panel as `changed in the store, not imported`; it is not imported, and it is not overwritten until a person chooses to export again. A store that already holds a `PRDs/` folder from an earlier version keeps working with no step by the owner.

## Guidance

The `graphban-prd` skill, the in-app help page for Specs and `docs/prds.md` each state: the Mermaid fence, the sketch scene format with one worked example, every citation token with one example, the markdown link form, and the two write-feedback fields. `docs/prds.md` also documents the library, search, the contract reader and the `SPEC_STORE` setting, and `docs/configuration.md` lists the setting and the `s3` values.

## Acceptance

### One library
- `GET /specs/library` on a project with a reference document in two versions and a contract on a live link returns one `reference` row at the newer version and one `contract` row with `link_id`, both project ids and `owner`. A project with neither returns `documents_other: []`. A test asserts both.
- The Spec reader renders a reference document and a contract through the shared Markdown component, including a Mermaid block. A component test asserts each.
- A reference document whose body is pending renders as pending, not as an empty document. A test asserts it, and a sabotage that returns an empty string for a pending body fails it.
- The Specs page lists reference documents and contracts under their own headings with counts. A component test asserts it.

### Library search
- `GET /specs/search` with `kinds=contract` returns a contract hit naming `kind: contract`; without `kinds` the same query returns no contract hit. A test asserts both.
- With more embedded chunks than `top_k`, a query whose terms appear only in a chunk stored without a vector returns that chunk within `top_k`. A test asserts it, and a sabotage that appends text matches after all vector matches fails it.
- When `top_k` cuts text matches, the reply carries how many were cut. A test asserts the count.
- Typing in the Specs page search box shows hits with heading and kind, and a hit opens the reader at that heading. A component test asserts it.
- The Specs page status filter narrows the PRD list to that status. A component test asserts it.

### Citations in every body
- `@code:`, `@item:`, `@prd:<id>`, `@prd:<id>#<section>`, `@stack:` and `@doc:<id>` in a paragraph, a list item and a diagram label each render as a link to the matching route. A test asserts each kind in each place.
- A token inside a code span or a non-diagram code fence renders as text and is not sent for resolving. A test asserts it.
- `@item:<key>` for an item in a project reached by a live project link resolves; the same token after the link is removed is unresolved with `no link to that project`. A test asserts both.
- `@item:<key>` whose project is reached by a live link but names no item there is unresolved with `no such item`, not `no link to that project`. A test asserts it.
- `[text](https://example.com)` renders as a link; `[text](javascript:alert(1))` renders as plain text with no anchor. A test asserts both.
- A document with citations in prose and in two diagrams makes one resolve request. A test counts the requests.

### Stored citations
- Saving a PRD body with three citations writes three rows, and saving it again with one removed leaves two for the new version. A test asserts the rows.
- The migration writes rows for a PRD, a reference document and an item description stored before it ran. A test on both database engines asserts it.
- `get_prd` on a PRD that another PRD cites by section returns that citation in `cited_by` with `cited_by_state: "built"`; on a PRD nothing cites it returns `cited_by: []`. A test asserts both.
- Before the table is built, `get_prd` returns `cited_by: null` with `cited_by_state: "not_built"`, and after a rebuild the same call returns the list. A test asserts both, and a sabotage that returns an empty list for an unbuilt table fails it.
- Renaming a heading that another document cites returns that citation in `broken_citations` on the reply, and the save is stored. A test asserts the reply and the stored body.
- A citation of a section that exists in the live draft but not in the approved baseline is unresolved. A test asserts it.

### Write feedback
- `update_prd` with a sketch block missing `shapes` returns one `diagram_problems` entry with that block's position and the reason, and the body is stored. A test asserts both.
- `update_prd` with a Mermaid block whose first line names no known diagram type returns one `diagram_problems` entry. A test asserts it.
- `put_document` with a citation to a missing item returns it in `unresolved_citations` with the reason. A test asserts it.
- A write whose body has no diagram and no citation returns both fields as empty lists. A test asserts it, and a sabotage that omits the fields fails it.

### Contracts for people
- `PUT /project-links/{link_id}/contract` by a person who can write the owning project stores a new version stamped `user:<id>`, and `GET` by a person on the linking project returns that body. A test asserts both.
- The same `PUT` by a person who can write only the linking project stores no version and returns the filed item on the owning project. A test asserts it.
- A person who can read neither project gets 404 on both routes. A test asserts it.
- The contract reader shows the editor to the owner and "Propose a change" to the linking side. A component test asserts each.
- The project links panel shows "no contract" for a link without one and a link to the reader for a link with one. A component test asserts both.

### Storage port
- The conformance suite passes against the local adapter, the in-memory adapter and the `s3` adapter run against an S3-compatible fake in CI. The suite covers list without bodies, absent versus unreadable on `get`, `put` with a wrong `if_hash` refused, and delete.
- With `SPEC_STORE` unset, a sync run against a folder written by the previous version reports every PRD in sync and writes no PRD file. A test asserts it.
- `SPEC_STORE=nonsense` stops start-up with an error naming the value. A test asserts it.
- A second sync run with nothing changed calls `get` for no object. A test with a counting adapter asserts zero.
- A document blob written with `SPEC_STORE=s3` is read back by `GET /documents/{id}/bytes`. A test asserts the bytes.
- The storage panel payload names the adapter and, for `s3`, the endpoint and bucket, and contains no credential value. A test asserts it.
- A blob whose row says stored but whose object is absent from the configured store is read as not in this store: `GET /documents/{id}/bytes` answers an error naming that, never empty bytes. A test asserts it.
- The copy command copies every object under `blobs/` from one adapter to another, skips one the target already holds, and prints both counts. A test with two in-memory adapters asserts the objects and the counts.
- A sync run that finds a `manifest.json` that is not valid JSON replaces it with a manifest rendered from the ledger and reads nothing from the corrupt one. A test asserts the file.

### Stored layout
- A sync run on a project with a preamble, a reference document and an owned contract writes `preamble.md`, `references/<title>.md`, `contracts/<link id>.md` and a `manifest.json` whose entries carry id, kind, version, content hash and path for each, PRDs included. A test asserts the files and the manifest.
- Editing `references/<title>.md` in the store and running sync leaves the ledger row unchanged, leaves the file unchanged, and reports the file as `changed in the store, not imported`. A test asserts all three.
- A contract this project does not own is not written to its folder. A test asserts it.

### Guidance
- The `graphban-prd` skill text, the Specs in-app help page and `docs/prds.md` each contain the sketch example, each citation token and both write-feedback field names. A test reads the three files and asserts each string.
- The sketch example in the skill parses with the server's sketch check. A test asserts it.
