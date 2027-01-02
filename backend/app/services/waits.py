"""Typed human waits on the same tracker (GRPH-612 / P30 D11).

A child that cannot proceed without a human does not invent a second queue.
It files a small item tagged `wait:merge` (or decision / secret / access /
deploy), blocks the original on that item, and leaves. Free-text `blocker`
without a type is not a wait — "please look" is stuck, not a human act.

A wait comes in two shapes, and answering a decision treats them differently
(GRPH-1714, GRPH-2775):

- A STANDALONE wait is an item another item depends on in order to hear the
  decision. That dependence is a `dependency` link whose reason is `wait:decision`
  (how a child files the wait, and how `attach_to_claim` writes it). An
  `## Acceptance` list on that wait describes the decision — what the answer must
  settle — and does not make the wait a build. Answering it marks the wait `done`
  and releases the dependent. The older shape is the same outcome: a dependency
  target with no acceptance of its own, whatever the link's reason.
- An item that ASKS ITS OWN QUESTION (`create_item(question=…)` on the work itself)
  is the work. It is that shape when no `wait:decision` dependency points at it, and
  it carries build acceptance (`## Acceptance` or any shape `fleet.parse_acceptance`
  reads, readable or not) or nothing depends on it. A plain build dependency (any
  other reason) does not turn it into a standalone wait: those dependents stay
  blocked, because the answer is not the build. Answering it records the answer,
  removes `wait:decision`, clears the blocker and returns it to `next`
  (`in_progress` while its lease is live). It never reaches `done`: an answer is not
  proof the work was built, and `done` without an attestation is the "absence reads
  as clean" class. Its holder is also its asker, so that holder is named in `notify`
  directly — and because the item never reaches `done`, `pending_answers` reads the
  stored answer rather than the status.

`carries_own_work` is the one rule that tells them apart.

When the wait item reaches `done`, dependents that were `blocked` return to
`next` unless another unmet dep remains. `in_progress` with a live lease is
not rewritten. Moving the original to `review` or `done` while a wait dep is
open is refused: filing a wait is not finishing the work.
"""
# area: core
from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy.orm import Session

from app.models import Agent, Item
from app.services import alerts as alerts_svc

WAIT_KINDS = ("merge", "decision", "secret", "access", "deploy")
WAIT_TAGS = tuple(f"wait:{kind}" for kind in WAIT_KINDS)
_WAIT_TAGS_LOWER = {t.lower() for t in WAIT_TAGS}


def wait_tag(kind: str) -> str:
    cleaned = (kind or "").strip().lower()
    if cleaned.startswith("wait:"):
        cleaned = cleaned[5:]
    if cleaned not in WAIT_KINDS:
        raise ValueError(
            f"unknown wait type {kind!r}. Typed waits are {', '.join(WAIT_TAGS)}. "
            "Free-text is not a type."
        )
    return f"wait:{cleaned}"


def wait_tags_on(item: Item) -> list[str]:
    return [t for t in (item.tags or []) if str(t).lower() in _WAIT_TAGS_LOWER]


def is_decision_wait(item: Item) -> bool:
    """THE test for "is this a decision wait" (GRPH-2240): it carries the `wait:decision` tag.

    `update_item`'s typed-wait refusal and `answer_wait` both read this, so an item one refuses
    as a decision wait the other accepts. A question/options payload is optional: a worker that
    tags a fix `wait:decision` to ask a planner something still filed a decision, and answering
    it is how it clears.
    """
    return "wait:decision" in {str(t).lower() for t in item.tags or []}


def is_human_wait(item: Item) -> bool:
    """A typed wait. `blocker="please look"` with no `wait:` tag is not one."""
    return item.status == "blocked" and bool(wait_tags_on(item))


CHECKING = "checking"
RESPONSE_NEEDED = "response_needed"


def _open_decision_state(wait: Item) -> str | None:
    """The state of ONE wait item: None unless it is an open `wait:decision`."""
    if not is_decision_wait(wait):
        return None
    if wait.status == "done":
        return None
    d = wait.decision or {}
    if d.get("answer"):
        return None
    return RESPONSE_NEEDED if d.get("needs_person_at") else CHECKING


def _state_with_deps(item: Item, deps) -> str | None:
    """One item's state, given the items it depends on.

    THE decision, shared by the single-item read and the batched list read (GRPH-1898): what
    differs between them is how the dependencies are fetched, never what they mean.
    """
    own = _open_decision_state(item)
    if own is not None:
        return own
    if item.status != "blocked":
        return None
    states = [st for st in (_open_decision_state(d) for d in deps if d is not None)
              if st is not None]
    if RESPONSE_NEEDED in states:
        return RESPONSE_NEEDED
    return CHECKING if states else None


#: A list read's warmed states, keyed by item id, on the session (GRPH-1898). Read-only for
#: as long as it is set — a write inside that window would not be seen — which is why only
#: `batched` sets it, and only for the length of one render.
_PRECOMPUTED_STATES = "waits.question_states"
#: Same window: every wait's Ruling rows, so `decision_read` does not query per list row.
_PRECOMPUTED_RULINGS = "waits.ruling_rows"


def question_state(db: Session, item: Item) -> str | None:
    """None | "checking" | "response_needed" (GRPH-P75 D1). The ONE definition every surface reads.

    An open `wait:decision` reads Checking context until `decision.needs_person_at` is set, then
    Response Needed. A `blocked` ticket that depends on one reads the same. Gate waits (merge,
    deploy, secret, access) and every other item read None, i.e. plain blocked. Answering the
    wait clears it on the wait and on whatever waited on it.

    Inside a `batched` window the answer comes from the warmed map instead of a query of its
    own, so a list of N blocked rows costs two statements rather than one per row. An item
    outside that map falls through to the single read, so warming can never change an answer.
    """
    warmed = db.info.get(_PRECOMPUTED_STATES)
    if warmed is not None and item.id in warmed:
        return warmed[item.id]
    own = _open_decision_state(item)
    if own is not None:
        return own
    if item.status != "blocked":
        return None
    from sqlalchemy import select

    from app.models import Link

    dep_ids = db.scalars(select(Link.b).where(Link.type == "dependency", Link.a == item.id)).all()
    return _state_with_deps(item, [db.get(Item, dep_id) for dep_id in dict.fromkeys(dep_ids)])


def question_states(db: Session, items: list[Item]) -> dict[str, str | None]:
    """`question_state` for a whole list, in two statements whatever its length (GRPH-1898).

    One query for every blocked row's dependency edges, one for the dependencies themselves,
    then the same `_state_with_deps` per row. Every item passed gets an entry: a missing key
    would send `question_state` straight back to the per-row query.
    """
    from sqlalchemy import select

    from app.models import Link

    states: dict[str, str | None] = {}
    blocked: list[str] = []
    for it in items:
        own = _open_decision_state(it)
        states[it.id] = own
        if own is None and it.status == "blocked":
            blocked.append(it.id)
    if not blocked:
        return states

    dep_ids: dict[str, list[str]] = {iid: [] for iid in blocked}
    edges = db.execute(select(Link.a, Link.b).where(
        Link.type == "dependency", Link.a.in_(blocked))).all()
    for a, b in edges:
        if b not in dep_ids[a]:
            dep_ids[a].append(b)
    wanted = {b for ids in dep_ids.values() for b in ids}
    deps = {d.id: d for d in db.scalars(select(Item).where(Item.id.in_(wanted)))} if wanted else {}
    by_id = {it.id: it for it in items}
    for iid in blocked:
        states[iid] = _state_with_deps(by_id[iid], [deps.get(d) for d in dep_ids[iid]])
    return states


