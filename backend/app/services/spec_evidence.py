"""Who wrote a system spec, who approved it, against which commit (GRPH-3457, GRPH-P160 S1).

These checks report; they never refuse (D2). Accepting a spec and approving a PRD work as
they did. Unknown stays unknown (D5): an approver or author nobody could resolve, an
unreadable diagram line, a commit no run has checked, are each reported as that — never as
a pass.

Each live spec gets exactly one status, the first that applies:

    unreadable        a diagram line the parser could not read
    unknown           the approver, or any author, cannot be resolved to a person
    by_author         the approver is one of the authors
    commit_unverified the commit has not been checked, or is not on the default branch
    verified          an independent approver, and a commit on the default branch

The commit is checked by the CLI, which has the repository (`record_commit_check`); the
box never probes anything.
"""
# area: core
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.models import (Agent, ApiKey, Document, GrillTurn, Prd, SpecFinding, SpecReview,
                        SpecVerdictAcceptance)
from app.services import diagrams as diagrams_svc
from app.services import documents as documents_svc

UNREADABLE = "unreadable"
UNKNOWN = "unknown"
BY_AUTHOR = "by_author"
COMMIT_UNVERIFIED = "commit_unverified"
VERIFIED = "verified"
# S2 (GRPH-3458): is the design still current. `changed` wins over `overdue`.
CURRENT = "current"
CHANGED = "changed"
OVERDUE = "overdue"
NOT_COMPARABLE = "not_comparable"
CURRENCY_STATUSES = (CURRENT, CHANGED, OVERDUE, NOT_COMPARABLE)
REVIEW_DUE = timedelta(days=365)  # GBC-P38 D12: 12 months since the last review

STATUSES = (UNREADABLE, UNKNOWN, BY_AUTHOR, COMMIT_UNVERIFIED, VERIFIED)

#: What the CLI may report for a commit, and the reason shown on the box for each failure.
COMMIT_RESULTS = {
    "verified": "",
    "not_found": "the commit does not exist in the repository",
    "not_on_default": "the commit is not on the project's default branch",
}


def resolve_owner(db: Session, project_id: str, identity: str) -> str | None:
    """The person (`user:<id>`) behind who wrote or relayed something, or None.

    A person is themselves. An agent or a key counts as the person who owns its key.
    Anything that cannot be traced to exactly one owner is None, never a guess."""
    who = (identity or "").strip()
    if not who:
        return None
    if who.startswith("user:"):
        return who if who[5:] else None
    if who.startswith("agent:") or who.startswith("key:"):
        name = who.split(":", 1)[1]
        agent = db.get(Agent, name)
        if agent is not None and agent.project_id == project_id:
            return _key_owner(db, agent.api_key_id)
        keys = db.scalars(select(ApiKey).where(
            ApiKey.name == name,
            (ApiKey.project_id == project_id) | (ApiKey.project_id.is_(None)))).all()
        owners = {k.user_id for k in keys}
        return f"user:{owners.pop()}" if len(owners) == 1 else None
    agent = db.get(Agent, who)
    if agent is not None and agent.project_id == project_id:
        return _key_owner(db, agent.api_key_id)
    return None


def _key_owner(db: Session, key_id: str | None) -> str | None:
    key = db.get(ApiKey, key_id) if key_id else None
    return f"user:{key.user_id}" if key is not None and key.user_id else None


def prd_approver(db: Session, prd: Prd) -> str:
    """The person whose act completed the PRD's grill: the supplier of the last answer in
    the current interrogation. "" when no person can be named."""
    turn = db.scalars(select(GrillTurn).where(
        GrillTurn.prd_id == prd.id, GrillTurn.project_id == prd.project_id,
        GrillTurn.role == "user").order_by(GrillTurn.seq.desc())).first()
    if turn is None:
        return ""
    actor = (turn.actor or "").strip()
    if turn.via == "human" and actor:
        return f"user:{actor.removeprefix('user:')}"
    return resolve_owner(db, prd.project_id, actor) or ""


def authors_of(db: Session, doc: Document, rows: list[Document]) -> list[str | None]:
    """Everyone who saved text for `doc` since the previous locked version of the slug, as
    persons; None stands for an author who could not be resolved. Another PRD's drafts are
    not this version's text."""
    below = [r for r in rows if r.status == documents_svc.LOCKED and r.version < doc.version]
    floor = below[-1].version if below else 0
    seen: list[str | None] = []
    for r in rows:
        if r.version <= floor or r.version > doc.version:
            continue
        if r is not doc and (r.status == documents_svc.LOCKED or r.prd_id not in (None, doc.prd_id)):
            continue
        person = resolve_owner(db, doc.project_id, r.created_by)
        if person not in seen:
            seen.append(person)
    return seen


_UNREAD = object()


def evidence(db: Session, doc: Document, rows: list[Document] | None = None,
             now_shape=_UNREAD) -> dict:
    """The evidence for one locked version. `now_shape` is the Stack map's shape already
    read for this request (None: unreadable); omitted, the map is read here."""
    rows = rows if rows is not None else documents_svc._spec_rows(db, doc.project_id, doc.slug)
    approver = (doc.approved_by or doc.accepted_by or "").strip() or None
    authors = authors_of(db, doc, rows)
    known = [a for a in authors if a is not None]
    if approver is None or None in authors or not authors:
        independent: bool | None = None
        if approver is not None and approver in known:
            independent = False  # a known fact even when another author is unknown
    else:
        independent = approver not in known
    problems = diagrams_svc.diagram_problems(documents_svc.body_text(doc))
    commit = (doc.accepted_commit or "").strip()
    if not commit:
        commit_state, reason = "unverified", "no commit was recorded for this version"
    elif doc.commit_check == "verified":
        commit_state, reason = "verified", ""
    elif doc.commit_check:
        commit_state = "unverified"
        reason = doc.commit_reason or COMMIT_RESULTS.get(doc.commit_check, "")
    else:
        commit_state, reason = "unverified", "no run has checked this commit yet"
    if problems:
        status = UNREADABLE
    elif approver is None or None in authors or not authors:
        status = UNKNOWN
    elif not independent:
        status = BY_AUTHOR
    elif commit_state != "verified":
        status = COMMIT_UNVERIFIED
    else:
        status = VERIFIED
    return {
        "slug": doc.slug, "spec_version": documents_svc.spec_label(doc), "status": status,
        "approver": approver,
        "authors": [a for a in authors],
        "independent": independent,
        "commit": commit, "commit_state": commit_state, "commit_reason": reason,
        "commit_checked_at": (doc.commit_checked_at.isoformat()
                              if doc.commit_checked_at is not None else None),
        "unreadable_lines": len(problems),
        "currency": currency(db, doc, shape=now_shape),
    }


