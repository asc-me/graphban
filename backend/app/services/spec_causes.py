"""Trace a gap in a live spec to the work behind it (GRPH-3732, GRPH-P176).

Two halves, and neither calls a model or the network:

* `record_first_seen` runs inside `stack.replace_app_topology`, in the same transaction as
  the new map. For each part and connection the replaced map did not hold, it keeps the
  commit range between the two maps and the files the producer named as proof.
* `trail` and `summary` only read. A trail has four steps: the gap, the merged ticket in that
  range whose changes touched the proof files, that ticket's PRD section at the version it was
  built from, and the instructions its agent received.

A step the ledger cannot prove is named in `missing` (D1: no trail, no tag). Two or more
tickets that could have added the part are all named and none is picked. A change no ticket
covers ends the trail at `no_ticket`. The server has no checkout: commits and changed files
are the ones the ledger holds for merged items (the merge receipt, and the declared
touchpoints the supervisor gates the branch against).
"""
# area: core
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from fnmatch import fnmatch

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Delegation, Item, SpecCauseDecision, StackFirstSeen

PART = "part"
CONNECTION = "connection"

# Trail statuses.
TRACED = "traced"          # one ticket; `missing` may still name a later step
AMBIGUOUS = "ambiguous"    # two or more tickets could have added it; none is picked
NO_TICKET = "no_ticket"    # a change merged with no ticket: the trail ends there
UNKNOWN = "unknown"        # an earlier step is missing: the range, or the files that prove it


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def connection_key(a: str, b: str) -> str:
    """One key for a connection whichever way round it is read."""
    x, y = sorted((a, b))
    return f"{x} > {y}"


def _files(entry: dict) -> list[str]:
    out: list[str] = []
    provs = [entry.get("provenance")]
    extra = entry.get("provenances")
    if isinstance(extra, list):
        provs.extend(extra)
    for p in provs:
        f = p.get("file") if isinstance(p, dict) else None
        if isinstance(f, str) and f.strip() and f.strip() not in out:
            out.append(f.strip())
    return out


def record_parts(components, infrastructure, external_services, unresolved, edges
                 ) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """`(parts, connections)` of a posted record: graph id or connection key -> proof files.

    Ids follow the exported map (`app:<dir>`, `infra:<id>`, `ext:<id>`, `unresolved:<id>`)."""
    from app.services import stack as stack_svc

    parts: dict[str, list[str]] = {}
    produced: dict[str, str] = {}
    for comp in components or []:
        if not isinstance(comp, dict):
            continue
        directory = comp.get("dir") if isinstance(comp.get("dir"), str) else ""
        # A posted record is already normalised, and so is the row kept from one.
        gid = stack_svc.own_node_id(directory)
        parts[gid] = _files(comp)
        produced[str(comp.get("id") or directory or ".")] = gid
    for group, prefix in ((infrastructure, "infra"), (external_services, "ext"),
                          (unresolved, "unresolved")):
        for item in group or []:
            if isinstance(item, dict) and item.get("id"):
                gid = f"{prefix}:{item['id']}"
                parts[gid] = _files(item)
                produced[str(item["id"])] = gid
    conns: dict[str, list[str]] = {}
    for e in edges or []:
        if not isinstance(e, dict):
            continue
        a, b = produced.get(str(e.get("from") or "")), produced.get(str(e.get("to") or ""))
        if a and b and a != b:
            conns[connection_key(a, b)] = _files(e)
    return parts, conns


def record_first_seen(db: Session, project_id: str, old, norm: dict, *, at: datetime) -> int:
    """Keep the range for each part and connection `old` did not hold. Adds rows and does not
    commit: the caller commits them with the map. `old` is the replaced `AppTopology` row, or
    None. With no old map, or one without a commit, there is no range to keep."""
    if old is None or not (old.mapped_sha or "") or not (norm.get("mapped_sha") or ""):
        return 0
    before_parts, before_conns = record_parts(old.components, old.infrastructure,
                                              old.external_services, old.unresolved, old.edges)
    parts, conns = record_parts(norm["components"], norm["infrastructure"], norm["external"],
                                norm["unresolved"], norm["edges"])
    have = {(r.kind, r.key) for r in db.scalars(
        select(StackFirstSeen).where(StackFirstSeen.project_id == project_id))}
    added = 0
    for kind, now, prior in ((PART, parts, before_parts), (CONNECTION, conns, before_conns)):
        for key, files in sorted(now.items()):
            if key in prior or (kind, key) in have:
                continue
            db.add(StackFirstSeen(
                project_id=project_id, kind=kind, key=key, from_sha=old.mapped_sha,
                to_sha=norm["mapped_sha"], from_at=_aware(old.mapped_at), to_at=_aware(at),
                files=list(files)))
            added += 1
    return added