@contextmanager
def batched(db: Session, items: list[Item]):
    """Answer `question_state` and a wait's ruling rows from warmed maps for this block.

    GRPH-1898 warmed question states; GRPH-3347 does the same for `decision_read`, which
    otherwise queries Ruling once per decision wait on a list page.

    The maps are dropped on exit, so no later read can be served a state computed from rows
    that have since changed. A caller that WRITES inside the block would not see its own
    write here — only a read path may open one.
    """
    db.info[_PRECOMPUTED_STATES] = question_states(db, items)
    from app.services import rulings as rulings_svc

    db.info[_PRECOMPUTED_RULINGS] = rulings_svc.rows_for(
        db, [it for it in items if it.decision])
    try:
        yield db.info[_PRECOMPUTED_STATES]
    finally:
        db.info.pop(_PRECOMPUTED_STATES, None)
        db.info.pop(_PRECOMPUTED_RULINGS, None)


def waiting(db: Session, project_id: str | None = None) -> list[Item]:
    """Blocked items carrying a `wait:` tag — the finder until/search_items use.

    Status+tag, not the free-text blocker. An empty list means no typed waits,
    not "nobody looked".
    """
    from app.services import items as items_svc

    return [it for it in items_svc.list_items(db, project_id=project_id) if is_human_wait(it)]


def unfinished_wait_deps(db: Session, item: Item) -> list[str]:
    """Wait-tagged items this one still depends on (not yet `done`)."""
    from app.services import prioritization as prio

    ctx = prio.context(db, item.project_id)
    out = []
    for dep_id in prio.blocked_by(ctx, item):
        # `ctx.item`, not `by_id`: a wait filed in another project is still a wait (GRPH-1063),
        # and missing it here let the original move to review past an open human wait.
        dep = ctx.item(dep_id)
        if dep is not None and wait_tags_on(dep):
            out.append(dep.id)
    return out


def release_waiters(db: Session, wait: Item) -> list[str]:
    """After a wait item reaches `done`: blocked dependents with no remaining
    unmet deps return to `next`. Does not rewrite `in_progress`.
    """
    from sqlalchemy import select

    from app.models import Link
    from app.services import prioritization as prio

    # Dependents are found by the LINK, not through the wait's project context: a dependent
    # in another project (GRPH-1063) is never in that context, and was left blocked forever.
    # Each one is then judged in its OWN project's context, where all its deps resolve.
    dependent_ids = db.scalars(
        select(Link.a).where(Link.type == "dependency", Link.b == wait.id)).all()
    contexts: dict[str, prio.Context] = {}
    released: list[str] = []
    for dep_id in dict.fromkeys(dependent_ids):
        dependent = db.get(Item, dep_id)
        if dependent is None or dependent.status != "blocked":
            continue
        ctx = contexts.get(dependent.project_id)
        if ctx is None:
            ctx = contexts[dependent.project_id] = prio.context(db, dependent.project_id)
        if prio.blocked_by(ctx, dependent):
            continue
        _leave_blocked(dependent)
        dependent.blocker = ""
        dependent.claimed_by = None
        dependent.claimed_at = None
        dependent.assignee = ""
        released.append(dependent.id)
    if released:
        db.commit()
    return released


# ---- Structured decisions and blocker actions (GRPH-1137 / PRD-60 D7) -------------------------
#
# A `wait:decision` item may carry `item.decision = {question, options, answer, notify}`.
# Answering it is the human act that unblocks the dependents through `release_waiters`.
# Every action below writes exactly ONE `blocker.*` event whose meta holds a before/after
# snapshot of each item it touched, which is all `undo` needs: it restores `before` only while
# every item still reads `after`. A later change by anyone makes the undo refuse.

ACTIONS = ("answer", "unblock", "release_claim", "escalate", "snooze")
_ACTION_EVENTS = tuple(f"blocker.{a}" for a in ACTIONS)
_SNAP_FIELDS = ("status", "blocker", "claimed_by", "claimed_at", "assignee", "snoozed_until",
                "decision", "tags")


class ActionRefused(ValueError):
    """The action does not apply to this item in its current state."""


class OwnWaitRefused(ActionRefused):
    """The agent that filed a decision wait tried to answer it (rule `decision.filer_cannot_answer`)."""


def _iso(v):
    """Aware-UTC ISO, so a snapshot taken before a commit equals one read back after it
    (SQLite hands datetimes back naive)."""
    return _aware(v).isoformat() if hasattr(v, "isoformat") else v


def _snap(item: Item) -> dict:
    return {f: _iso(getattr(item, f)) for f in _SNAP_FIELDS}


def _parse_dt(v):
    from datetime import datetime

    return datetime.fromisoformat(v) if isinstance(v, str) else v


def _restore(item: Item, snap: dict) -> None:
    # A snapshot written before a field joined `_SNAP_FIELDS` restores what it holds.
    for f in _SNAP_FIELDS:
        if f not in snap:
            continue
        v = snap[f]
        setattr(item, f, _parse_dt(v) if f in ("claimed_at", "snoozed_until") else v)


def _aware(dt):
    from datetime import timezone

    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def _lease_live(item: Item) -> bool:
    from datetime import timedelta

    from app.models import utcnow
    from app.services.items import DEFAULT_LEASE_SECONDS

    at = _aware(item.claimed_at)
    return bool(item.claimed_by) and at is not None and (
        utcnow() - at < timedelta(seconds=DEFAULT_LEASE_SECONDS))


def _get(db: Session, item_id: str) -> Item:
    from app.services import keys

    item = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if item is None:
        raise ActionRefused(f"no item {item_id!r}")
    return item


#: What a read says about a model or harness nobody recorded (GRPH-3347). An absence says so;
#: it never reads as a blank value or a guess, and never as "different" from a recorded one.
NOT_RECORDED = "not recorded"


def not_recorded_note(labels: dict) -> str:
    """`labels` maps a spoken field name to its recorded value. Returns a sentence naming the
    ones that were not recorded, "" when every one was. GRPH-3347: the quiet reading of an
    absence is the reassuring one, so a read names what is missing instead of leaving it blank.
    """
    missing = [name for name, value in labels.items() if not str(value or "").strip()]
    if not missing:
        return ""
    were = "was" if len(missing) == 1 else "were"
    return f"the {' and '.join(missing)} {were} {NOT_RECORDED}"


def asker_facts(db: Session, agent_id: str | None) -> dict:
    """The asking agent's `model` and `harness` as its registration declared them, each "" when
    the agent is unknown or declared neither (GRPH-3347). `harness` is the adapter/CLI the agent
    runs on, read from the `harness` capability; a registration that names only a vendor has not
    named a harness, and that reads as not recorded rather than as the vendor standing in for one.
    """
    agent = db.get(Agent, agent_id) if agent_id else None
    caps = (agent.capabilities or {}) if agent is not None else {}
    if not isinstance(caps, dict):
        caps = {}
    return {"model": str(caps.get("model") or "").strip(),
            "harness": str(caps.get("harness") or "").strip()}


