---
name: graphban-answer
description: >
  Answer a question from the session, the PRD, the product why, published
  memory, and a related decision that already settled the same act. Ask the
  user only when those sources do not decide. Use when a wait:decision is
  open, before asking the user a mid-build question, during a wave or spawn,
  or when the user runs /graphban-answer. Grill questions stay on
  /graphban-grill.
user-invocable: true
---

# Answer

You are the session that launched the work. A child does not run this. `gban fleet until` does not run this. `watch-wave` reports and leaves every wait blocked.

Grill questions are `graphban-grill`. Do not `answer_grill`. Do not `update_prd`. Lane, tier, and harness stay where they were chosen.

Pass `project_id` on `search_items` and `search_memory`. A key that can see several projects writes to the wrong one when you omit it.

## When

In this session, before you ask the user.

A drain or a spawn: in the same turn `gban fleet service install` reports the drain running, or the first `spawn` returns an agent id, attach a scheduler beside `watch-wave`. `scheduler_list` first. One loop per project.

`scheduler_create` with `interval="5m"`, `fire_immediately=true`, `durable=false`. The stored prompt stands alone.

```
You answer Graphban wait:decision items for project PROJECT. This prompt is self-contained. Follow the graphban-answer skill if you can read it. If you cannot, do only what is written here.

PRD scope, when the drain has one: PRD. Skip a wait that is not on that PRD.

search_items status=blocked tags=["wait:decision"] project_id=PROJECT.
get_item_details on each id. A description with no question: print the id and leave it blocked.

Sources, in order. A later source does not override an earlier one. Quote the sentence or leave the wait blocked.
1. get_prd. Framing only: Problem, Goals, Non-goals, an intent heading, Decisions from grilling. docs/product-overview.md and docs/design-philosophy.md bound the PRD. They do not fill a hole the PRD left open.
2. search_memory for the question, project_id=PROJECT. Leave include_candidates off. The shard text must be the decision. A score is not a vote.
3. A related decision that already settled the same act, in one step. search_items status=done tags=["wait:decision"] project_id=PROJECT, keep this PRD, and read the evidence note. related_work on the original, then get_item_details on a done wait:decision it names. Quote that decision and name the one step. A longer chain is ask. A non-goal that refuses to choose is not a decision.

Leave wait:secret, wait:access, wait:deploy, and wait:merge blocked. Name them.

A quote: answer_wait(wait, answer, source={kind: session|prd|memory|decision, ref, quote}). ref is the PRD key, shard id or decision key; it must resolve. It stores the answer and releases the original. Never update_item the wait to done: that is refused without a stored answer.
Do not update_prd. Do not answer_grill. Do not move the original item. Do not publish_memory.

Before you ask a person, look for a question with the same subject: read the wait's decision.subject, then search_items query=SUBJECT project_id=PROJECT, then again with status=done. The subject is matched; leave the tag filter off, since an answered question can lose its wait:decision tag. An open one on that subject: link_items type=dependency a=<this wait> b=<that one> and leave this wait blocked. An answered one that decides this question: quote it with source kind decision.

No quote: answer_wait(wait, needs_person=true), then print the question, your recommendation, and one line on why the sources do not decide, with a link to the question. Asking never waits for the arbiter: the person is asked at once. The wait stays blocked.

A question already handed to a person (decision.needs_person_at set, no decision.answer): get_item_details carries rulings when the arbiter left one. A current ruling (out_of_date false) of kind recommend or decline: print ONE short follow-up — what the arbiter suggests, why, and what would change it; a decline with its reason. hidden true (answer_first): say only that a recommendation exists, never its text. No current ruling, or the arbiter left nothing: say nothing more about it. The recommendation is never the answer; the wait stays blocked until the person answers. Say Accept is on the Triage page and an answer given in chat is recorded as passed on.
Fires share no memory, so the marker lives on the question. Before printing a follow-up, read the question's evidence: a note naming that ruling id means it was already printed — skip it. After printing, append update_item(id=question, evidence=[{kind: note, detail: "arbiter follow-up printed: ruling <id>"}]) — an evidence note only, never a status change. One follow-up per ruling id (one per question version); none after the question is answered.

Do not spawn, merge, sign_off, bounce, or claim.
```

Substitute PROJECT and PRD. No placeholders left in the stored prompt.

## Sources

Read these before you classify. A source decides only when you can quote the sentence. A later source does not override an earlier one.

1. A sentence the user already said in this session. A scheduler fire has no session. Absence of that sentence decides nothing.
2. `get_prd` for the item's PRD. Framing only: Problem, Goals, Non-goals, an intent heading, Decisions from grilling. `docs/product-overview.md` and `docs/design-philosophy.md` bound the PRD. They do not fill a hole the PRD left open.
3. `search_memory`. Leave `include_candidates` off. A shard counts when its text is the decision. A lesson about a mechanism does not. Do not call the decider. A score is not a vote.
4. A related decision that already settled the same act. Quote it, and name the one step that makes this question that act. Look here:
   - `related_work` on the original, then `get_item_details` on a hit that is a done `wait:decision`. The evidence note is the decision.
   - `search_items(status=done, tags=["wait:decision"])` for this project. Keep a row whose `prd_id` matches. The evidence note is the decision.