def live_specs(db: Session, project_id: str) -> list[dict]:
    """Evidence for each live system spec: the governing locked version of each slug."""
    docs = db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == documents_svc.SYSTEM_SPEC,
        Document.status == documents_svc.LOCKED, Document.governing.is_(True),
        Document.slug != documents_svc.STACK_SLUG).order_by(Document.slug)).all()
    shape = readable_shape(db, project_id) if docs else None
    return [evidence(db, d, now_shape=shape) for d in docs]


def record_commit_check(
    db: Session, *, project_id: str, slug: str, spec_version: str, commit: str, result: str,
    reason: str = "",
) -> dict:
    """Record what the CLI found when it checked a version's commit. Reporting only: a
    result for a commit the version does not carry is refused, so a stale run cannot
    mark a changed version."""
    if result not in COMMIT_RESULTS:
        raise errors.Validation(
            f"result {result!r} is not one of {sorted(COMMIT_RESULTS)}")
    rows = documents_svc._spec_rows(db, project_id, slug)
    doc = next((r for r in rows if r.status == documents_svc.LOCKED
                and documents_svc.spec_label(r) == spec_version), None)
    if doc is None:
        raise errors.NotFound(f"no locked version {spec_version} of {slug}")
    if (doc.accepted_commit or "").strip() != (commit or "").strip():
        raise errors.Validation(
            f"{slug} {spec_version} was accepted against {doc.accepted_commit!r}, not {commit!r}")
    doc.commit_check = result
    doc.commit_reason = (reason or COMMIT_RESULTS[result]).strip()
    doc.commit_checked_at = datetime.now(timezone.utc)
    db.commit()
    return evidence(db, doc, rows)


def _shape_of(exported: dict) -> dict:
    """Ids and connections only: liveness, labels and provenance are left out, and so is a
    box or connection drawn only because something is online now (as for snapshots)."""
    boxes = sorted({str(b.get("id") or "") for b in exported.get("boxes") or []
                    if isinstance(b, dict) and not b.get("drawn_when_online")} - {""})
    edges = sorted({(str(e.get("from") or ""), str(e.get("to") or ""),
                     str(e.get("protocol") or ""))
                    for e in exported.get("connections") or []
                    if isinstance(e, dict) and not e.get("drawn_when_online")})
    return {"boxes": boxes, "connections": [list(e) for e in edges]}


def current_shape(db: Session, project_id: str, *, require_current: bool = False) -> dict | None:
    """The Stack map's shape today, or None when there is no map (or, with
    `require_current`, no current one). Writes nothing."""
    from app.services import stack as stack_svc

    exported = stack_svc.export_map(db, project_id, release_offline=False)
    state = exported.get("freshness") or "unmapped"
    if state == "unmapped" or (require_current and state != "mapped"):
        return None
    return _shape_of(exported)


def _edge_key(e) -> str:
    a, b, proto = (list(e) + ["", "", ""])[:3]
    return f"{a} > {b}" + (f" ({proto})" if proto else "")


def _diff(old: dict, new: dict) -> dict:
    ob, nb = set(old.get("boxes") or []), set(new.get("boxes") or [])
    oe = {tuple(e) for e in old.get("connections") or []}
    ne = {tuple(e) for e in new.get("connections") or []}
    return {"added": sorted(nb - ob) + sorted(_edge_key(e) for e in ne - oe),
            "removed": sorted(ob - nb) + sorted(_edge_key(e) for e in oe - ne)}


def readable_shape(db: Session, project_id: str) -> dict | None:
    """The current map's shape, or None when it cannot be read. The read runs in a
    savepoint, so a database error leaves the request's transaction usable."""
    try:
        with db.begin_nested():
            return current_shape(db, project_id, require_current=True)
    except Exception:  # noqa: BLE001 — an unreadable map is unknown, not a pass
        return None


def currency(db: Session, doc: Document, now: datetime | None = None, *,
             shape=_UNREAD) -> dict:
    """Is a live version still current: `changed` (the map's shape differs from the one
    stored at the last review, listing what was added and removed), `overdue` (more than 12
    months since it), `not_comparable` (no shape then, or no readable current map now), or
    `current`. Reads only; writes nothing."""
    now = now or datetime.now(timezone.utc)
    reviewed = doc.reviewed_at or doc.created_at
    if reviewed is not None and reviewed.tzinfo is None:
        reviewed = reviewed.replace(tzinfo=timezone.utc)
    out = {"status": CURRENT, "reviewed_at": reviewed.isoformat() if reviewed else None,
           "added": [], "removed": []}
    now_shape = readable_shape(db, doc.project_id) if shape is _UNREAD else shape
    then = doc.stack_shape if isinstance(doc.stack_shape, dict) else None
    if then is None or now_shape is None:
        out["status"] = NOT_COMPARABLE
        out["reason"] = ("no Stack map was recorded when this version was last reviewed"
                         if then is None else "there is no readable, current Stack map")
        return out
    diff = _diff(then, now_shape)
    out.update(diff)
    if diff["added"] or diff["removed"]:
        out["status"] = CHANGED
    elif reviewed is not None and now - reviewed > REVIEW_DUE:
        out["status"] = OVERDUE
    return out


