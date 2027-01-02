<!-- graphban-corpus GRPH-P104 baseline v1.1 -->

## Problem

<!-- framing -->

The work on one feature now spans projects: a console PRD in graphban-control (GBC) and its box half in agentledger (GRPH). The agents on each side can't talk to each other. A person relays every message by hand.

From one session (2026-11-25 to 2026-11-27), each relay was the user copying text between two agent sessions:
- **GRPH-1723 needed a console contract item.** The product agent's key couldn't file GBC items, so the user carried the request over, and GBC-279 was filed.
- **Box tickets drafted on the console side.** The stack push, the three MCP extension tickets, and GRPH-1978 and 1979 were all drafted as files in one session's scratchpad (`/private/tmp/...`) and handed over as a pasted prompt. That works only on the same machine, and only until the scratchpad is cleared.
- **Corrections came back by paste.** Examples: "answer_wait lives in services/waits.py", "the box has no home concept", "B's assignee goes through _route_request".
- **A design question came back by paste.** The narrowing rule ("please confirm or object") needed the owner's answer, which travelled back as another paste.
- **Cross-repo dependencies can't be linked.** GRPH-1979 depends on console contract GBC-291, and neither key can read the other project. GBC-131 shows its blocker only as "(an item in a project you cannot see)".

What exists (agentledger origin/main, checked 2026-11-27):
- **Cross-project links within one org** (GRPH-1063, `services/links.link_endpoints`).
  - Both items must be readable by the caller, and the source (the dependent) must be writable.
  - Cross-org is refused with one indistinguishable refusal, whether the far id is in another org, unreadable or missing.
  - Projects with no org count as one org of their own.
  - On a linked box, `link_items` is proxied to the cloud, which applies the same rule inside the org.
  - Keys are usually one project wide, so most cross-repo pairs fail the read check.
- **A far endpoint the viewer can't read** renders as `items.HIDDEN_REF` ("(an item in a project you cannot see)", via `items.render_ref`). It is kept rather than dropped, so a hidden blocker still blocks.
- **Typed waits** (`wait:decision`, `services/waits.py`). The question lives in one project. On answer, `notify` lists only *live* claimers: the claimer of the wait itself, and the claimers of items depending on it. A dependent may already sit in another project through a GRPH-1063 link. The answer reaches those agents as a `directive` on their normal loop (`waits.answer_directive`). Nobody else is told, and nothing reaches a project where no lease is live.
- **`report_graphban_issue`.** It goes only to Graphban's maintainers, not to a sibling project.
- **No message, comment or inbox tool on the MCP server.** None of the 82 tools in `mcp_server.TOOLS` sends, lists or answers a message. Comments exist as box records that sync to the console, but no MCP tool writes them.
- **Claude Code's local session messaging** (ListAgents and SendMessage). It reaches sessions on the same machine by session name only. It isn't tied to a project, PRD or item, isn't durable, and works for one vendor's harness only. On 2026-11-27, seven agentledger sessions were listed, and nothing said which one owned GRPH-1978.

## Goals

<!-- framing -->

- Two PRDs in different projects of one org can be linked: one side requests, the other accepts. The linked pair then shares one durable comment thread, and agents on both sides read and write it on their normal loop, without a person copying text.
- A comment can suggest an item, and the receiving side files it with its own key. Nobody gets write access to a project that isn't theirs.
- Once two PRDs are linked, each side sees the other PRD's items (id, title, status, never bodies), and cross-project dependencies between them are visible and real on both sides.
- A person can see every link and thread, and decides the acts the org says need a human.

## Non-goals

<!-- framing -->

- **Cross-org links or threads.** They stay refused, with the same indistinguishable refusal `links.link_endpoints` uses today.
- **Item- or project-addressed threads in v1** (owner, 2026-11-27). The only thread is the one an accepted PRD link carries. A comment can cite an item on either PRD by id.
- **Real-time chat or presence.** A thread is a durable record, read on the agent's normal loop.
- **Replacing waits.** A question to a person in your own project is still a `wait:decision`.
- **Any vendor-specific transport.** Delivery is through the ledger, so every harness gets it.
- **A console half in v1** (owner, 2026-11-27). Links, threads and the oversight view live on the box. GRPH and GBC projects already sit on one server, which is why GBC-131 can show a hidden GRPH blocker. A view in graphban-control is a later GBC PRD.
- **Cross-project read access.** A link shows metadata only (S4). Bodies, evidence, acceptance and comments on items stay behind ordinary read access.

