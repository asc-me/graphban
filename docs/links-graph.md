# Links graph

The **Links** view is an interactive graph of **typed relationships** between tracker items
and requests — dependencies, shared code, semantic similarity, and shared tags.

## Link types

| Type | Color | Meaning |
| --- | --- | --- |
| `dependency` | `#c6f24e` | One item depends on another |
| `code` | `#7ca2ff` | They touch shared code |
| `semantic` | `#a78bfa` | Conceptually related (e.g. reuse vectors) |
| `tag` | `#e0b34a` | Share a tag / theme |

Each link has a `confidence` (0–1) and a human `reason`.

## Using it

- **Nodes** are items (`AL-…`, lime) and requests (`R-…`, teal). **Edges** are colored by
  type.
- **Filter** — toggle the type chips top-right to show/hide edge types.
- **Inspect a node** — click it to highlight its neighborhood (its edges + connected nodes,
  dimming the rest) and open a detail card listing each connection with its reason.
- **Inspect an edge** — click it to see the two endpoints, type, confidence, and reason.
- **Layout** — nodes are placed by a small **deterministic force-directed** simulation
  (repulsion + edge springs + center pull), so the graph is stable across renders (no
  randomness).

## How it works

- Data comes from `GET /api/links` (the `links` table; typed links are also created by the
  `link_items` MCP tool — see [MCP tools](mcp.md)).