def asker_read(d: dict) -> dict:
    """The asker's identity and what it ran on, as every item read returns them (GRPH-3347):
    `asked_by`, `asker_model`, `asker_harness` (each None when not recorded) and `asker_note`
    saying in words which were not. Shared by `decision_dict` (agent reads, Triage) and the
    web item serializer, so the two surfaces never disagree. A question filed before these were
    stored, or by a credential rather than a registered agent, reads as not recorded — never as
    a blank or a guess.
    """
    asked_by = str(d.get("asked_by") or "").strip()
    asker_model = str(d.get("asker_model") or "").strip()
    asker_harness = str(d.get("asker_harness") or "").strip()
    return {"asked_by": asked_by or None,
            "asker_model": asker_model or None,
            "asker_harness": asker_harness or None,
            "asker_note": ("the asking agent was " + NOT_RECORDED if not asked_by
                           else not_recorded_note({"asker's model": asker_model,
                                                   "asker's harness": asker_harness}))}


def check_asker_fields(issue: str | None, options: list | None, recommended: str | None,
                       recommended_text: str | None, recommended_reason: str | None) -> None:
    """GRPH-3345. A NEW question names its issue; a recommendation, when sent, carries a reason and
    one of the options or text of its own. Raises ValueError saying what to add. Questions already
    filed are never re-checked."""
    if not (issue or "").strip():
        raise ValueError(
            "a question needs `issue`: one or two sentences saying what the issue is. "
            "Add `recommended` (one of the options) or `recommended_text`, with "
            "`recommended_reason`, to say what you would choose and why. Nothing was written.")
    check_recommendation(
        [str(o).strip() for o in (options or []) if str(o).strip()],
        recommended, recommended_text, recommended_reason)


def check_recommendation(opts: list, recommended: str | None, recommended_text: str | None,
                         recommended_reason: str | None) -> dict | None:
    option, text = (recommended or "").strip(), (recommended_text or "").strip()
    reason = (recommended_reason or "").strip()
    if not option and not text:
        if reason:
            raise ValueError("`recommended_reason` explains a recommendation: send `recommended` "
                             "(one of the options) or `recommended_text` with it")
        return None
    if option and text:
        raise ValueError("send `recommended` or `recommended_text`, not both")
    if not reason:
        raise ValueError("a recommendation needs `recommended_reason`: why you would choose it")
    if option and option not in opts:
        raise ValueError(f"`recommended` {option!r} is not one of the options: "
                         f"{', '.join(opts) or 'none were sent'}")
    return {"option": option, "reason": reason} if option else {"text": text, "reason": reason}


def decision_dict(item: Item) -> dict | None:
    """The question/options/answer an item read carries. None when it is not a decision.

    `question_kind` is always there: a question filed before kinds existed, or with none, is
    `other` (GRPH-3108). `subject` only when one was filed. The asker's identity and what it ran
    on ride `asker_read` (GRPH-3347).
    """
    d = item.decision
    if not d:
        return None
    out = {"question": d.get("question", ""), "options": d.get("options") or [],
           "question_kind": d.get("question_kind") or DEFAULT_QUESTION_KIND}
    if d.get("subject"):
        out["subject"] = d["subject"]
    # GRPH-3345: the issue and the asking agent's recommendation, only when the question has them
    # (an older question, or one filed without a recommendation, carries no such field).
    if d.get("issue"):
        out["issue"] = d["issue"]
    if isinstance(d.get("asker_recommendation"), dict):
        out["asker_recommendation"] = dict(d["asker_recommendation"])
    if d.get("answer"):
        out["answer"] = d["answer"]
    out.update(asker_read(d))
    # GRPH-3351. The arbiter's live status on this question, derived on the read (version-current,
    # unexpired, no saved recommendation): present only while an arbiter is working on it. The
    # stored start lives in `decision`, which this shape otherwise keeps server-side.
    from sqlalchemy.orm import object_session

    from app.services import rulings as rulings_svc

    working = rulings_svc.working_state(object_session(item), item)
    if working:
        out["arbiter_working"] = working
    return out


def decision_read(item: Item) -> dict | None:
    """The public item-read of a decision wait (GRPH-3347): `decision_dict` plus this version's
    recommendation and the arbiter's tries, the same facts the Triage row already returns.
    A detached item (no session) keeps the asker slice; serialization must not raise."""
    out = decision_dict(item)
    if out is None:
        return None
    from sqlalchemy.orm import object_session

    db = object_session(item)
    if db is not None:
        from app.services import rulings as rulings_svc

        warmed = db.info.get(_PRECOMPUTED_RULINGS)
        rows = warmed.get(item.id) if warmed is not None else None
        out.update(rulings_svc.current_for_person(db, item, rows))
        # current_for_person always names arbiter_working; the public read omits it when
        # nobody is working, matching GRPH-3351's decision_dict.
        if not out.get("arbiter_working"):
            out.pop("arbiter_working", None)
    return out


# ---- Question kinds and subjects (GRPH-3108, P153 "Question kinds and subjects") ---------------
#
# A question may name what kind of decision it asks for, and a short `subject` for what it is
# about. A subject belongs to ONE project: while a question on it is open there, another is
# refused and the refusal names the open one, so the asker depends on it instead of asking a
# person the same thing twice. An answered one is handed back with the new question.

QUESTION_KINDS = ("merge-order", "send-back", "scope", "priority", "release", "other")
DEFAULT_QUESTION_KIND = "other"
SUBJECT_MAX_LEN = 80


class SubjectOpen(ValueError):
    """A question on this subject is already open in the project (`decision.one_open_per_subject`)."""

    def __init__(self, subject: str, open_item: Item):
        self.subject, self.open_item = subject, open_item
        q = ((open_item.decision or {}).get("question") or open_item.title or "").strip()
        super().__init__(
            f"a question on subject {subject!r} is already open in this project: "
            f"{open_item.key} ({q!r}). Depend on it instead of filing another: "
            f"link_items type=dependency a=<your item> b={open_item.key}")


def check_question_kind(kind: str | None) -> str:
    """The stored kind: unset is `other`; one outside `QUESTION_KINDS` is refused, listing them."""
    k = (kind or "").strip()
    if not k:
        return DEFAULT_QUESTION_KIND
    if k not in QUESTION_KINDS:
        raise ValueError(f"unknown question_kind {k!r}: one of {', '.join(QUESTION_KINDS)}")
    return k


def normalize_subject(subject: str | None) -> str:
    """The stored subject, stripped; "" when none. Refused past `SUBJECT_MAX_LEN` characters."""
    s = " ".join(str(subject or "").split())
    if len(s) > SUBJECT_MAX_LEN:
        raise ValueError(f"subject is a short name (at most {SUBJECT_MAX_LEN} characters), "
                         f"got {len(s)}")
    return s


def _same_subject(item: Item, subject: str) -> bool:
    d = item.decision if isinstance(item.decision, dict) else {}
    return bool(d.get("subject")) and str(d["subject"]).casefold() == subject.casefold()


def subject_questions(db: Session, project_id: str, subject: str) -> tuple[Item | None, Item | None]:
    """`(open, last_answered)` among this project's questions on `subject`.

    Open is an unanswered decision wait that is not done. Last answered is the one whose answer
    was recorded most recently. Only this project: the same subject elsewhere is another question.
    """
    from sqlalchemy import select

    rows = db.scalars(select(Item).where(Item.project_id == project_id,
                                         Item.decision.is_not(None))).all()
    open_item: Item | None = None
    answered: Item | None = None
    for item in rows:
        if not _same_subject(item, subject):
            continue
        d = item.decision
        if d.get("answer"):
            at = (d["answer"] or {}).get("at") or 0
            if answered is None or at >= ((answered.decision.get("answer") or {}).get("at") or 0):
                answered = item
        elif item.status != "done" and is_decision_wait(item) and open_item is None:
            open_item = item
    return open_item, answered