def review_spec(db: Session, *, project_id: str, slug: str, reviewed_by: str, at_commit: str,
                actor: str = "") -> dict:
    """A person records "still correct at this commit" on the live version (GRPH-3459).

    Makes no version and leaves the text alone: it stores the person, the time, the commit
    and the Stack map's current shape, which clears `changed` and `overdue`. An agent is
    refused on the accepting rule: a person must be named, and must be a member with write.
    """
    from app.services import design_sets, handles

    slug = documents_svc._spec_slug(slug)
    person, _relayed = design_sets._person(db, actor, reviewed_by)
    member = handles.resolve_project_person(db, project_id, person)
    if member is None:
        raise errors.Validation(
            f"reviewed_by {reviewed_by!r} is not a person with write on this project",
            hint="name a real member by id, handle or email; an agent cannot invent one")
    if not (at_commit or "").strip():
        raise errors.Validation("reviewing names the commit the spec was checked against",
                                hint="pass commit with the revision the spec describes")
    rows = documents_svc._spec_rows(db, project_id, slug)
    if not rows:
        raise errors.NotFound(f"system spec not found: {slug}")
    live = next((r for r in reversed(rows) if r.status == documents_svc.LOCKED and r.governing), None)
    if live is None:
        raise errors.Validation(f"{slug} has no live version to review",
                                hint="accept the spec first")
    live.reviewed_by = f"user:{member.id}"
    live.reviewed_at = datetime.now(timezone.utc)
    live.reviewed_commit = at_commit.strip()
    live.stack_shape = documents_svc._live_shape(db, project_id)
    db.commit()
    return currency(db, live)


# ---------------------------------------------------------------------------------------
# Does the design match the recorded system (GRPH-3460, GRPH-P160 S3). Reports; never
# refuses. The Stack map is what the box has recorded, not a probe (D4). A box is linked to
# a map id only by a `%% stack` line a person or agent wrote: never by its name.
# ---------------------------------------------------------------------------------------

MEASURED = "measured"
NO_MAP = "no_map"
MAP_STALE = "map_stale"
INCOMPLETE = "incomplete"
MATCH_STATUSES = (MEASURED, NO_MAP, MAP_STALE, INCOMPLETE)
_AGE_UNKNOWN = "map_age_unknown"   # internal: reads as MAP_STALE, with its own reason
_APP_PREFIXES = ("app:", "infra:", "ext:", "unresolved:")


def _app_map(db: Session, project_id: str) -> tuple[str, dict, dict]:
    """`(state, nodes by id, edges by unordered id pair)` for the app's own map: the
    Graphban parts of the box are left out. State is measured, no_map or map_stale."""
    from app.services import stack as stack_svc

    exported = stack_svc.export_map(db, project_id, release_offline=False)
    fresh = exported.get("freshness") or "unmapped"
    if fresh == "unmapped":
        return NO_MAP, {}, {}
    if fresh == "freshness_unknown":
        return _AGE_UNKNOWN, {}, {}
    if fresh != "mapped":
        return MAP_STALE, {}, {}
    nodes = {str(b["id"]): b for b in exported.get("boxes") or []
             if isinstance(b, dict) and str(b.get("id") or "").startswith(_APP_PREFIXES)
             and not b.get("drawn_when_online")}
    edges: dict[frozenset, dict] = {}
    for e in exported.get("connections") or []:
        if not isinstance(e, dict) or e.get("drawn_when_online"):
            continue
        a, b = str(e.get("from") or ""), str(e.get("to") or "")
        if a in nodes and b in nodes and a != b:
            edges.setdefault(frozenset((a, b)), {"from": a, "to": b,
                                                 "protocol": str(e.get("protocol") or "")})
    return MEASURED, nodes, edges


def resolve_stack_id(written: str, nodes) -> str | None:
    """The map id a `%% stack` value names: a prefixed id as written, a component's
    directory (`web/`), or an infrastructure or external id."""
    w = written.strip()
    if w in nodes:
        return w
    directory = w.strip("/") or "."
    for cand in (f"app:{directory}", f"infra:{w}", f"ext:{w}", f"unresolved:{w}"):
        if cand in nodes:
            return cand
    return None


def stack_ids(db: Session, project_id: str) -> list[dict]:
    """The ids an editor may offer when linking a box. Nothing is linked by name."""
    state, nodes, _edges = _app_map(db, project_id)
    out = []
    for nid, b in sorted(nodes.items()):
        if nid.startswith("unresolved:"):
            continue
        link = nid[4:] + "/" if nid.startswith("app:") and nid != "app:." else nid
        out.append({"id": nid, "label": b.get("label") or nid, "kind": b.get("kind"),
                    "link": link})
    return out


def _architecture_diagrams(db: Session, project_id: str) -> tuple[list[tuple[str, int, object]], bool]:
    """Every live architecture diagram as `(slug, block, DiagramText)`, and whether any
    line of one could not be read."""
    docs = db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == documents_svc.SYSTEM_SPEC,
        Document.status == documents_svc.LOCKED, Document.governing.is_(True),
        Document.slug != documents_svc.STACK_SLUG).order_by(Document.slug)).all()
    found, unreadable = [], False
    for doc in docs:
        block = 0
        for fence in diagrams_svc._fences(documents_svc.body_text(doc) or ""):
            if fence.lang not in diagrams_svc.DIAGRAM_LANGS:
                continue
            block += 1
            if fence.lang != "mermaid":
                continue
            d = diagrams_svc.read_diagram(fence.inner)
            if d.type_tag != "architecture":
                continue
            if (not fence.closed or diagrams_svc._mermaid_problem(fence.inner) is not None
                    or d.problems or d.unread or not d.names_known):
                unreadable = True
            found.append((doc.slug, block, d))
    return found, unreadable


