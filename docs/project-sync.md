# Project sync wire contract (v1)

The box is home for every project it syncs (GRPH-P89 D1). The console holds a read
replica. Cloud edits come back as proposals the box applies. This is the contract
both sides build against (GRPH-1732, console PRD GBC-P19). The box client is
`backend/app/services/project_sync_client.py`. Tests use the in-process console
`backend/tests/project_sync_fake.py`.

Every call is under the linked console URL. The credential is the one
`code_sync._console_auth` already resolves: a deployment token as
`Authorization: Bearer`, or a migrated key as `X-API-Key`. Project-scoped calls
also send `X-Cloud-Project` with the cloud project id. The token is never a
response field and is never logged.

Every push sends `X-Sync-Contract: 1`. An unknown major is
`422 {detail: "contract", field}` naming the header or the body field.

Each call returns one of three states:

| State | When |
| --- | --- |
| `ok` | The console answered the call. A `304` is `ok` with `not_modified`. |
| `refused` | A definite no. `reason` is the console's `detail`. |
| `unknown` | No answer: not linked, network error, timeout, `408`, `425`, `429`, or `5xx`. Never read as a refusal. |

A `429` is `unknown` and carries `retry_after`, the `Retry-After` delta-seconds.
A per-entity `refused` list on a `200` is not a refused call: the flusher parks
those entities and the rest of the batch counts as stored.

## `GET /api/sync/contract`

No body. `200 {version: "1"}`. One global version (D9), read once per cycle.

## `POST /api/sync/projects`

Request: `{tag, name}`.

| Answer | Body |
| --- | --- |
| `201` | `{cloud_project_id, tag}` — a new replica. `adopted` is absent. |
| `200` | `{cloud_project_id, tag, adopted: true}` — the tag's previous home deployment is revoked and this deployment belongs to the same engineer. The id is the old replica, not a new one. |
| `409` | `{detail: "tag_taken", owner_label}` — the tag belongs to someone else. `owner_label` names that owner. |

## `POST /api/sync/project-entities`

Gzip body (`Content-Encoding: gzip`, `Content-Type: application/json`). Headers
`X-Cloud-Project: <cloud project id>` and `X-Sync-Max-Delay: <seconds>`. The
delay is the box's max flush delay. D11's default is 60.

Request:

```json
{"contract": "1", "entities": [
  {"type": "item|prd|comment|wait", "id": "…", "version": 1, "hash": "sha256:…", "body": {}}
]}
```

`200 {stored: [{type, id, version}], refused: [{type, id, version, reason}]}`.
`reason` is `too_large`, `invalid`, or `forbidden_type`. Idempotent by
`(type, id, version)`: a replay is `stored` again and does not create a second
row. The first body wins.

`too_large` is one entity whose canonical JSON (sorted keys, no extra
whitespace) exceeds 1 MiB, the D11 batch ceiling. One over-cap entity does not
refuse its neighbours.

| Answer | Body |
| --- | --- |
| `429` | `Retry-After` seconds. The call is `unknown`, not refused. |
| `422` | `{detail: "contract", field}` for an unknown major. |
| `403` | `{detail: "not_home"}` when this deployment is not the project's home. |

### How the box sizes a batch

The console charges the **uncompressed** JSON body against its ceiling, not the
gzip bytes on the wire. Both of the box's limits are measured on that same
uncompressed body: the per-minute budget (`bytes_per_min`, default 262144) and
the 1 MiB batch cap. So with the default budget no request body exceeds 262144
bytes. One entity larger than that on its own parks as `too_large`.

After a `429` the next batch for that project carries half as many entities,
down to one, and each accepted batch doubles the number again. After 5 `429`
answers in a row with none accepted between, `GET /api/sync/status` and
`GET /api/sync/projects` report the project `held_by: rate_limit` with
`rate_limit: {count, retry_after}`, the latter being the last `Retry-After`.

## `DELETE /api/sync/project-entities?project=<cloud project id>`

`200 {deleted}` — the count of entity versions removed. The console closes open
proposals for that project as `refused: project unsynced`. Also sends
`X-Cloud-Project`.

## `GET /api/sync/proposals?project=<cloud project id>&after=<cursor>`

Send `If-None-Match` when the caller holds an `ETag`.