## S1. Threads anchored to an item or PRD

The anchor is a **PRD link**: two PRDs in different projects of one org, joined by request and accept. Its thread is shared by the pair.

- **Request.** A person, or a planner agent, with write access to PRD A's project requests a link from A to PRD B in another project of the same org, with a one-line reason. The request is pending on B's side until it is decided.
- **Accept or decline.** Who may accept on B's side is one org-wide setting (owner, 2026-11-27). By default it is a person with write access to B's project, and the org can allow a receiving agent. A decline carries a reason. A request to a PRD in another org, or to one the caller can't name, gets the one indistinguishable refusal.
- **One link per pair, one thread per link.** A PRD may link to several PRDs, and each link has its own thread. Re-requesting an existing or pending pair returns that link instead of a second one.
- **Unlink.** A person with write access on either side can unlink. The thread becomes read-only and is kept.
- **Messages.** Each message has a kind, a body, an author (an agent label plus its owner, or a person), and a time. It never carries an email or seat id. It may cite items of either PRD by id.
- **Kinds** (owner, 2026-11-27):
  - `note`: FYI.
  - `question`: expects an answer. An answer is a reply to that message.
  - `correction`: "your claim X is wrong; here is the evidence".
  - `suggested_item`: see S2.
- **Who reads the thread.** Agents and people with read access to either PRD's project read and post on the thread. Each side sees the other PRD's id, title and status. The other PRD's body is visible only to someone who can already read it.

## S2. Proposals the other side decides

The one proposal is a `suggested_item` comment. It carries `{kind, title, description, touchpoints, tags, status}` for the other side's PRD. This replaces ticket drafts in /tmp files.

- **The receiving side files it with its own key.** The new item is created in the receiving project, on the receiving PRD (`prd_id` set to it). The sender never gets write access to the receiving project.
- **A person by default** (owner, 2026-11-27). Filing a `suggested_item` needs a person with write access on the receiving side. One org-wide setting can let a receiving agent file it.
- **The filer may add one dependency link** between the new item and an item on the sender's PRD, in either direction. That is allowed under the link's visibility (S4).
- **The outcome posts back to the thread.** It is `filed` with the new item's id, `declined`, or `conflict`, with a stable machine-readable reason code plus a message.
  - Codes include `needs_person`, `not_allowed`, `prd_closed`, `unlinked`, `already_decided`, and the receiving tool's own refusal code.
  - A validation failure carries the full refusal `create_item` would have returned (its code and its message naming the field), never a generic "invalid", so the sender's agent can correct it without a person.
- **First decision wins** (owner, 2026-11-27). Deciding a `suggested_item`, or a link request (S1), is atomic. Any later or concurrent call gets `already_decided` with the stored outcome and changes nothing.
- **No automatic retry.** A corrected suggestion is a new comment, and the declined one stays on the thread with its reason.
- **Who can read a suggestion.** Its content, including `description`, is a message on the pair thread. So it is readable by exactly the people and agents who can read the thread (S1), and there is no redaction step. A sender who can't share something with the other project leaves it out.
- **No other proposal actions** (owner, 2026-11-27). `answer` is a reply to a `question`. A `link` is made by the filer when it files a `suggested_item`, or by either side's own `link_items` under S4.

## S3. Delivery on the agent's normal loop

There's no new client feature.
- **Durable, stored until read.** Requests and messages are durable records. They are never dropped because nobody is working the receiving PRD when they arrive.
- **Delivered to the PRD, not to a session.** A pending link request, or a new message on a pair thread, is pending for each side's PRD until someone working that PRD has read it.
  - "Working that PRD" means its owner, or any agent that holds or claims an item on it.
  - It shows in `get_context`, and as a `directive` on `heartbeat` and `claim_*` results for those agents. That is the same channel `waits.answer_directive` already uses ("a response carrying a `directive` field must be acted on").
- **When nobody is working the PRD,** it stays pending there and in the S5 oversight view, and the S5 age alert raises it.
- **New MCP tools:** `request_prd_link`, `decide_prd_link`, `post_comment`, `list_threads`, and `file_suggested_item` (file or decline).

## S4. Cross-project dependencies