def match(db: Session, project_id: str) -> dict:
    """Compare every live spec's `architecture` diagrams, together, with the app's map.

    `no_map`, `map_stale` and `incomplete` carry no counts. An exception (`off-map`,
    `undrawn`) is counted apart and never as matched. A connection matches when its two
    ends match, either way round; a protocol difference is shown, not failed."""
    state, nodes, edges = _app_map(db, project_id)
    if state != MEASURED:
        if state == NO_MAP:
            reason = "the project has no Stack map"
        elif state == _AGE_UNKNOWN:
            state, reason = MAP_STALE, "the Stack map's age could not be confirmed"
        else:
            reason = "the Stack map is behind the project's head"
        return {"status": state, "reason": reason}
    diagrams, unreadable = _architecture_diagrams(db, project_id)
    if unreadable:
        return {"status": INCOMPLETE,
                "reason": "a line of an architecture diagram could not be read"}
    linked: dict[str, set[str]] = {}       # map id -> boxes drawn for it
    box_id: dict[tuple, str] = {}          # (slug, box) -> map id
    drawn_not_recorded, unlinked, unresolved, off_map = [], [], [], []
    undrawn: dict[str, str] = {}
    for slug, _block, d in diagrams:
        undrawn.update(d.undrawn)
        for bid in d.boxes:
            name = f"{slug}:{bid}"
            if bid in d.off_map:
                off_map.append({"box": name, "reason": d.off_map[bid]})
            elif bid not in d.stack_links:
                unlinked.append(name)
            else:
                nid = resolve_stack_id(d.stack_links[bid], nodes)
                if nid is None:
                    drawn_not_recorded.append(name)
                elif nid.startswith("unresolved:"):
                    unresolved.append(name)
                else:
                    linked.setdefault(nid, set()).add(name)
                    box_id[(slug, bid)] = nid
    excepted = {}
    for written, reason in sorted(undrawn.items()):
        nid = resolve_stack_id(written, nodes)
        excepted[written] = {"id": written, "reason": reason, "in_map": nid is not None}
    excepted_ids = {resolve_stack_id(w, nodes) for w in undrawn} - {None}
    recorded = sorted(n for n in nodes if not n.startswith("unresolved:"))
    map_unresolved = sorted(n for n in nodes if n.startswith("unresolved:"))
    matched = sorted(n for n in recorded if n in linked and n not in excepted_ids)
    not_drawn = [n for n in recorded if n not in linked and n not in excepted_ids]
    # Connections: by the ids the boxes are linked to.
    drawn_pairs: dict[frozenset, str] = {}
    drawn_edge_not_recorded, unlinked_edges = [], 0
    for slug, _block, d in diagrams:
        for c in d.connections:
            a, b = box_id.get((slug, c.source)), box_id.get((slug, c.target))
            if a is None or b is None:
                unlinked_edges += 1
            elif a != b:
                drawn_pairs.setdefault(frozenset((a, b)), c.label or "")
    conn_matched, conn_not_drawn, protocol_diffs = [], [], []
    for pair, e in sorted(edges.items(), key=lambda kv: sorted(kv[0])):
        label = f'{e["from"]} > {e["to"]}'
        if pair in drawn_pairs:
            conn_matched.append(label)
            drawn, rec = drawn_pairs[pair].strip(), e["protocol"].strip()
            if drawn and rec and drawn.lower() != rec.lower():
                protocol_diffs.append({"connection": label, "drawn": drawn, "recorded": rec})
        elif not ({e["from"], e["to"]} & excepted_ids):
            conn_not_drawn.append(label)
    for pair in drawn_pairs:
        if pair not in edges:
            a, b = sorted(pair)
            drawn_edge_not_recorded.append(f"{a} > {b}")
    return {
        "status": MEASURED,
        "components": {
            "matched": matched, "recorded_not_drawn": not_drawn,
            "drawn_not_recorded": sorted(drawn_not_recorded),
            "unlinked": sorted(unlinked), "unresolved": sorted(set(unresolved) | set(map_unresolved)),
        },
        "connections": {
            "matched": conn_matched, "recorded_not_drawn": conn_not_drawn,
            "drawn_not_recorded": sorted(drawn_edge_not_recorded),
            "unlinked": unlinked_edges, "protocol_differences": protocol_diffs,
        },
        "exceptions": {"off_map": sorted(off_map, key=lambda x: x["box"]),
                       "undrawn": list(excepted.values())},
        "counts": {
            "components_matched": len(matched), "components_recorded_not_drawn": len(not_drawn),
            "components_drawn_not_recorded": len(drawn_not_recorded),
            "components_unlinked": len(unlinked),
            "components_unresolved": len(set(unresolved) | set(map_unresolved)),
            "connections_matched": len(conn_matched),
            "connections_recorded_not_drawn": len(conn_not_drawn),
            "connections_drawn_not_recorded": len(drawn_edge_not_recorded),
            "exceptions": len(off_map) + len(excepted),
        },
    }


# GRPH-3461 (GRPH-P160 S4): security labels on the live architecture diagrams.
_PLAIN = {"http", "ws", "ftp", "telnet"}


def _inside(d, box: str) -> set[str]:
    """The boundary groups a box sits in, through nested groups."""
    out: set[str] = set()
    g = d.boxes[box].group if box in d.boxes else None
    seen: set[str] = set()
    while g is not None and g not in seen:
        seen.add(g)
        if g in d.boundaries:
            out.add(g)
        g = d.groups[g].parent if g in d.groups else None
    return out


def labels(db: Session, project_id: str) -> dict:
    """Boundary crossings and stores on the live architecture diagrams, and how many are
    labelled (GRPH-3461). A crossing is labelled when it has both `auth` and `transit`
    (`none` is an answer). `transit=tls` on a connection the Stack map records as plain
    HTTP is contradicted; with no protocol in the map there is nothing to compare.
    `unprotected` and `local` count labelled crossings whose `transit` is `none` or
    `local` (GRPH-3547); `auth=none` adds to neither. Reports only."""
    diagrams, unreadable = _architecture_diagrams(db, project_id)
    state, nodes, edges = _app_map(db, project_id)
    crossings, stores = [], []
    for slug, _block, d in diagrams:
        for c in d.connections:
            if not _inside(d, c.source) ^ _inside(d, c.target):
                continue
            lab = d.links.get((c.source, c.target)) or d.links.get((c.target, c.source)) or {}
            labelled = "auth" in lab and "transit" in lab
            transit = lab.get("transit")
            auth = lab.get("auth")
            # GRPH-3547: `none` and `local` still count as labelled; they are named apart
            # so a declared-unprotected or on-machine crossing is not read as protection.
            unprotected = labelled and transit == "none"
            local = labelled and transit == "local"
            contradicted = False
            # GRPH-3732: the map connection the crossing is drawn for, when both ends link.
            a = resolve_stack_id(d.stack_links.get(c.source, ""), nodes) if c.source in d.stack_links else None
            b = resolve_stack_id(d.stack_links.get(c.target, ""), nodes) if c.target in d.stack_links else None
            stack_key = " > ".join(sorted((a, b))) if a and b and a != b else None
            if transit == "tls" and state == MEASURED:
                e = edges.get(frozenset((a, b))) if a and b else None
                proto = (e or {}).get("protocol", "").strip().lower()
                contradicted = proto in _PLAIN
            crossings.append({"connection": f"{slug}:{c.source} > {c.target}",
                              "labelled": labelled, "contradicted": contradicted,
                              "auth": auth, "transit": transit,
                              "unprotected": unprotected, "local": local, "stack": stack_key})
        for bid in d.boxes:
            is_store = bid in d.data or bid in d.db_boxes
            if not is_store and bid in d.stack_links:
                nid = resolve_stack_id(d.stack_links[bid], nodes)
                is_store = bool(nid and (nodes.get(nid) or {}).get("kind") == "infra")
            if is_store:
                nid_s = (resolve_stack_id(d.stack_links[bid], nodes)
                         if bid in d.stack_links else None)
                stores.append({"box": f"{slug}:{bid}", "classes": d.data.get(bid, []),
                               "labelled": bid in d.data, "stack": nid_s})
    return {
        "status": INCOMPLETE if unreadable else MEASURED,
        "crossings": crossings, "stores": stores,
        "counts": {
            "crossings": len(crossings),
            "crossings_labelled": sum(c["labelled"] for c in crossings),
            "crossings_unlabelled": sum(not c["labelled"] for c in crossings),
            "crossings_contradicted": sum(c["contradicted"] for c in crossings),
            "labelled": sum(c["labelled"] for c in crossings),
            "unprotected": sum(c["unprotected"] for c in crossings),
            "local": sum(c["local"] for c in crossings),
            "stores": len(stores),
            "stores_labelled": sum(s["labelled"] for s in stores),
        },
    }