| Answer | Body |
| --- | --- |
| `304` | Empty. Same `ETag`. An idle poll, including this one, is what keeps the console from showing the project as stale, so the poll keeps running while nothing has changed. The client reports `ok` / `not_modified` and does not invent a cursor. |
| `200` | `{cursor, proposals: [{id, kind, target, base_version, payload, proposer, created_at}]}` and an `ETag`. |

`kind` is `comment`, `answer`, `edit`, or `create`. `target` is `{type, id}` or
`null`. `proposer` is `{label, role}`. `after` is exclusive. A non-numeric
`after` reads as the start, not as an empty page.

## `POST /api/sync/proposals/outcomes`

Request: `{outcomes: [{id, status, reason?, current_version?, item_id?}]}`. `status` is
`applied`, `refused`, or `conflict`. `item_id` is the key of the item an
`applied` `create` made, on the first post and on every retry. The box sends it
only while the latest box-push receipt lists the capability `proposal_item_id`.
No other kind carries it.

| Answer | Meaning |
| --- | --- |
| `200` | Recorded. The same id and status again is a no-op, still `200`. |
| `409` | `{detail: "already_resolved"}` — a different status for an id already resolved. Nothing from that request is written. |

## Not a call

Unlink is not on this contract. The console treats a revoked deployment as
unlinked and closes its open proposals as `refused: box unlinked`. A relink
through device sign-in supersedes the old deployment and the console moves the
home; the box does not send a call for that. Adopting a tag whose home
deployment was revoked is the `POST /api/sync/projects` `200`, above, and only
when the new deployment is the same engineer.

## Client

| Call | Function |
| --- | --- |
| `GET /api/sync/contract` | `get_contract` |
| `POST /api/sync/projects` | `register_project` |
| `POST /api/sync/project-entities` | `push_entities` |
| `DELETE /api/sync/project-entities` | `purge_entities` |
| `GET /api/sync/proposals` | `pull_proposals` |
| `POST /api/sync/proposals/outcomes` | `report_outcomes` |

Each takes the box `Session` and an optional `transport` (the fake's
`transport()`). `push_entities` takes `max_delay` (default 60) and sends it as
`X-Sync-Max-Delay`.

## Fake

`FakeConsole` implements the answers above. `add_deployment(token, engineer=, label=)`
registers a credential. `revoke(token)` is the console-side unlink.
`enqueue_proposal` queues a proposal. `timeout_once`, `fail_once`,
`status_once`, and `retry_after_once` inject the failure the next call sees.
`max_entity_bytes` defaults to 1 MiB.

## Box apply (GRPH-1737)

`project_sync_proposals` pulls `GET /api/sync/proposals` for each project at
`sync_level=sync` that has a cloud id. The normal interval is 60s. While that
project has an open `wait:decision`, it is 10s, measured from the last poll.
`after_push(local_project_id)` marks the project due on the next pass, which
is how a push is followed immediately. The leader loop ticks every
`proposal_poll_seconds` (`0` disables it). The tick is not the interval.

Each proposal goes through the service layer. `cloud_permission` is enforced
on the box: `read_only` refuses every proposal, `comments` allows only
comment and answer, `proposals` allows all four. In every permission the box
also refuses, naming the rule: status `done`, `sign_off`, an attestation
waiver, closing a PRD, and rules changes. An edit whose `base_version` is not
the entity's current version is `conflict` and changes nothing.

The proposal id is stored in the same transaction as the apply. A re-delivery
reports the stored outcome and does not apply again. Outcomes go to
`POST /api/sync/proposals/outcomes`. A failed post stays queued (`reported`
false) and is retried; the apply is not repeated. The actor on the item
history is `cloud:<proposer.label>`, and the history records the proposal id.

## Box admin (GRPH-1739)

These routes are on the box. They are not the console's `POST /api/sync/projects`.
A box admin is required for every write. A non-admin is `403` with
`sync.link_needs_box_admin`, and the stored row is unchanged.