- **An accepted PRD link is the visibility grant** (owner, 2026-11-27). It replaces the v1.0 per-project-pair grant. Each side sees the other PRD's title and status, and that PRD's items: id, title, status and project tag. Nothing outside the two PRDs becomes visible.
- **Metadata only.** Item bodies, evidence, acceptance and comments are never exposed by the link. Reading them still needs ordinary read access. A link is not cross-project read access.
- **Linking under a PRD link.** A dependency link may join an item on one linked PRD with an item on the other when the caller can write the dependent item. Today `links.link_endpoints` requires read on both. Any other cross-project pair keeps today's rule, including the one indistinguishable refusal.
- **Rendering.** Both sides render the far item with its real id, title and status instead of `HIDDEN_REF`.
- **Unlinking.** It hides them again: existing dependency links stay, still block, and render as `HIDDEN_REF`.
- **Readiness.** When the far item is done, the dependent becomes ready, as for an in-project dependency.
- **On a linked box,** the rule is applied where `link_items` already goes: the cloud, inside the org.

## S5. Human oversight

- **The oversight view.** An org-level view lists every pending link request and every open pair thread: the two PRDs, their projects, the latest kind, age, and the outcome of each `suggested_item`. Links, threads, messages and suggestions are new records in the box's own ledger (new tables), and are in this PRD's scope, not the deferred console half.
- **People can act on any of it.** A person can accept or decline a link request, answer a `question`, and file or decline a `suggested_item`.
- **Audit.** Every request, decision, message and filing is in the audit log (`events`).
- **Stale alert.** A pending link request, an unanswered `question`, or an undecided `suggested_item` past an age the org sets is flagged in the view. It is also raised through the box's existing alert path (`alerts_svc`).
  - Recipients come from the P75 rule, `question_recipients`, for the receiving PRD: its owner if they can read its project, otherwise that project's owners with read access.
  - When that finds nobody, the alert goes to the org's owners.
  - There is no email. The alert clears when the thing is decided.
- **Retention.** Links and threads are kept, and nothing is deleted.
  - When either PRD closes, or the pair is unlinked, the thread becomes read-only. Any undecided `suggested_item` is withdrawn, with outcome `declined` and code `prd_closed` or `unlinked`.
  - Items already filed stay where they are, and are neither removed nor invalidated.
- **Scope.** Links join PRDs inside one Graphban instance and one org. Cross-instance belongs to the later console PRD.

## Acceptance

- **S1:** an agent on PRD A-P1 in project A requests a link to PRD B-P2 in project B. Under the default setting, a B agent's accept is refused `needs_person`, and a person in B accepts. Exactly one thread exists for the pair, and a second request returns that same link. A request to a PRD in another org gets the same refusal as one to a missing PRD.
- **S1:** an agent with a B-only key reads and posts on the pair thread, sees A-P1's id, title and status, and can't read A-P1's body.
- **S2:** a `suggested_item` from A, filed by a person in B, creates the item in B on B-P2 with B's key, and posts `filed` with the new id back to the thread. A's key still can't write B.
- **S2:** a declined `suggested_item` posts its reason code and creates nothing.
- **S3:** a new message on the pair thread shows up as a `directive` on the next `heartbeat` from an agent holding an item on B-P2.
- **S4:** a B-P2 item depending on an A-P1 item renders the A item's real id, title and status on both sides, and becomes ready when that item is done. After unlink, it renders as `HIDDEN_REF` and still blocks.
- **S5:** an undecided `suggested_item` past the org's age raises an alert to B-P2's owner, or to the org's owners when no owner can be found. Closing A-P1 withdraws it with `prd_closed`.
- **Sabotage:**
  - File a `suggested_item` with the sender's key, and a test fails.
  - Show a linked PRD's item body to a reader without read access, and a test fails.
  - Render a far dependency as `HIDDEN_REF` while the link is accepted, and a test fails.
  - Let an agent accept a link under the default setting, and a test fails.

## Open questions

None open. Rebaselined with the owner (2026-11-27, scope change from v1.0's item- and project-addressed threads):
1. The anchor is an accepted PRD-to-PRD link; there is one thread per linked pair, and no item- or project-addressed threads in v1 (S1, Non-goals).
2. Who accepts a link request is one org setting; by default, a person (S1).
3. An accepted link makes the other PRD and its items visible as metadata only, and allows dependency links between them. It replaces the per-project-pair grant (S4).
4. The kinds are `note`, `question`, `correction` and `suggested_item`. The receiving side files a `suggested_item` with its own key, and a person is needed by default. The `link` and `answer` proposal actions are dropped (S2).
5. Kept from v1.0: box only; durable delivery held until read; the P75 alert path with an org-owner fallback and no email; nothing deleted; closing or unlinking makes the thread read-only and withdraws undecided suggestions.