# GRPH-3547: the counts-only `labels` result the box sends in `health.design`.
NO_DESIGN = "no_design"
LABELS_SENT_COUNTS = (
    "labelled", "unprotected", "local", "contradicted",
    "crossings", "unlabelled", "stores", "stores_labelled",
)


def labels_sent(db: Session, project_id: str) -> dict:
    """Counts-only labels result for `health.design` (GRPH-3547). No connection, box or
    spec name is copied. `no_design` and `incomplete` carry status and no counts."""
    diagrams, unreadable = _architecture_diagrams(db, project_id)
    if not diagrams:
        return {"status": NO_DESIGN}
    if unreadable:
        return {"status": INCOMPLETE}
    got = labels(db, project_id)
    counts = got["counts"]
    out = {"status": MEASURED}
    out.update({
        "labelled": counts["labelled"],
        "unprotected": counts["unprotected"],
        "local": counts["local"],
        "contradicted": counts["crossings_contradicted"],
        "crossings": counts["crossings"],
        "unlabelled": counts["crossings_unlabelled"],
        "stores": counts["stores"],
        "stores_labelled": counts["stores_labelled"],
    })
    return out


# GRPH-3462 (GRPH-P160 S5): a bullet in a spec's Rules section may end with one check.
PASSING, FAILING, STALE, UNCHECKED = "passing", "failing", "stale", "unchecked"
RULE_CHECK_STATUSES = (PASSING, FAILING, STALE, UNCHECKED)
_CHECK_TAIL = re.compile(r"\[check:([^\]]*)\]\s*$")
_BULLET = re.compile(r"^\s*[-*]\s+(.*\S)\s*$")


def _rule_bullets(body: str) -> list[tuple[str, str | None]]:
    """`(rule text, check text or None)` for each bullet of the `## Rules` section."""
    out = []
    for heading, text in documents_svc.extract_exact(body):
        if heading.strip().casefold() != "rules":
            continue
        for line in text.splitlines():
            m = _BULLET.match(line)
            if not m:
                continue
            bullet = m.group(1)
            t = _CHECK_TAIL.search(bullet)
            out.append((bullet[:t.start()].strip() if t else bullet, t.group(1).strip() if t else None))
    return out


def _result(status: str, reason: str = "") -> dict:
    return {"status": status, "reason": reason}


def _check_stack(kind: str, arg: str, map_state) -> dict:
    state, nodes, edges = map_state
    if state != MEASURED:
        return _result(STALE, "the Stack map is missing or behind the project's head")
    left, sep, right = arg.partition(">")
    names = [n.strip() for n in left.split(",") if n.strip()]
    target = right.strip()
    if not sep or not names or not target or ">" in right:
        return _result(UNCHECKED, "the check could not be read")
    tid = resolve_stack_id(target, nodes)
    ids = [resolve_stack_id(n, nodes) for n in names]
    if tid is None or any(i is None for i in ids):
        return _result(UNCHECKED, "a name in the check is not in the Stack map")
    neighbours = {(e["from"] if e["to"] == tid else e["to"]) for pair, e in edges.items() if tid in pair}
    if kind == "only":
        extra = sorted(neighbours - set(ids))
    else:
        extra = sorted(neighbours & set(ids))
    if extra:
        return _result(FAILING, ("also connected: " if kind == "only" else "connected: ") + ", ".join(extra))
    return _result(PASSING)


def _check_rule(db: Session, project_id: str, rule_id: str) -> dict:
    from app.services import rules as rules_svc

    level = rules_svc.levels_in_force(db, project_id).get(rule_id)
    if level == "enforce":
        return _result(PASSING)
    if level == "observe":
        return _result(FAILING, "at observe, not enforced")
    return _result(FAILING, "the rule is not on for this project")


def _check_scan(db: Session, project_id: str, category: str) -> dict:
    from app.services import scans as scans_svc
    from app.services import stack as stack_svc

    head = stack_svc.project_head_sha(db, project_id) or ""
    state = scans_svc.category_state(db, project_id, category, head) if head else None
    if state == "findings":
        return _result(FAILING, "the scan has findings")
    if state == "clean":
        return _result(PASSING)
    return _result(STALE, "the scan has never run, is behind the head, or did not complete")


def _rule_level(db: Session, project_id: str, check: str | None) -> str:
    """What this check does on the box (GRPH-3464): `enforce` or `observe` only for a
    `rule` check, at the project rule's real level; every other check `report`s only."""
    parts = (check or "").split(None, 2)
    if len(parts) != 2 or parts[0] != "rule":
        return "report"
    from app.services import rules as rules_svc

    level = rules_svc.levels_in_force(db, project_id).get(parts[1])
    return level if level in ("enforce", "observe") else "report"