`GET /api/sync/projects` adds `local`: one object per local project. A project
with no `sync_project` row is `sync_level: local`. It is not reported as
digests, and it is not reported as synced. Each object carries `cloud_permission`,
`backfill` (`{state: off}` when `sync_level` is `local` or `digests`, so a cleared manifest is not reported as `running`; at `sync`, `total`, `confirmed`, `parked`, and `state` of `running`, `done`, `parked`, or `refused`), `queued`, `parked`
(`count`, `reasons`), `backlog_bytes`, `backlog_full`, `held_by` (`budget`,
`retry_after`, `contract`, `rate_limit`, or null), `rate_limit`, `last_push_at`, and `last_push_result`.
`backlog_full` is `true` when `backlog_bytes()` of the outbox table is at the
100 MB cap, `false` when that table was measured under it, and null when this
read did not measure the table. Null is not under the cap. `unknown` is
returned as `unknown`. The same facts are copied onto each `mapping` row. A
mapping this read did not measure keeps `backlog_full` null.
`held_by: retry_after` means this project still has an unparked row and the
box is inside a console `Retry-After` (a 429, a timeout, or a 5xx). A 429
records `last_push_result: unknown` and does not park the row.

`PUT /api/sync/projects/{id}` body is `{sync_level?, cloud_permission?,
create_in_org?, purge?, cloud_project_id?, cloud_project_tag?, share_details?}`. `sync_level` is
`sync`, `digests`, or `local`. `create_in_org` with no stored cloud id calls the
console register. A `409` answers `{detail: tag_taken, owner_label}` and stores
no mapping. A project that is already mapped keeps its mapping: create-in-org
syncs to the cloud project it has, and a refusal changes nothing. `purge`
defaults to true when leaving `sync`.

`share_details` (GRPH-3438) is one yes/no per synced project: may this box share
host names, recommendations and arbiter status with the console? Off for every
row, existing and new. Only a signed-in box admin changes it: a project owner
who is not a box admin gets 403 (`sync.link_needs_box_admin`), an API key gets
401, and nothing changes. A change writes the audit event
`set_sync_share_details` (the admin, the time, and `{share_details, was}`) and
records `enabled_by` / `enabled_at`. Saving the stored value again is not a
change and writes neither. It adds to full sync and never changes the sync
level. `project_sync_lifecycle.details_may_go_out(mapping)` is the one test
senders call: true only when `share_details` is on AND `holders_on` is true.
Pointing a project at a different console project (`set_project_map`, the project
sync admin save, a legacy link fill) turns it back off, so an admin has to say yes
again (GRPH-3481); saving the same console project keeps it.
The project list returns `share_details` on every `local` and `mapping` row.
`GET /api/sync/status` returns it on each project the viewer can read, so the
owner who cannot change it still sees it. Status also returns `effective_sync`
and `share_details_unconfirmed` on that row: Settings draws the sharing switch
from status when the viewer is not a box admin, because `GET /api/sync/projects`
is admin-only.

`cloud_project_id` (with `sync_level` `sync` or `digests`, never with
`create_in_org`) maps this one project to an existing cloud project. No other
project's mapping changes, unlike `PUT /api/sync/projects`. A local-only project
needs it, or `create_in_org`, to leave local only: `digests` never creates a cloud
project. Re-pointing a project that syncs, or that still owes a purge, is `422`
— set it to local only first. The wizard's ③ and Settings → Sync both save one
project at a time this way.

`POST /api/sync/projects/{id}/retry-parked` clears this project's parked rows
and returns `{retried}`. Zero means the project was read and nothing was parked.

`GET /api/sync/budget` is any signed-in user: `{bytes_per_min, requests_per_min}`.
`bytes_per_min` counts uncompressed body bytes.
The env defaults (256 KiB/min and 30 requests/min) are what the process starts
with. `PUT /api/sync/budget` replaces them for this process. Zero is a ceiling.
Negative is `422`. A restart returns to the env.

## The box push from the running sync (GRPH-3407)

The running sync makes `POST /api/sync/box-push` at most once an hour, so the box learns what its
console advertises (the repository-wide scan categories, stored in `sync_link.scan_categories`)
without a person running a sync. What it sends depends on how the box is linked:

- **Signed in with a deployment token:** the linked projects only, under the console's names. No
  other project on the box is named. Per project: rule states and rates, item counts by status,
  open claims, active agents and the two publish switches; for the box: its version and whether
  project sync is failing, with the reason. The receipt opens only `box_build`, `rule_level` and
  the scan categories. `triage_facts` and `detail_sharing` are not stored from this push.