# ── reading a trail ──────────────────────────────────────────────────────────

def _touches(touchpoints, files: list[str]) -> bool:
    for tp in touchpoints or []:
        if not isinstance(tp, str) or not tp.strip():
            continue
        tp = tp.strip()
        base = tp.rstrip("*").rstrip("/")
        for f in files:
            if f == tp or fnmatch(f, tp) or (base and f.startswith(base + "/")):
                return True
    return False


def _merged_in(db: Session, project_id: str, lo: datetime, hi: datetime) -> list[Item]:
    from app.services import audit_export

    rows = list(db.scalars(select(Item).where(Item.project_id == project_id,
                                              Item.status == "done").order_by(Item.id)))
    times = audit_export.merge_times(db, rows)
    out = []
    for it in rows:
        t = _aware(times.get(it.id))
        if t is not None and lo < t <= hi and audit_export.is_merged(it):
            out.append(it)
    return out


def _prd_step(db: Session, item: Item) -> dict:
    from app.models import PrdVersion
    from app.services import prds as prds_svc

    if not item.prd_id or not item.prd_section:
        return {"recorded": False, "reason": "the ticket names no PRD section"}
    prd = prds_svc.get_prd(db, item.prd_id, project_ids=[item.project_id])
    # People see `GRPH-P176`, never the stored `PRD-176`.
    shown = prd.key if prd else item.prd_id
    version = item.baseline_at_claim
    if not version:
        return {"recorded": False, "prd_id": item.prd_id, "prd_key": shown,
                "section": item.prd_section,
                "reason": "the version the ticket was built from was not recorded"}
    row = db.scalars(select(PrdVersion).where(PrdVersion.prd_id == item.prd_id,
                                              PrdVersion.version == version)).first()
    body = prds_svc.section_bodies(row.body or "").get(item.prd_section) if row else None
    if body is None:
        return {"recorded": False, "prd_id": item.prd_id, "prd_key": shown,
                "section": item.prd_section, "version": version, "reason": "that section is not in the recorded version"}
    return {"recorded": True, "prd_id": item.prd_id, "prd_key": shown,
            "section": item.prd_section, "version": version, "text": body}


def _instructions_step(db: Session, item: Item) -> dict:
    from app.services import agent_instructions

    rows = list(db.scalars(select(Delegation).where(Delegation.item_id == item.id)
                           .order_by(Delegation.created_at, Delegation.id)))
    if not rows:
        return {"recorded": False, "reason": "no delegation recorded for the ticket"}
    chosen = next((d for d in reversed(rows) if d.outcome == "signed_off"), rows[-1])
    got = agent_instructions.for_delegation(db, chosen)
    if not got["recorded"]:
        return {"recorded": False, "delegation_id": chosen.id, "hash": got.get("hash"),
                "reason": "the instructions were not recorded, or are past 180 days"}
    return {"recorded": True, "delegation_id": chosen.id, "hash": got["hash"],
            "text": got["text"], "skills": got["skills"]}


def trail(db: Session, project_id: str, kind: str, key: str) -> dict:
    """The trail for one part (`kind=part`, a graph id) or connection (`kind=connection`, a
    `connection_key`). Reads only."""
    gap = {"kind": kind, "key": key}
    row = db.scalars(select(StackFirstSeen).where(
        StackFirstSeen.project_id == project_id, StackFirstSeen.kind == kind,
        StackFirstSeen.key == key)).first()
    out = {"gap": gap, "status": UNKNOWN, "range": None, "tickets": [],
           "prd_section": None, "instructions": None, "missing": []}
    if row is None:
        out["missing"].append("range: no commit range was recorded for this part")
        return out
    out["range"] = {"from": row.from_sha, "to": row.to_sha}
    files = list(row.files or [])
    if not files:
        out["missing"].append("files: the producer named no file that proves this part")
        return out
    lo, hi = _aware(row.from_at), _aware(row.to_at)
    if lo is None or hi is None:
        out["missing"].append("range: the time of the range was not recorded")
        return out
    hits = [it for it in _merged_in(db, project_id, lo, hi) if _touches(it.touchpoints, files)]
    if not hits:
        out["status"] = NO_TICKET
        return out
    out["tickets"] = [{"id": it.id, "title": it.title} for it in hits]
    if len(hits) > 1:
        out["status"] = AMBIGUOUS
        return out
    item = hits[0]
    out["status"] = TRACED
    out["prd_section"] = _prd_step(db, item)
    out["instructions"] = _instructions_step(db, item)
    for name in ("prd_section", "instructions"):
        if not out[name]["recorded"]:
            out["missing"].append(f"{name}: {out[name]['reason']}")
    return out