def earlier_answer(item: Item) -> dict:
    """What a reply says about an answered question on the same subject."""
    d = item.decision or {}
    return {"question": item.key, "text": d.get("question", ""), "subject": d.get("subject", ""),
            "question_kind": d.get("question_kind") or DEFAULT_QUESTION_KIND,
            "answer": d.get("answer")}


def _note_question_edit(item: Item, before: dict | None, question: str, opts: list) -> None:
    """Record that a question already on the item changed text or options (GRPH-3443).

    The sync version climbs on these events (`rulings.sync_question_version`). They are ledger
    rows, so an undo that restores the item's snapshot cannot take the count back. A question
    filed fresh (no earlier one) writes nothing: its version starts at the digest.
    """
    from sqlalchemy.orm import object_session

    if not before or not before.get("question"):
        return
    old = (str(before.get("question") or ""), [str(o) for o in (before.get("options") or [])])
    if old == (question, [str(o) for o in opts]):
        return
    db = object_session(item)
    if db is None or not item.id:
        return
    from app.models import Event

    db.add(Event(actor_type="system", actor_id="", actor_label="", surface="service",
                 action="question.edit", target_type="item", target_id=item.key,
                 project_id=item.project_id, meta={}))


def set_decision(item: Item, question: str | None, options: list | None, *,
                 question_kind: str | None = None, subject: str | None = None,
                 asked_by: str | None = None, asker_model: str | None = None,
                 asker_harness: str | None = None, issue: str | None = None,
                 recommended: str | None = None, recommended_text: str | None = None,
                 recommended_reason: str | None = None) -> None:
    """Attach a question/options to a freshly filed wait. Tags it `wait:decision`.

    `issue` (GRPH-3345) is what the question is about; `recommended` (one of `options`) or
    `recommended_text`, with `recommended_reason`, is the asking agent's own opinion, checked by
    `check_recommendation`. Stored beside the question but outside `question_version`.

    `question_kind` and `subject` are checked and stored by `create_item` first; here they ride
    the same dict. A kind or subject with no question is refused: they describe a question.
    `asked_by` is the agent that filed it (GRPH-3109): stored for `rulings.parties`.
    `asker_model` and `asker_harness` (GRPH-3347) snapshot what that agent ran on, as known at
    filing; each is stored only when an asker is recorded and the value is non-empty, so a read
    can say "not recorded" rather than guess. All three are returned by `decision_dict`.
    """
    question = (question or "").strip()
    opts = [str(o).strip() for o in (options or []) if str(o).strip()]
    subject = normalize_subject(subject)
    if not question and not opts:
        if question_kind or subject:
            raise ValueError("`question_kind` and `subject` describe a question: send `question`")
        return
    if opts and not question:
        raise ValueError("`options` need a `question`")
    before = item.decision if isinstance(item.decision, dict) else None
    item.decision = {"question": question, "options": opts}
    _note_question_edit(item, before, question, opts)
    if (issue or "").strip():
        item.decision["issue"] = issue.strip()
    rec = check_recommendation(opts, recommended, recommended_text, recommended_reason)
    if rec:
        item.decision["asker_recommendation"] = rec
    if (question_kind or "").strip():
        # Unsent stays unstored, so a question filed as today stores what it did; reads say `other`.
        item.decision["question_kind"] = check_question_kind(question_kind)
    if subject:
        item.decision["subject"] = subject
    if (asked_by or "").strip():
        item.decision["asked_by"] = asked_by.strip()
        if (asker_model or "").strip():
            item.decision["asker_model"] = asker_model.strip()
        if (asker_harness or "").strip():
            item.decision["asker_harness"] = asker_harness.strip()
    tags = list(item.tags or [])
    if "wait:decision" not in {str(t).lower() for t in tags}:
        tags.append("wait:decision")
    item.tags = tags


def open_decision_waits(db: Session, project_id: str) -> list[Item]:
    """Unanswered ``wait:decision`` items in this project.

    ``done`` is closed, and a stored answer is closed. An empty list means
    this project has none open. It does not mean the question was not asked:
    the caller named the project.
    """
    from sqlalchemy import select

    rows = db.scalars(select(Item).where(
        Item.project_id == project_id, Item.status != "done")).all()
    open_rows: list[Item] = []
    for item in rows:
        if not is_decision_wait(item):
            continue
        decision = item.decision if isinstance(item.decision, dict) else {}
        if decision.get("answer"):
            continue
        open_rows.append(item)
    return open_rows


def _event(db: Session, action: str, items: dict[str, tuple[Item, dict]], *, actor, surface: str,
           meta: dict | None = None, primary: Item, actor_type: str = "user",
           label: str = "") -> int:
    from app.models import Event

    ev = Event(
        actor_type=actor_type, actor_id=getattr(actor, "id", "") or "",
        actor_label=label or getattr(actor, "handle", "") or getattr(actor, "name", "") or "",
        surface=surface, action=f"blocker.{action}", target_type="item",
        target_id=primary.key, project_id=primary.project_id,
        meta={**(meta or {}), "items": {
            it.id: {"before": before, "after": _snap(it)} for it, before in items.values()}},
    )
    db.add(ev)
    db.flush()
    # Decision waits write the audit row here, not through events.record (GRPH-1733).
    from app.services import project_sync_outbox as outbox
    outbox.note_event(
        db, project_id=primary.project_id, target_type="item", target_id=primary.key,
        action=f"blocker.{action}", meta=ev.meta,
    )
    return ev.id


SOURCE_KINDS = ("session", "prd", "memory", "decision")


def _resolve_source(db: Session, source: dict | None) -> dict:
    """Validate an agent answer's source. `ref` must resolve for prd, memory and decision."""
    from app.models import MemoryShard, Prd
    from app.services import keys

    if not isinstance(source, dict) or source.get("kind") not in SOURCE_KINDS:
        raise ValueError(f"an agent answer needs a `source` with kind one of {', '.join(SOURCE_KINDS)}")
    kind = source["kind"]
    ref, quote = str(source.get("ref") or "").strip(), str(source.get("quote") or "").strip()
    if kind in ("prd", "memory", "decision") and not ref:
        raise ValueError(f"a {kind} source needs a `ref`")
    if kind == "prd":
        pid = keys.resolve_prd(db, ref) or ref
        if db.get(Prd, pid) is None:
            raise ValueError(f"source ref {ref!r} does not resolve to a PRD")
    elif kind == "memory":
        if db.get(MemoryShard, ref) is None:
            raise ValueError(f"source ref {ref!r} does not resolve to a memory shard")
    elif kind == "decision":
        other = db.get(Item, keys.resolve_item(db, ref) or ref)
        if other is None or not (other.decision or {}).get("answer"):
            raise ValueError(f"source ref {ref!r} does not resolve to an answered decision")
    return {"kind": kind, "ref": ref, "quote": quote}