- **An API key and no token:** the body a manual sync sends, which names every project on the box.

A linked project the token does not reach, or whose name the console holds twice, is left out. The
console refuses the whole push while a linked project is archived there; it is tried again hourly.

## Team triage capabilities and the report (GRPH-3440)

The box-push receipt may list `triage_facts` and `detail_sharing`. The last receipt's answer for
each is stored on `sync_link` (`triage_facts_seen`, `detail_sharing_seen`), not in a process
global, so a restart or a second worker still knows. Linking to a different console forgets both,
and the last report of every project (`sync_project.reported_sends`, `reported_detail_sharing`).

`POST /api/sync/project-sync` carries `sends` (`triage_facts`, plus `detail_sharing` once seen;
`answer_decision` is added by the ticket that applies answers) and `detail_sharing` (`on`/`off`)
beside `effective_sync`, each only once the capability it depends on has been seen. A console
that lists neither gets the body it always did. `lifecycle.report` compares all three with what
the console last answered 200 to and sends nothing when none moved; a change requeues the
project's entities (`_resume`). Two gates, open only after that 200:
`lifecycle.triage_facts_on` (`triage`, `question`, `model`, `harness`, `asked_by`) and
`lifecycle.detail_fields_on` (`host`, `recommendations`, `arbiter`; the setting is on now and the
console stored `on`). Turning sharing off closes the second at once, before any report; the
stored `on` stays until a report of `off` is answered. A 422 naming `triage`, `question`,
`asked_by`, `host`, `recommendations` or `arbiter` re-reads the choice, reports again and rebuilds.