# ── deciding the possible cause (GRPH-3734) ─────────────────────────────────

PRD_GAP_LEFT_OUT = "prd_gap_left_out"
PRD_GAP_LOST_IN_SPLIT = "prd_gap_lost_in_split"
PROMPT_ISSUE = "prompt_issue"
NONE = "none"
UNKNOWN_CAUSE = "unknown"
# One ticket missed it: the trail shows the miss, with no tag (GRPH-3733).
SINGLE_MISS = "single_miss"
# A prompt issue needs this many distinct tickets that missed the same thing.
PROMPT_ISSUE_MIN_TICKETS = 2

CAUSE_LABELS = {
    PRD_GAP_LEFT_OUT: "PRD gap: left out",
    PRD_GAP_LOST_IN_SPLIT: "PRD gap: lost when it was split into tickets",
    PROMPT_ISSUE: "Prompt issue",
    NONE: "None. The trail says the agent was told",
    SINGLE_MISS: "One ticket missed it: not enough to call a prompt issue",
}

# What a label gap should have carried: the tokens the diagram format defines.
# Bare words such as "auth" match author/authentication prose and would read as a
# clean trail (D1). These tokens do not.
LABEL_WORDS = ("%% boundary", "%% data", "%% link", "auth=", "transit=", "security label")


def mentions(text: str | None, terms) -> bool:
    """True when `text` cites any of `terms` (a spec id or slug, or a label token)."""
    low = (text or "").lower()
    return any(t and t.lower() in low for t in terms or [])


def decide(section_mentions: bool, rule_asks: bool, tickets_mention: bool,
           instructions_mention: bool) -> str:
    """The table, as one pure function over recorded facts (no model, D3).

    The PRD column counts as "mentions it" when the section does or a rule in force asks.
    When no ticket mentions it the instructions are "not needed" (nothing reached them to
    pass on). A combination the table does not name gives `none`: nothing in the trail shows
    the agent was not told."""
    asked = section_mentions or rule_asks
    if not tickets_mention:
        return PRD_GAP_LOST_IN_SPLIT if asked else PRD_GAP_LEFT_OUT
    if asked and not instructions_mention:
        return PROMPT_ISSUE
    return NONE


def spec_terms(db: Session, project_id: str) -> list[str]:
    """The live specs' ids and slugs: what a part or connection gap should have carried."""
    from app.services import spec_evidence as ev

    out: list[str] = []
    for s in ev.live_specs(db, project_id):
        for k in ("slug", "id", "spec_id"):
            v = s.get(k)
            if isinstance(v, str) and v and v not in out:
                out.append(v)
    return out


def needed_terms(db: Session, project_id: str, need: str, *,
                 specs: list[str] | None = None) -> list[str]:
    """What the work should have carried for one gap: the live specs' ids and slugs for a
    part or connection, the diagram format's label tokens for a label."""
    if need == "label":
        return list(LABEL_WORDS)
    return list(specs) if specs is not None else spec_terms(db, project_id)


def rules_ask(rul: dict | None, terms: list[str]) -> bool:
    """True when a rule on a live spec cites what the work should have carried."""
    for r in (rul or {}).get("rules") or []:
        if mentions(r.get("rule"), terms) or mentions(r.get("check"), terms):
            return True
    return False


def _prd_tickets_text(db: Session, item: Item) -> list[str]:
    rows = db.scalars(select(Item).where(Item.project_id == item.project_id,
                                         Item.prd_id == item.prd_id)).all()
    return [f"{r.title or ''}\n{r.description or ''}" for r in rows]