def rule_checks(db: Session, project_id: str) -> dict:
    """Each rule of each live spec with its check's result (GRPH-3462). Reads what the box
    holds; runs no command and calls no network. A rule is never passing because its
    source is missing. Reports only."""
    docs = db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == documents_svc.SYSTEM_SPEC,
        Document.status == documents_svc.LOCKED, Document.governing.is_(True),
        Document.slug != documents_svc.STACK_SLUG).order_by(Document.slug)).all()
    map_state = None
    rules = []
    for doc in docs:
        for text, check in _rule_bullets(documents_svc.body_text(doc) or ""):
            if check is None:
                res = _result(UNCHECKED, "no check")
            else:
                parts = check.split(None, 2)
                kind = parts[0] if parts else ""
                if kind == "stack" and len(parts) == 3 and parts[1] in ("only", "no"):
                    if map_state is None:
                        map_state = _app_map(db, project_id)
                    res = _check_stack(parts[1], parts[2], map_state)
                elif kind == "rule" and len(parts) == 2:
                    res = _check_rule(db, project_id, parts[1])
                elif kind == "scan" and len(parts) == 2:
                    res = _check_scan(db, project_id, parts[1])
                else:
                    res = _result(UNCHECKED, "the check could not be read")
            rules.append({"spec": doc.slug, "rule": text, "check": check,
                          "level": _rule_level(db, project_id, check), **res})
    counts = {s: sum(r["status"] == s for r in rules) for s in RULE_CHECK_STATUSES}
    return {"rules": rules, "counts": {"rules": len(rules), **counts}}


# GRPH-3463 (GRPH-P160 S6): the counts-only results the box sends in `health.design`.
#: One capability per result. A result is sent only after the latest receipt listed its own.
DESIGN_CAPABILITIES = {
    "approval": "design_approval", "currency": "design_currency", "match": "design_match",
    "labels": "design_labels", "rules": "design_rules",
    "security_review": "design_security_review",
}
APPROVAL_SENT_COUNTS = ("specs", *STATUSES)
CURRENCY_SENT_COUNTS = ("specs", *CURRENCY_STATUSES)
MATCH_SENT_COUNTS = (
    "components_matched", "components_recorded_not_drawn", "components_drawn_not_recorded",
    "components_unlinked", "components_unresolved", "connections_matched",
    "connections_recorded_not_drawn", "connections_drawn_not_recorded", "exceptions",
)
RULES_SENT_COUNTS = ("rules", *RULE_CHECK_STATUSES)
# GRPH-3478 (GRPH-P165): counts-only security-review result. No finding text, spec name,
# rule or person is copied. `not reviewed` and `not_computable` carry status and no counts.
NOT_REVIEWED = "not reviewed"
NOT_COMPUTABLE = "not_computable"
SECURITY_REVIEW_SENT_COUNTS = (
    "required", "current",
    "open_critical", "open_high", "open_medium", "open_low",
    "accepted",
    "matches", "differs", "not_verified",
)


def _live_spec_docs(db: Session, project_id: str) -> list:
    return list(db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == documents_svc.SYSTEM_SPEC,
        Document.status == documents_svc.LOCKED, Document.governing.is_(True),
        Document.slug != documents_svc.STACK_SLUG).order_by(Document.slug)).all())


def security_review_sent(db: Session, project_id: str) -> dict:
    """Counts-only security-review result for `health.design` (GRPH-3478).

    A project with no recorded review is `not reviewed` with no counts. A result that
    could not be worked out is `not_computable` with no counts, never zeros."""
    try:
        return _security_review_counts(db, project_id)
    except Exception:  # noqa: BLE001 — a failed count is a status, never zeros
        return {"status": NOT_COMPUTABLE}


def _security_review_counts(db: Session, project_id: str) -> dict:
    from app.services import spec_checks as checks
    from app.services import spec_reviews as reviews

    reviewed = db.scalars(select(SpecReview.id).where(
        SpecReview.project_id == project_id).limit(1)).first()
    if reviewed is None:
        return {"status": NOT_REVIEWED}

    docs = _live_spec_docs(db, project_id)
    slugs = [d.slug for d in docs if d.slug]
    required = current = 0
    for doc in docs:
        setting = reviews.review_setting(db, project_id=project_id, slug=doc.slug)
        if not setting.get("required"):
            continue
        required += 1
        # GRPH-3796: `current` is a review that counts, the answer approval and the watcher read.
        if reviews.review_standing(db, project_id=project_id, slug=doc.slug,
                                   version=documents_svc.spec_label(doc)) == reviews.COUNTS:
            current += 1

    open_by = {s: 0 for s in reviews.SEVERITIES}
    accepted = 0
    findings = []
    if slugs:
        findings = db.scalars(select(SpecFinding).where(
            SpecFinding.project_id == project_id, SpecFinding.slug.in_(slugs))).all()
    for finding in findings:
        state = reviews.effective_state(finding)
        if state == "accepted":
            accepted += 1
        elif state == "open" and finding.severity in open_by:
            open_by[finding.severity] += 1

    now = datetime.now(timezone.utc)
    if slugs:
        for row in db.scalars(select(SpecVerdictAcceptance).where(
                SpecVerdictAcceptance.project_id == project_id,
                SpecVerdictAcceptance.slug.in_(slugs))).all():
            until = row.until
            if until is not None and until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            if until is not None and until > now:
                accepted += 1

    matches = differs = not_verified = 0
    for slug in slugs:
        for verdict in checks._prior_for_rule(db, project_id, slug).values():
            kind = verdict.get("verdict")
            if kind == "matches":
                matches += 1
            elif kind == "differs":
                differs += 1
            elif kind == "not verified":
                not_verified += 1

    return {"status": MEASURED, "counts": {
        "required": required, "current": current,
        "open_critical": open_by["critical"], "open_high": open_by["high"],
        "open_medium": open_by["medium"], "open_low": open_by["low"],
        "accepted": accepted,
        "matches": matches, "differs": differs, "not_verified": not_verified,
    }}