def drain_note(db: Session, wait: Item, status: str | None = None) -> dict:
    """The drain-status sentence for an answered wait (GRPH-1529).

    The PRD is the asking ticket's (a dependent), falling back to the wait's own. `status`
    is injectable so a failed read can be shown without a broken database.
    """
    from sqlalchemy import select

    from app.models import Link
    from app.services import fleet as fleet_svc

    holder = wait
    if not wait.prd_id:
        for dep_id in db.scalars(select(Link.a).where(Link.type == "dependency", Link.b == wait.id)):
            dep = db.get(Item, dep_id)
            if dep is not None and dep.prd_id:
                holder = dep
                break
    prd_key = holder.prd_key if holder.prd_id else None
    status = status or fleet_svc.drain_status(db, wait.project_id, holder.prd_id)
    label = prd_key or "this project"
    note: dict = {"status": status, "prd": prd_key}
    if status == "live":
        note["message"] = f"A drain is running for {label}. It will pick this ticket up."
    elif status == "scheduled":
        note["message"] = (f"The drain for {label} is between runs. "
                           "It will pick this ticket up on its next cycle.")
    elif status == "not_live":
        note["message"] = f"No drain is running for {label}."
        note["command"] = (f"gban fleet until --project {wait.project_id} --prd {prd_key}"
                           if prd_key else f"gban fleet until --project {wait.project_id}")
    else:
        note["message"] = "Could not check for a running drain."
    return note


def answered_by_line(answer: dict) -> str:
    """"answered by <person>" or "answered from <source> by <agent>" for the Triage row."""
    by = answer.get("by") or {}
    src = answer.get("source")
    if by.get("agent") and src:
        return f"answered from {src.get('kind')} by {by['agent']}"
    if by.get("console"):
        return f"answered by {by.get('user') or 'a person'} on the console"
    return f"answered by {by.get('user') or 'a person'}"


def hand_to_person(db: Session, wait: Item) -> dict:
    """Hand an open decision wait to a person: one transaction (GRPH-1527, P75 D4).

    Re-reads the wait under a row lock. Answered, or already handed: a no-op. Otherwise writes
    one alert per recipient and stamps `needs_person_at` in the SAME commit, so alerts that
    fail to write leave the wait unhanded for the next sweep. With no recipient no alert is
    written and `decision.nobody_alerted` records it for the Triage row.
    """
    from sqlalchemy import select

    from app.models import Link, utcnow
    from app.services.question_recipients import question_recipients

    try:
        locked = db.execute(select(Item).where(Item.id == wait.id).with_for_update()
                            .execution_options(populate_existing=True)).scalar_one()
        d = locked.decision or {}
        if locked.status == "done" or d.get("answer") or d.get("needs_person_at"):
            db.rollback()
            return {"handed": False, "alerts": 0}
        holder = locked
        if not locked.prd_id:
            for dep_id in db.scalars(select(Link.a).where(Link.type == "dependency",
                                                          Link.b == locked.id)):
                dep = db.get(Item, dep_id)
                if dep is not None and dep.prd_id:
                    holder = dep
                    break
        recipients = question_recipients(db, holder)
        users = list(recipients["users"])
        rows = alerts_svc.write_for_wait(db, locked, users,
                                         body=f"{locked.key}: {recipients['reason']}") if users else []
        new = {**d, "needs_person_at": _iso(utcnow())}
        if not users:
            new["nobody_alerted"] = True
        locked.decision = new
        alert_ids = [r.id for r in rows]
        db.commit()
        db.refresh(wait)
    except Exception:
        db.rollback()
        raise
    # After the commit; best-effort, so a push failure never fails the hand-off or the alert.
    try:
        from app.services import push as push_svc
        push_svc.send_for_alerts(db, alert_ids)
    except Exception:  # noqa: BLE001
        db.rollback()
    return {"handed": True, "alerts": len(alert_ids)}


def sweep_questions(db: Session, *, grace_seconds: int | None = None, now=None) -> list[str]:
    """Hand every open decision wait older than the grace period to a person. Returns the keys
    handed. One wait failing is rolled back and left for the next pass."""
    from datetime import timedelta

    from sqlalchemy import select

    from app.config import settings
    from app.models import utcnow

    grace = settings.question_grace_seconds if grace_seconds is None else grace_seconds
    cutoff = _aware(now or utcnow()) - timedelta(seconds=grace)
    rows = db.scalars(select(Item).where(Item.decision.is_not(None), Item.status != "done")).all()
    due = [w.id for w in rows
           if is_decision_wait(w)
           and not (w.decision or {}).get("answer") and not (w.decision or {}).get("needs_person_at")
           and _aware(w.created_at) <= cutoff]
    handed = []
    for wid in due:
        try:
            wait = db.get(Item, wid)
            if wait is not None and hand_to_person(db, wait)["handed"]:
                handed.append(wait.key)
        except Exception:  # noqa: BLE001 - the next sweep retries it
            db.rollback()
    return handed


def carries_own_work(db: Session, item: Item) -> bool:
    """True when a decision item is itself the work, not a standalone wait.

    A `dependency` whose reason is `wait:decision` means another item is waiting on
    this decision (GRPH-2775). Acceptance text on that item describes the decision,
    so the item is a standalone wait even when `parse_acceptance` finds clauses.
    Answering marks it `done` and releases that dependent.

    Otherwise it is the work when its description carries build acceptance (a clause
    `parse_acceptance` reads, or acceptance text it cannot read), or when no item
    depends on it, since a wait nothing waits on releases nothing by being `done`
    (GRPH-1714). A plain dependency plus build acceptance is still the work:
    answering does not finish the build, and those dependents stay blocked.
    """
    from sqlalchemy import select

    from app.models import Link
    from app.services.fleet import parse_acceptance

    # Reason written by `attach_to_claim` and by `link_items` when a child files the wait.
    waited_on = db.scalar(select(Link.a).where(
        Link.type == "dependency", Link.b == item.id,
        Link.reason == "wait:decision").limit(1))
    if waited_on is not None:
        return False
    clauses, unreadable = parse_acceptance(item.description or "")
    if clauses or unreadable:
        return True
    return db.scalar(select(Link.a).where(
        Link.type == "dependency", Link.b == item.id).limit(1)) is None


def _console_accept_says_the_same(row, choice: str, text: str) -> bool:
    """Whether a console accept says the same as this version's recommendation.

    The console's nested accept of an option recommendation carries `text` equal to
    that option and no `choice`. A recommendation of an option stores `option` and
    empty `text`, so equality of `text` alone never matches. Saying the same is:
    the accept's text is the recommendation's text, or its text is the recommended
    option, or its choice matches that option.
    """
    rec_text = (row.text or "").strip()
    rec_option = (row.option or "").strip()
    if choice and rec_option and choice != rec_option:
        return False
    if text and rec_text and text == rec_text:
        return True
    if text and rec_option and text == rec_option:
        return True
    if choice and rec_option and choice == rec_option:
        return True
    return False


def _check_answer_shape(choice: str, text: str, decision: dict) -> None:
    """An answer says something, and a choice is one of the question's options."""
    if not choice and not text:
        raise ValueError("an answer needs a chosen `option` or free `text`")
    options = decision.get("options") or []
    if choice and options and choice not in options:
        raise ValueError(f"{choice!r} is not one of the options: {', '.join(options)}")