def cause_of(db: Session, t: dict, terms: list[str], *, rule_asks: bool = False) -> dict:
    """The possible cause for one trail. D1: a trail with a missing step, or without a single
    ticket, is `unknown` and names what is missing. Only ever "possible" (D2)."""
    if t["status"] != TRACED or t["missing"]:
        why = t["missing"] or [f"trail: it ends at {t['status']}"]
        return {"cause": UNKNOWN_CAUSE, "label": "Unknown", "possible": True, "missing": why}
    item = db.get(Item, t["tickets"][0]["id"])
    tickets = any(mentions(x, terms) for x in _prd_tickets_text(db, item))
    c = decide(mentions(t["prd_section"]["text"], terms), rule_asks, tickets,
               mentions(t["instructions"]["text"], terms))
    return {"cause": c, "label": CAUSE_LABELS[c], "possible": True, "missing": []}


def gap_needs(db: Session, project_id: str, mat=None, lab=None) -> dict[tuple[str, str], str]:
    """`(kind, key)` -> `spec` or `label`: which thing the work should have carried."""
    from app.services import spec_evidence as ev

    m = ev.match(db, project_id) if mat is None else mat
    need: dict[tuple[str, str], str] = {}
    if m.get("status") == ev.MEASURED:
        for n in m["components"]["recorded_not_drawn"]:
            need[(PART, n)] = "spec"
        for label in m["connections"]["recorded_not_drawn"]:
            a, _, b = label.partition(" > ")
            need[(CONNECTION, connection_key(a, b))] = "spec"
    lab = ev.labels(db, project_id) if lab is None else lab
    for c in lab.get("crossings") or []:
        if c.get("stack") and (not c["labelled"] or c["contradicted"]):
            need.setdefault((CONNECTION, c["stack"]), "label")
    for st in lab.get("stores") or []:
        if st.get("stack") and not st["labelled"]:
            need.setdefault((PART, st["stack"]), "label")
    return need


def limit_prompt_issues(trails: list[dict], needs: dict[tuple[str, str], str]) -> None:
    """A prompt issue is shown only when two or more tickets missed the same thing (the spec
    a part or connection should have cited, or the security labels). One miss keeps its trail
    and loses the tag. Each gap keeps at most one possible cause. Edits `trails` in place."""
    who: dict[str, set[str]] = {}
    for t in trails:
        if t["possible_cause"]["cause"] == PROMPT_ISSUE and t["tickets"]:
            need = needs.get((t["gap"]["kind"], t["gap"]["key"]), "spec")
            who.setdefault(need, set()).add(t["tickets"][0]["id"])
    for t in trails:
        pc = t["possible_cause"]
        if pc["cause"] != PROMPT_ISSUE:
            continue
        need = needs.get((t["gap"]["kind"], t["gap"]["key"]), "spec")
        if len(who.get(need, ())) < PROMPT_ISSUE_MIN_TICKETS:
            pc.update(cause=SINGLE_MISS, label=CAUSE_LABELS[SINGLE_MISS])


def summary(db: Session, project_id: str, mat=None, lab=None, rul=None) -> dict:
    """Every gap's trail, its possible cause, and the counts the Specs page shows.
    `with_missing_step` is how many trails name a missing step, so recording that has stopped
    working is noticed. `causes` counts each possible cause; nothing here refuses (D4).
    `mat`, `lab` and `rul` are the project-wide results when the caller already computed them."""
    from app.services import spec_evidence as ev

    needs = gap_needs(db, project_id, mat, lab)
    specs = spec_terms(db, project_id)
    rul = ev.rule_checks(db, project_id) if rul is None else rul
    trails = []
    for k, key in sorted(needs):
        t = trail(db, project_id, k, key)
        terms = needed_terms(db, project_id, needs[(k, key)], specs=specs)
        t["need"] = needs[(k, key)]
        t["possible_cause"] = cause_of(db, t, terms, rule_asks=rules_ask(rul, terms))
        trails.append(t)
    limit_prompt_issues(trails, needs)
    annotate_decisions(db, project_id, trails)
    by: dict[str, int] = {}
    for t in trails:
        c = t["possible_cause"]["cause"]
        by[c] = by.get(c, 0) + 1
    return {
        "trails": trails,
        "counts": {
            "trails": len(trails),
            "with_missing_step": sum(bool(t["missing"]) for t in trails),
            "ambiguous": sum(t["status"] == AMBIGUOUS for t in trails),
            "no_ticket": sum(t["status"] == NO_TICKET for t in trails),
            "causes": by,
            "undecided": sum(is_undecided(t) for t in trails),
            "rejected": sum(bool(t["decision"]) and t["decision"]["decision"] == REJECTED
                            for t in trails),
        },
    }


