"""The arbiter's recommendation record (GRPH-P153 "Recommendation record", GRPH-3107).

An agent recommends an answer to a decision wait, or declines because the question is a
person's alone. Either is one `Ruling` row on one version of the question. Recording it
changes nothing else: the wait stays open, what waits on it stays blocked, and no claim moves.
The person decides through `answer_wait` (REST or MCP), exactly as before.

- Sources use `waits.SOURCE_KINDS` and resolve through `waits._resolve_source`, the check
  `answer_wait` already applies, so a reference one refuses the other refuses too.
- A recommendation with no source must say that nothing recorded decides the question
  (`nothing_recorded=true`); the person sees `NOTHING_RECORDED`.
- One row per (wait, `question_version`). The version is a digest of the question and its
  options, so editing either makes the earlier row read `out_of_date` and frees a new one.
- The app's purpose (GRPH-3156): the project's governing preamble is what the arbiter reads as a
  limit, never as proof — it is not a source kind. The server stores the version in force on
  each row (0 = none); the arbiter may name a `purpose_conflict`, refused on a decline and
  when the project has no preamble.
- Industry standards (GRPH-3200): with the project's "Look up industry standards" switch on,
  the arbiter may send `standards`, `[{title, url, applies}]` its web search found, and
  `standards_searched`. A standard is never a source kind and never makes a question
  "recorded"; https URLs only, bounded counts and lengths, and the server never opens a URL.
  Either is refused while the switch is off (rule `ruling.standards_need_switch`).
"""
# area: core
from __future__ import annotations

import hashlib
import json
import secrets

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Agent, ApiKey, ArbiterStart, Item, Project, Ruling
from app.services import arbiter_config, arbiter_pause, arbiter_starts
from app.services import waits as waits_svc

KINDS = ("recommend", "decline")

#: One question in this many is answered by the person before its recommendation is shown
#: (owner decision 2026-12-25). Drawn once, when the recommendation is recorded.
ANSWER_FIRST_ONE_IN = 5
OUTCOMES = ("accepted", "answered_differently", "passed_on")

#: What the person reads on a recommendation that cites nothing.
NOTHING_RECORDED = ("Nothing recorded decides this question: this recommendation is the "
                    "arbiter's own judgement.")


#: The most preamble text an arbiter key's `get_context` returns (GRPH-3156); longer is cut and
#: the reply says so.
PREAMBLE_CAP = 6000

#: What the person reads on a recommendation made when the project had no preamble.
NO_PREAMBLE = "This project has no stated purpose, so the recommendation wasn't checked against one."


class RulingRefused(ValueError):
    """The recommendation cannot be recorded as sent."""


class SourceRefused(RulingRefused):
    """A source does not resolve, or none is sent without saying nothing recorded decides
    (rule `ruling.sources_resolve`)."""


class AlreadyRecommended(RulingRefused):
    """This version of the question already carries a recommendation (rule `ruling.one_per_version`)."""


class PartyRefused(RulingRefused):
    """The agent asked the question, or built or reviewed the item that waits on it
    (rule `ruling.not_by_a_party`, GRPH-3109)."""


class AcceptNeedsPerson(RulingRefused):
    """Accepting a recommendation is a signed-in person's act: an agent or an API key cannot
    (rule `ruling.accept_by_person`, GRPH-3111)."""


class QuestionChanged(RulingRefused):
    """The question or its options changed since the page loaded, so Accept is refused and the
    page shows the new version (rule `ruling.accept_current_version`)."""

    def __init__(self, message: str, version: str):
        super().__init__(message)
        self.version = version


class PurposeConflictRefused(RulingRefused):
    """A `purpose_conflict` on a decline, or where the project has no preamble to conflict with
    (rule `ruling.purpose_conflict_needs_preamble`)."""


class StandardsRefused(RulingRefused):
    """`standards` or `standards_searched` sent while the project's "Look up industry
    standards" switch is off, or a standard that is malformed: not https, too many, too long
    (rule `ruling.standards_need_switch`, GRPH-3200)."""


#: The most standards one recommendation carries, and the longest title, URL and `applies`.
MAX_STANDARDS = 8
STANDARD_TITLE_MAX = 200
STANDARD_URL_MAX = 500
STANDARD_APPLIES_MAX = 400

#: What the person reads beside the standards: who found them, and that nobody checked them.
STANDARDS_NOTE = "Found by the arbiter's web search; not checked by Graphban."
#: What the person reads when the arbiter searched and listed none.
NO_STANDARD_FOUND = "No clear standard found."


def check_standards(standards, searched: bool, *, switch_on: bool) -> list[dict]:
    """The standards as they are stored, or `StandardsRefused`. Nothing is fetched."""
    from urllib.parse import urlsplit

    if standards is None and not searched:
        return []
    if not switch_on:
        raise StandardsRefused(
            "this project's \"Look up industry standards\" switch is off: send no `standards` "
            "and no `standards_searched` (a project owner or admin turns it on from the Triage "
            "page)")
    if standards is None:
        return []
    if not isinstance(standards, list):
        raise StandardsRefused("`standards` is a list of {title, url, applies}")
    if len(standards) > MAX_STANDARDS:
        raise StandardsRefused(f"at most {MAX_STANDARDS} standards on one recommendation")
    out: list[dict] = []
    for i, std in enumerate(standards, 1):
        if not isinstance(std, dict):
            raise StandardsRefused(f"standard {i} is not an object {{title, url, applies}}")
        title = str(std.get("title") or "").strip()
        url = str(std.get("url") or "").strip()
        applies = str(std.get("applies") or "").strip()
        if not title or not url or not applies:
            raise StandardsRefused(f"standard {i} needs a `title`, a `url` and `applies`, one "
                                   "sentence on how it bears on the question")
        if len(title) > STANDARD_TITLE_MAX or len(url) > STANDARD_URL_MAX \
                or len(applies) > STANDARD_APPLIES_MAX:
            raise StandardsRefused(
                f"standard {i} is too long: title at most {STANDARD_TITLE_MAX}, url at most "
                f"{STANDARD_URL_MAX}, applies at most {STANDARD_APPLIES_MAX} characters")
        # The URL comes from search results others wrote: one `urlsplit` cannot parse (an
        # unclosed IPv6 bracket, a bad port) is refused by the same rule, never a bare error.
        try:
            parts = urlsplit(url)
            host, _port = parts.hostname, parts.port
            has_userinfo = parts.username is not None or parts.password is not None
        except ValueError as e:
            raise StandardsRefused(f"standard {i}: the url cannot be read ({e})") from e
        if parts.scheme != "https" or not host or any(c.isspace() for c in url):
            raise StandardsRefused(f"standard {i}: the url must be an https address")
        if has_userinfo or "@" in parts.netloc:
            # `https://owasp.org@evil.example/` reads as OWASP and opens another site.
            raise StandardsRefused(f"standard {i}: the url must not carry a user name or "
                                   "password (`user@host`)")
        if any(seen["url"] == url for seen in out):
            continue  # the same address twice: the first is kept
        out.append({"title": title, "url": url, "applies": applies})
    return out