def answer_wait(db: Session, wait_id: str, *, choice: str | None = None, text: str | None = None,
                actor=None, surface: str = "rest", agent: str | None = None,
                source: dict | None = None, needs_person: bool = False,
                proposal_id: str | None = None, defer=None,
                accept_ruling: int | None = None, shown_version: str | None = None,
                says_same: bool | None = None, console: dict | None = None) -> dict:
    """Record the answer on a decision wait, mark it done, and release what waited on it.

    An item that asks its own question (`carries_own_work`) is not marked done: the answer is
    recorded, `wait:decision` and the blocker are removed, and it returns to `next` (or stays
    `in_progress` while its lease is live) to be built, reviewed and signed off as any work.

    An agent (`agent` set) must name a `source`; a person's answer carries none. `needs_person`
    records no answer: it only stamps `decision.needs_person_at` (S4 hands it to a person).

    `shown_version` is the question version the person's page showed (GRPH-3660), on any answer:
    an option, written text or Accept. It is checked under the same lock and before the answer's
    shape, so an edit that removed the chosen option is still `QuestionChanged`. None skips it.

    `defer` schedules the judge and the lesson extractor that `done` triggers. A request handler
    must pass one: inline, the caller times out on an answer that was recorded (GRPH-3080).

    `console` is an answer a person gave on the console (GRPH-3447): `{by, version, accept,
    in_transaction}`. The person is recorded as the console named them, marked `console`, and
    never matched to an account here. `version` is the sync question version, checked under the
    row lock that writes the answer (`QuestionChanged` when it moved) and BEFORE the choice is
    held against the options: an answer to an earlier version is refused as that, also when
    the edit removed the option it chose. `accept` settles the
    arbiter's ruling as accepted only when it is for this version and says the same: the
    recorded text is the recommendation's text or its option, or the recorded choice matches.
    `in_transaction(db)` runs before the commit that records the answer, so a record of the delivery lands with the answer.
    """
    from sqlalchemy import select

    from app.models import Link, utcnow

    wait = _get(db, wait_id)
    if not is_decision_wait(wait):
        raise ActionRefused(f"{wait.key} is not a decision wait")
    # A tag with no question payload is still a decision (GRPH-2240): answer it against {}.
    decision = wait.decision if isinstance(wait.decision, dict) else {}
    if wait.status == "done" or decision.get("answer"):
        raise ActionRefused(f"{wait.key} is already answered")
    if "contract-clause" in (wait.tags or []) and isinstance(decision.get("negotiation"), dict):
        # A clause question is answered on the link, where the owners of both projects can
        # (GRPH-3672): POST /api/project-links/{id}/negotiation/answer. The failed-turn
        # question (GRPH-3771) has no clause; a signed-in person answering it through Triage's
        # ordinary answer route is passed on to the same link answer, while an agent is still
        # refused on that route.
        info = decision["negotiation"]
        if info.get("cause") == "agent_failed" and not agent:
            from app.errors import Validation as DomainValidation
            from app.services import negotiation_questions as nq

            try:
                nq.answer(db, user=actor, neg_id=info["id"], clause_id=None,
                          option=choice, text=text, defer=defer)
            except nq.NotOwner as e:
                raise ActionRefused(str(e)) from e
            except DomainValidation as e:
                raise ValueError(str(e)) from e
            db.refresh(wait)
            answer = (wait.decision or {}).get("answer") or {}
            return {"wait": wait.key, "status": wait.status, "answer": answer,
                    "released": [], "event_id": None,
                    "answered_by": answered_by_line(answer), "quote": None,
                    "drain": drain_note(db, wait)}
        raise ActionRefused(f"{wait.key} is a contract clause: answer it on the link "
                            f"({info['link_id']}/negotiation/answer)")
    if agent:
        dependents = db.scalars(select(Item).join(Link, Link.a == Item.id).where(
            Link.type == "dependency", Link.b == wait.id)).all()
        askers = {who for d in dependents for who in (d.claimed_by, d.built_by) if who}
        if agent in askers:
            raise OwnWaitRefused(f"{agent} filed the question on {wait.key} and cannot answer it; "
                                "another agent or a person must")
    if needs_person:
        handed = hand_to_person(db, wait)
        return {"wait": wait.key, "needs_person": True, "released": [], "handed": handed["handed"]}
    src = _resolve_source(db, source) if agent else None
    accepted = None
    if accept_ruling is not None:
        # Accept answers with the recommendation's own words (GRPH-3111). The version check is
        # made below, under the row lock; this only reads which answer is being accepted.
        from app.services import rulings as rulings_svc

        accepted = rulings_svc.accept_target(db, wait, accept_ruling, agent=agent)
        choice, text = accepted.option, accepted.text
    choice, text = (choice or "").strip(), (text or "").strip()
    if console is None and not shown_version:
        _check_answer_shape(choice, text, decision)
    # A console answer (GRPH-3447), or one naming the version it was read on (GRPH-3660), is
    # checked below, under the row lock and AFTER its question version: the options read here may
    # be a later version's, and an answer to an earlier version is `QuestionChanged` whatever it
    # chose.

    dependent_ids = list(dict.fromkeys(db.scalars(
        select(Link.a).where(Link.type == "dependency", Link.b == wait.id)).all()))
    touched: dict[str, tuple[Item, dict]] = {wait.id: (wait, _snap(wait))}
    notify: list[str] = []
    for dep_id in dependent_ids:
        dep = db.get(Item, dep_id)
        if dep is None:
            continue
        touched[dep.id] = (dep, _snap(dep))
        # Told BEFORE the release clears the lease: the holder is the agent that asked.
        if dep.claimed_by and _lease_live(dep) and dep.claimed_by not in notify:
            notify.append(dep.claimed_by)

    # An item that asks its own question has no dependent standing in for its asker — the
    # holder IS the asker, and answering leaves it `in_progress` on that same live lease
    # rather than `done` (GRPH-1717). Without this the agent that asked hears nothing until
    # its lease lapses, which is the wait it was told would end.
    own_work = carries_own_work(db, wait)
    if own_work and wait.claimed_by and _lease_live(wait) and wait.claimed_by not in notify:
        notify.append(wait.claimed_by)

    user = getattr(actor, "handle", "") or getattr(actor, "name", "") or ""
    if console is not None:
        user = str(console.get("by") or "").strip() or "the console"
        answer = {"choice": choice, "text": text, "by": {"user": user, "console": True},
                  "at": int(utcnow().timestamp())}
    elif agent:
        answer = {"choice": choice, "text": text, "by": {"agent": agent, "user": user},
                  "source": src, "at": int(utcnow().timestamp())}
    else:
        answer = {"choice": choice, "text": text, "by": {"user": user},
                  "at": int(utcnow().timestamp())}
    # Re-read under a row lock and write from THAT row (GRPH-3110): a field another session
    # committed since the read above (an arbiter try, `needs_person_at`) is kept, and an answer
    # recorded meanwhile refuses this one instead of being overwritten.
    locked = db.execute(select(Item).where(Item.id == wait.id).with_for_update()
                        .execution_options(populate_existing=True)).scalar_one()
    decision = locked.decision if isinstance(locked.decision, dict) else {}
    if locked.status == "done" or decision.get("answer"):
        db.rollback()
        raise ActionRefused(f"{wait.key} is already answered")
    from app.services import rulings as rulings_svc

    try:
        if console is not None:
            now = rulings_svc.sync_question_version_for(db, locked)
            if not is_decision_wait(locked) or str(console.get("version") or "") != now:
                raise rulings_svc.QuestionChanged(
                    f"the question on {wait.key} changed since the console showed it", now)
            # The version is this one, so these are the options the person chose from.
            _check_answer_shape(choice, text, decision)
            if console.get("accept"):
                row = db.scalars(select(rulings_svc.Ruling).where(
                    rulings_svc.Ruling.item_id == locked.id,
                    rulings_svc.Ruling.question_version == rulings_svc.question_version(locked),
                    rulings_svc.Ruling.kind == "recommend")).first()
                # Nested accept sends the recommended option as `text` and no `choice`.
                # An option recommendation stores option=… and text='', so matching only
                # row.text never treats that accept as saying the same.
                if row is not None and _console_accept_says_the_same(row, choice, text):
                    accepted = row
        elif shown_version:
            now = rulings_svc.question_version(locked)
            if shown_version != now:
                raise rulings_svc.QuestionChanged(
                    f"the question on {wait.key} changed since this page loaded; the new "
                    "version is shown", now)
            _check_answer_shape(choice, text, decision)
        if accepted is not None:
            if console is None:
                rulings_svc.check_version(locked, accepted, shown_version)
            answer["recommendation"] = {"id": accepted.id,
                                        "question_version": accepted.question_version}
        settled = rulings_svc.settle(db, locked, answer, accepted=accepted, agent=agent,
                                     says_same=says_same, can_ask=surface != "sync")
    except (rulings_svc.RulingRefused, ValueError):
        db.rollback()
        raise
    wait.decision = {**decision, "answer": answer, "notify": notify, "notified": []}
    if console is not None and console.get("in_transaction"):
        # Before `update_item`, which commits: the answer and the record of its delivery are one
        # commit, so a stop between them cannot leave an answer the next delivery would call
        # someone else's.
        console["in_transaction"](db)
    # Through `update_item`, the one gated writer of `done`: it clears a typed wait without an
    # attestation and releases its dependents (`release_waiters`).
    from app.services import items as items_svc

    if own_work:
        wait.tags = [t for t in (wait.tags or []) if str(t).lower() != "wait:decision"]
        wait.blocker = ""
        if wait.status == "blocked":
            if _lease_live(wait):
                wait.status = "in_progress"
            else:
                _leave_blocked(wait)
                wait.claimed_by, wait.claimed_at, wait.assignee = None, None, ""
        db.flush()
    else:
        items_svc.update_item(db, wait.id, defer=defer, status="done", blocker="")
    db.refresh(wait)
    for dep, _ in touched.values():
        db.refresh(dep)
    released = [d.key for d, b in touched.values()
                if d is not wait and b["status"] == "blocked" and d.status != "blocked"]
    answer_meta = {"released": released}
    if settled is not None:
        answer_meta["ruling"] = settled.id
    if proposal_id:
        # The cloud proposal that answered this wait. The actor type is cloud
        # only for that path; a person answering from the box stays `user`.
        answer_meta["proposal_id"] = proposal_id
    # A console answer's ledger row names the console as the actor and carries the name it gave
    # as a label only: no account id, whoever here has that name.
    eid = _event(db, "answer", touched, actor=actor, surface=surface, primary=wait,
                 meta=answer_meta, label=user if console is not None else "",
                 actor_type="console" if console is not None else
                 "cloud" if proposal_id else "user")
    alerts_svc.clear_for_item(db, wait.id)
    db.commit()
    db.refresh(wait)
    return {"wait": wait.key, "status": wait.status, "answer": answer, "released": released,
            "event_id": eid,
            "answered_by": answered_by_line(answer),
            "quote": (answer.get("source") or {}).get("quote"),
            "drain": drain_note(db, wait)}