- Service: `backend/app/services/links.py` (`create_link`, `list_links`).
- Frontend: `web/src/features/links/LinksGraphView.tsx` draws the SVG. Placement comes
  from `useGraphLayout` in `web/src/lib/graph/`, the same deterministic force-directed
  layout the code graph uses (no graph library).

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/links` | List typed links (optional `?project_id=`) |

Create links via the `link_items` MCP tool, or `create_link` in the service layer. (A
dedicated REST create endpoint and embedding-based auto-suggestion are natural follow-ons.)

## PRD links and project links

`links.py` also holds PRD links (`request_prd_link` / `accept_prd_link`), which join two PRDs
in different projects of one org. By default the receiving side's person decides. Once two
projects have an **open project link** (either direction), both sides have already agreed:
a PRD link between them is accepted on request, its `decided_by` is `project link <pjl_id>`
and the rendered link carries `accepted_by_project_link`. A request still pending from
before the project link existed can then be accepted by the receiving agent without the
org's `prd_link_accept_agents` setting. A removed project link stops counting; links it
already accepted stay accepted. Decline and unlink are unchanged, and they outrank the project
link: once a pair has been declined or unlinked, a re-request stays pending until a person
decides it (GRPH-2805).

## Link actions (GRPH-P174)

Each project link row stores two lists of actions: `forward_actions` (what the from project's
agents may do in the to project) and `back_actions` (the other way). The eight actions are
`read_prds`, `read_tickets`, `read_specs`, `open_prds`, `open_tickets`, `wait_on_tickets`
(needs `read_tickets`), `edit_prds` (needs `open_prds`) and `edit_tickets` (needs
`open_tickets`); `services/link_actions.py` is the only place they are spelled out. A new link
has all eight on both ways; turning one off turns off what needs it (`link_actions.turn_off`).
Links made before the lists existed store the reach they had: forward all eight, back only the
open and edit actions, and `back_fixes_only` true so the linked side still opens only fixes.
A new link stores `back_fixes_only` false. Changing a stored list (`link_actions.write_lists`)
clears that limit when the caller owns the from project. `project_links.as_dict` and `list_touching` return both lists and the flag.
`security/authz.py` enforces them for every call across a link, one path for both directions (GRPH-3665).

### Changing the lists (GRPH-3666)

`PUT /api/project-links/{id}/actions` saves one direction's whole list. An owner of the project the
agents act in turns actions on or off; an owner of the agents' own project only turns them off.
Keys, agents and anyone else are refused. A removed link is refused (409, rule `project_links.actions_link_gone`). An adopted `link_reach` rule that holds an action off
is named in the reply, the action is returned as off, and it cannot be turned on. A save by an
owner of the from project clears the legacy fixes-only limit, including a save that leaves the
list unchanged; a save by an owner of only the to project leaves that limit set. Each
change is one `change_link_actions` event on both projects' activity.

## Asking with an action list (GRPH-3667)

A link is asked for with an action list for each direction and a choice to agree a contract (defaults: all eight, yes). A link is live once an owner of each project has agreed (GRPH-3740). Asking counts as agreeing for each project the signed-in asker owns, so a person who owns both projects gets a live link; anyone else gets a request that waits on an owner of each project they do not own, and the asker may change or withdraw it until it is answered. Widening a list after an owner of a project the asker does not own has agreed asks that owner again. An API key or an agent never agrees for anyone. The request shows in Triage and on the Linked projects panel of each project that has yet to answer, and not of one that has; either owner's decline ends it, and asking again (even after a removal) starts the agreement over. A link that was live before this change stays live and is not asked about again. Either owner may turn actions off when accepting (what each turns off is kept), never on one that was not asked for, and the asker's Activity names what was turned off. `GET /api/projects/{id}/links` shows A→B and B→A as one link, and removing it removes both rows.

### The link setup page (GRPH-3677)

`links/new` (opened by "Link a project" on Linked projects) is the one screen for asking: pick a
project (radio rows: "You own it", "Its owner will be asked", or why it cannot be picked), set the
eight actions each way, choose whether two agents agree a contract, and press "Link projects"
(the person owns both) or "Ask <project>'s owner". It posts `POST /api/projects/{id}/links` with
`forward_actions`, `back_actions` and `agree_contract`. `LinkActionsList` is the table (grouped Read,
Open, Change; one switch per action per direction; turning one off turns off and disables what needs
it; an action held off by a rule is disabled and names it). Triage renders the same list for a
link request with the actions not asked for off and disabled; Accept sends what is left on as
`forward_actions` and `back_actions`. After linking it returns to Linked projects until a page for
the link exists. The page is checked at 1280 and 390 px by `web/e2e/link-setup.play.ts`.

## Contract negotiation (GRPH-3668)

A project link can carry one open contract negotiation: clauses and turns stored in
`contract_negotiations`, `contract_negotiation_clauses` and `contract_negotiation_turns`
(see `data-model.md`). `services/negotiations.py:take_turn` accepts a turn only from the side
whose turn it is (`from` or `to`), needs an answer to every clause waiting for that side, and
locks the negotiation row so two turns sent together store one. A clause is agreed when both
sides accepted the same text; when every clause is agreed the state is `ready_to_sign`.
Removing the link stops the open negotiation and keeps its rows. No agent, key or page yet.

### When it starts (GRPH-3669)

A live link whose "agree a contract" choice is on gets a negotiation (`negotiations.begin_for_link`); a link with the choice off gets none. It is `waiting_for_work` until `services/shared_work.py:find` lists open work touching both projects: a ticket waiting on a ticket in the other project, a ticket or PRD opened through the link, a PRD joined across the link, or a ticket or PRD whose text names the other project by tag, name or one of its ids (whole words only). Closed work and archived projects do not count; each entry carries its reason, and the number of queries is fixed. Then the negotiation is `running` and the linking (`from`) side goes first. A contract already on the link becomes the first clauses, already agreed. `negotiations.recheck_project` is the one hook, called after a ticket or PRD is created or its text changes and after a dependency or PRD join is made; a project with no live link that agrees a contract pays one query.

## Signing a contract (GRPH-3673)

When a negotiation is `ready_to_sign`, a signed-in owner of each project signs the hash of
the whole contract text (`services/contract_signing.py`); one person who owns both signs
once. An API key or agent cannot. The negotiation row is locked while signing, and any clause
change clears the signatures in its own transaction (rows are marked, not deleted). An owner
may send it back with a note. Reading a negotiation returns, per earlier signer, the clauses
added, removed and reworded since. The last signature stores the next contract version
through `project_links.store_contract` (`put_contract` only proposes, GRPH-3674: an agent's or a person's text goes into the negotiation, and is kept for the sender's next turn when sent out of turn), so builders get it with their tickets; until then the
earlier version stays in force. A contract from before signing stays in force, `signed: false`.
Each owner has a Triage row (`contract_signature`) until they sign or the contract changes.

### When the agents stop on a clause (GRPH-3671)

A clause becomes `needs_person` when it has had three rounds without agreement (six stored
turns that are not acceptances), when the negotiation reaches 20 clauses or one side its 12th
turn (the turn that crosses the limit stops the first open clause; a 21st clause and a 13th
turn from that side are refused), when a side refuses it,
when a refusal carries `needs_action` (a link action that is off in a direction), or when it
carries `contradicts_prd` `{prd_id, section}` (an approved PRD of that side's project with that
section). `services/negotiation_questions.py:ask` files one `wait:decision` item in the linking
project: the clause, each side's text and why, two options (one per side's text), and, for an
action, the action and who can turn it on. The linked project's Triage lists the same item as a
`negotiation_question` row, so there is one question. Other clauses carry on; the negotiation is
`needs_person` only when no other clause can move. No time limit: an unanswered question agrees
nothing and the contract in force stays. Answering it is GRPH-3672.

## The link's page

`links/:linkId` (GRPH-3678), reached from Linked projects ("Open") shows the link from
`GET /api/project-links/{id}`: the four steps (only Linked when there is no contract), the two
agents (the one whose turn it is blinks with three moving dots), the clauses with a count and their
turns (a new turn slides in and its text is written out), and why nothing is running, with a
"Set up a machine" link to Arbiter settings when no machine is set up. It polls every 3 seconds
while agents work and every 30 otherwise. Motion is CSS only; with reduced motion on nothing moves.
Answering, signing and changing the list are on the same page (GRPH-3679). Signing sends the
hash of the text on screen; a refused sign shows the new text and what changed. The in-force
line names the version that stays until both owners sign the next one. "Ask for a change" and
"Start a contract" wait until `PUT /contract` starts a negotiation instead of writing a version
(GRPH-3674).