# ── showing it, and a person's answer (GRPH-3736) ───────────────────────────

CONFIRMED = "confirmed"
REJECTED = "rejected"
TAGS = {PRD_GAP_LEFT_OUT: "Possible PRD gap", PRD_GAP_LOST_IN_SPLIT: "Possible PRD gap",
        PROMPT_ISSUE: "Possible prompt issue"}


def trail_hash(t: dict) -> str:
    """A hash of what the trail shows: the range, the tickets, the PRD section text and
    version, the instructions' hash, the missing steps and the cause. A rejection lasts only
    while this stays the same."""
    prd = t.get("prd_section") or {}
    ins = t.get("instructions") or {}
    basis = {
        "gap": t["gap"], "status": t["status"], "range": t.get("range"),
        "tickets": [x["id"] for x in t.get("tickets") or []],
        "prd": [prd.get("version"), hashlib.sha256((prd.get("text") or "").encode()).hexdigest()],
        "instructions": ins.get("hash"), "missing": t.get("missing") or [],
        "cause": (t.get("possible_cause") or {}).get("cause"),
    }
    return hashlib.sha256(json.dumps(basis, sort_keys=True, default=str).encode()).hexdigest()


def annotate_decisions(db: Session, project_id: str, trails: list[dict]) -> None:
    """Give each trail its `trail_hash`, its `tag` (only a PRD gap or a prompt issue has one),
    and the person's `decision`. A rejection for the same trail sets `possible_cause.hidden`;
    for a changed trail the tag returns and `decision.current` is False. Edits in place."""
    rows = {(r.kind, r.key): r for r in db.scalars(select(SpecCauseDecision).where(
        SpecCauseDecision.project_id == project_id))}
    for t in trails:
        pc = t["possible_cause"]
        t["trail_hash"] = trail_hash(t)
        pc["tag"] = TAGS.get(pc["cause"])
        pc["hidden"] = False
        row = rows.get((t["gap"]["kind"], t["gap"]["key"]))
        t["decision"] = None
        if row is None:
            continue
        cur = row.trail_hash == t["trail_hash"]
        t["decision"] = {"decision": row.decision, "by": row.decided_by, "current": cur,
                         "at": _aware(row.decided_at).isoformat() if row.decided_at else None,
                         "filed_item_id": row.filed_item_id,
                         "reported_request_id": row.reported_request_id}
        if row.decision == REJECTED and cur:
            pc["hidden"] = True


def is_undecided(t: dict) -> bool:
    pc = t["possible_cause"]
    if not pc.get("tag") or pc.get("hidden"):
        return False
    d = t.get("decision")
    return not (d and d["decision"] == CONFIRMED and d["current"])


def undecided(db: Session, project_id: str, summ: dict | None = None) -> list[dict]:
    """The possible causes a person has not decided, for the Specs page."""
    summ = summary(db, project_id) if summ is None else summ
    return [{"gap": t["gap"], "need": t["need"], "cause": t["possible_cause"]["cause"],
             "tag": t["possible_cause"]["tag"], "label": t["possible_cause"]["label"],
             "tickets": t["tickets"]} for t in summ["trails"] if is_undecided(t)]


def visible_causes(db: Session, project_id: str) -> list[dict]:
    """Each tagged, not-hidden cause with its trail: what `get_document` gives an agent sent
    to fix a gap. Reading only; an agent may not act on it until `decision` is confirmed (D2)."""
    return [{"gap": t["gap"], "need": t["need"], "cause": t["possible_cause"]["cause"],
             "tag": t["possible_cause"]["tag"], "possible": True,
             "trail_hash": t["trail_hash"], "decision": t["decision"],
             "report_offer": report_offer(project_id, t)
             if t["possible_cause"]["cause"] == PROMPT_ISSUE else None,
             "confirmed": bool(t["decision"] and t["decision"]["decision"] == CONFIRMED
                               and t["decision"]["current"]),
             "trail": {k: t[k] for k in ("status", "range", "tickets", "prd_section",
                                         "instructions", "missing")}}
            for t in summary(db, project_id)["trails"]
            if t["possible_cause"].get("tag") and not t["possible_cause"].get("hidden")]


def _find(db: Session, project_id: str, kind: str, key: str) -> dict:
    from app import errors

    for t in summary(db, project_id)["trails"]:
        if t["gap"] == {"kind": kind, "key": key}:
            return t
    raise errors.NotFound("no such gap in the live specs")