**`triage` on item records (GRPH-3442).** Behind the `triage_facts` gate at the `full` level only
(`project_sync_payload.triage_facts_sent`), every open item carries `triage`: `work`, `holds_up`
(`[]` only when looked for and none found), and, for a ticket the Triage page lists, `view` and
`next_step` (left out where Triage says "Not recorded"). `since` is the time the ticket's open
question was asked, else the time of the status change that put the ticket in `blocked`, and is
left out when neither is recorded. The status change is read from the ticket's open `blocked`
stage (`flow_stages`), which every status write goes through. A ticket with no such row falls
back to the audit log: the first row naming `blocked` after the latest row naming another
status, never the newest one, because an agent's edit of a blocked ticket logs `blocked` again.
An edit never moves `since`. The facts come from `triage.sync_facts`, read once
per `_Bulk`. A backfill of 2,000 items makes exactly the reads one of 20 does: a whole-project
build (`backfill`, `entity_hashes`) finds its links by a subquery on the project's items, not by
lists of 500 ids, and names their far ends (another project's item, a request) in two reads.
A link is found by its end, so one filed under another project is still sent. Never on digests.

**A ticket sent again when another ticket moves its `triage` (GRPH-3444).** Finishing A changes
the next step of every ticket waiting on it, down the chain (C waits on B waits on A: C's
`_chain_end` changes though C has no link to A), and `holds_up` of what A waited on. Adding or
removing a ticket link captures both its ends (`links.create_link` / `delete_link` ->
`project_sync_outbox.note_link_change`), a status change already captures its ticket. The
flush then runs `project_sync_outbox.requeue_triage` once, outside the request: for each project
at `full` with the `triage_facts` gate, it finds the connected tickets
(`triage.linked_component`, one read per level, a loop ends at the revisit), builds their records
once, and queues those whose body hash differs from the console's confirmed one, with a newer
version. Rows it queues carry `hash` starting `triage:`, so they do not start another pass; a real
change overwrites the hash. A ticket never confirmed is `backfill`'s, not this pass's.

**`question` on an item record (GRPH-3443).** A ticket that asks one carries
`question: {text, options, version}`, plus `answer` (the answer's text) once answered; an open
question has no `answer` key. It rides the asking item's own record behind `triage_facts_on`, on a
home and a non-home server alike; only the home server also sends `wait` records.
`version` is `rulings.sync_question_version`, the one function sending and applying an answer
both use. It is the arbiter's `question_version` digest (unchanged) with `-N` added, where N
counts the ledger's `question.edit` events (text or options changed) and `blocker.undo` events
of an answer. Ledger rows are not restored by `waits.undo`, so the version never comes back.
A question with none of those has the bare digest, so earlier rulings still match.

## Host and recommendations on item records (GRPH-3445)

Behind `lifecycle.detail_fields_on` (sharing on, console stored `on`), an item record may carry
`host` and `recommendations` (keys in graphban-control `docs/contract.md`, GBC-P37).

- `host` is `projects.outpost_host` of the agent Triage names for the row (`triage.outpost_agent_id`,
  one function for both): for a question, the holder or else builder of the first unfinished
  ticket that waits on it (lowest number, then key); the question ticket's own holder or builder
  only when nothing waits on it; for any other ticket, its own. `decision.asked_by` is not read
  for it. Triage's "Host not recorded" and "No agent has worked on this" are never sent; with no
  host the key is absent.
- `recommendations` needs the question (the `triage_facts` gate) and has at most one entry per
  `from`: `asker` (`decision.asker_recommendation`; no `based_on`, it stores no basis) and
  `arbiter` (the `recommend` ruling whose `question_version` is the question's current digest;
  one for an earlier version is not sent). `answer` is the option or text, `why` the stored
  reason, with "Goes against the project's purpose: …" at its end when a `purpose_conflict` was
  recorded; `based_on` is the sources, or the sentence that nothing was recorded.
- **Answer-first.** An arbiter recommendation drawn to be answered first is not in the record at
  all until the question is answered (same rule as `rulings.to_dict`). While it is held back,
  `recommendations` carries the asker's entry only, and is absent (never `[]`) when there is
  none. It is also absent when every stored recommendation is for an earlier version.
- `_Bulk` reads a whole build's rulings in one statement by project (a part of the project reads
  its own items'), the waiting tickets from the dependency links it already read, and the host
  agents from one project read; only when the gate is open. `test_project_sync_payload_bulk` pins
  the count with the gate open.

## The arbiter's status on item records (GRPH-3446)

Behind the same gate (`lifecycle.detail_fields_on`), an item with a question carries
`arbiter: {status, at}`; with sharing off no body has it. `rulings.sync_status` reads, in order:
`hidden_until_you_answer` (an answer-first recommendation for this version, question open),
`answered` (any recommendation for this version), `left_to_you` (a decline, or the last try
left to the person), `off` (`arbiter_config.arbiter_is_on`, so a project on Follow reads the
server's setting; the project's own column is never read), `looking` / `writing`
(`rulings.working_state`, which uses the attempt's own limit), else `not_answered`.

- `at` is when this server read the status. `project_sync_payload.content_hash` leaves
  `arbiter.at` out, so only a changed `status` changes a hash.
- A start, an ending, a recommendation or decline (`rulings.queue_for_sync`) and a status report
  beginning "writing" from an arbiter child (`fleet.report_status`) queue the item. A failed push
  leaves its outbox row, so it goes on the next flush.
- A dead attempt writes nothing. `project_sync_flush._requeue_dead_attempts` runs at most once a
  minute: for each item with a stored start past its limit, it builds the record and queues the
  item only when its hash differs from the confirmed one and no row is already waiting. Nothing on
  the item is edited.
- A child that reported "writing" and then goes stale (presence TTL) reads as `looking` on this
  server, but nothing queues that change until the attempt's limit passes, so the console keeps
  `writing` until then.

## Agent labels without their host (GRPH-3439)

Unless the project's sharing setting (`share_details`, GRPH-3438) is on, every agent label
sent to the console goes through `project_sync_payload.short_agent_label`: everything from
`@` on is dropped, and so is any host an agent registered with (`capabilities.host`), wherever
it appears. Nothing left means `agent`. It applies to `held_by.label` (`holders`, in item
records and digests) and to each agent `actor` in `status_history` (`_display_actor`); a
person's name is never shortened. `asked_by` must use it too. With sharing on, labels go as
registered. After an upgrade `_resume` queues the items whose body hash changed, once.

The Live snapshot has no sender today and none is built here. When it is built, its labels
must use `short_agent_label`.

## The sharing switch in Settings (GRPH-3448)

Each project's row in Settings, cloud sync, has "Share host names and recommendations with the
console". It saves through `PUT /api/sync/projects/{id}` with `share_details` (box admin); a
refused save shows why and the switch stays on the stored value. A person who is not an admin
sees the value and a disabled control with the reason. That read is `GET /api/sync/status`,
not the admin-only project list. While `effective_sync` is not `full` the
row says nothing is sent whatever the switch says. `GET /api/sync/projects` and
`GET /api/sync/status` return `share_details_unconfirmed` on each project: sharing is off here
but `reported_detail_sharing` is still `on`, so the console has not confirmed deleting. The row
then shows that the server tries again on each sync; a project that never shared reads `false`.

## Model, harness and who asked (GRPH-3441)

Behind the `triage_facts` gate (`project_sync_lifecycle.triage_facts_on`) and `holders_on`,
`held_by` also carries `model` and `harness` from the holder's declared capabilities, and an
item with an open decision question carries `asked_by`: `{kind: "agent", label, model?,
harness?}`. `asked_by` is read from what was stored when the question was asked
(`decision.asked_by`, `asker_model`, `asker_harness`); the asker's current model is never
looked up, so an asker that changed model or was removed keeps the stored one. The vendor never
stands in for either; an unknown value is left out, never sent empty. The label is the agent's
shortened label, or `agent` when the row is gone; no agent id, seat id, key name or email is
sent. An answered question carries no `asked_by`. At summaries, or without the capability, none
of the three keys goes out.

## Answers given on the console (GRPH-3447)

A console `answer` decision on an item target is applied through `waits.answer_wait`. Its payload
is `answer: {question_version, and one of choice, text, accept}` with `answered_by` beside it
(graphban-control `docs/contract.md`, "The `answer` decision"); an `accept` names `asker` or
`arbiter` and comes with the recommended `text`. The question version
(`rulings.sync_question_version_for`) is checked under the row lock that writes the answer, before
the choice is held against the options: an answer to an earlier version is `question_changed` also
when the edit removed the option it chose. The applied event is written in the same commit. The person is recorded as the console named them,
marked `console`, and never matched to an account here: pages say "answered by <name> on the
console". `accept` records the `text` the console sent and settles the arbiter's ruling as accepted
only when it is for that version and says the same: the text is the recommendation's text or its
option, or the choice matches. The report is `applied`; `refused` with
`already_answered` (carrying that answer's text), `question_changed`, or `other` (the reason in
words). The text `already_answered` carries is built by the function the pushed record
uses for `question.answer` and the wait record's `answer` (`project_sync_payload._answer_text`), so
the console is never told an answer that differs from the one in its record: a choice given with a
text is "choice: text", and an answer stored as a plain string is that string. A question closed
with no answer on it is `question_changed`, as it asks nothing now. Every refused answer carries
one of those three as `code`: an item in another project, an
item this server does not have and a choice that is not an option are each `other`. The other
decisions report the `reason` they always did and no `code`. The ledger rows of a console answer
have the console as actor and the name it gave as a label. The box names `answer_decision` in
`sends`.

## Design evidence in the stack report (GRPH-3463)

`health.design` carries up to six results: `approval`, `currency`, `match`, `labels`,
`rules` and `security_review`. Each is sent only after the latest box-push receipt has listed
its own capability (`design_approval`, `design_currency`, `design_match`, `design_labels`,
`design_rules`, `design_security_review`), so an older console receives the same report as
before and a result not sent reads as not reported, never as zero. `approval`, `currency`,
`match`, `rules` and `security_review` are `{status, counts}` from a fixed list of counts.
`labels` is sent flat (`{status, labelled, unprotected, …}`, the GRPH-3547 shape). No spec
slug, title, box name, Stack id, difference, reason, finding text, rule or person is sent.
With no live architecture spec a P160 result is `{status: "no_design"}`; a check that could
not run (`no_map`, `map_stale`, `incomplete`) is sent with its status and no counts. A
project with no security review sends `security_review` as `{status: "not reviewed"}` with
no counts; a result that could not be worked out is `{status: "not_computable"}` with no
counts, never zeros. `security_review.counts` holds live specs with a required review, those
with a current review, open findings by severity, accepted risks, and rules that match,
differ or are not verified. Matching those counts to controls is the console's work. A
contradicted label is counted in `labels.contradicted`. A stale rule is counted in
`rules.stale`. Nothing is sent when the project's `publish_to_org` `stack_health` flag is
off.