class SaysSameNeeded(RulingRefused):
    """The person answered first and the two answers are not both one of the options: nothing
    is recorded until they say whether they mean the same."""


def parties(db: Session, wait: Item) -> set[str]:
    """The agents who may not recommend on `wait`: whoever asked it, and whoever built or
    reviewed the item waiting on it (GRPH-3109).

    The asker is the agent stored as `decision.asked_by` when it was filed, plus, as
    `answer_wait` reads it, the holder or builder of an item that depends on the wait, and the
    agent that filed it through a project link. A wait that carries its own work counts as
    waiting on itself.
    """
    from app.models import Link

    waiting = [wait] + list(db.scalars(select(Item).join(Link, Link.a == Item.id).where(
        Link.type == "dependency", Link.b == wait.id)).all())
    out = {wait.filed_by_agent_id} if wait.filed_by_agent_id else set()
    decision = wait.decision if isinstance(wait.decision, dict) else {}
    if decision.get("asked_by"):
        # The agent that filed it (GRPH-3109). A question filed before this is recorded
        # carries none, and keeps the check on the items waiting on it.
        out.add(str(decision["asked_by"]))
    for it in waiting:
        out |= {who for who in (it.claimed_by, it.built_by, it.reviewed_by,
                                it.review_claimed_by) if who}
    return out


def question_open(db: Session, item_id: str | None) -> bool:
    """Is this decision wait still there and unanswered: not `done`, no recorded answer?"""
    question = db.get(Item, item_id) if item_id else None
    if question is None or question.status == "done":
        return False
    decision = question.decision if isinstance(question.decision, dict) else {}
    return not decision.get("answer")


def _question(item: Item) -> tuple[str, list[str]]:
    d = item.decision if isinstance(item.decision, dict) else {}
    return str(d.get("question") or ""), [str(o) for o in (d.get("options") or [])]