def design_sent(db: Session, project_id: str, wanted) -> dict:
    """`{result: {status, counts?}}` for each wanted result. Built from fixed lists of
    counts: no slug, title, box, Stack id, difference, reason, finding text, rule or
    person is copied. With no live architecture spec a P160 result is `no_design`; a
    result whose check could not run carries its status and no counts. The security
    review result is independent of the architecture spec: no review is `not reviewed`."""
    wanted = [k for k in DESIGN_CAPABILITIES if k in set(wanted)]
    if not wanted:
        return {}
    diagrams, _unreadable = _architecture_diagrams(db, project_id)
    out: dict = {}
    for key in wanted:
        if key == "labels":
            got = labels_sent(db, project_id)  # reads its own diagrams
            out[key] = {"status": got["status"]}
            if got["status"] == MEASURED:
                out[key].update({k: got[k] for k in LABELS_SENT_COUNTS})
        elif key == "security_review":
            got = security_review_sent(db, project_id)
            row: dict = {"status": got["status"]}
            if got["status"] == MEASURED:
                counts = got.get("counts") or {}
                row["counts"] = {k: int(counts[k]) for k in SECURITY_REVIEW_SENT_COUNTS}
            out[key] = row
        elif not diagrams:
            out[key] = {"status": NO_DESIGN}
        elif key == "approval":
            specs = live_specs(db, project_id)
            out[key] = {"status": MEASURED, "counts": {
                "specs": len(specs), **{s: sum(x["status"] == s for x in specs) for s in STATUSES}}}
        elif key == "currency":
            specs = live_specs(db, project_id)
            out[key] = {"status": MEASURED, "counts": {
                "specs": len(specs),
                **{s: sum(x["currency"]["status"] == s for x in specs) for s in CURRENCY_STATUSES}}}
        elif key == "match":
            got = match(db, project_id)
            res: dict = {"status": got["status"]}
            if got["status"] == MEASURED:
                res["counts"] = {k: int(got["counts"][k]) for k in MATCH_SENT_COUNTS}
            out[key] = res
        elif key == "rules":
            counts = rule_checks(db, project_id)["counts"]
            out[key] = {"status": MEASURED,
                        "counts": {k: int(counts[k]) for k in RULES_SENT_COUNTS}}
    return out


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _label_action(bad: int, missing: int) -> str:
    """Plain words for the labels to-do: no '(s)', and no zero part."""
    parts: list[str] = []
    if bad:
        parts.append(f"Correct {_n(bad, 'security label', 'security labels')}")
    if missing:
        add = f"add {_n(missing, 'security label', 'security labels')}"
        parts.append(add if parts else add[0].upper() + add[1:])
    return " and ".join(parts)


def _security_review_state(db: Session, project_id: str, slug: str) -> dict:
    """Needed / reviewed / turned off, from the existing review and setting reads."""
    from app.services import spec_reviews as reviews

    setting = reviews.review_setting(db, project_id=project_id, slug=slug)
    review = reviews.security_review(db, project_id=project_id, slug=slug, include_details=False)
    matched = list((setting.get("proposal") or {}).get("matched") or [])
    required = bool(setting.get("required"))
    turned_off = (not required) and setting.get("source") == "person"
    # GRPH-3796: done is a review of the newest version that counts, the answer approval and
    # the watcher read. One that is there and is not independent leaves the review needed.
    rows = documents_svc._spec_rows(db, project_id, slug)
    standing = reviews.review_standing(
        db, project_id=project_id, slug=slug,
        version=documents_svc.spec_label(rows[-1])) if rows else reviews.NOT_REVIEWED
    done = standing == reviews.COUNTS
    if turned_off:
        status = "turned_off"
    elif not required:
        status = "not_required"
    elif done:
        status = "reviewed"
    else:
        status = "needed"
    return {
        "status": status, "required": required, "needed": status == "needed",
        "not_independent": status == "needed" and standing == reviews.NOT_INDEPENDENT,
        "matched": matched, "reason": setting.get("reason") or "",
        "set_by": setting.get("set_by"), "set_at": setting.get("set_at"),
        "source": setting.get("source"), "review": review,
    }


def _rules_for(rul: dict, slug: str) -> dict:
    rules = [r for r in rul["rules"] if r["spec"] == slug]
    return {"rules": rules, "counts": {"rules": len(rules),
            **{k: sum(r["status"] == k for r in rules) for k in RULE_CHECK_STATUSES}}}


def _hold(key: str, action: str, why: str) -> dict:
    return {"key": key, "action": action, "why": why, "who": "person", "blocking": True}