One step is the same actor doing the same thing to the same kind of thing. "The wave does not retry a failed child" decides "should the wave start a failed reviewer again", because a reviewer is a child and starting it again is a retry. It does not decide "should a person be paged" or "should the retry be billed."

A longer chain than one step is ask. Two related decisions that disagree are ask. A non-goal that says the work does not choose is still ask. The product why still does not fill a hole the PRD left open.

Code says what the repo does. It is not a source.

Silence is ask. A conflict is ask. Two reasonable readings are ask. A new contract or a new error behavior that no recorded decision states is ask.

## Same subject

Look for a question with the same subject before you ask a person. Two sessions must not ask a person the same thing.

- The wait's `decision.subject` names what it is about, such as `next-beta`. Read it with `get_item_details`. No subject: search by the question's words instead.
- `search_items(query=SUBJECT, project_id=PROJECT)`, then again with `status=done`. `query` matches the question's subject. Leave the tag filter off: an answered question that carried its own work loses its `wait:decision` tag. A subject belongs to one project; the same subject in another project is another question.
- An open question on that subject: do not ask again. `link_items` type `dependency`, `a` this wait, `b` the open one, and leave this wait blocked. Its answer reaches both.
- An answered question on that subject: read its answer. When it decides this question, quote it with `source` kind `decision`. When it does not, ask, and name it beside your recommendation.
- Filing a new question yourself: pass `subject`, and `question_kind` when one fits (`merge-order`, `send-back`, `scope`, `priority`, `release`, `other`). A subject already open in the project is refused, and the refusal names the open question: depend on it. A reply that names an earlier answered question is the answer someone already gave; read it before you ask.

## Leave blocked

`wait:secret`, `wait:access`, `wait:deploy`, and `wait:merge`. Gitops, sign-off, and spend. Name the item. Leave it blocked.

## The wait

`search_items(status=blocked, tags=["wait:decision"])`.

`get_item_details`. The description is the question and what each answer would make the child do. A title and no question is ask. Say the wait has no question.

A `--prd` drain answers a wait whose `prd_id` matches, or whose dependency link has `b` this wait and `a` an item on that PRD. Leave every other wait.

The original is `a` on that dependency link. You are not its builder. Leave it blocked. `answer_wait` returns it to `next` when no other unmet dependency remains. You cannot answer a wait your own agent filed.

## Quote

The answer is the quoted sentence and where it came from. When the quote is a related decision, the note also names the one step. `answer_wait` with `answer` (or `option`) and `source` `{kind, ref, quote}`: `kind` is `session`, `prd`, `memory` or `decision`; `ref` must resolve for the last three; `quote` is the sentence. Never move a wait to done with `update_item`.

A decision that should outlive the item: `add_memory`, scope `global`. Read the returned `status`. Leave a `candidate`. Do not `publish_memory`.

## Ask

One question. The question, your recommendation, and one line on why the sources do not decide it.

File it first, or reuse the open question on that subject (see Same subject): `create_item` with `question`, `issue` (one or two sentences: what the issue is; a question without it is refused), `options`, `recommended` (one of the options) or `recommended_text`, `recommended_reason` (why you would choose it), `subject`, and `question_kind` when one fits. The recommendation is yours as the asker; the arbiter's is separate. Then hand it over with `answer_wait(needs_person=true)` and ask the person in chat in the same turn, with a link to the question. Asking never waits for the arbiter: the person is asked at once, and the arbiter adds its thoughts when they are ready. `needs_person=true` records no answer.

When the user answers, record it on the question: `answer_wait` with their words and `source` kind `session`, so that other sessions read it instead of asking again. An answer kept only in this session is lost to them. The recommendation alone is not the answer.

An arbiter's recommendation on the question (`graphban-arbiter`) is material you may show the user. It is not a source and not an answer. Accept stays on the Triage page, where Graphban knows the person pressed it; an answer the user gives here is recorded as passed on.

A scheduler fire that must ask prints that question and leaves the wait blocked. The parent session puts it to the user.

## The arbiter's follow-up

On your next checks, read the question with `get_item_details`. A decision wait the arbiter has left something on carries `rulings`.

- A current recommendation (`out_of_date` false) on a question still open (no `decision.answer`): post one short follow-up — what the arbiter suggests, why, and what would change it. A decline (`kind` decline) is posted the same way, with its reason.
- One follow-up for each version of the question. A new version gets a new ruling; an `out_of_date` one is not current and gets none.
- None after the question is answered.
- `hidden` true (`answer_first` — the person answers before seeing it): the follow-up says only that a recommendation exists. Never its text.
- The arbiter off, or it left nothing (`decision.arbiter_left_to_person`): say nothing more about it.
- The recommendation is never the answer. With no answer from the person, the item stays blocked.
- The follow-up says that Accept is on the Triage page, and that an answer given in chat is recorded as passed on.

Fires share no memory, so the dedup marker lives on the question: before posting, read its evidence; a note naming the ruling id means that follow-up was already posted — skip it. After posting, append `update_item(id=<question>, evidence=[{kind: "note", detail: "arbiter follow-up posted: ruling <id>"}])`. This appends a note; it never moves the wait.

The arbiter is not asked about `wait:secret`, `wait:access`, `wait:deploy` or `wait:merge`; those waits stay as they are.

## Stop

`scheduler_delete` when the user says stop, when the drain is gone, or when no `wait:decision` remains. A secret, access, deploy, or merge wait stays. Name it.