def decide_cause(db: Session, project_id: str, kind: str, key: str, decision: str,
                 person: str) -> dict:
    """Record a person's answer for a tagged cause. `person` is `user:<id>`: an access key
    has none, and is refused. Only a tagged cause can be decided; the answer is kept with the
    hash of the trail as shown. Commits."""
    from app import errors

    if decision not in (CONFIRMED, REJECTED):
        raise errors.Validation("decision must be confirmed or rejected")
    if not (person or "").startswith("user:"):
        raise errors.Validation("only a signed-in person can confirm or reject a cause")
    t = _find(db, project_id, kind, key)
    pc = t["possible_cause"]
    if not pc.get("tag"):
        raise errors.Validation("this gap has no possible PRD gap or prompt issue to decide")
    row = db.scalars(select(SpecCauseDecision).where(
        SpecCauseDecision.project_id == project_id, SpecCauseDecision.kind == kind,
        SpecCauseDecision.key == key)).first()
    if row is None:
        row = SpecCauseDecision(project_id=project_id, kind=kind, key=key)
        db.add(row)
    elif row.trail_hash != t["trail_hash"] or row.decision != decision:
        row.filed_item_id = None
        row.reported_request_id = None
    row.cause, row.decision = pc["cause"], decision
    row.trail_hash, row.decided_by = t["trail_hash"], person
    row.decided_at = datetime.now(timezone.utc)
    db.commit()
    return _find(db, project_id, kind, key)


def _confirmed(db: Session, project_id: str, kind: str, key: str, cause) -> tuple[dict, SpecCauseDecision]:
    from app import errors

    t = _find(db, project_id, kind, key)
    d = t["decision"]
    allowed = (cause,) if isinstance(cause, str) else tuple(cause)
    if t["possible_cause"]["cause"] not in allowed:
        raise errors.Validation("this gap's possible cause is not "
                                + ("a prompt issue" if allowed == (PROMPT_ISSUE,) else "a PRD gap"))
    if not d or d["decision"] != CONFIRMED or not d["current"]:
        raise errors.Validation("no person has confirmed this cause for its current trail")
    row = db.scalars(select(SpecCauseDecision).where(
        SpecCauseDecision.project_id == project_id, SpecCauseDecision.kind == kind,
        SpecCauseDecision.key == key)).one()
    return t, row


def _trail_text(t: dict) -> str:
    lines = [f"Gap: {t['gap']['kind']} {t['gap']['key']}",
             f"Possible cause (confirmed by a person): {t['possible_cause']['label']}"]
    lines += [f"Ticket: {x['id']} {x['title']}" for x in t["tickets"]]
    prd = t.get("prd_section") or {}
    if prd.get("recorded"):
        lines.append(f"PRD section: {prd.get('prd_key') or prd['prd_id']} / {prd['section']} v{prd['version']}")
    ins = t.get("instructions") or {}
    if ins.get("recorded"):
        lines.append(f"Instructions: delegation {ins['delegation_id']} ({ins['hash'][:12]})")
        if ins.get("skills"):
            lines.append("Skills: " + ", ".join(sorted(ins["skills"])))
    return "\n".join(lines)


def report_offer(project_id: str, t: dict) -> dict | None:
    """The report to Graphban offered instead of a local fix: when the instructions named
    a Graphban skill and this project is not Graphban's own. The text is shown to the person
    and sent only when they send it."""
    from app.config import settings

    skills = sorted(((t.get("instructions") or {}).get("skills") or {}))
    if not skills or project_id == settings.upstream_feedback_project:
        return None
    return {"component": "grph", "type": "feedback",
            "title": f"Prompt issue: {', '.join(skills)} did not carry the spec update",
            "detail": _trail_text(t)}