def pending_answers(db: Session, agent_id: str) -> list[Item]:
    """Answered decisions that still owe this agent a directive, newest answer first.

    Not the `done` ones: an item that asked its own question is answered IN PLACE and stays
    `in_progress` on its holder's live lease (GRPH-1717), so a `done` filter dropped exactly
    the agent that asked. What marks an answer owed is the stored `answer` plus a `notify`
    naming this agent, not the status the item landed on.

    Ordered by `updated_at`, which every row carries. `done_at` is NULL on the self-decision
    shape, and a NULL sorts first under DESC on Postgres but last on SQLite — ordering by it
    would pick a different winner per engine once more than `limit` answers were owed.
    """
    from sqlalchemy import select

    rows = db.scalars(select(Item).where(Item.decision.is_not(None))
                      .order_by(Item.updated_at.desc()).limit(100)).all()
    return [w for w in rows
            if (w.decision or {}).get("answer")
            and agent_id in (w.decision.get("notify") or [])
            and agent_id not in (w.decision.get("notified") or [])]


def answer_directive(db: Session, agent_id: str) -> dict | None:
    """The next answer the live holder has not heard, marked delivered. None if nothing waits."""
    waits = pending_answers(db, agent_id)
    if not waits:
        return None
    wait = waits[0]
    wait.decision = {**wait.decision, "notified": [*(wait.decision.get("notified") or []), agent_id]}
    db.commit()
    # An item that asked its own question is still this agent's, still `in_progress` on the
    # lease it held when it asked (GRPH-1717). Telling that holder to claim it again sends it
    # after work it already owns.
    still_held = wait.status == "in_progress" and wait.claimed_by == agent_id
    next_step = ("it never left you: continue building it with this answer" if still_held else
                 "the blocked item is back in `next`: claim it again and continue with this answer")
    return {
        "type": "decision_answered",
        "wait": wait.key,
        "question": wait.decision.get("question", ""),
        "answer": wait.decision["answer"],
        "next": next_step,
    }


def _leave_blocked(item: Item) -> None:
    """Move a released `blocked` item to `next`. A new task with no type goes to `backlog`
    with a note saying why (GRPH-3485): a release has nobody to name the type, and it is
    not guessed."""
    from app.services import items as items_svc

    landing = items_svc.next_or_held(item)
    if landing != "next":
        item.evidence = items_svc.append_evidence(item.evidence, [items_svc.held_note()])
    item.status = landing


def unblock(db: Session, item_id: str, *, actor=None, surface: str = "rest") -> dict:
    """Clear the blocker. `next`, or `in_progress` when the lease is still live. A new task
    with no type lands in `backlog` (`_leave_blocked`); the reply's `status` says which."""
    item = _get(db, item_id)
    if item.status != "blocked":
        raise ActionRefused(f"{item.key} is {item.status}, not blocked")
    before = _snap(item)
    item.blocker = ""
    if _lease_live(item):
        item.status = "in_progress"
    else:
        _leave_blocked(item)
    eid = _event(db, "unblock", {item.id: (item, before)}, actor=actor, surface=surface,
                 primary=item)
    db.commit()
    return {"item": item.key, "status": item.status, "event_id": eid}


def release_when_blocking_fix_done(db: Session, fix: Item) -> list[str]:
    """After `fix` reaches `done`, return items it was the last open blocking fix for.

    The dependency is `item DEPENDS ON fix` with reason ``blocking fix``. Each such
    item that is blocked only by that filing goes through `unblock`. A typed wait,
    a manual blocker, or a second blocking fix that is still open is left alone
    (GRPH-1772).
    """
    from sqlalchemy import select

    from app.models import Link
    from app.services.items import BLOCKING_FIX_BLOCKER_SUFFIX, BLOCKING_FIX_REASON

    if fix.status != "done":
        return []
    dependent_ids = db.scalars(select(Link.a).where(
        Link.type == "dependency", Link.b == fix.id,
        Link.reason == BLOCKING_FIX_REASON)).all()
    released: list[str] = []
    for dep_id in dict.fromkeys(dependent_ids):
        dependent = db.get(Item, dep_id)
        if dependent is None or dependent.status != "blocked":
            continue
        if not _blocked_only_by_filing(db, dependent, BLOCKING_FIX_BLOCKER_SUFFIX):
            continue
        if _open_blocking_fixes(db, dependent, BLOCKING_FIX_REASON):
            continue
        unblock(db, dependent.id)
        released.append(dependent.id)
    return released


def _blocked_only_by_filing(db: Session, item: Item, suffix: str) -> bool:
    """The block is the text filing writes, not a wait and not a person's note."""
    if wait_tags_on(item) or unfinished_wait_deps(db, item):
        return False
    return (item.blocker or "").endswith(suffix)