# GRPH-3464 (GRPH-P160 S7): everything the Evidence tab shows for one live spec.
def _todo(approval: dict, cur: dict, mat: dict, lab: dict, rul: dict,
          sec: dict | None = None) -> list[dict]:
    """The things to do, one action each. An unknown result is a thing to do, never a pass.
    `who` says whether an agent can do it or a person is needed; `blocking` is always False
    because these checks report and never refuse (GRPH-P160 D2)."""
    out: list[dict] = []

    def add(key, act, why, who="agent"):
        if key in ("update_map", "still_correct") and any(t["key"] == key for t in out):
            return
        out.append({"key": key, "action": act, "why": why, "who": who, "blocking": False})

    st = approval["status"]
    if st == UNREADABLE:
        n = approval["unreadable_lines"]
        add("fix_line", f"Fix {_n(n, 'unreadable diagram line', 'unreadable diagram lines')}",
            "A line can't be read, so approval, labels and the match can't be judged.")
    elif st == UNKNOWN:
        add("accept_version", "Accept a new version, so the approver is recorded",
            "Nobody is recorded as approving this version.", "person")
    elif st == BY_AUTHOR:
        add("independent_approval", "Ask another member to accept the next version",
            "The person who wrote this version also approved it.", "person")
    elif st == COMMIT_UNVERIFIED:
        add("settle_commit", "Settle the approved commit",
            approval.get("commit_reason") or "The approved commit could not be confirmed.", "person")
    cs = cur["status"]
    if cs == CHANGED:
        add("still_correct", "Say whether the design is still right",
            "The system changed since the last review.", "person")
    elif cs == OVERDUE:
        add("still_correct", "Say whether the design is still right",
            "The last review was more than 12 months ago.", "person")
    elif cs == NOT_COMPARABLE:
        add("update_map", "Update the Stack map",
            cur.get("reason") or "There is no readable, current Stack map.")
    if mat["status"] in (NO_MAP, MAP_STALE):
        add("update_map", "Set up or update the Stack map", mat.get("reason", ""))
    elif mat["status"] == INCOMPLETE:
        pass  # the unreadable line is already listed
    elif mat["status"] == MEASURED:
        c = mat["counts"]
        parts = c["components_recorded_not_drawn"] + c["components_drawn_not_recorded"] + c["components_unlinked"] + c["components_unresolved"]
        conns = c["connections_recorded_not_drawn"] + c["connections_drawn_not_recorded"] + mat["connections"]["unlinked"]
        if parts or conns:
            add("settle_match", f"Settle {parts} parts and {conns} connections",
                "The design and the system don't match. Draw, link or excuse each one.")
    if lab["status"] == MEASURED:
        c = lab["counts"]
        missing = c["crossings_unlabelled"] + (c["stores"] - c["stores_labelled"])
        if c["crossings_contradicted"] or missing:
            add("fix_labels", _label_action(c["crossings_contradicted"], missing),
                "A label disagrees with the system or is missing.")
    for r in rul["rules"]:
        if r["status"] == PASSING:
            continue
        name = r["rule"]
        if r["check"] and r["check"].startswith("rule ") and r["status"] == FAILING:
            add("change_rule_level", f"Change the level of “{name}” to enforce", r["reason"], "person")
        elif r["status"] == UNCHECKED:
            add("add_check", f"Add a check to “{name}” or leave it as a statement", r["reason"] or "no check")
        elif r["status"] == STALE:
            add("run_scan", f"Bring the check of “{name}” up to date", r["reason"])
        else:
            add("fix_rule", f"Fix the failing rule “{name}”", r["reason"])
    if sec and sec.get("needed"):
        why = ("Needed because " + ", ".join(sec.get("matched") or []) + "."
               if sec.get("matched") else "This spec needs a security review.")
        if sec.get("not_independent"):
            why += (" The review of this version is not independent, so it does not count: "
                    "another agent reviews it.")
        add("security_review", "Get the security review done", why)
    return out


def design_evidence(db: Session, project_id: str, slug: str, *,
                    mat: dict | None = None, lab: dict | None = None,
                    rules: dict | None = None, causes: list | None = None) -> dict | None:
    """The Evidence tab for the live version of `slug`, or None when it has no live spec.
    Reads only; writes nothing. `mat`, `lab` and `rules` are the project-wide results when
    the caller already computed them (the Specs page summary)."""
    doc = db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == documents_svc.SYSTEM_SPEC,
        Document.status == documents_svc.LOCKED, Document.governing.is_(True),
        Document.slug == slug)).first()
    if doc is None or slug == documents_svc.STACK_SLUG:
        return None
    from app.services import spec_causes
    from app.services import stack as stack_svc

    ap = evidence(db, doc)
    mat = match(db, project_id) if mat is None else mat
    lab = labels(db, project_id) if lab is None else lab
    rul = _rules_for(rule_checks(db, project_id) if rules is None else rules, slug)
    sec = _security_review_state(db, project_id, slug)
    todo = _todo(ap, ap["currency"], mat, lab, rul, sec)
    head = stack_svc.project_head_sha(db, project_id)
    # GRPH-3795: what the server would refuse, read from the functions that refuse it.
    from app.services import spec_reviews as reviews

    level = reviews.review_level(db, project_id)
    a_holds = reviews.approval_holds(db, project_id=project_id, slug=slug)
    s_holds = reviews.signoff_holds(db, project_id=project_id, commit=head) if head else []
    # A required review that does not count (missing, or not independent) is one Blocking
    # row: the hold, with the agent's action and button, not a hold row plus a later
    # "Get the security review done" (GRPH-3795, GRPH-3796).
    review_hold = next((h for h in a_holds if h in reviews.REVIEW_HOLDS), None)
    finding_holds = [h for h in a_holds if h not in reviews.REVIEW_HOLDS]
    review_row = None
    rest = []
    for t in todo:
        if review_hold and t["key"] == "security_review":
            review_row = {**t, "blocking": True, "who": "agent", "why": review_hold}
        else:
            rest.append(t)
    if review_hold and review_row is None:
        review_row = {"key": "security_review", "action": "Get the security review done",
                      "why": review_hold, "who": "agent", "blocking": True}
    todo = ([_hold("approval_held", "Approving this spec is held", h) for h in finding_holds]
            + ([review_row] if review_row else [])
            + [_hold("signoff_held", "Signing off work is held", h) for h in s_holds]
            + rest)
    return {"slug": slug, "spec_version": ap["spec_version"], "approval": ap,
            "currency": ap["currency"], "match": mat, "labels": lab, "rules": rul,
            "security_review": sec, "project_head_sha": head or "",
            "todo": todo, "todo_count": len(todo), "blocking": bool(a_holds or s_holds),
            "review_level": level,
            "holds": {"approval": a_holds, "signoff": s_holds},
            "differing_rules": reviews.differing_rules(
                db, project_id=project_id, slug=slug, commit=head),
            "causes": spec_causes.visible_causes(db, project_id) if causes is None else causes,
            "levels": {"approval": "report", "currency": "report", "match": "report",
                       "labels": "report",
                       "security_review": "enforce" if level == "enforce" else "report"}}


def design_summary(db: Session, project_id: str) -> dict:
    """The counts the console is sent, and each live spec's number of things to do.
    Match, labels and rules are computed once for the project, then reused per spec."""
    sent = design_sent(db, project_id, list(DESIGN_CAPABILITIES))
    mat, lab, rul = match(db, project_id), labels(db, project_id), rule_checks(db, project_id)
    specs = []
    for s in live_specs(db, project_id):
        ev = design_evidence(db, project_id, s["slug"], mat=mat, lab=lab, rules=rul, causes=[])
        specs.append({"slug": s["slug"], "todo_count": ev["todo_count"] if ev else 0,
                      "blocking": bool(ev and ev["blocking"])})
    from app.services import spec_causes

    counts = spec_causes.summary(db, project_id, mat, lab, rul)["counts"]
    return {"sent": sent, "specs": specs,
            "trails": {"total": counts["trails"],
                       "with_missing_step": counts["with_missing_step"]}}