def file_prompt_issue(db: Session, project_id: str, kind: str, key: str, person: str, *,
                      local: bool = False) -> dict:
    """File a confirmed prompt issue as a fix on the maintenance line, with the trail. When a
    report to Graphban is offered, it is returned unfiled for the person to read, unless
    `local` says file it here. Refused for a cause no person has confirmed. Commits."""
    from app import errors
    from app.services import items as items_svc

    if not (person or "").startswith("user:"):
        raise errors.Validation("only a signed-in person can file a cause")
    t, row = _confirmed(db, project_id, kind, key, PROMPT_ISSUE)
    if row.filed_item_id:
        return {"filed": True, "item_id": row.filed_item_id}
    if row.reported_request_id and not local:
        rid = row.reported_request_id
        return {"filed": False, "sent": True, "request_id": None if rid == "sent" else rid}
    offer = report_offer(project_id, t)
    if offer and not local:
        return {"filed": False, "report_offer": offer}
    line_id, _ = items_svc.default_maintenance_line(
        db, kind="fix", explicit_kind=True, agent_create=False, prd_id=None, line_id=None,
        project_id=project_id)
    if not line_id:
        raise errors.Validation("the project has no maintenance line to file a fix on")
    it = items_svc.create_item(
        db, title=f"Prompt issue: {t['gap']['key']} was not carried to the agents",
        description=_trail_text(t), tags=["prompt-issue"], project_id=project_id, kind="fix",
        line_id=line_id, submitted_by=person, commit=False)
    row.filed_item_id = it.id
    db.commit()
    return {"filed": True, "item_id": it.id}


def send_report(db: Session, project_id: str, kind: str, key: str, person: str, *,
                title: str, detail: str) -> dict:
    """Send the report the person read, with the text they give, through the same path as
    `report_graphban_issue`. Refused for a cause no person has confirmed, or when no report
    is offered. Commits."""
    from app import errors
    from app.services import upstream as up_svc

    if not (person or "").startswith("user:"):
        raise errors.Validation("only a signed-in person can send a report")
    t, row = _confirmed(db, project_id, kind, key, PROMPT_ISSUE)
    if row.reported_request_id:
        rid = row.reported_request_id
        return {"sent": True, "request_id": None if rid == "sent" else rid}
    offer = report_offer(project_id, t)
    if offer is None:
        raise errors.Validation("no report to Graphban is offered for this cause")
    if not (title or "").strip():
        raise errors.Validation("the report needs the title the person read")
    result = up_svc.submit_upstream(component=offer["component"], type_=offer["type"],
                                    title=title, detail=detail, source="in-app")
    rid = (result.get("request") or {}).get("id")
    row.reported_request_id = str(rid or "sent")
    db.commit()
    return {"sent": True, "request_id": rid}


def file_prd_gap(db: Session, project_id: str, kind: str, key: str, person: str) -> dict:
    """File a confirmed PRD gap (GRPH-3735). On an open PRD it is a ticket on the section the
    trail names; on a closed PRD, which takes no new work, a fix on the project's maintenance
    line that names the PRD. Refused for a cause no person has confirmed. Commits."""
    from app import errors
    from app.services import items as items_svc
    from app.services import prds as prds_svc

    if not (person or "").startswith("user:"):
        raise errors.Validation("only a signed-in person can file a cause")
    t, row = _confirmed(db, project_id, kind, key, (PRD_GAP_LEFT_OUT, PRD_GAP_LOST_IN_SPLIT))
    if row.filed_item_id:
        return {"filed": True, "item_id": row.filed_item_id}
    prd = t.get("prd_section") or {}
    if not prd.get("prd_id") or not prd.get("section"):
        raise errors.Validation("the trail names no PRD section to file the gap on")
    found = prds_svc.get_prd(db, prd["prd_id"], project_ids=[project_id])
    if found is None:
        raise errors.NotFound("the PRD in the trail is not in this project")
    shown = found.key
    title = f"PRD gap: {key} is not asked for in {prd['section']}"
    body = _trail_text(t)
    closed = found.status == "closed"
    if closed:
        line_id, _ = items_svc.default_maintenance_line(
            db, kind="fix", explicit_kind=True, agent_create=False, prd_id=None, line_id=None,
            project_id=project_id)
        if not line_id:
            raise errors.Validation("the project has no maintenance line to file a fix on")
        it = items_svc.create_item(
            db, title=f"{title} ({shown} is closed)", description=f"{body}\nPRD: {shown} (closed)",
            tags=["prd-gap"], project_id=project_id, kind="fix", line_id=line_id,
            submitted_by=person, commit=False)
    else:
        it = items_svc.create_item(
            db, title=title, description=body, tags=["prd-gap"], project_id=project_id,
            kind="feature", prd_id=found.id, prd_section=prd["section"],
            submitted_by=person, commit=False)
    row.filed_item_id = it.id
    db.commit()
    return {"filed": True, "item_id": it.id, "prd": shown, "closed": closed}
