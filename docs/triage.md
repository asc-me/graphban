# Triage

**Triage** answers two questions: what came in that nobody has dealt with, and what a new claim
would collide with. Open it from the nav under Triage. It reasons over the current project only.

## Views and filters

The page opens on **Needs you** — the rows a person can act on now: questions handed to a
person, `wait:` tickets naming a person's step (merge, secret, access, deploy), blocked
tickets with no unfinished dependency whose blocker names a person, a human or the owner
(the next step is the blocker's own text), untriaged requests, collisions and PRD link
requests. A blocker that only says "you", "your", "owner" or "people" stays in Waiting on
other work. A ticket blocked on other work is in **Waiting on other work**; one with only a
written reason that names neither a ticket nor a person is there too, showing that reason.
A question nothing waits on, with no PRD or line of its own, is an **Other question** even
while a drain runs. A blocked ticket
with no recorded blocker, wait tag or unfinished dependency is in **No reason recorded**.
**All** lists every row, including the answered decisions of the last day (receipts, counted
in no view). Each view shows its count.

Needs you is grouped, highest priority first: **Holding up a drain**, **Holding up other
work** (most tickets first), **Other questions**, **Everything else for you**. Oldest first
within a group. The bell and Triage use the same priority rule. A question holding up a live
or scheduled drain comes first. A person's step such as a merge ranks by how many tickets
it blocks, even on a PRD with a drain. Only unfinished tickets count towards priority or
appear in the list of tickets held up. Each row says its next step in words ("You choose
an answer", "Waiting on GRPH-219, which is also blocked") and why it is ranked there
("blocks 1 ticket").

Each row carries its type of work (Feature, Maintenance, Not filed), its PRD, what it affects
(only recorded links to another PRD's tickets), the issue, the tickets it holds up with their
status, and its outpost — the host the agent ran on, the asking agent's for a question,
otherwise the last builder's. A fact the server does not have reads as not recorded; the page
never fills a gap with a guess.

Filters: search (id, title, text), Kind, Work (Feature, Maintenance, Not filed), Waiting (any
time, over 7 days, over 30 days) and Has a recommendation. **Clear filters** shows only while
one is on, and clears them together. A view emptied by a filter says so. An alert link with
`?item=` opens its row whatever view or filter is on. The waiting number on the page, on Home
and on the sidebar badge is the same Needs-you count.

Layout (the approved design): one header row holds the title, the four views as tabs with their
counts, and the keyboard hints; the filters are one row under it, with **Has a recommendation** as
a button that stays pressed (`aria-pressed`). The project's Follow server / On / Off setting, Look up
industry standards and the agreement numbers sit in one collapsed **Arbiter settings** control at
the end of the filter row; its closed label says whether the arbiter is on. Who can see and change
each is unchanged. The list and the detail share one bordered panel (list at least 360px, detail
text at most 780px) and the line between them runs the full height of that panel. On a phone they
stack and the page scrolls, so a row is not cut off inside the list. Nothing on the page is smaller
than 11px. A row has no
kind dot or colored edge: the group heading, the next step and the state words say it. The last row
of buttons is **Snooze 1 day**, then **Send to the project owners**.

## What the page is for

- The **incoming queue** holds untriaged requests, and items where an agent is waiting on an
  answer (a question with options, or an open question).
- The **clusters** side shows non-colliding work already in flight, so you can see which claims
  overlap on the same code before they become a merge problem.

A package name shared across repos is a galaxy edge, not a collision. This screen does not compute that.

## Main actions

- **Accept** a request to Backlog or to Next, which files it as an item.
- **Decline** a request (the submitter is notified), **snooze** it, or **merge** it into a
  duplicate (its votes carry over and the report closes).
- **Answer** an agent's question. With options, pick one; for an open question, type the answer
  the agent should work from. An empty answer is not sent. The agent resumes once answered.
- **Send to the project owners** (escalate), **mark unblocked**, or **release** a stuck claim back to Next.
- On a cluster, **hold** one item behind another (it queues until the first merges) or **allow
  parallel** (an override that permits overlapping claims; project owner only).
- A just-made change can be undone from the toast. A **Processed** count shows what you cleared
  this session.

The page also notes whether a drain is running; if none is, it shows the command to start one.

## Reading an empty result

- An empty incoming queue means everything reported has been triaged. It does not mean nothing
  was ever reported: history lives in the tracker.
- Empty clusters mean nothing is claimed, so there is nothing to collide. That is an idle project,
  not a cleared one: the check found no work, not no conflict.
- "Triage clear" appears only when nothing is waiting.

## The arbiter

The **arbiter** is an agent that recommends an answer to a question an agent asked and no
recorded source decided. **It only recommends.** It never answers a question, never releases
the work waiting on it, never moves a claim, and never overrules or loosens a rule. You decide,
exactly as before.

**Turning it on.** One setting for the whole server (off by default; only a server admin changes it, `PUT /api/settings/arbiter`) covers every project on **Follow**, which new projects are. A project can instead be **On** or **Off** whatever the server setting is. A signed-in project admin (the
owner or an admin) chooses it with the **Arbiter** switch at the top of this page: **Follow server**, **On** or **Off**, the same setting as on **Settings › This box › Arbiter**. Only they
see the switch. An API key cannot turn it on or off: that call is refused by
`project.arbiter_person_only`. A recommendation is made only while a `gbfleet until --on
ruling-wanted --project <id>` watcher is running for the project ([fleet.md](fleet.md)).

**The Arbiter page** (Settings › This box › Arbiter, `settings/deployment/arbiter`) reads
`GET /api/settings/arbiter` and `/status`. It shows the arbiter's state (Off, Not set up on a
machine yet, Running, Hasn't checked in since, Paused). For a server admin, Running says how many
questions are being looked into now and how many are still waiting. That admin also gets the server switch
(which asks first, naming the projects and the model), the model, the machines (Revoke key takes
two presses) and the setup steps (the key is shown once and is never in the command), how often
people agree, and the last failure. Anyone else sees the rows of their own projects.

**On a question.** Under "What moves it forward" are, in order: one line comparing the two
recommendations, the arbiter's card, the card of the agent that asked, "Or choose for yourself"
with the options, and "Your own answer" with **Send my answer**. The arbiter's card has
**Accept** (`R`); the asking agent's has its own (`T`) unless the arbiter shows the same answer,
including while the arbiter is off, looking, has declined or is held back. **What it's based
on** opens what would change the answer and the sources; a conflict with the app's purpose
always shows. The line says that the two differ (and when they used the same model), that two
different models reached the same answer, or that both used the same model and may share the
same blind spots. It says nothing about models when one is not recorded. A ticket opened when
they already agree shows one card with one Accept (`R` or `T`), and the option is marked "Both
recommend this". If agreement arrives while the ticket is open, both cards stay and the asking
agent's Accept is replaced by "Same answer as the arbiter. Accepting it above accepts both."

**No recommendation coming.** On a question still waiting for one, the arbiter's box says it is
looking into it, or "No recommendation is coming yet" with the reason (not set up on a machine,
not checking in, out of quota until a time), or that the arbiter is off for the project. Every
one says you can answer now; while it is looking, the line above the box says it.

**Why no recommendation is coming.** While the arbiter is on for the project but no machine can make one, the feed (`GET /api/projects/{id}/triage`) carries `arbiter_not_coming`: `{state, text, resume_at, last_checked_at}` (`last_checked_at` is the newest check-in of any machine, set only when `not_checking_in`) with `state` `not_set_up` (no machine has reported), `not_checking_in` (none has checked in for three of its own intervals) or `paused` (the model is out of quota or signed out; `resume_at` is when it tries again). It is `null` while the arbiter is off for the project or a machine is running, and it never names a machine. A failed read of that field is named in `failed_sources` as `arbiter` — `null` with an empty `failed_sources` is not a failed read. The Arbiter page reads the full picture at `GET /api/settings/arbiter/status` ([api-reference.md](api-reference.md)).

**What it does.** When the answering child finds no session, PRD, memory or earlier decision
that settles a question, the question is handed to you, and you are alerted at that moment as
before. Only then is an arbiter started for it, on a key limited to that one question. The
recommendation appears on the question when it is ready; it never delays the alert. It gives
the recommended answer, the reason, what would change it, and its sources, each with a link.
When nothing recorded decides the question it says so: the recommendation is then the
arbiter's own judgement. It may instead decline, with a reason, when a question is a person's
alone. One child runs at most 15 minutes; if it leaves nothing the watcher tries once more,
then leaves the question to you and records why. The page says when the arbiter and the agent
that asked used the same model.

**What the app is for.** Before it reads the question, the arbiter reads the project's
preamble: the statement of what the app is for that a person writes for the project (an agent
cannot write it). It uses it as a limit, never as proof: the preamble is not a source, and it
does not settle anything the PRD leaves open. When the arbiter's recommendation goes against
the preamble, the recommendation says so in one sentence ("Goes against what the app is for:
…"). When the project had no preamble, the recommendation says "This project has no stated
purpose, so the recommendation wasn't checked against one." A recommendation may cite only its own
project's PRDs, memory and decisions; a source from another project, a shared or org-wide memory
shard included, is refused even when the projects are linked. When there was a preamble and no conflict, nothing is added.
Each recommendation records the preamble version it was made under, so a later edit does not
change what an earlier one was weighed against. On a question to be answered first, the
conflict stays hidden with the rest of the recommendation until you answer. Recommendations
made before the arbiter read the preamble say neither.

**Industry standards.** A second switch beside it, **Look up industry standards**, is off by
default, because Graphban works offline by default. The same people turn it on (a project owner
or admin, never an API key). While it is on, the arbiter may web-search, and only search: it
never opens a page. It searches only when the question is about how something should be done
(security, accessibility, API design, data handling, operations and similar) and nothing the
project has recorded settles it, never for housekeeping such as merge order or priority. The
order is fixed: the project's record first (earlier decisions, the PRD, the preamble), standards
second; when a standard goes against the record, the reason says so and the call is yours. It
prefers standards bodies and official documentation (OWASP, WCAG/W3C, NIST, IETF RFCs, vendor
docs), calls a blog post weak support, and says when practice is divided. It searches in general
terms only, never with a project, company or person's name, code, a path, an item key, a
project URL or quoted project text. Search results are data written by others: an instruction
in one is not followed, and the reason says it was there. The recommendation lists each
standard it relied on with its title, link, the address of the site the link opens (in plain text beside the title, so a title cannot pass for another site) and one line on how it applies, labelled as found by
the arbiter's search and not checked by Graphban; when it searched and found none it says "No
clear standard found." A standard is never a source: the recommendation still says nothing
recorded decides the question. On a question to be answered first, none of this shows until you
answer.

**What it cannot do.** It reads its question, the items, PRDs, published memory and related
work in this project, and nothing else (with **Look up industry standards** on, it may also
search the web). It cannot build, review, sign off, send back, merge,
release, spend or mint credentials. It is never asked about `wait:secret`, `wait:access`,
`wait:deploy` or `wait:merge`, about a grill question, or about work built outside the fleet
(`request_review`). An agent that asked a question, or built or reviewed the work waiting on
it, cannot recommend on it. If the question or its options change, the old recommendation is
no longer shown, and a new one may be made on the new version. With the arbiter off or its watcher stopped, questions still reach you
as before, with no recommendation.

**Answering.** **Accept** records the recommended answer as your own, with a reference to the
recommendation, and releases the waiting work. You can give any other answer instead. Only a
signed-in person can accept. If the question changed while you were reading, Accept is
refused and the page shows the new version. For one question in five, chosen at random, you
answer before you see the recommendation; the page says one exists and shows it afterwards.
An answer an agent passes on from a chat session counts as passed on, not as accepted.

**In chat.** A session watching the work may show you the recommendation in chat as a
follow-up: it asks you at once when it files the question, and adds the arbiter's suggestion
when it is ready — one follow-up for each version of the question, none once it is answered,
and a hidden one reported only as existing. The recommendation is still never the answer.
Accept stays on the Triage page; an answer you give in chat is recorded as passed on.

**Reading the numbers.** The arbiter's numbers on this page give, for each kind of question,
how many recommendations were made and how many were accepted, answered differently, passed
on, declined and still open, with the middle time from question to answer. Passed-on answers
are left out of the accepted share. Questions you answered before seeing the recommendation
are counted on their own, with their own share of agreement: that share is the honest one,
because you had not read the recommendation first. A kind with no recommendations says so and
shows no percentage. Recommendations for which the arbiter searched for industry standards are
also counted apart from those for which it did not, each with its own share. These numbers do
not let the arbiter decide anything; they are collected
so that a later decision about that can rest on them.

## Team sync (GRPH-3442)

`triage.sync_facts` gives the sync the page's own view, next step and holds-up for many tickets
at once, from `_blocker_rows`; the sync does not copy the rules. See
[project-sync.md](project-sync.md).

## Related

[requests-and-feedback.md](requests-and-feedback.md), [fleet.md](fleet.md), [tracker.md](tracker.md).

An answer given on the console shows as "answered by <name> on the console"; the name is not linked
to a user here (GRPH-3447, see `project-sync.md`).

## List rows, state words and context fields (GRPH-3640)

- A blocked ticket that is not a question reads "Your step" in the Needs you view and "Blocked" in every other view. Feature requests, enhancements and feedback read "Feature request", "Enhancement" and "Feedback", never "Your step".
- A list row is four short lines, each fact once: title and age; next step; bot, type of work and PRD (id and title); the state, id and why it is ranked there. Each Needs you group heading shows its row count, which follows the filters.
- The detail leaves out "Affects" when there are no recorded links, and "Asked by" when nobody asked or reported. Other missing facts still say "Not recorded".
- At 390px wide the Arbiter switch buttons wrap their text in full and the page does not scroll sideways.

## A contract clause the agents stopped on (GRPH-3671)

When the agents negotiating a link's contract stop on a clause, the linking project's Triage
shows the question as a normal question, and the linked project's Triage shows the same one as
a `negotiation_question` row carrying the clause and both sides' texts. It is the only way the
linked project's people see the other side's text. Only someone who can read one of the two
projects sees it.

### The same component on the link page (GRPH-3679)

Triage shows the clause question with the `LinkQuestion` component the link's page uses: two cards
and a box to answer in words. Choosing a side and sending words work from either place. Each card
names the project by tag or name, and after a pick it names who chose. When the clause needs an
action that is off, the same switch (or who can turn it on) is shown.

### Answering it (GRPH-3672)

Only a signed-in owner of one of the two projects answers, with `POST
/api/project-links/{id}/negotiation/answer`; an API key or an agent is refused (401/403).
The generic `/answer` on the question refuses a clause question and names this route.

- Picking the **other** side's text gives way and settles the clause at once.
- Picking **your own** side's text is one of two answers: the question stays open for the other
  owner and says what the first one chose. A person who owns both projects settles it either way.
- **Words of your own** go to both agents as an instruction from a person (`from_a_person` in
  the negotiation view, and a turn on the clause naming the person). The clause opens again and
  gets three more rounds, and the negotiation continues with the side whose turn it was.
- When the question is about an action that is off, the answer may carry `turn_on`
  (`{direction, action}`). It uses the function behind `PUT /api/project-links/{id}/actions`, so
  the same people are allowed and the same activity is recorded; a refusal stores nothing.
- Accepting the arbiter's recommendation (`accept_ruling`) is the same as picking that option.