def question_version(item: Item) -> str:
    """A digest of the wait's question and options. Same text, same version."""
    question, options = _question(item)
    raw = json.dumps({"question": question, "options": options}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


#: Ledger actions that move the sync version of a question (GRPH-3443): an edit of its text or
#: options (`waits.set_decision`) and the undo of an answer (`waits.undo`). Events are never
#: restored by an undo, so the count only climbs.
_VERSION_ACTIONS = ("question.edit", "blocker.undo")


def _moves_version(event) -> bool:
    if event.action == "question.edit":
        return True
    return event.action == "blocker.undo" and (event.meta or {}).get("action") == "blocker.answer"


def sync_question_version(item: Item, events=()) -> str:
    """The version the console keeps an answer against. The one function for it: sending the
    question and applying an answer both call it.

    `question_version` (the arbiter's digest) is its base and stays as it is. Each edit of the
    text or options and each undone answer adds one to a counter kept in the audit ledger,
    not in `decision`, so an edit back or an undo never returns an earlier version. A question
    with none of those events has the bare digest, so a ruling recorded before this ticket
    still matches without a rewrite. `events` is the item's ledger rows (any others are ignored).
    """
    digest = question_version(item)
    n = sum(1 for e in events if _moves_version(e))
    return digest if n == 0 else f"{digest}-{n}"


def sync_question_version_for(db: Session, item: Item) -> str:
    from app.models import Event

    rows = db.scalars(select(Event).where(
        Event.target_type == "item", Event.target_id.in_({item.key, item.id}),
        Event.action.in_(_VERSION_ACTIONS))).all()
    return sync_question_version(item, rows)


#: `record_try` takes a `question_version` argument, which shadows the function there.
_version_of = question_version


def _model_of(db: Session, agent_id: str) -> str:
    agent = db.get(Agent, agent_id) if agent_id else None
    caps = (agent.capabilities or {}) if agent is not None else {}
    return str(caps.get("model") or "")


def _harness_of(db: Session, agent_id: str) -> str:
    """The harness the agent declared (GRPH-3347), "" when it declared none. The watcher fills
    an empty one from what it launched (`record_try`); a vendor is not a harness and never stands
    in for one."""
    agent = db.get(Agent, agent_id) if agent_id else None
    caps = (agent.capabilities or {}) if agent is not None else {}
    return str(caps.get("harness") or "")


def to_dict(row: Ruling, current_version: str | None = None, *, answered: bool = False) -> dict:
    """One recommendation as a read returns it. A row chosen to be answered first is a bare
    stub until the question is answered (`answered`): no read returns its text before then, to
    anybody, the arbiter that wrote it included (GRPH-3111)."""
    out = {
        "id": row.id, "kind": row.kind, "question_version": row.question_version,
        "answer_first": bool(row.answer_first), "outcome": row.outcome or "",
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    if row.answer_first and not answered:
        out["hidden"] = True
    else:
        out.update({
            "hidden": False, "question": row.question, "options": list(row.options or []),
            "option": row.option, "text": row.text, "reason": row.reason,
            "would_change": row.would_change, "sources": list(row.sources or []),
            "nothing_recorded": row.nothing_recorded, "agent_id": row.agent_id,
            # GRPH-3347. None = not recorded, never a blank or a guess; `identity_note` says in
            # words which of the two is missing. The watcher fills an empty one from its launch.
            "model": row.model or None,
            "harness": row.harness or None,
            "identity_note": waits_svc.not_recorded_note({"model": row.model,
                                                          "harness": row.harness}),
            # GRPH-3156. None = recorded before the preamble was read: say neither.
            "preamble_version": row.preamble_version,
            "purpose_conflict": row.purpose_conflict or "",
            "no_preamble": NO_PREAMBLE if row.preamble_version == 0 else "",
            # GRPH-3200. Hidden with the rest on an answer-first row still open.
            "standards": list(row.standards or []),
            "standards_searched": bool(row.standards_searched),
            "standards_note": STANDARDS_NOTE if row.standards else "",
            "no_standard_found": NO_STANDARD_FOUND
            if row.standards_searched and not row.standards else "",
        })
    if current_version is not None:
        out["out_of_date"] = row.question_version != current_version
    return out


def _answered(item: Item) -> bool:
    return item.status == "done" or bool(_decision(item).get("answer"))


def _draw_answer_first() -> bool:
    """One question in `ANSWER_FIRST_ONE_IN`, at random, when the recommendation is recorded."""
    return secrets.randbelow(ANSWER_FIRST_ONE_IN) == 0


def rows_for(db: Session, items: list[Item]) -> dict[str, list[Ruling]]:
    """Every wait's recommendations in one statement, for a list that renders many."""
    out: dict[str, list[Ruling]] = {it.id: [] for it in items}
    if out:
        for r in db.scalars(select(Ruling).where(Ruling.item_id.in_(list(out)))
                            .order_by(Ruling.id)).all():
            out[r.item_id].append(r)
    return out


def for_item(db: Session, item: Item, rows: list[Ruling] | None = None) -> list[dict]:
    """Every recommendation on this wait, oldest first, each saying whether it is out of date.
    One chosen to be answered first is hidden until the wait is answered."""
    if rows is None:
        rows = db.scalars(select(Ruling).where(Ruling.item_id == item.id)
                          .order_by(Ruling.id)).all()
    current = question_version(item)
    answered = _answered(item)
    return [to_dict(r, current, answered=answered) for r in rows]


def current_for_person(db: Session, item: Item, rows: list[Ruling] | None = None) -> dict:
    """What the Triage row shows beside the question: this version's recommendation (hidden when
    answer-first and still open), the arbiter's tries and why it left the question to the
    person, and whether an arbiter is working on it now (GRPH-3351). Only the current version of
    the question is shown."""
    version = question_version(item)
    out = [r for r in for_item(db, item, rows) if r["question_version"] == version]
    d = _decision(item)
    left = d.get("arbiter_left_to_person")
    return {"question_version": version, "rulings": out,
            "arbiter_tries": [_try_read(t) for t in _tries(item, version)],
            "arbiter_left_to_person": left if isinstance(left, dict)
            and left.get("question_version") == version else None,
            "arbiter_working": working_state(db, item)}


def _governing_preamble(db: Session, project_id: str):
    from app.services import design_sets

    return design_sets._preamble(db, project_id)


def preamble_for_arbiter(db: Session, project_id: str | None) -> dict | None:
    """The governing preamble of `project_id` as an arbiter key reads it (GRPH-3156):
    `{version, text, cut}`, the text capped at `PREAMBLE_CAP`; None when there is none.
    Written by a person for this project, so it is not fenced as somebody else's material."""
    doc = _governing_preamble(db, project_id) if project_id else None
    if doc is None:
        return None
    from app.services.specs import _reassemble

    full = _reassemble(doc)
    out = {"version": doc.version, "text": full[:PREAMBLE_CAP], "cut": len(full) > PREAMBLE_CAP}
    if out["cut"]:
        out["note"] = f"cut at {PREAMBLE_CAP} of {len(full)} characters"
    return out


def _own_project_source(db: Session, project_id: str, src: dict) -> None:
    """Refuse a source that belongs to another project (GRPH-3430), linked or not. A shared or
    org-wide memory shard is another project's source here too. Only `recommend` checks this;
    an answer to a question resolves sources as before."""
    from app.models import MemoryShard, Prd
    from app.services import keys

    kind, ref = src["kind"], src["ref"]
    owner: str | None = None
    if kind == "prd":
        prd = db.get(Prd, keys.resolve_prd(db, ref) or ref)
        owner = prd.project_id if prd is not None else None
    elif kind == "memory":
        shard = db.get(MemoryShard, ref)
        owner = shard.project_id if shard is not None else None
    elif kind == "decision":
        other = db.get(Item, keys.resolve_item(db, ref) or ref)
        owner = other.project_id if other is not None else None
    else:
        return
    if owner != project_id:
        raise SourceRefused(f"source {kind} {ref!r} belongs to another project; a "
                            "recommendation rests only on its own project's record")


def recommend(db: Session, wait_id: str, *, agent: str, kind: str = "recommend",
              option: str | None = None, text: str | None = None, reason: str | None = None,
              would_change: str | None = None, sources: list | None = None,
              nothing_recorded: bool = False, purpose_conflict: str | None = None,
              standards: list | None = None, standards_searched: bool = False) -> dict:
    """Record a recommendation (or a decline) on the current version of a decision wait.

    Writes one `Ruling` row and nothing else.
    """
    wait = waits_svc._get(db, wait_id)
    if not waits_svc.is_decision_wait(wait):
        raise RulingRefused(f"{wait.key} is not a decision wait")
    decision = wait.decision if isinstance(wait.decision, dict) else {}
    if wait.status == "done" or decision.get("answer"):
        raise RulingRefused(f"{wait.key} is already answered")
    if agent and agent in parties(db, wait):
        raise PartyRefused(
            f"{agent} asked the question on {wait.key}, or built or reviewed the work waiting "
            "on it, and cannot recommend an answer; another agent must")
    kind = (kind or "recommend").strip().lower()
    if kind not in KINDS:
        raise RulingRefused(f"kind is one of {', '.join(KINDS)}")
    option, text = (option or "").strip(), (text or "").strip()
    reason, would_change = (reason or "").strip(), (would_change or "").strip()
    if not reason:
        raise RulingRefused("a recommendation or a decline needs a `reason`")
    question, options = _question(wait)

    resolved: list[dict] = []
    note = ""
    if kind == "decline":
        if option or text:
            raise RulingRefused("a decline recommends nothing: send no `option` or `text`")
    else:
        if not option and not text:
            raise RulingRefused("a recommendation needs an `option` or `text`")
        if option and options and option not in options:
            raise RulingRefused(f"{option!r} is not one of the options: {', '.join(options)}")
    if sources is not None and not isinstance(sources, list):
        raise RulingRefused("`sources` is a list")
    for src in sources or []:
        if isinstance(src, dict) and str(src.get("kind") or "").strip().lower() in (
                "standard", "standards"):
            raise SourceRefused("a standard is not a source: send it in `standards`, never "
                                "`sources`; it decides nothing recorded")
        try:
            one = waits_svc._resolve_source(db, src)
        except ValueError as e:
            raise SourceRefused(str(e).replace("an agent answer", "a source")) from e
        _own_project_source(db, wait.project_id, one)
        resolved.append(one)
    if kind == "recommend" and not resolved:
        if not nothing_recorded:
            raise SourceRefused(
                "a recommendation with no source must say that nothing recorded decides the "
                "question (`nothing_recorded: true`)")
        note = NOTHING_RECORDED
    elif nothing_recorded and resolved:
        raise RulingRefused("`nothing_recorded` contradicts the sources sent")
    # GRPH-3156. The version in force is the server's to record, never the arbiter's.
    preamble = _governing_preamble(db, wait.project_id)
    preamble_version = preamble.version if preamble is not None else 0
    purpose_conflict = (purpose_conflict or "").strip()
    if purpose_conflict and kind == "decline":
        raise PurposeConflictRefused(
            "a decline recommends nothing, so it cannot go against the app's purpose: send no "
            "`purpose_conflict`")
    if purpose_conflict and preamble is None:
        raise PurposeConflictRefused(
            f"project {wait.project_id} has no preamble, so there is no stated purpose for a "
            "recommendation to go against: send no `purpose_conflict`")

    project = db.get(Project, wait.project_id)
    stored = check_standards(standards, bool(standards_searched),
                             switch_on=bool(project is not None and project.arbiter_standards))
    searched = bool(standards_searched) or bool(stored)

    version = question_version(wait)
    existing = db.scalars(select(Ruling).where(
        Ruling.item_id == wait.id, Ruling.question_version == version)).first()
    if existing is not None:
        raise AlreadyRecommended(
            f"{wait.key} already has a {existing.kind} on this version of the question "
            f"(by {existing.agent_id or 'unknown'}); a new one can be made when the question "
            "or its options change")
    row = Ruling(
        project_id=wait.project_id, item_id=wait.id, question_version=version,
        question=question, options=options, kind=kind, option=option, text=text,
        reason=reason, would_change=would_change, sources=resolved, nothing_recorded=note,
        agent_id=agent or "", model=_model_of(db, agent), harness=_harness_of(db, agent),
        preamble_version=preamble_version, purpose_conflict=purpose_conflict,
        standards=stored, standards_searched=searched,
        answer_first=kind == "recommend" and _draw_answer_first(),
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError as e:
        raise AlreadyRecommended(
            f"{wait.key} already has a recommendation on this version of the question") from e
    # GRPH-3351. The recommendation (or decline) is saved: the arbiter's working status ends.
    # Only touched when one is stored, so a recommendation on a question nobody started an
    # arbiter for changes nothing else.
    from sqlalchemy.orm.attributes import flag_modified

    wd = dict(_decision(wait))
    if wd.pop("arbiter_working", None) is not None:
        wait.decision = wd
        flag_modified(wait, "decision")
    # GRPH-3425. The recommendation closes the start it came from.
    opened = arbiter_starts.open_start(db, wait.id, version)
    arbiter_starts.close(db, wait.id, version, ending="recommended")
    if opened is not None:
        arbiter_pause.succeeded(db, opened.machine)  # GRPH-3429: the pause on it ends
    queue_for_sync(db, wait)
    db.commit()
    return {"wait": wait.key, "ruling": to_dict(row, version), "rulings": for_item(db, wait)}


# ---- starting the arbiter (GRPH-P153 "Starting the arbiter", GRPH-3110) ------------------------
#
# A `ruling-wanted` watcher asks `wanted()` which questions an arbiter may be started for, with
# its own key, and records each child it ran with `record_try()`. Nothing here touches the
# person's alert: `waits.hand_to_person` writes it exactly as before, and a question is wanted
# only AFTER it was handed, so a recommendation can never delay it.

#: Children per version of a question. The second starts only when the first left no
#: recommendation, so a person never sees two for one version.
MAX_TRIES = 2
#: What the watcher saw of a child: it exited by itself, it was stopped at its time limit, or
#: it never started. Whether it recommended is read from the `rulings` table here, never taken
#: on the watcher's word: an `exited` try is stored as `recommended` or `no_recommendation`.
TRY_ENDINGS = ("exited", "timed_out", "failed_to_start")
#: Endings that add no try and pause the machine instead (GRPH-3429).
PAUSE_ENDINGS = ("out_of_quota", "signed_out")
#: What is recorded when the last try left nothing (`decision.arbiter_left_to_person`).
LEFT_TO_PERSON = ("{n} arbiter tries on this version of the question ended without a "
                  "recommendation; it is left to the person")
#: What is recorded when a try never started (GRPH-3214). The watcher records `failed_to_start`
#: when the server refused the arbiter's key by rule, and starts no other child on that version,
#: so the first one is final: the person reads why on the Triage page, where a try's `detail`
#: is not shown.
COULD_NOT_START = "The arbiter could not start{why}; it is left to the person"

#: GRPH-3351. The event a watcher sends when it STARTS an arbiter child — not an ending. It
#: records `decision.arbiter_working` (the question reads as being looked at) and costs no try.
START_EVENT = "started"
#: How long a started arbiter reads as working before it expires on its own (GRPH-3351). The
#: watcher stops its child at the same limit (`gbfleet.watcher.ARBITER_LIMIT`, owner decision
#: 2026-12-25); a backend test pins the two equal. A child that dies or never reports back stops
#: reading as working once this passes, with nobody having to clear it.
WORKING_SECONDS = 15 * 60
#: The status an arbiter heartbeats when it begins writing its recommendation (GRPH-3351). The
#: skill instructs it; a live arbiter agent reporting it turns the stored "looking" into
#: "writing" on reads. Matched as a prefix, so "writing recommendation" and "writing the answer"
#: both read as writing.
WRITING_STATUS_PREFIX = "writing"


class ArbiterTryRefused(RulingRefused):
    """A try cannot be recorded as sent (422)."""


def _decision(item: Item) -> dict:
    return item.decision if isinstance(item.decision, dict) else {}


def _tries(item: Item, version: str) -> list[dict]:
    return [t for t in (_decision(item).get("arbiter_tries") or [])
            if isinstance(t, dict) and t.get("question_version") == version]


def _try_read(t: dict) -> dict:
    """One stored try as a read returns it (GRPH-3347): model/harness/asker_model/asker_harness
    are None when not recorded, `identity_note` says in words which are missing, and `same_model`
    is recomputed from the try's own two models — True when both are known and equal, False when
    both are known and differ, None when either is unknown. Recomputing reads a try stored before
    this change (which wrote `same_model: false` for an unknown asker) as not-recorded, never as
    "different"."""
    model = str(t.get("model") or "")
    harness = str(t.get("harness") or "")
    asker = str(t.get("asker_model") or "")
    asker_harness = str(t.get("asker_harness") or "")
    out = dict(t)
    out["model"] = model or None
    out["harness"] = harness or None
    out["asker_model"] = asker or None
    out["asker_harness"] = asker_harness or None
    out["same_model"] = (model == asker) if (model and asker) else None
    out["identity_note"] = waits_svc.not_recorded_note(
        {"model": model, "harness": harness,
         "asker's model": asker, "asker's harness": asker_harness})
    return out


def _has_ruling(db: Session, item: Item, version: str) -> bool:
    return db.scalars(select(Ruling.id).where(
        Ruling.item_id == item.id, Ruling.question_version == version)).first() is not None


def _asker_model(item: Item) -> str:
    """The asker's model as snapshotted when the question was filed (GRPH-3347), "" when not
    recorded. A question filed before the snapshot, or by a credential rather than a registered
    agent, reads as not recorded: the asker's current capabilities are not what it ran on then."""
    return str(_decision(item).get("asker_model") or "")


def _asker_harness(item: Item) -> str:
    """The asker's harness as snapshotted at filing (GRPH-3347), "" when not recorded."""
    return str(_decision(item).get("asker_harness") or "")


def wanted(db: Session, project_id: str) -> list[dict]:
    """The questions in `project_id` an arbiter may be started for now: a decision wait that is
    open, already handed to a person (`decision.needs_person_at`), carries no recommendation on
    its current version, has fewer than `MAX_TRIES` tries on that version, and none of them
    failed to start.

    A question not handed yet is never here: the answering child looks for a source first, and
    the arbiter is started only for what that left to a person. A question whose current version
    already has a start with no ending is not here either (GRPH-3425); starts that have run
    past their limit are given up first."""
    return [row for _item, row in wanted_rows(db, [project_id])]


def wanted_rows(db: Session, project_ids: list[str]) -> list[tuple[Item, dict]]:
    """`wanted` for any number of projects, as (question item, row) pairs (GRPH-3427).

    Every read is made once for all the projects named, so the statement count does not grow
    with the questions: the open decisions, the starts with no ending, the recommendations
    and the work each question is about (`_outside_work`) are each one query.

    Named more than one project, it settles the stale starts of every project on the server,
    not only the ones named, so a reader of some projects (a member's
    `GET /api/settings/arbiter/status`) also gives up stale starts in projects they cannot
    read. That is the same giving up each project's own read would have done; nothing of those
    projects is returned."""
    from app.models import Link
    from app.services import outside_review

    if not project_ids:
        return []
    # One statement however many projects; settling every project's stale starts is what each
    # of them would have done (GRPH-3433).
    arbiter_starts.settle(db, project_id=project_ids[0] if len(project_ids) == 1 else None)
    running = {(q, v) for q, v in db.execute(select(
        ArbiterStart.question_id, ArbiterStart.question_version).where(
        ArbiterStart.project_id.in_(project_ids), ArbiterStart.open_slot.is_not(None)))}
    rows = db.scalars(select(Item).where(Item.project_id.in_(project_ids),
                                         Item.decision.is_not(None),
                                         Item.status != "done")).all()
    cands = []
    for item in rows:
        d = _decision(item)
        if not waits_svc.is_decision_wait(item) or d.get("answer") or not d.get("needs_person_at"):
            continue
        version = question_version(item)
        if (item.id, version) in running:
            continue
        tries = _tries(item, version)
        if len(tries) >= MAX_TRIES or any(t.get("ended") == "failed_to_start" for t in tries):
            # GRPH-3214. A start the server refused is refused again while nothing changed;
            # the question is left to the person until it is edited.
            continue
        cands.append((item, version, tries))
    if not cands:
        return []
    ids = [i.id for i, _v, _t in cands]
    ruled = {(i, v) for i, v in db.execute(select(Ruling.item_id, Ruling.question_version).where(
        Ruling.item_id.in_(ids)))}
    about: dict[str, list[Item]] = {i: [] for i in ids}
    for wait_id, it in db.execute(select(Link.b, Item).join(Item, Link.a == Item.id).where(
            Link.type == "dependency", Link.b.in_(ids))):
        about[wait_id].append(it)
    out = []
    for item, version, tries in cands:
        if (item.id, version) in ruled:
            continue
        if any(outside_review.filed_by_request_review(it) for it in [item, *about[item.id]]):
            continue  # `arbiter.outside_work_goes_to_person`: never wanted
        out.append((item, {"id": item.key, "question_version": version, "tries": tries,
                           "asker_model": _asker_model(item)}))
    return out


def arbiter_state(db: Session, project, *, can_change: bool) -> dict:
    """The project's arbiter switch and, while it is on, the questions wanted now."""
    on = arbiter_config.arbiter_is_on(db, project)
    return {"project_id": project.id, "on": on, "mode": project.arbiter_mode, "can_change": can_change,
            # GRPH-3200: may the default child search for industry standards. A watcher that
            # reads no such field grants no web tool.
            "standards": bool(project.arbiter_standards),
            "max_tries": MAX_TRIES, "wanted": wanted(db, project.id) if on else []}


def _try_owns_ruling(db: Session, wait: Item, row: Ruling, agent_id: str, seat: str) -> bool:
    """Whether this try may fill `row`'s empty model/harness (GRPH-3347 bounce).

    The watcher names a launch by seat. Two children can run on the same question version,
    so a late ending must match the author's key even after the working status has cleared.
    Older callers can name the agent directly or omit both when there is only one child."""
    author = (row.agent_id or "").strip()
    if not author:
        return False
    named = (agent_id or "").strip()
    if named:
        if author != named:
            return False
        if not seat:
            return True
    agents = select(Agent.id).join(ApiKey, Agent.api_key_id == ApiKey.id).where(
        ApiKey.arbiter_question_id == wait.id)
    if seat:
        return db.scalar(agents.where(Agent.id == author, ApiKey.arbiter_seat_id == seat)) == author
    return set(db.scalars(agents)) == {author}


def record_try(db: Session, project_id: str, wait_ref: str, *, model: str, ended: str,
               detail: str = "", question_version: str = "", harness: str = "",
               agent_id: str = "", seat: str = "", reset_at: str = "",
               _gave_up: bool = False) -> dict:
    """Record one arbiter child on the question it ran for: its model and harness, the asker's
    model and harness beside them, and how it ended. The last try on a version that left no
    recommendation, and one that never started, also record `decision.arbiter_left_to_person`
    with why.

    GRPH-3347: the watcher started the child, so it knows the model and harness it ran on even
    when the child registered without capabilities. What it names here backfills that child's
    recommendation row when `model`/`harness` are empty (a value the child declared is kept,
    never overwritten). A ruling by any other agent on the same version is left as it was.
    `same_model` is True only when both models are known and equal,
    False when both are known and differ, and None when either is unknown — an unknown is never
    reported as "different".

    `ended=START_EVENT` is the watcher saying it STARTED a child (GRPH-3351), not an ending: it
    writes `decision.arbiter_working` (the question reads as being looked at, with the start
    time, the model and the harness carried in `detail`) and appends no try, so a start costs the
    question nothing. A terminal ending clears that working status on the version it ran on.

    `seat` is the id of the seat the watcher minted for that one child — an id, never the seat's
    code. The start stores it, and it is what binds "writing" to this attempt: only the agent
    registered on the key limited to that seat and this question turns the status to writing
    (`_arbiter_writing`). An ending that names a seat ends only the status its own child started
    and fills only a ruling by an agent registered on that seat's key.

    The try counts on `question_version`, the version the child was started for, so an edit
    while it ran neither costs the new version a try nor turns a recommendation made on the old
    one into `no_recommendation`. Absent (an older watcher), the question's version now.

    The wait is re-read under a row lock and written in the same transaction, as
    `waits.hand_to_person` does, so an answer committed meanwhile is kept, never overwritten."""
    from sqlalchemy.orm.attributes import flag_modified

    from app.models import utcnow

    ended = (ended or "").strip().lower()
    if (ended != START_EVENT and ended not in TRY_ENDINGS and ended not in PAUSE_ENDINGS
            and not _gave_up):
        raise ArbiterTryRefused(f"`ended` is one of {', '.join(TRY_ENDINGS + PAUSE_ENDINGS)} "
                                f"or {START_EVENT!r}")
    try:
        found = waits_svc._get(db, wait_ref)
    except Exception as e:  # noqa: BLE001 - the router answers 404 the same way for both
        raise ArbiterTryRefused(f"no such question {wait_ref!r}") from e
    if found.project_id != project_id:
        raise ArbiterTryRefused(f"no such question {wait_ref!r} in this project")
    if not waits_svc.is_decision_wait(found):
        raise ArbiterTryRefused(f"{found.key} is not a decision wait")
    model = (model or "").strip()
    harness = (harness or "").strip()
    seat = (seat or "").strip()[:64]
    detail = (detail or "").strip()[:500]
    asker = _asker_model(found)
    asker_harness = _asker_harness(found)
    try:
        wait = db.execute(select(Item).where(Item.id == found.id).with_for_update()
                          .execution_options(populate_existing=True)).scalar_one()
        current_version = _version_of(wait)
        version = (question_version or "").strip()[:64] or current_version
        if ended == START_EVENT:
            # GRPH-3351. The watcher started a child: the question reads as being looked at,
            # with the start time, the model and the harness (`detail`). No try is appended, so
            # a start costs the question nothing. An older watcher never sends this, and the
            # question then reads as it does today. A version already carrying a recommendation
            # is not working — nothing to look at.
            # A delayed start for an edited-away question must leave the current child's
            # status intact. Compare against the version re-read under the lock.
            working = None
            if version == current_version and not _has_ruling(db, wait, version):
                working = {"question_version": version, "started_at": utcnow().isoformat(),
                           "model": model, "harness": detail, "limit_seconds": WORKING_SECONDS}
                # The seat stays server-side: reads carry the phase it decides, never the id.
                d = dict(_decision(wait))
                d["arbiter_working"] = {**working, "seat": seat}
                wait.decision = d
                flag_modified(wait, "decision")
            arbiter_starts.note_launch(db, wait.id, version, seat, model=model, harness=detail)
            queue_for_sync(db, wait)
            db.commit()
            return {"wait": wait.key, "try": None, "working": working, "left_to_person": None}
        # GRPH-3425. The ending closes the start it names. One that arrives after its start
        # was given up adds no second try and closes nothing else.
        # GRPH-3432. Whether it recommended is read from the rulings table, never from the
        # watcher's ending: a child that recommended is recorded as `exited` (then
        # `recommended`) even if a quota or signed-out message follows.
        if ended in PAUSE_ENDINGS and _has_ruling(db, wait, version):
            ended = "exited"
        if ended in PAUSE_ENDINGS:
            # GRPH-3429. Out of quota or signed out: no try. The start closes, the machine it
            # ran on pauses, and the question stays wanted. `waits.hand_to_person` is not run.
            start = (arbiter_starts.start_for_seat(db, wait.id, version, seat) if seat
                     else arbiter_starts.open_start(db, wait.id, version))
            closed = arbiter_starts.close(db, wait.id, version, seat=seat, ending=ended)
            if closed == "closed" and start is not None:
                arbiter_pause.pause(db, start.machine, ended, reset_at=reset_at, model=model)
            d = dict(_decision(wait))
            working = d.get("arbiter_working")
            if isinstance(working, dict) and working.get("question_version") == version and (
                    not seat or not working.get("seat") or working["seat"] == seat):
                d.pop("arbiter_working", None)
                wait.decision = d
                flag_modified(wait, "decision")
            db.commit()
            return {"wait": wait.key, "try": None, "paused": closed == "closed",
                    "left_to_person": None}
        started = (arbiter_starts.start_for_seat(db, wait.id, version, seat) if seat
                   else arbiter_starts.open_start(db, wait.id, version))
        closed = arbiter_starts.close(db, wait.id, version, seat=seat, ending=ended,
                                      gave_up=_gave_up)
        if closed == "closed" and started is not None and not _gave_up and ended not in (
                "failed_to_start", "timed_out"):
            arbiter_pause.succeeded(db, started.machine)
        if closed == "late":
            queue_for_sync(db, wait)
            db.commit()
            left = _decision(wait).get("arbiter_left_to_person") or {}
            return {"wait": wait.key, "try": None, "late": True,
                    "left_to_person": left if left.get("question_version") == version else None}
        recommended = _has_ruling(db, wait, version)
        if ended == "exited":
            ended = "recommended" if recommended else "no_recommendation"
        # GRPH-3347. The watcher's launch facts fill the launched child's empty model/harness.
        # A ruling by another agent on this version is not this try's to rewrite.
        row = db.scalars(select(Ruling).where(Ruling.item_id == wait.id,
                                              Ruling.question_version == version)).first()
        if row is not None and _try_owns_ruling(db, wait, row, agent_id, seat):
            if model and not row.model:
                row.model = model
            if harness and not row.harness:
                row.harness = harness
        d = dict(_decision(wait))
        # GRPH-3351. The attempt ended: the working status it carried ends with it, on the
        # version it ran on. A start on a newer version (the question was edited) is left alone,
        # and so is one another child started: an ending that names its seat ends only the
        # status stored for that seat. An ending with no seat (an older watcher) ends the
        # version's status, as does one on a start that stored none.
        working = d.get("arbiter_working")
        if isinstance(working, dict) and working.get("question_version") == version and (
                not seat or not working.get("seat") or working["seat"] == seat):
            d.pop("arbiter_working", None)
        tries = list(d.get("arbiter_tries") or [])
        entry = {"n": len(_tries(wait, version)) + 1, "question_version": version,
                 "model": model, "harness": harness,
                 "asker_model": asker, "asker_harness": asker_harness,
                 "same_model": (model == asker) if (model and asker) else None,
                 "ended": ended, "recommended": recommended, "detail": detail,
                 "at": utcnow().isoformat()}
        tries.append(entry)
        d["arbiter_tries"] = tries
        if not recommended and ended == "failed_to_start":
            d["arbiter_left_to_person"] = {
                "question_version": version, "at": entry["at"],
                "reason": COULD_NOT_START.format(why=f": {detail}" if detail else "")}
        elif not recommended and entry["n"] >= MAX_TRIES:
            d["arbiter_left_to_person"] = {"question_version": version, "at": entry["at"],
                                           "reason": LEFT_TO_PERSON.format(n=entry["n"])}
        wait.decision = d
        flag_modified(wait, "decision")
        queue_for_sync(db, wait)
        db.commit()
    except Exception:
        db.rollback()
        raise
    left = d.get("arbiter_left_to_person") or {}
    return {"wait": wait.key, "try": _try_read(entry),
            "left_to_person": left if left.get("question_version") == version else None}


def _parse_iso(value):
    from datetime import datetime, timezone

    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _arbiter_writing(db: Session, item: Item, seat: str) -> bool:
    """Is the arbiter of THIS attempt reporting that it is writing (GRPH-3351)?

    The attempt is the seat the watcher minted for one child and named when it recorded the
    start. Only an agent registered on the key limited to that seat and this question counts, so
    another attempt on the same question — an earlier child still heartbeating, or one started
    for a version the question has since left — never turns this start into writing. Binding by
    seat rather than by time also means the order of the child's first heartbeat and the
    watcher's start report does not matter: the watcher spawns the child before it reports the
    start, and a child that was already writing when the report landed reads as writing.

    The child heartbeats the status the skill names; only a status renewed within the presence
    TTL counts, so a child that died after saying "writing" does not keep the question reading
    as writing. A start that named no seat cannot be bound to an agent and reads as looking."""
    from app.models import ApiKey
    from app.services import fleet as fleet_svc

    if not seat:
        return False
    agents = db.scalars(select(Agent).join(ApiKey, Agent.api_key_id == ApiKey.id)
                        .where(ApiKey.arbiter_question_id == item.id,
                               ApiKey.arbiter_seat_id == seat)).all()
    return any(fleet_svc.status_state(agent) == "reported"
               and (agent.status_text or "").strip().lower().startswith(WRITING_STATUS_PREFIX)
               for agent in agents)


def working_state(db: Session | None, item: Item, *, now=None) -> dict | None:
    """The arbiter's live status on this question (GRPH-3351), or None when it is not working.

    Derived on every read, never stored as a flag to clear: the question reads as working only
    while the stored start is on the CURRENT version, the question is unanswered, no
    recommendation or decline is saved on it, and the time limit has not passed. So an edited
    question drops the old version's status, a saved recommendation ends it, and a child that
    dies or never reports back stops reading as working once its limit passes — nobody clears it.

    `phase` is "looking" until the arbiter of this attempt reports it is writing, then
    "writing". The attempt is the seat the start named (`_arbiter_writing`), so a new start
    after an edit or a restart does not inherit another attempt's writing, whichever of the two
    reported last. The status carries only the start time, model, harness and phase: never the
    seat, the recommendation, nor whether one exists while it is held back until the person
    answers. `db` may be None on a detached read; the version and expiry checks still apply, the
    ruling and writing checks need a session.
    """
    from datetime import datetime, timezone

    w = _decision(item).get("arbiter_working")
    if not isinstance(w, dict):
        return None
    version = question_version(item)
    if w.get("question_version") != version or _answered(item):
        return None
    started = _parse_iso(w.get("started_at"))
    if started is None:
        return None
    limit = w.get("limit_seconds")
    if not isinstance(limit, (int, float)) or limit <= 0:
        limit = WORKING_SECONDS
    now = now or datetime.now(timezone.utc)
    if (now - started).total_seconds() >= limit:
        return None
    if db is not None and _has_ruling(db, item, version):
        return None
    seat = w.get("seat") if isinstance(w.get("seat"), str) else ""
    phase = "writing" if db is not None and _arbiter_writing(db, item, seat) else "looking"
    return {"question_version": version, "phase": phase, "started_at": w.get("started_at"),
            "model": w.get("model") or "", "harness": w.get("harness") or "",
            "limit_seconds": int(limit)}


# ---- the arbiter's status on a synced item record (GRPH-3446) -----------------------------------

#: The statuses an item record's `arbiter` may carry.
SYNC_STATUSES = ("off", "looking", "writing", "answered", "left_to_you",
                 "hidden_until_you_answer", "not_answered")


def sync_status(db: Session, item: Item, rows: list[Ruling], *, arbiter_on: bool,
                now=None) -> str:
    """The arbiter's status on a question for the console, from what is stored now.

    `rows` are the item's rulings. Order: a recommendation to be answered first (while the
    question is open) is `hidden_until_you_answer`; any other recommendation for this version
    is `answered`; a decline, or the last try ending with nothing, is `left_to_you`; then `off`
    when the arbiter is off for the project; then a live attempt (`working_state`, which
    carries its own limit) as `looking` or `writing`. Anything else, including an attempt past
    its limit, is `not_answered`. Nothing is stored: an attempt that dies simply stops reading
    as live."""
    version = question_version(item)
    current = [r for r in rows if r.question_version == version]
    answered = _answered(item) or item.status == "done"
    if any(r.kind == "recommend" and r.answer_first and not answered for r in current):
        return "hidden_until_you_answer"
    if any(r.kind == "recommend" for r in current):
        return "answered"
    if any(r.kind == "decline" for r in current):
        return "left_to_you"
    left = _decision(item).get("arbiter_left_to_person")
    if isinstance(left, dict) and left.get("question_version") == version:
        return "left_to_you"
    if not arbiter_on:
        return "off"
    live = working_state(db, item, now=now)
    if live is not None:
        return live["phase"]
    return "not_answered"


def queue_for_sync(db: Session, item: Item) -> None:
    """Queue the item's record for the console after the arbiter's status on it may have
    moved (a start, looking to writing, a ruling, a decline, an ending). Does not commit.
    The flush drops a send whose body the console already holds, so a call that changes
    nothing costs nothing."""
    from app.services import project_sync_outbox as outbox

    try:
        with db.begin_nested():
            outbox.capture(db, project_id=item.project_id, entity_type="item",
                           entity_id=item.key, change_class=outbox.CHANGE_STATUS,
                           action="arbiter.status", meta={"item": item.key})
    except Exception:  # noqa: BLE001 — the sync must never break the arbiter's own write
        import logging

        logging.getLogger("graphban.rulings").exception("arbiter status capture failed")


# ---- the person's answer (GRPH-P153 "The person's answer", GRPH-3111) --------------------------
#
# `waits.answer_wait` calls these inside the transaction that holds the wait's row lock, so the
# version check on Accept and the write of the outcome are made against the question as it is
# at that moment, never as the page last saw it.

def accept_target(db: Session, wait: Item, ruling_id: int, *, agent: str | None) -> Ruling:
    """The recommendation a person presses Accept on. An agent cannot; a decline or another
    wait's recommendation is not acceptable; one still hidden cannot be accepted unread."""
    if agent:
        raise AcceptNeedsPerson(
            "accepting a recommendation is a signed-in person's act; an agent or an API key "
            "cannot accept one")
    row = db.get(Ruling, ruling_id)
    if row is None or row.item_id != wait.id or row.kind != "recommend":
        raise RulingRefused(f"{ruling_id} is not a recommendation on {wait.key}")
    if row.answer_first and not _answered(wait):
        raise RulingRefused("this question is answered first: give an answer, then the "
                            "recommendation is shown")
    return row


def check_version(locked: Item, row: Ruling, shown_version: str | None) -> None:
    """On Accept, under the lock: the recommendation and the page must both be on the question
    as it stands now."""
    now = question_version(locked)
    if row.question_version != now or (shown_version and shown_version != now):
        raise QuestionChanged(
            f"the question on {locked.key} changed since this page loaded; the new version is "
            "shown", now)


def settle(db: Session, wait: Item, answer: dict, *, accepted: Ruling | None, agent: str | None,
           says_same: bool | None, can_ask: bool = True) -> Ruling | None:
    """Store what was done with this version's recommendation, in the answer's transaction:
    `passed_on` for an agent passing on a session's answer, `accepted` for Accept or an answer
    that says the same, `answered_differently` otherwise. `can_ask` is false where the person cannot
    be asked whether they say the same (a console sync): such an answer is `passed_on`.
    Nothing when there is none."""
    from app.models import utcnow

    row = accepted
    if row is None:
        version = question_version(wait)
        row = db.scalars(select(Ruling).where(
            Ruling.item_id == wait.id, Ruling.question_version == version,
            Ruling.kind == "recommend")).first()
    if row is None:
        return None
    if agent:
        outcome = "passed_on"
    elif accepted is not None:
        outcome = "accepted"
    else:
        choice = str(answer.get("choice") or "")
        both_options = bool(row.options and row.option and choice)
        given = " ".join(str(answer.get("text") or "").split())
        recommended = " ".join((row.text or "").split())
        if not choice and given and recommended and given == recommended:
            # GRPH-3661: the same free text is an agreement whichever button sent it and
            # whether or not the recommendation had finished appearing; the server decides.
            outcome = "accepted"
        elif both_options:
            outcome = "accepted" if choice == row.option else "answered_differently"
        elif row.answer_first and says_same is None and not can_ask:
            # A linked console cannot show the recommendation or ask: the answer is kept and
            # counts as neither (GRPH-3111).
            outcome = "passed_on"
        elif row.answer_first:
            if says_same is None:
                raise SaysSameNeeded(
                    "your answer and the recommendation are not both one of the question's "
                    "options: say whether they mean the same")
            outcome = "accepted" if says_same else "answered_differently"
        else:
            outcome = "answered_differently"
    row.outcome = outcome
    row.settled_at = utcnow()
    return row


def unsettle(db: Session, ruling_id: int | None) -> None:
    """An answer was undone: the recommendation it settled is unsettled again. If it was to be
    answered first, the person has now seen its text, so it is shown from here on and their next
    answer is not counted as given before seeing it. Other versions' rows are never touched."""
    row = db.get(Ruling, ruling_id) if ruling_id else None
    if row is not None:
        row.outcome, row.settled_at, row.answer_first = "", None, False


def for_answered(db: Session, wait: Item) -> list[dict]:
    """The recommendations on the version of the question that was answered, never an older one."""
    version = question_version(wait)
    return [r for r in for_item(db, wait) if r["question_version"] == version]


# ---- agreement numbers (GRPH-P153 "Agreement numbers", GRPH-3112) -----------------------------
#
# Read from the rows as they are, never from running totals: undoing an answer clears a row's
# outcome and its answer-first mark, and the next read simply counts it again. Counts only — no
# text, no per-question rows — so an answer-first recommendation still hidden leaks nothing.

#: What the Triage page says under the numbers (owner decision 2026-12-25).
DECIDES_NOTHING = (
    "These numbers do not let the arbiter decide anything: it only recommends. Letting it decide "
    "one kind of question alone is for a later PRD. As a guide only, that would take at least 30 "
    "answered questions of that kind, with 95% agreement on those the person answered first.")


def _share(accepted: int, differently: int) -> float | None:
    """Accepted over accepted plus answered differently. Passed on is in neither. None (no
    percentage) when nothing was answered either way."""
    answered = accepted + differently
    return round(accepted / answered, 4) if answered else None


def _answered_at(item: Item, row: Ruling):
    from datetime import datetime, timezone

    answer = _decision(item).get("answer")
    at = answer.get("at") if isinstance(answer, dict) else None
    if isinstance(at, (int, float)):
        return datetime.fromtimestamp(at, tz=timezone.utc)
    return row.settled_at


def _aware(dt):
    from datetime import timezone
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def _empty_outcomes() -> dict:
    return {"accepted": 0, "answered_differently": 0, "passed_on": 0, "agreement": None}


def _empty_kind(kind: str) -> dict:
    return {"searched": _empty_outcomes(), "not_searched": _empty_outcomes(),"kind": kind, "recommendations": 0, "accepted": 0, "answered_differently": 0,
            "passed_on": 0, "declined": 0, "open": 0, "out_of_date": 0, "not_recorded": 0,
            "agreement": None, "middle_seconds": None,
            "answer_first": {"accepted": 0, "answered_differently": 0, "passed_on": 0,
                             "agreement": None}}


def summary(db: Session, project_id: str) -> dict:
    """The agreement numbers of one project; see `summary_many`."""
    return summary_many(db, [project_id])[project_id]


def summary_many(db: Session, project_ids: list[str]) -> dict[str, dict]:
    """`summary` for several projects in two statements (GRPH-3433), keyed by project id.

    Per question kind, what was done with the arbiter's recommendations in `project_id`.

    - `recommendations`: `recommend` rows on any version; `declined`: `decline` rows, which
      never get an outcome and are counted only there.
    - `accepted`, `answered_differently`, `passed_on`: the stored outcome.
    - `open`: no outcome, the question unanswered and on the version recommended on.
      `out_of_date`: no outcome and the question has changed since — never settled, never open.
      `not_recorded`: no outcome although the question was answered on that version (answered
      before outcomes were stored).
    - `agreement`: accepted / (accepted + answered differently); None with no such answers.
    - `answer_first`: the same outcomes and share for those the person answered before seeing
      the recommendation. They are also in the kind's totals.
    - `searched` / `not_searched` (GRPH-3200): the same outcomes and share split by whether the
      arbiter searched for industry standards. Every settled recommendation is in one of them.
    - `middle_seconds`: the median time from the question's creation to its answer, over the
      recommendations with an outcome.

    Every kind in `waits.QUESTION_KINDS` is listed; one with no recommendations reads zeros
    and `agreement` None. Two statements: the rulings, then their questions.
    """
    all_rows = db.scalars(select(Ruling).where(Ruling.project_id.in_(project_ids))
                          .order_by(Ruling.id)).all() if project_ids else []
    ids = sorted({r.item_id for r in all_rows})
    items = {it.id: it for it in db.scalars(select(Item).where(Item.id.in_(ids))).all()} \
        if ids else {}
    return {pid: _summary_of(pid, [r for r in all_rows if r.project_id == pid], items)
            for pid in project_ids}


def _summary_of(project_id: str, rows: list, items: dict) -> dict:
    from statistics import median

    kinds = {k: _empty_kind(k) for k in waits_svc.QUESTION_KINDS}
    waits: dict[str, list[float]] = {k: [] for k in kinds}
    for r in rows:
        item = items.get(r.item_id)
        if item is None:
            continue
        kind = (waits_svc.decision_dict(item) or {}).get("question_kind") \
            or waits_svc.DEFAULT_QUESTION_KIND
        out = kinds.setdefault(kind, _empty_kind(kind))
        waits.setdefault(kind, [])
        if r.kind == "decline":
            out["declined"] += 1
            continue
        out["recommendations"] += 1
        if r.outcome in OUTCOMES:
            out[r.outcome] += 1
            if r.answer_first:
                out["answer_first"][r.outcome] += 1
            out["searched" if r.standards_searched else "not_searched"][r.outcome] += 1
            at, made = _aware(_answered_at(item, r)), _aware(item.created_at)
            if at is not None and made is not None:
                waits[kind].append(max(0.0, (at - made).total_seconds()))
        elif r.question_version != question_version(item):
            out["out_of_date"] += 1
        elif _answered(item):
            out["not_recorded"] += 1
        else:
            out["open"] += 1
    for kind, out in kinds.items():
        out["agreement"] = _share(out["accepted"], out["answered_differently"])
        af = out["answer_first"]
        af["agreement"] = _share(af["accepted"], af["answered_differently"])
        for split in ("searched", "not_searched"):
            out[split]["agreement"] = _share(out[split]["accepted"],
                                             out[split]["answered_differently"])
        out["middle_seconds"] = int(median(waits[kind])) if waits[kind] else None
    return {"project_id": project_id, "kinds": list(kinds.values()),
            "decides_nothing": DECIDES_NOTHING}