def _open_blocking_fixes(db: Session, item: Item, reason: str) -> list[Item]:
    from sqlalchemy import select

    from app.models import Link

    ids = db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item.id, Link.reason == reason)).all()
    open_fixes: list[Item] = []
    for dep_id in dict.fromkeys(ids):
        dep = db.get(Item, dep_id)
        if dep is not None and dep.status != "done":
            open_fixes.append(dep)
    return open_fixes


def release_claim(db: Session, item_id: str, *, actor=None, surface: str = "rest") -> dict:
    """Drop the lease and return the item to `next` with no holder."""
    from app.services import fleet as fleet_svc

    item = _get(db, item_id)
    if not item.claimed_by:
        raise ActionRefused(f"{item.key} has no holder")
    if item.status in ("done", "review"):
        raise ActionRefused(f"{item.key} is {item.status}; there is no build claim to release")
    before = _snap(item)
    fleet_svc.release_reservations(db, item_id=item.id)
    item.claimed_by = None
    item.claimed_at = None
    item.assignee = ""
    _leave_blocked(item)  # `next`; a held `backlog`/`blocked` task with no type: `backlog`
    eid = _event(db, "release_claim", {item.id: (item, before)}, actor=actor, surface=surface,
                 primary=item)
    db.commit()
    return {"item": item.key, "status": item.status, "event_id": eid}


def snooze(db: Session, item_id: str, *, until, actor=None, surface: str = "rest") -> dict:
    """Hide the blocker from triage until `until` (a datetime in the future)."""
    from app.models import utcnow

    item = _get(db, item_id)
    until = _aware(until)
    if until is None or until <= utcnow():
        raise ValueError("`until` must be in the future")
    before = _snap(item)
    item.snoozed_until = until
    eid = _event(db, "snooze", {item.id: (item, before)}, actor=actor, surface=surface,
                 primary=item, meta={"until": until.isoformat()})
    db.commit()
    return {"item": item.key, "snoozed_until": until.isoformat(), "event_id": eid}


def escalate(db: Session, item_id: str, *, actor=None, surface: str = "rest") -> dict:
    """Record an escalation and email the project owner(s) when email is configured.

    Nothing changes on the item, so there is no state to restore: undoing it retracts the
    record but cannot unsend the email.
    """
    from sqlalchemy import select

    from app.config import settings
    from app.models import Membership, User
    from app.services.email import send_email

    item = _get(db, item_id)
    to: list[str] = []
    if settings.smtp_host:
        owners = db.scalars(select(Membership.user_id).where(
            Membership.project_id == item.project_id, Membership.role == "owner")).all()
        to = [u.email for u in (db.get(User, o) for o in owners) if u is not None and u.email]
    eid = _event(db, "escalate", {item.id: (item, _snap(item))}, actor=actor, surface=surface,
                 primary=item, meta={"emailed": len(to)})
    db.commit()
    for addr in to:
        send_email(addr, f"[Graphban] {item.key} needs attention",
                   f"{item.key} {item.title} was escalated from triage.\n"
                   f"Blocker: {item.blocker or '(none)'}")
    return {"item": item.key, "emailed": len(to), "event_id": eid}


def undo(db: Session, item_id: str, *, actor=None, surface: str = "rest") -> dict:
    """Undo the newest blocker action on this item, if nothing has changed since."""
    from sqlalchemy import select

    from app.models import Event

    item = _get(db, item_id)
    last = db.scalar(select(Event).where(
        Event.target_type == "item", Event.target_id == item.key,
        Event.action.like("blocker.%")).order_by(Event.id.desc()).limit(1))
    if last is None or last.action not in _ACTION_EVENTS:
        raise ActionRefused(f"nothing to undo on {item.key}")
    snaps = (last.meta or {}).get("items") or {}
    rows = {i: db.get(Item, i) for i in snaps}
    for i, row in rows.items():
        after = snaps[i]["after"]
        if row is None or {k: v for k, v in _snap(row).items() if k in after} != after:
            raise ActionRefused(
                f"{item.key} changed after `{last.action}`; undo is only for the latest change")
    for i, row in rows.items():
        _restore(row, snaps[i]["before"])
    if last.action == "blocker.answer":
        from app.services import rulings as rulings_svc

        rulings_svc.unsettle(db, (last.meta or {}).get("ruling"))
    ev = Event(
        actor_type="user", actor_id=getattr(actor, "id", "") or "",
        actor_label=getattr(actor, "handle", "") or getattr(actor, "name", "") or "",
        surface=surface, action="blocker.undo", target_type="item", target_id=item.key,
        project_id=item.project_id, meta={"undoes": last.id, "action": last.action})
    db.add(ev)
    db.flush()
    from app.services import project_sync_outbox as outbox
    outbox.note_event(
        db, project_id=item.project_id, target_type="item", target_id=item.key,
        action="blocker.undo", meta=ev.meta,
    )
    db.commit()
    return {"item": item.key, "undone": last.action, "event_id": ev.id}


def triage_blockers(db: Session, project_id: str | None = None,
                    include_open_questions: bool = False) -> list[dict]:
    """Blocked items for triage, snoozed ones hidden. Decision waits carry question/options.

    `include_open_questions` also lists unblocked items holding an open decision (GRPH-1606), so
    Triage shows everything `question_state` calls waiting on a person; each item appears once.
    """
    from app.models import utcnow
    from app.services import items as items_svc

    now = utcnow()
    out = []
    cands = list(items_svc.list_items(db, project_id=project_id, status="blocked"))
    if include_open_questions:
        seen = {it.id for it in cands}
        # Open items only: a finished item holds no open decision (GRPH-3063).
        cands += [it for it in items_svc.list_items(db, project_id=project_id, open_only=True)
                  if it.id not in seen and _open_decision_state(it) is not None]
    for it in cands:
        until = _aware(it.snoozed_until)
        if until is not None and until > now:
            continue
        row = {"id": it.key, "title": it.title, "blocker": it.blocker,
               "tags": it.tags, "claimed_by": it.claimed_by}
        d = decision_dict(it)
        if d:
            row["decision"] = d
        out.append(row)
    return out


def attach_to_claim(db: Session, wait: Item, agent_id: str | None) -> dict:
    """GRPH-1650. A decision wait filed by an agent holding an `in_progress` claim: store the
    wait `blocked`, link claimed item -> wait as a `dependency` (reason `wait:decision`) and
    block the claimed item with `blocker` = the wait id, in one transaction.

    A caller holding no claim gets no guessed link, and the reply says so.
    """
    from app.models import Link
    from app.services import items as items_svc

    held = items_svc.live_claim(db, agent_id) if agent_id else None
    if held is None or held.status != "in_progress" or held.id == wait.id:
        db.commit()  # the wait itself, left uncommitted by an MCP caller for this one write
        db.refresh(wait)
        return {"linked": False,
                "note": "no ticket was linked: the caller holds no in_progress claim. "
                        "File the wait `blocked`, link the item to it as a dependency "
                        "and set its blocker yourself."}
    wait.status = "blocked"
    db.add(Link(project_id=held.project_id, a=held.id, b=wait.id, type="dependency",
                reason="wait:decision", confidence=1.0))
    held.status = "blocked"
    held.blocker = wait.id
    db.commit()
    db.refresh(wait)
    return {"linked": True, "item": held.key, "wait": wait.key,
            "note": f"{wait.key} stored blocked; {held.key} linked as dependent and blocked "
                    f"on it. Stop and exit: answering {wait.key} releases {held.key}."}
