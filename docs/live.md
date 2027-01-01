# Live

**Live** shows who is on this project right now, what they hold, what they called, and whether a PR was recorded.

## What it shows

- **Header**: "On now" lists the people online as initials, each with the person's name for screen
  readers, and the number of agents online from the board's own count. Unattributed calls are not
  a person. The Show list offers all projects or one project and its linked ones; benchmark
  projects are left out of the list and out of All projects until "Show benchmark projects" is on.
  That list, Bot theme, Pause/Resume (with "Motion is off" under reduced motion), and the Fleet
  link sit beside the title, so the legend below them does not push the side panel down.
- **Legend**: explains the marks the rooms draw — model-family face shapes, the issue colours on
  ticket faces, waiting, held/needs you, bounced back, the unstick agent, and the escalation agent.
  Waiting is the dashed blue ring a waiting ticket draws where its face would be, the same mark
  the room's pill uses, in the same blue as the stage's hollow waiting ring. A bounce count uses
  the room's mono mark. The control shows the word Legend when the legend is open and when it is
  closed. It can be closed, stays closed after a reload, and can be opened again.
- **Project chips**: below the header, one chip per project in the filter shows or hides its room
  and reports its state with `aria-pressed`. A hidden room that needs a person keeps the needs-you
  mark on its chip. Hidden rooms are remembered in the browser, and "Show all" appears whenever
  any room is hidden.
- **Agents, grouped by person**: filter by user; Unattributed is a real bucket for keys with no
  user. Offline agents are collapsed under headers with counts; one that still holds work
  (a holding, a lease, an unclaimed delegation) stays in view, faded. This is the Agent board view.
- **Leases**: files are area leases, not writes; Graphban cannot see the agent's disk. An online
  agent holding work with no lease is unreserved, not idle. Predicted and off-map are labelled.
- **Recorded PRs**: shown only if a URL was stored on a holding. Graphban does not fetch git.
- **What it is doing**: every call an agent makes, reads included. Click a row for its timeline,
  or focus an agent to narrow the stream. Calls that named no agent are counted on the credential.
- **Delegations**: what a planner handed to children: open, claimed (by whom, declared model),
  expired (a spawn that died before registering), or superseded. A tier mismatch is stated.
- **Room cards**: rooms sit in a grid of cards at least 380px wide, one per row on a narrow
  window. The header shows the project name and tag, which projects it links to, the count line,
  a By stage / PRDs and maintenance choice on each room, Collapse, and Hide. The page keeps two
  views, Rooms and Agent board; an old `view=prd` link opens Rooms with every room on PRDs and
  maintenance. Collapse keeps the header and stage row and hides what is below them. Clicking
  the project name opens that room alone at full width with its queues by stage, and "All rooms"
  goes back. A room with a ticket that needs a person has the needs-you border and a badge
  reading "N needs you"; the planner's count keeps the words "N held back", or
  "held back not reported" when no drain reported a count. That count line uses the
  regular text face. The header and the stage row each end in a full-width divider, and
  the "Linked to" words are blue.
- **Rooms and waiting tickets**: a room draws held tickets and also the ones nobody holds
  (waiting for a builder, a reviewer or a person), with their status and no agent face. Each
  stage lists up to a cap and says "+N more" past it; backlog is counted, not listed.
- **Stage cells**: above each stage, its total tickets (not agents), up to five marks (round ones
  move or wait, square ones are stopped) and the most urgent state: needs you, unstick, escalated,
  blocked, in review, working, queued. An empty stage shows a dash. A cell that needs a person is
  tinted. The words working, in review and unstick stay muted, with only their marks coloured;
  a waiting mark is a hollow blue ring and its word "queued" is blue. "Blocked" means stopped
  without needing a person; a state the page does not know also reads blocked.
- **Stations and conveyor**: each stage value in the API schema has one station, in the order
  Spec, Plan, Build, Review, Merge, Release, Learn. A ticket draws at its stage's station, with
  at most four pills and "+N more"; Release renders empty with a dashed outline. A ticket whose
  stage changes between two polls travels the walkway over `--duration-travel` and rings once on
  landing. A pill's state word stays in the DOM for screen readers and shows on focus. Under
  reduced motion, or after three missed polls, no room element animates.
- **PRD lanes**: the rooms read names each PRD with a ticket in the room, with its title, `done` of
  `total` and last activity, and the same for fixes on the maintenance line. The counts are the
  Roadmap card's, over every ticket of the PRD, including ones not on the board. A PRD in a project
  you cannot read is not named.
- **Planner line**: one line above the rooms shows the planner's mark, how many tickets are queued
  across how many projects, and the latest dispatch in words. "Planner detail" opens the allocated,
  latest decisions, and held-back lists; a drain that did not report its held tickets reads
  "not reported". With several planners it names the most recent and counts the rest; with none
  online it says so.
- **Alert cards and side panel**: alerts that need a person are cards with project, stage, asker,
  the question and why it is waiting, plus "Answer in Triage" and "Show room"; an alert an agent
  is handling is drawn in the unstick colour and names the agent. The heading counts both groups.
  Five needing-a-person cards show, then "Show all N". Ask Graphban and Stream share the space
  below as two tabs; Stream can be filtered to a ticket, and the chosen tab survives a reload.
- **Faces**: faces on Live have eyes and blink while their agent works. The shape names the model
  family and the colour names the issue type (or the model on a face standing alone). The unstick
  agent is a dashed ring with a U, the escalation agent a square with an up arrow; neither takes a
  themed shape. Bot theme choices are saved in this browser only. Nothing blinks under reduced
  motion.
- **Tickets in motion** (lanes over the last ten minutes) and the **planner desk** (open
  allocations and anything waiting on a colliding area) remain on the Agent board view.

## Reading an empty result

"No agents on this project yet" means none has registered. Labels are words, not blanks:
"unrecorded" PR, "no calls recorded", "no delegations", "no status reported", "no planner
online". Each is a measurement. A feed that fails to load is an error, not an empty feed.

## Related

[fleet.md](fleet.md), [code-graph.md](code-graph.md), [activity.md](activity.md), [delegation.md](delegation.md).
