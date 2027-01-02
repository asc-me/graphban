"""Design sets (GRPH-1279 / GRPH-P64).

An optional record on a PRD: the hashes a set was compiled from, its set constraints, and per
screen a tier, a prompt hash, a canvas hash and findings. Compile, findings and accept belong
to later items; this module owns the set, its staleness and its freeze.

A set that moved under a preamble edit or a PRD baseline change is `stale`, never hidden: it
says which hash moved, and its prompt rows stay retrievable with `stale_reason`.
"""
# area: core
from __future__ import annotations

import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.hashing import content_hash
from app.models import (
    Agent, CodeNode, DesignAcceptance, DesignCanvas, DesignCorrection, DesignFinding, DesignScreen,
    DesignSet, Document, PlatformConfig, Prd,
)
from app.services import prds as prd_svc
from app.services import spec_alignment

STATUSES = ("open", "accepted", "stale", "frozen")
TIERS = ("BACKED", "HALF", "UNBACKED")
STALE_REASONS = ("preamble", "prd_baseline", "sections")
FINDING_KINDS = ("prompt_defect", "design_edit", "authority_conflict", "spec_gap")
RESOLUTIONS = ("applied", "rejected", "withdrawn")
# Who wins an authority conflict, in order: a shipped decision, the PRD for what the server can
# answer, then the design for layout and copy.
WINNERS = ("shipped_decision", "prd", "design")
_DESIGN_DOCS = ("design_prompt", "design_review")


def new_id() -> str:
    return f"DS-{uuid.uuid4().hex[:10]}"


def _preamble(db: Session, project_id: str) -> Document | None:
    return db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == "preamble",
        Document.set_id == "", Document.governing.is_(True))).first()


def _set_prd(db: Session, ds: DesignSet) -> Prd | None:
    """The set's own PRD.

    A stored PRD id is unique per project only (GRPH-2537). A set is opened inside its PRD's
    project, so the pair is exact where the bare id names nobody once two projects hold it.
    """
    return db.get(Prd, (ds.project_id, ds.prd_id))


def _set_baseline(db: Session, ds: DesignSet):
    """The current baseline of the set's own PRD, never the newest one filed under its id."""
    return prd_svc.baseline_of(db, ds.prd_id, project_id=ds.project_id)


def _prd_hash(db: Session, prd) -> tuple[str, bool]:
    """(hash, baselined): the baseline body hash, or the live body hash when none exists."""
    base = prd_svc.baseline_of(db, prd.id, project_id=prd.project_id)
    if base is not None:
        return content_hash(base.body), True
    return content_hash(prd.body), False


def _get(db: Session, project_id: str, set_id: str, fresh: bool = False) -> DesignSet:
    """The set, scoped to the project.

    `fresh` re-reads the row over whatever the session's identity map holds (GRPH-2228). A
    session that outlives a commit keeps the set it loaded afterwards, and another session's
    commit does not reach it. A writer that sets a flag to the value that stale copy already
    holds records no change, so the UPDATE leaves the column as the other session wrote it.
    """
    ds = db.get(DesignSet, set_id, populate_existing=fresh)
    if ds is None or ds.project_id != project_id:
        raise errors.NotFound(f"design set not found: {set_id}")
    return ds


def _writable(ds: DesignSet) -> None:
    if ds.status == "frozen":
        raise errors.Validation(
            f"{ds.id} is frozen: its PRD is closed",
            hint="a frozen design set stays readable and takes no further writes")


def _pin_preamble(db: Session, ds: DesignSet) -> None:
    pre = _preamble(db, ds.project_id)
    ds.preamble_version = pre.version if pre else 0
    ds.preamble_hash = pre.prd_hash if pre else ""


def _stale_cite(db: Session, ds: DesignSet) -> bool:
    """Mark `ds` stale when the preamble it pins cites a superseded baseline. Run at every pin as
    well as in `refresh`, so a set's state never waits on some unrelated event to catch up."""
    pre = _preamble(db, ds.project_id)
    if pre is None:
        return False
    cited = _cited_hash(db, pre)
    if cited == ds.preamble_hash:
        return False
    _mark_stale(db, ds, "prd_baseline", ds.preamble_hash, cited, prd_id=pre.prd_id)
    return True


def open_design(db: Session, project_id: str, prd_id: str, created_by: str = "") -> dict:
    prd = prd_svc.get_prd(db, prd_id, project_ids=[project_id])
    if prd is None or prd.project_id != project_id:
        raise errors.NotFound(f"prd not found in this project: {prd_id}")
    if prd.status == "closed":
        raise errors.Validation(f"{prd.id} is closed", hint="a closed PRD takes no design set")
    # Another project's set on the same stored id is not this PRD's set.
    existing = _live_set(db, prd.id, project_id=project_id)
    if existing is not None:
        # A stale set is the existing set, not a second one.
        raise errors.Validation(
            f"{prd.id} already has a {existing.status} design set: {existing.id}",
            hint="one set per PRD; a stale set is revised, not replaced")
    digest, baselined = _prd_hash(db, prd)
    ds = DesignSet(id=new_id(), project_id=project_id, prd_id=prd.id, status="open",
                   prd_hash=digest, prd_baselined=baselined, sections=[], created_by=created_by)
    _pin_preamble(db, ds)
    db.add(ds)
    _stale_cite(db, ds)
    db.commit()
    return to_dict(db, ds)


def put_preamble(db: Session, project_id: str, body: str, cites_prd_id: str | None,
                 created_by: str = "") -> dict:
    """Write the project's standing preamble; a new version stales the sets built on the old."""
    from app.services import documents as documents_svc

    out = documents_svc.put_document(
        db, project_id=project_id, kind="preamble", body=body, prd_id=cites_prd_id,
        created_by=created_by)
    # Same text still pushes: already_published is the honest second answer.
    from app.services import sync_storage
    sync_storage.publish_if_on(db)
    return {"preamble_version": out["version"], "cites_prd_id": out["prd_id"],
            "prd_hash": out["prd_hash"], "content_hash": out["content_hash"], "id": out["id"]}


def put_set_constraints(db: Session, project_id: str, set_id: str, body: str,
                        sections: list[str] | None = None,
                        screens: list[dict] | None = None) -> dict:
    """Store the candidate set constraints. Does not accept them. Compiling re-pins the set to the
    current preamble and PRD hash, so revising a stale set is what clears the staleness."""
    ds = _get(db, project_id, set_id, fresh=True)
    _writable(ds)
    if ds.status == "accepted":
        if content_hash(body or "") != ds.constraints_hash:
            raise errors.Validation(
                f"{ds.id} is accepted", hint="its constraints are accepted as a unit")
        # Same constraints: only the gated list is being edited.
        return _edit_sections(db, ds, sections)
    if not (body or "").strip():
        raise errors.Validation("body is empty", hint="constraints need text")
    old_sections = list(ds.sections or [])
    ds.prd_hash, ds.prd_baselined = _prd_hash(db, _set_prd(db, ds))
    _pin_preamble(db, ds)
    ds.constraints_body, ds.constraints_hash = body, content_hash(body)
    ds.constraints_accepted = False
    if sections is not None:
        ds.sections = _section_names(sections)
    for s in screens or []:
        row = _screen(db, ds, str(s["screen"]), s.get("routes"))
        if "brief" in s:
            row.brief = str(s.get("brief") or "")
    ds.status, ds.stale_reason, ds.stale_detail = "open", "", None
    # Re-pinning to a preamble that cites a superseded baseline does not clear staleness.
    _stale_cite(db, ds)
    _unblock_removed(db, ds, set(old_sections) - set(ds.sections or []))
    db.flush()
    _index_prompts(db, ds)
    db.commit()
    return to_dict(db, ds)


def accept_set_constraints(db: Session, project_id: str, set_id: str, actor: str,
                           on_behalf_of: str = "") -> dict:
    """A person accepts the constraints hash currently stored on the set (GRPH-1304).

    A later `put_set_constraints` clears `constraints_accepted`, so this pins the hash that
    is current now. The caller is always a relay; `on_behalf_of` is the person. The writer
    of the constraints may be that person: unlike a compiled prompt, the constraints are
    the person's own text.
    """
    ds = _get(db, project_id, set_id, fresh=True)
    _writable(ds)
    if not (ds.constraints_body or "").strip() or not ds.constraints_hash:
        raise errors.Validation("no constraints to accept", hint="put_set_constraints first")
    person, relayed = _person(db, actor, on_behalf_of)
    ds.constraints_accepted = True
    db.add(DesignAcceptance(
        design_set_id=ds.id, kind="constraints", screen="",
        prompt_hash=ds.constraints_hash, person=person, relayed_by=relayed))
    db.commit()
    from app.services import sync_storage
    sync_storage.publish_if_on(db)
    return to_dict(db, ds) | {
        "accepted_by": person, "relayed_by": relayed,
        "constraints_hash": ds.constraints_hash,
    }


def _section_names(sections: list[str]) -> list[str]:
    """The titles `gating_set` will compare, stripped once at the write.

    Alignment reads this list as stored. Stripping only at read would approve `Tokens `
    while decompose, which matches the stored string, never attaches `Tokens`.
    """
    out: list[str] = []
    for raw in sections:
        name = str(raw).strip()
        if name and name not in out:
            out.append(name)
    return out


def _edit_sections(db: Session, ds: DesignSet, sections: list[str] | None) -> dict:
    old = list(ds.sections or [])
    new = _section_names(sections) if sections is not None else old
    removed = set(old) - set(new)
    ds.sections = new
    if removed:
        # The accepted checklist no longer matches the gates.
        _mark_stale(db, ds, "sections", ",".join(sorted(removed)), ",".join(new))
        _unblock_removed(db, ds, removed)
    db.commit()
    return to_dict(db, ds)


def propose_tier(db: Session, project_id: str, routes: list[str]) -> tuple[str, str]:
    """(tier, basis) from the code graph. Anything that is not a present route node is UNBACKED,
    including a graph never pushed and a project with `sync_graph` off."""
    if not routes:
        return "", ""  # nothing to look up: no proposal, and no basis to explain one
    cfg = db.get(PlatformConfig, project_id)
    if cfg is not None and not cfg.sync_graph:
        return "UNBACKED", "sync_graph is off for this project"
    have = {p for p in db.scalars(select(CodeNode.path).where(
        CodeNode.project_id == project_id, CodeNode.path.in_(routes)))}
    if not have:
        return "UNBACKED", "no listed route is in the code graph (or it was never pushed)"
    if len(have) < len(set(routes)):
        return "HALF", f"{len(have)} of {len(set(routes))} routes are in the code graph"
    return "BACKED", "every listed route is in the code graph"


def _screen(db: Session, ds: DesignSet, name: str, routes: list[str] | None) -> DesignScreen:
    row = next((s for s in ds.screens if s.screen == name), None)
    if row is None:
        row = DesignScreen(screen=name, findings=[])
        ds.screens.append(row)
    if routes is not None:
        row.routes = [str(r) for r in routes]
    row.tier_proposal, row.tier_proposal_basis = propose_tier(db, ds.project_id, row.routes or [])
    return row


def confirm_tier(db: Session, project_id: str, set_id: str, screen: str, tier: str, note: str,
                 routes: list[str] | None = None, confirmed_by: str = "") -> dict:
    ds = _get(db, project_id, set_id)
    _writable(ds)
    if tier not in TIERS:
        raise errors.Validation(f"unknown tier {tier!r}", hint=f"one of {', '.join(TIERS)}")
    if not (note or "").strip():
        raise errors.Validation("note is empty", hint="say what backs the screen or what is missing")
    row = _screen(db, ds, screen, routes)
    row.tier, row.tier_confirmed, row.tier_note = tier, True, note.strip()
    row.confirmed_by = confirmed_by
    db.commit()
    return to_dict(db, ds)


def acceptance_blockers(ds: DesignSet) -> list[str]:
    """Why this set cannot be accepted now (empty means nothing here blocks it)."""
    out = []
    if ds.status == "frozen":
        out.append("frozen: the PRD is closed")
    if ds.status == "stale":
        out.append(f"stale: {ds.stale_reason} moved")
    if not ds.prd_baselined:
        out.append("the PRD has no baseline: a design cannot govern a spec that was not grilled")
    return out


def screen_dict(s: DesignScreen) -> dict:
    return {"screen": s.screen, "routes": s.routes or [], "tier": s.tier,
            "tier_confirmed": s.tier_confirmed, "tier_note": s.tier_note,
            "brief": s.brief or "", "tier_proposal": s.tier_proposal, "tier_proposal_basis": s.tier_proposal_basis,
            "prompt_hash": s.prompt_hash, "canvas_hash": s.canvas_hash,
            "findings": s.findings or []}


def _canvas(db: Session, ds_id: str, screen: str, digest: str) -> DesignCanvas | None:
    if not digest:
        return None
    return db.scalars(select(DesignCanvas).where(
        DesignCanvas.design_set_id == ds_id, DesignCanvas.screen == screen,
        DesignCanvas.content_hash == digest)).first()


def _member_map(cv: DesignCanvas | None) -> dict[str, str]:
    return {m["path"]: m["hash"] for m in (cv.members or [])} if cv is not None else {}


def _member_drift(f: DesignFinding, reviewed: dict[str, str], now: dict[str, str]) -> dict:
    """How the canvas moved since the one `f` reviewed, seen from the member `f` names: did that
    member change, and which other members changed instead (the review-miss case)."""
    if not f.member or not now:
        return {}
    others = sorted(p for p in set(reviewed) | set(now)
                    if p != f.member and reviewed.get(p) != now.get(p))
    return {"member_changed": now.get(f.member) != f.member_hash,
            "member_present": f.member in now, "changed_elsewhere": others}


def _screen_findings(db: Session, ds: DesignSet, s: DesignScreen) -> list[dict]:
    cur = _member_map(_canvas(db, ds.id, s.screen, s.canvas_hash))
    out = []
    for f in _findings(db, ds.id, s.screen):
        d = finding_dict(f)
        if f.member and cur and f.canvas_hash != s.canvas_hash:
            d["drift"] = _member_drift(
                f, _member_map(_canvas(db, ds.id, s.screen, f.canvas_hash)), cur)
        out.append(d)
    return out


def _screen_canvas(db: Session, ds: DesignSet, s: DesignScreen) -> dict:
    cv = _canvas(db, ds.id, s.screen, s.canvas_hash)
    if cv is None or cv.members is None:
        return {}
    return {"members": cv.members, "root": cv.root}


def to_dict(db: Session, ds: DesignSet) -> dict:
    out = {
        "id": ds.id, "project_id": ds.project_id, "prd_id": ds.prd_id, "status": ds.status,
        "preamble_version": ds.preamble_version, "preamble_hash": ds.preamble_hash,
        "constraints_hash": ds.constraints_hash, "constraints_accepted": ds.constraints_accepted,
        "sections": ds.sections or [], "prd_hash": ds.prd_hash, "prd_baselined": ds.prd_baselined,
        "external_artifact": ds.external_artifact or None,
        "screens": [screen_dict(s) | _screen_canvas(db, ds, s)
                    | {"findings": _screen_findings(db, ds, s)} for s in ds.screens],
        "acceptance_blockers": acceptance_blockers(ds),
        "alignment": spec_alignment.for_design_set(db, ds),
    }
    if ds.status == "stale":
        out["stale_reason"], out["stale_detail"] = ds.stale_reason, ds.stale_detail or {}
    return out


def get_design_set(db: Session, project_id: str, set_id: str) -> dict:
    return to_dict(db, _get(db, project_id, set_id))


def _cited_project(db: Session, pre: Document) -> str | None:
    """The project whose PRD `pre` cites, when its stored id alone does not say.

    A preamble may cite another project's PRD (GRPH-1307), and the row keeps only the stored
    id and the baseline hash it pinned. One holder: None, the bare id is exact. Several: the
    preamble's own project, unless the pinned hash was never a baseline there and was one in
    another holder.
    """
    holders = set(db.scalars(select(Prd.project_id).where(Prd.id == pre.prd_id)))
    if len(holders) < 2:
        return None

    def pinned(project_id: str) -> bool:
        return pre.prd_hash in {content_hash(v.body) for v in prd_svc.baseline_chain(
            db, pre.prd_id, project_id=project_id)}

    own = pre.project_id in holders
    if own and pinned(pre.project_id):
        return pre.project_id
    cited = next((p for p in sorted(holders - {pre.project_id}) if pinned(p)), None)
    return cited or (pre.project_id if own else None)


def _cited_hash(db: Session, pre: Document | None) -> str:
    """The current baseline hash of the PRD the preamble cites ("" when it has none now)."""
    if pre is None or not pre.prd_id:
        return ""
    base = prd_svc.baseline_of(db, pre.prd_id, project_id=_cited_project(db, pre))
    return content_hash(base.body) if base is not None else ""


def _mark_stale(db: Session, ds: DesignSet, reason: str, was: str, now: str,
                prd_id: str | None = None) -> None:
    ds.status, ds.stale_reason = "stale", reason
    ds.stale_detail = {reason: {"was": was, "now": now, "prd_id": prd_id or ds.prd_id}}
    # The set's prompt and review rows stay retrievable, labelled: stale is not governing.
    for d in db.scalars(select(Document).where(
            Document.set_id == ds.id, Document.kind.in_(_DESIGN_DOCS))):
        d.status, d.stale_reason = "stale", reason
    _block_citing_items(db, ds, reason)


def refresh(db: Session, project_id: str, prd_id: str | None = None) -> int:
    """Re-check every live set of the project against the current preamble and PRD hashes, marking
    the ones that moved `stale`. Called after a preamble write or a baseline change. Returns the
    number marked."""
    n = 0
    if prd_id:
        # Other projects whose preamble cites this PRD (a cross-project cite, GRPH-1307).
        others = db.scalars(select(Document.project_id).where(
            Document.kind == "preamble", Document.governing.is_(True),
            Document.prd_id == prd_id, Document.project_id != project_id).distinct()).all()
        for other in others:
            n += refresh(db, other)
    pre = _preamble(db, project_id)
    for ds in db.scalars(select(DesignSet).where(
            DesignSet.project_id == project_id, DesignSet.status.in_(("open", "accepted")))):
        # A set pinned to no preamble (version 0) was compiled without one, so the first preamble
        # write moves its inputs exactly as an edit does.
        if pre is not None and (
                pre.version != ds.preamble_version or pre.prd_hash != ds.preamble_hash):
            _mark_stale(db, ds, "preamble", ds.preamble_hash, pre.prd_hash)
            n += 1
            continue
        # The preamble's cited PRD was rebaselined: the hash the preamble pinned no longer matches.
        if _stale_cite(db, ds):
            n += 1
            continue
        prd = _set_prd(db, ds)
        if prd is None or (prd_id and ds.prd_id != prd_id):
            continue
        digest, baselined = _prd_hash(db, prd)
        if ds.prd_baselined and (not baselined or digest != ds.prd_hash):
            _mark_stale(db, ds, "prd_baseline", ds.prd_hash, digest if baselined else "")
            n += 1
        elif not ds.prd_baselined and baselined:
            if digest != ds.prd_hash:
                _mark_stale(db, ds, "prd_baseline", ds.prd_hash, digest)
                n += 1
            else:
                ds.prd_baselined = True
    db.commit()
    return n


def _of_prd(prd_id: str, project_id: str | None):
    """The filter for one PRD's sets. With the project, another holder of the stored id keeps
    its own sets; without it the old id-only match stands for a caller that holds no project."""
    if project_id:
        return (DesignSet.prd_id == prd_id, DesignSet.project_id == project_id)
    return (DesignSet.prd_id == prd_id,)


def freeze_for_prd(db: Session, prd_id: str, *, project_id: str | None = None) -> int:
    """A closed PRD freezes its design set: readable, no further writes."""
    n = 0
    for ds in db.scalars(select(DesignSet).where(
            *_of_prd(prd_id, project_id), DesignSet.status != "frozen")):
        ds.status = "frozen"
        n += 1
    db.commit()
    return n


# ---- Review loop (GRPH-1280) -----------------------------------------------------------------


def _norm(who: str) -> str:
    return (who or "").removeprefix("key:").strip().lower()


def _person(db: Session, actor: str, on_behalf_of: str) -> tuple[str, str]:
    """(person, relayed_by). Every caller here is a relay, the way `answer_grill` records an MCP
    call as via=agent: a bare credential (`key:<name>`) is what any agent becomes by omitting
    agent_id, so it is never a person by itself. The named person cannot be a credential or a
    registered agent either."""
    person = (on_behalf_of or "").strip()
    if not person:
        raise errors.Validation(
            "this decision is a person's, and no person is named",
            hint="ask the person, then pass accepted_by with their name; an agent cannot decide")
    if person.lower().startswith("key:") or db.get(Agent, person.removeprefix("agent:")):
        raise errors.Validation(
            f"accepted_by {person!r} is an agent or a credential, not a person",
            hint="name the person whose decision this is")
    return person, actor


def _prompts(db: Session, ds_id: str, screen: str | None = None) -> list[Document]:
    q = select(Document).where(Document.set_id == ds_id, Document.kind == "design_prompt")
    if screen is not None:
        q = q.where(Document.screen == screen)
    return list(db.scalars(q.order_by(Document.version)))


def _latest_prompt(db: Session, ds_id: str, screen: str) -> Document | None:
    rows = _prompts(db, ds_id, screen)
    return rows[-1] if rows else None


def _screen_row(ds: DesignSet, screen: str) -> DesignScreen:
    row = next((s for s in ds.screens if s.screen == screen), None)
    if row is None:
        raise errors.NotFound(f"{ds.id} has no screen {screen!r}")
    return row


def _findings(db: Session, ds_id: str, screen: str | None = None) -> list[DesignFinding]:
    q = select(DesignFinding).where(DesignFinding.design_set_id == ds_id)
    if screen is not None:
        q = q.where(DesignFinding.screen == screen)
    return list(db.scalars(q.order_by(DesignFinding.created_at, DesignFinding.id)))


def finding_dict(f: DesignFinding) -> dict:
    return {"id": f.id, "screen": f.screen, "kind": f.kind, "text": f.text,
            "canvas_hash": f.canvas_hash, "status": f.status, "reason": f.reason,
            "winner": f.winner, "correction_id": f.correction_id, "created_by": f.created_by,
            "member": f.member, "member_hash": f.member_hash,
            "canvas_check": f.canvas_check}


def _norm_check(kind: str, check: dict | None) -> dict | None:
    """Validate a finding's canvas check. Only the kinds that carry a correction may have one."""
    if not check:
        return None
    if kind not in ("prompt_defect", "design_edit", "authority_conflict"):
        raise errors.Validation(f"a {kind} cannot carry a canvas check",
                                hint="only prompt_defect, design_edit, authority_conflict do")
    if not isinstance(check, dict):
        raise errors.Validation("canvas_check must be an object")
    extra = set(check) - {"must_contain", "must_not_contain", "member"}
    if extra:
        raise errors.Validation(f"unknown canvas_check keys: {', '.join(sorted(extra))}",
                                hint="must_contain, must_not_contain, member")
    out: dict = {}
    for key in ("must_contain", "must_not_contain"):
        vals = check.get(key) or []
        if not isinstance(vals, list) or not all(isinstance(v, str) and v for v in vals):
            raise errors.Validation(f"canvas_check.{key} must be a list of non-empty strings")
        out[key] = vals
    member = check.get("member") or ""
    if not isinstance(member, str):
        raise errors.Validation("canvas_check.member must be a string")
    out["member"] = member
    if not out["must_contain"] and not out["must_not_contain"]:
        raise errors.Validation("canvas_check names no text to look for")
    return out


def _canvas_haystack(data: bytes, member: str) -> tuple[bytes | None, str]:
    """The bytes the check reads: the whole canvas, or the named member of a zip canvas."""
    if not member:
        return data, ""
    import io
    import zipfile

    if not zipfile.is_zipfile(io.BytesIO(data)):
        return None, f"the canvas is not a zip, so it has no member {member!r}"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        try:
            return z.read(member), ""
        except KeyError:
            return None, f"the canvas zip has no member {member!r}"


def run_canvas_check(check: dict, data: bytes) -> list[str]:
    """Failures of `check` against canvas bytes; empty means it passes."""
    hay, err = _canvas_haystack(data, check.get("member") or "")
    if hay is None:
        return [err]
    fails = [f"missing: {t!r}" for t in check.get("must_contain") or []
             if t.encode() not in hay]
    fails += [f"present but forbidden: {t!r}" for t in check.get("must_not_contain") or []
              if t.encode() in hay]
    return fails


def _accepted_canvas(db: Session, ds: DesignSet, screen: str):
    """The screen's bound canvas (`row.canvas_hash`) drawn from its accepted prompt, or None.

    Looked up by hash, the same way accept_design does: re-uploading earlier bytes creates no
    new row, so "newest row" is not "the canvas the screen carries"."""
    row = _screen_row(ds, screen)
    if not row.prompt_hash or not row.canvas_hash:
        return None
    return db.scalars(select(DesignCanvas).where(
        DesignCanvas.design_set_id == ds.id, DesignCanvas.screen == screen,
        DesignCanvas.content_hash == row.canvas_hash,
        DesignCanvas.prompt_hash == row.prompt_hash)).first()


def _check_results(db: Session, ds: DesignSet, screen: str, data: bytes,
                   counts: bool) -> list[dict]:
    """Per open correction's check. `counts` is False for an orphan upload: its result is
    reported but cannot satisfy the applied gate, which reads only the bound canvas."""
    out = []
    for f in _findings(db, ds.id):
        if f.screen != screen or f.status != "open" or not f.canvas_check:
            continue
        fails = run_canvas_check(f.canvas_check, data)
        out.append({"finding_id": f.id, "passed": not fails, "failures": fails,
                    "counts": counts})
    return out


def _chunk_text(doc: Document) -> str:
    return "\n\n".join(c.text for c in sorted(doc.chunks, key=lambda c: c.ordinal)
                        if c.governing)


def correction_stale(db: Session, ds: DesignSet, c: DesignCorrection) -> bool:
    """A correction that cites code is stale once that code's node changed or went away."""
    if not c.cited_path:
        return False
    node = db.scalars(select(CodeNode).where(
        CodeNode.project_id == ds.project_id, CodeNode.path == c.cited_path)).first()
    return node is None or node.content_hash != c.cited_hash


def _compile_text(db: Session, ds: DesignSet, row: DesignScreen, prd, base) -> str:
    pre = _preamble(db, ds.project_id)
    corrections = list(db.scalars(select(DesignCorrection).where(
        DesignCorrection.design_set_id == ds.id, DesignCorrection.screen == row.screen,
        DesignCorrection.status == "open").order_by(DesignCorrection.id)))
    stale = [c for c in corrections if correction_stale(db, ds, c)]
    corrections = [c for c in corrections if c not in stale]
    body = base.body if base is not None else prd.body
    head = [f"## Screen\n{row.screen}"]
    if base is None:
        head.append("## Not acceptable\nThe PRD has no baseline; this prompt cannot be accepted.")
    head.append(f"## Tier\n{row.tier} - {row.tier_note}")
    head.append(f"## Governing PRD\n{prd.key} {ds.prd_hash}\n{body}")
    head.append(f"## Set constraints\n{ds.constraints_body}")
    head.append(f"## Screen brief\n{row.brief or '(none)'}")
    head.append("## Standing preamble\n" + (_chunk_text(pre) if pre is not None else "(none)"))
    head.append("## Corrections\n" + ("\n".join(f"[C{c.id}] {c.text}" for c in corrections)
                                      if corrections else "(none)"))
    if stale:
        # Not a rule: the code it quotes changed. The finding stays open for a person.
        head.append("## Stale corrections (the cited code changed; not rules)\n" + "\n".join(
            f"stale C{c.id} cites {c.cited_path}: {c.text}" for c in stale))
    return "\n\n".join(head) + "\n"


def compile_prompts(db: Session, project_id: str, set_id: str, screen: str | None = None,
                    actor: str = "") -> dict:
    """Compile candidate `design_prompt` rows. A pure function of the PRD text, the set
    constraints, the preamble, each confirmed tier and the open corrections: the same inputs give
    the same prompt hash and no new row. Writes nothing when any screen in it is refused."""
    ds = _get(db, project_id, set_id)
    _writable(ds)
    rows = [_screen_row(ds, screen)] if screen is not None else list(ds.screens)
    if not rows:
        raise errors.Validation(f"{ds.id} has no screens", hint="put_set_constraints lists them")
    if ds.status == "stale":
        # Recompiling is what re-pins a stale set to the current hashes.
        ds.prd_hash, ds.prd_baselined = _prd_hash(db, _set_prd(db, ds))
        _pin_preamble(db, ds)
        ds.status, ds.stale_reason, ds.stale_detail = "open", "", None
        _stale_cite(db, ds)
    prd = _set_prd(db, ds)
    base = _set_baseline(db, ds)
    out = []
    for row in rows:
        text = _compile_text(db, ds, row, prd, base)
        digest = content_hash(text)
        latest = _latest_prompt(db, ds.id, row.screen)
        new = latest is None or latest.content_hash != digest
        if new:
            from app.services import documents as documents_svc

            latest = Document(
                id=documents_svc.new_id(), project_id=project_id, kind="design_prompt",
                title=f"{row.screen} prompt", prd_id=ds.prd_id, prd_hash=ds.prd_hash,
                set_id=ds.id, screen=row.screen, version=(latest.version + 1) if latest else 1,
                status="active", content_hash=digest, governing=False, accepted=False,
                created_by=actor)
            documents_svc._chunk(latest, text)
            db.add(latest)
        if row.prompt_hash != digest:
            # Compiling pins the screen's prompt: nobody accepts it, so a canvas binds to it.
            row.prompt_hash = digest
            row.canvas_hash = ""
        # The newest compile governs its screen; whether search may return it is the set's
        # alignment (documents.indexed), not a person's accept.
        for old in _prompts(db, ds.id, row.screen):
            if old.id != latest.id and old.governing:
                old.governing = False
                for c in old.chunks:
                    c.governing = False
        latest.governing = True
        for c in latest.chunks:
            c.governing = True
        out.append({"screen": row.screen, "prompt_hash": digest, "document_id": latest.id,
                    "version": latest.version, "new": new, "acceptable": base is not None})
    db.flush()
    _index_prompts(db, ds)
    db.commit()
    return {"design_set_id": ds.id, "prompts": out}


def _index_prompts(db: Session, ds: DesignSet) -> None:
    """Embed the set's governing prompts once it is approved to build, and drop their vectors
    when it is not. Called whenever a compile or a constraints write can move the alignment."""
    from app.services import documents as documents_svc

    approved = spec_alignment.for_design_set(db, ds)["approved_to_build"]
    for d in db.scalars(select(Document).where(
            Document.set_id == ds.id, Document.kind == "design_prompt",
            Document.governing.is_(True))):
        if approved:
            documents_svc.embed_document(db, d)
        else:
            for c in d.chunks:
                c.embedding = None


def _not_compiler(cand: Document, person: str) -> None:
    """The person deciding cannot be the actor that compiled the prompt. The compiling key may
    relay a different person's decision (GRPH-1354)."""
    if cand.created_by and _norm(cand.created_by) == _norm(person):
        raise errors.Validation(
            "the compiler cannot accept its own prompt",
            hint="a person other than the actor that compiled it accepts it")


def accept_prompts(db: Session, project_id: str, set_id: str, accepts: list[dict], actor: str,
                   on_behalf_of: str = "") -> dict:
    """Accept several screens' current candidate prompts in one call: [{screen, prompt_hash}].
    One acceptance row per hash. Any hash that is not that screen's current candidate refuses
    the whole call and writes nothing."""
    ds = _get(db, project_id, set_id)
    _writable(ds)
    if not accepts:
        raise errors.Validation("nothing to accept", hint="list [{screen, prompt_hash}]")
    person, relayed = _person(db, actor, on_behalf_of)
    base = _set_baseline(db, ds)
    plan = []
    seen = set()
    for a in accepts:
        screen, digest = str(a.get("screen") or ""), str(a.get("prompt_hash") or "")
        if screen in seen:
            raise errors.Validation(f"{screen!r} is listed twice")
        seen.add(screen)
        row = _screen_row(ds, screen)
        cand = _latest_prompt(db, ds.id, screen)
        if cand is None:
            raise errors.Validation(f"{screen!r} has no compiled prompt",
                                    hint="compile_prompts first")
        if cand.content_hash != digest:
            raise errors.Validation(
                f"{screen!r}: {digest!r} is not its current candidate prompt",
                hint=f"the current candidate is {cand.content_hash}")
        _not_compiler(cand, person)
        if base is None or content_hash(base.body) != cand.prd_hash:
            raise errors.Validation(
                f"{screen!r}: its PRD is not the current baseline",
                hint="baseline the PRD, then compile_prompts again")
        plan.append((row, cand))
    out = []
    for row, cand in plan:
        if row.prompt_hash != cand.content_hash:
            row.prompt_hash = cand.content_hash
            row.canvas_hash = ""
        db.add(DesignAcceptance(design_set_id=ds.id, kind="prompt", screen=row.screen,
                                prompt_hash=cand.content_hash, person=person, relayed_by=relayed))
        out.append({"screen": row.screen, "prompt_hash": cand.content_hash})
    db.commit()
    return {"design_set_id": ds.id, "accepted": out, "accepted_by": person, "relayed_by": relayed}


def accept_prompt(db: Session, project_id: str, set_id: str, screen: str, actor: str,
                  on_behalf_of: str = "") -> dict:
    """A person accepts the screen's current candidate prompt. Not the design, and not an embed."""
    ds = _get(db, project_id, set_id)
    _writable(ds)
    row = _screen_row(ds, screen)
    cand = _latest_prompt(db, ds.id, screen)
    if cand is None:
        raise errors.Validation(f"{screen!r} has no compiled prompt", hint="compile_prompts first")
    person, relayed = _person(db, actor, on_behalf_of)
    _not_compiler(cand, person)
    base = _set_baseline(db, ds)
    if base is None or content_hash(base.body) != cand.prd_hash:
        raise errors.Validation(
            "this prompt is not acceptable: its PRD is not the current baseline",
            hint="baseline the PRD, then compile_prompts again")
    if row.prompt_hash != cand.content_hash:
        row.prompt_hash = cand.content_hash
        row.canvas_hash = ""  # a canvas drawn from an older prompt is superseded, not deleted
    db.add(DesignAcceptance(design_set_id=ds.id, kind="prompt", screen=screen,
                            prompt_hash=cand.content_hash, person=person, relayed_by=relayed))
    db.commit()
    return {"design_set_id": ds.id, "screen": screen, "prompt_hash": row.prompt_hash,
            "accepted_by": person, "relayed_by": relayed}


def put_canvas(db: Session, project_id: str, set_id: str, screen: str, data: bytes, mime: str,
               prompt_hash: str, actor: str = "", backend=None, root: str = "") -> dict:
    """Always stores the bytes (immutable, keyed by hash). They become the screen's reviewable
    canvas only when `prompt_hash` is its accepted prompt hash; any other is an orphan.

    A zip is the screen plus the files it imports: its members (path, hash) are recorded and
    `root` names the member that is the screen. `changed` lists the members that differ from
    the screen's current canvas. The server does not unpack it beyond reading the listing."""
    from app.services import documents as documents_svc

    ds = _get(db, project_id, set_id)
    _writable(ds)
    row = _screen_row(ds, screen)
    if not data:
        raise errors.Validation("bytes are empty")
    if not (mime or "").strip():
        raise errors.Validation("mime is empty")
    # One identity per distinct bytes, so a second upload never replaces the first.
    import hashlib

    digest = hashlib.sha256(data).hexdigest()
    members = _zip_members(data) if _is_zip(data, mime) else None
    root = (root or "").strip()
    if members is None and root:
        raise errors.Validation("root names a member of a zip canvas; this upload is not a zip")
    if members is not None:
        if not members:
            raise errors.Validation("zip canvas has no files")
        paths = [m["path"] for m in members]
        if not root and len(paths) == 1:
            root = paths[0]
        if root not in paths:
            raise errors.Validation(
                f"root {root!r} is not a member of the zip", hint=f"members: {paths}")
    previous = _canvas(db, ds.id, screen, row.canvas_hash)
    doc = documents_svc.put_blob(
        db, project_id=project_id, kind="canvas", data=data, mime=mime, prd_id=ds.prd_id,
        set_id=ds.id, screen=f"{screen}@{digest[:16]}", title=f"{screen} canvas",
        created_by=actor, backend=backend)
    have = db.scalars(select(DesignCanvas).where(
        DesignCanvas.design_set_id == ds.id, DesignCanvas.screen == screen,
        DesignCanvas.content_hash == digest, DesignCanvas.prompt_hash == prompt_hash)).first()
    if have is None:
        db.add(DesignCanvas(design_set_id=ds.id, screen=screen, content_hash=digest,
                            prompt_hash=prompt_hash, document_id=doc["id"], created_by=actor,
                            members=members, root=root))
    bound = bool(prompt_hash) and prompt_hash == row.prompt_hash
    if bound:
        row.canvas_hash = digest
    checks = _check_results(db, ds, screen, data, counts=bound)
    db.commit()
    out = {"checks": checks, "design_set_id": ds.id, "screen": screen, "content_hash": digest,
           "document_id": doc["id"], "prompt_hash": prompt_hash, "bound": bound,
           "orphan": not bound}
    if members is not None:
        old = {m["path"]: m["hash"] for m in (previous.members or [])} if previous else {}
        new = {m["path"]: m["hash"] for m in members}
        out["members"] = members
        out["root"] = root
        out["changed"] = sorted(p for p in new if old.get(p) != new[p]) if previous else []
        out["removed"] = sorted(p for p in old if p not in new)
        # Findings that name a member: say whether this upload touched it, or only others.
        drift = []
        for f in _findings(db, ds.id, screen):
            if not f.member or f.status in ("rejected", "withdrawn") or f.canvas_hash == digest:
                continue
            reviewed = _member_map(_canvas(db, ds.id, screen, f.canvas_hash))
            drift.append({"finding_id": f.id, "member": f.member}
                         | _member_drift(f, reviewed, new))
        out["findings"] = drift
    return out


def _is_zip(data: bytes, mime: str) -> bool:
    return data[:4] == b"PK\x03\x04" or (mime or "").lower().endswith("zip")


#: A canvas zip is a screen and the handful of files it imports. These bound what hashing it
#: may cost, whatever the archive claims about itself: a small upload must not expand without
#: limit (a zip bomb) or list a million entries.
ZIP_MAX_MEMBERS = 500
ZIP_MAX_BYTES = 64 * 1024 * 1024
_ZIP_CHUNK = 64 * 1024


def _zip_members(data: bytes, max_members: int | None = None,
                 max_bytes: int | None = None) -> list[dict]:
    """Path and sha256 of every file in the zip, sorted by path. Each member is hashed as a
    stream and the decompressed total is counted as it is read, so the declared sizes in the
    archive are never trusted."""
    import hashlib
    import io
    import zipfile

    max_members = ZIP_MAX_MEMBERS if max_members is None else max_members
    max_bytes = ZIP_MAX_BYTES if max_bytes is None else max_bytes
    out: list[dict] = []
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = [i for i in z.infolist() if not i.is_dir()]
            if len(infos) > max_members:
                raise errors.Validation(
                    f"canvas zip has {len(infos)} files; at most {max_members}",
                    hint="zip the screen and the files it imports, nothing else")
            seen: set[str] = set()
            for i in infos:
                if i.filename in seen:
                    raise errors.Validation(f"canvas zip lists {i.filename!r} twice")
                seen.add(i.filename)
                h = hashlib.sha256()
                with z.open(i) as fh:
                    while chunk := fh.read(_ZIP_CHUNK):
                        total += len(chunk)
                        if total > max_bytes:
                            raise errors.Validation(
                                f"canvas zip expands past {max_bytes} bytes",
                                hint="zip the screen and the files it imports, nothing else")
                        h.update(chunk)
                out.append({"path": i.filename, "hash": h.hexdigest()})
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError) as e:
        raise errors.Validation("canvas is not a readable zip") from e
    return sorted(out, key=lambda m: m["path"])


def read_canvas(db: Session, project_id: str, set_id: str, content_hash_: str, backend=None,
                member: str = ""):
    """Fetch stored canvas bytes by content hash (orphans included). With `member`, the bytes of
    that one file of a zip canvas (its hash was checked against the recorded one)."""
    from app.services import documents as documents_svc

    ds = _get(db, project_id, set_id)
    cv = db.scalars(select(DesignCanvas).where(
        DesignCanvas.design_set_id == ds.id, DesignCanvas.content_hash == content_hash_)).first()
    if cv is None:
        raise errors.NotFound(f"no canvas {content_hash_} in {ds.id}")
    data, mime = documents_svc.read_blob(db, project_id, cv.document_id, backend=backend)
    if not member:
        return data, mime
    want = _member_map(cv).get(member)
    if want is None:
        raise errors.NotFound(f"{member!r} is not a member of canvas {content_hash_}",
                              hint=f"members: {sorted(_member_map(cv))}")
    import hashlib
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        info = z.getinfo(member)
        if info.file_size > ZIP_MAX_BYTES:
            raise errors.Validation(f"member {member!r} is larger than {ZIP_MAX_BYTES} bytes")
        with z.open(info) as fh:
            body = fh.read(ZIP_MAX_BYTES + 1)
    if len(body) > ZIP_MAX_BYTES or hashlib.sha256(body).hexdigest() != want:
        raise errors.Validation(f"member {member!r} does not match its recorded hash")
    return body, "application/octet-stream"


def canvas_info(db: Session, project_id: str, set_id: str, content_hash_: str) -> dict:
    """What a stored canvas is: its screen, prompt hash and, for a zip, members and root."""
    ds = _get(db, project_id, set_id)
    cv = db.scalars(select(DesignCanvas).where(
        DesignCanvas.design_set_id == ds.id, DesignCanvas.content_hash == content_hash_)).first()
    if cv is None:
        raise errors.NotFound(f"no canvas {content_hash_} in {ds.id}")
    return {"screen": cv.screen, "content_hash": cv.content_hash, "prompt_hash": cv.prompt_hash,
            "members": cv.members, "root": cv.root}


def _headings(body: str) -> list[str]:
    import re

    return [m.group(1).strip() for m in re.finditer(r"^#{1,6}\s+(.*\S)\s*$", body or "", re.M)]


def _add_correction(db: Session, ds: DesignSet, screen: str, text: str, actor: str,
                    cited_path: str = "", cited_hash: str = "") -> DesignCorrection:
    digest = content_hash(text)
    have = db.scalars(select(DesignCorrection).where(
        DesignCorrection.design_set_id == ds.id, DesignCorrection.screen == screen,
        DesignCorrection.text_hash == digest)).first()
    if have is not None:
        have.status = "open"
        if cited_path:
            have.cited_path, have.cited_hash = cited_path, cited_hash
        return have
    c = DesignCorrection(design_set_id=ds.id, screen=screen, text=text, text_hash=digest,
                         created_by=actor, cited_path=cited_path, cited_hash=cited_hash)
    db.add(c)
    db.flush()
    return c


def file_finding(db: Session, project_id: str, set_id: str, screen: str, kind: str, text: str,
                 canvas_hash: str = "", winner: str = "", actor: str = "",
                 member: str = "", canvas_check: dict | None = None,
                 cites_file: str = "", cites_symbol: str = "") -> dict:
    ds = _get(db, project_id, set_id)
    _writable(ds)
    row = _screen_row(ds, screen)
    cited_path = cited_hash = ""
    cites_file, cites_symbol = (cites_file or "").strip(), (cites_symbol or "").strip()
    if cites_file or cites_symbol:
        if not (cites_file and cites_symbol):
            raise errors.Validation("cites_file and cites_symbol go together")
        if kind == "spec_gap":
            raise errors.Validation("a spec_gap has no correction to cite code from")
        cited_path = f"{cites_file}::{cites_symbol}"
        node = db.scalars(select(CodeNode).where(
            CodeNode.project_id == project_id, CodeNode.path == cited_path)).first()
        if node is None or not node.content_hash:
            raise errors.Validation(
                f"no described code node {cited_path!r} with a content hash",
                hint="describe_code that symbol first, so a later change can be seen")
        cited_hash = node.content_hash
    if kind not in FINDING_KINDS:
        raise errors.Validation(f"unknown kind {kind!r}", hint=f"one of {', '.join(FINDING_KINDS)}")
    text = (text or "").strip()
    if not text:
        raise errors.Validation("text is empty")
    cand = _latest_prompt(db, ds.id, screen)
    if cand is not None and cand.created_by and _norm(cand.created_by) == _norm(actor):
        raise errors.Validation(
            "the actor that compiled the current prompt cannot file a finding on it",
            hint="another writer files the finding")
    member = (member or "").strip()
    if member and not canvas_hash:
        raise errors.Validation("member names a file of a canvas; give its canvas_hash too")
    member_hash = ""
    if kind != "spec_gap" or canvas_hash:
        known = _canvas(db, ds.id, screen, canvas_hash)
        if known is None:
            raise errors.Validation(
                f"canvas_hash {canvas_hash!r} is not a canvas stored for {screen!r}",
                hint="name the hash of the canvas that was reviewed")
        if member:
            members = _member_map(known)
            if member not in members:
                raise errors.Validation(
                    f"member {member!r} is not a file of canvas {canvas_hash}",
                    hint=f"members: {sorted(members)}" if members else "this canvas is not a zip")
            member_hash = members[member]
    check = _norm_check(kind, canvas_check)
    if kind == "authority_conflict" and winner not in WINNERS:
        raise errors.Validation(f"winner must be one of {', '.join(WINNERS)}",
                                hint="shipped decision, then the PRD, then the design")
    if kind == "spec_gap":
        prd = _set_prd(db, ds)
        base = _set_baseline(db, ds)
        heads = _headings(base.body if base is not None else prd.body)
        if not any(h.lower() in text.lower() for h in heads):
            raise errors.Validation(
                "a spec_gap cites a PRD section heading, and this text cites none",
                hint=f"name one of: {', '.join(heads) or '(the PRD has no headings)'}")
    digest = content_hash(text)
    dup = db.scalars(select(DesignFinding).where(
        DesignFinding.design_set_id == ds.id, DesignFinding.screen == screen,
        DesignFinding.text_hash == digest)).first()
    if dup is not None:
        return finding_dict(dup) | {"duplicate": True}
    f = DesignFinding(id=f"FND-{uuid.uuid4().hex[:10]}", design_set_id=ds.id, screen=screen,
                      kind=kind, text=text, text_hash=digest, canvas_hash=canvas_hash,
                      winner=winner if kind == "authority_conflict" else "", created_by=actor,
                      member=member, member_hash=member_hash, canvas_check=check)
    if kind in ("prompt_defect", "design_edit", "authority_conflict"):
        ctext = text if kind != "authority_conflict" else (
            f"Authority conflict ({f.winner} governs): draw the absence of - {text}")
        f.correction_id = _add_correction(db, ds, screen, ctext, actor,
                                          cited_path, cited_hash).id
        if canvas_hash and canvas_hash == row.canvas_hash:
            row.canvas_hash = ""  # the reviewed canvas is superseded, not deleted
    db.add(f)
    db.commit()
    recompiled = None
    if f.correction_id and cand is not None and ds.status != "stale":
        # Only this screen recompiles, and only now that the correction is stored. The new
        # candidate keeps its compiler's name: the filer did not author the compile, and
        # stamping them would bar them from filing the next finding.
        recompiled = compile_prompts(db, project_id, ds.id, screen,
                                     actor=cand.created_by)["prompts"][0]
    return finding_dict(f) | {"duplicate": False, "recompiled": recompiled}


def resolve_finding(db: Session, project_id: str, finding_id: str, status: str, reason: str = "",
                    actor: str = "", backend=None) -> dict:
    from app.services import documents as documents_svc

    f = db.get(DesignFinding, finding_id)
    ds = db.get(DesignSet, f.design_set_id) if f is not None else None
    if f is None or ds is None or ds.project_id != project_id:
        raise errors.NotFound(f"finding not found: {finding_id}")
    _writable(ds)
    if status not in RESOLUTIONS:
        raise errors.Validation(f"unknown status {status!r}", hint=f"one of {', '.join(RESOLUTIONS)}")
    if f.status != "open":
        raise errors.Validation(f"{f.id} is already {f.status}")
    if status in ("rejected", "withdrawn") and not (reason or "").strip():
        raise errors.Validation(f"{status} needs a reason")
    corr = db.get(DesignCorrection, f.correction_id) if f.correction_id else None
    if status == "applied":
        latest = _latest_prompt(db, ds.id, f.screen)
        if corr is None or latest is None or f"[C{corr.id}]" not in _chunk_text(latest):
            raise errors.Validation(
                "applied needs its correction in the latest compiled prompt for the screen",
                hint="store the correction, then compile_prompts for this screen"
                     if corr else "a spec_gap has no correction; withdraw it or request_rebaseline")
        if f.canvas_check:
            cv = _accepted_canvas(db, ds, f.screen)
            if cv is None:
                raise errors.Validation(
                    "applied needs a canvas for the accepted prompt, and this finding's check "
                    "reads it",
                    hint="put_canvas drawn from the screen's accepted prompt_hash")
            data, _ = documents_svc.read_blob(db, project_id, cv.document_id,
                                                backend=backend)
            fails = run_canvas_check(f.canvas_check, data)
            if fails:
                raise errors.Validation(
                    "applied needs the latest canvas to pass this finding's check: "
                    + "; ".join(fails),
                    hint="redraw the canvas, then put_canvas again")
    elif corr is not None:
        corr.status = "withdrawn"
    f.status, f.reason, f.resolved_by = status, (reason or "").strip(), actor
    db.commit()
    return finding_dict(f)


def withdraw_spec_gaps(db: Session, prd_id: str, *, project_id: str | None = None) -> int:
    """A rebaseline was requested on the PRD: its open spec gaps stay open no longer."""
    n = 0
    for f in db.scalars(select(DesignFinding).join(
            DesignSet, DesignSet.id == DesignFinding.design_set_id).where(
            *_of_prd(prd_id, project_id), DesignFinding.kind == "spec_gap",
            DesignFinding.status == "open")):
        f.status, f.reason = "withdrawn", "request_rebaseline on the PRD"
        n += 1
    db.commit()
    return n


def _review_record(db: Session, ds: DesignSet) -> str:
    lines = []
    for f in _findings(db, ds.id):
        if f.status != "applied":
            continue
        corr = db.get(DesignCorrection, f.correction_id) if f.correction_id else None
        where = f"{f.screen} ({f.member})" if f.member else f.screen
        lines.append(f"- [x] {where}: {f.kind}: {corr.text if corr else f.text}")
    return "## Review record\n" + ("\n".join(lines) if lines else "No findings were applied.")


def accept_design(db: Session, project_id: str, set_id: str, actor: str,
                  on_behalf_of: str = "") -> dict:
    from app.services import documents as documents_svc

    ds = _get(db, project_id, set_id)
    _writable(ds)
    person, relayed = _person(db, actor, on_behalf_of)
    why = list(acceptance_blockers(ds))
    base = _set_baseline(db, ds)
    if base is not None and content_hash(base.body) != ds.prd_hash:
        why.append("the set's PRD hash is not the current baseline hash")
    pre = _preamble(db, project_id)
    if (pre.prd_hash if pre else "") != ds.preamble_hash:
        why.append("the set's preamble hash is not the current preamble")
    compilers = {_norm(d.created_by) for d in _prompts(db, ds.id) if d.created_by}
    if _norm(person) in compilers or (relayed and _norm(relayed) in compilers):
        why.append("the accepting person compiled a prompt of this set")
    if not ds.screens:
        why.append("the set has no screens")
    accepted_docs: list[Document] = []
    for s in ds.screens:
        doc = next((d for d in reversed(_prompts(db, ds.id, s.screen))
                    if s.prompt_hash and d.content_hash == s.prompt_hash), None)
        if doc is None:
            why.append(f"{s.screen}: no accepted prompt")
            continue
        accepted_docs.append(doc)
        latest = _latest_prompt(db, ds.id, s.screen)
        if latest is not None and latest.content_hash != s.prompt_hash:
            # A correction (or any input) moved the prompt after it was accepted: the canvas
            # drawn from the accepted one does not carry it.
            why.append(f"{s.screen}: a newer prompt was compiled after the accepted one; "
                       "accept_prompt it and export against its hash")
        bound = s.canvas_hash and db.scalars(select(DesignCanvas.id).where(
            DesignCanvas.design_set_id == ds.id, DesignCanvas.screen == s.screen,
            DesignCanvas.content_hash == s.canvas_hash,
            DesignCanvas.prompt_hash == s.prompt_hash)).first()
        if not bound:
            why.append(f"{s.screen}: no canvas stored against the accepted prompt")
    open_f = [f.id for f in _findings(db, ds.id) if f.status == "open"]
    if open_f:
        why.append(f"open findings: {', '.join(open_f)}")
    if why:
        raise errors.Validation("cannot accept the design: " + "; ".join(why),
                                hint="each reason names what to fix")
    # Accepted: pin the hashes, then (and only then) embed the prompts and the review record.
    db.add(DesignAcceptance(design_set_id=ds.id, kind="design", prd_hash=ds.prd_hash,
                            preamble_hash=ds.preamble_hash, person=person, relayed_by=relayed))
    ds.status, ds.stale_reason, ds.stale_detail = "accepted", "", None
    for doc in accepted_docs:
        for old in _prompts(db, ds.id, doc.screen):
            if old.governing and old.id != doc.id:
                old.governing = False
                for c in old.chunks:
                    c.governing = False
        doc.governing, doc.accepted, doc.status, doc.stale_reason = True, True, "active", ""
        documents_svc.embed_document(db, doc)
    reviews = list(db.scalars(select(Document).where(
        Document.set_id == ds.id, Document.kind == "design_review").order_by(Document.version)))
    for r in reviews:
        r.governing = False
        for c in r.chunks:
            c.governing = False
    review = Document(
        id=documents_svc.new_id(), project_id=project_id, kind="design_review",
        title="Review record", prd_id=ds.prd_id, prd_hash=ds.prd_hash, set_id=ds.id,
        version=(reviews[-1].version + 1) if reviews else 1, status="active",
        governing=True, accepted=True, created_by=actor)
    record = _review_record(db, ds)
    review.content_hash = content_hash(record)
    documents_svc._chunk(review, record)
    db.add(review)
    db.flush()
    documents_svc.embed_document(db, review)
    db.commit()
    return to_dict(db, ds) | {"accepted_by": person, "relayed_by": relayed,
                              "review_record_id": review.id}


# ---- Build handoff (GRPH-1281) ---------------------------------------------------------------

REVISION_MARK = "Design revision: "
_BLOCK_PREFIX = "design: "


def gating_set(db: Session, prd_id: str, section: str, *,
               project_id: str | None = None) -> DesignSet | None:
    """The design set of `prd_id` that lists `section` among the headings it gates."""
    for ds in db.scalars(select(DesignSet).where(*_of_prd(prd_id, project_id))
                         .order_by(DesignSet.created_at.desc())):
        if section in (ds.sections or []):
            return ds
    return None


def _revision(db: Session, ds: DesignSet) -> Document | None:
    return db.scalars(select(Document).where(
        Document.set_id == ds.id, Document.kind == "design_review",
        Document.governing.is_(True))).first()


def handoff(db: Session, ds: DesignSet | None, section: str) -> dict:
    """What `decompose_prd` carries for a gated section: `{blocked, text}`. An accepted set yields
    the pinned revision and its review record; anything else yields a blocked item that says so."""
    if ds is None:
        return {"blocked": True, "blocker": _BLOCK_PREFIX + "no design set",
                "text": "## Design\n\nThis section is gated by a design set, but none exists. "
                        "The design revision is not accepted; the PRD section alone is not "
                        "sufficient to build from."}
    rev = _revision(db, ds) if ds.status == "accepted" else None
    if rev is None and ds.status not in ("stale", "frozen"):
        # GRPH-1368: nobody accepts a set any more. It is buildable when it aligns to a PRD
        # that has passed its gates; the handoff pins the hashes it was aligned at.
        # A screen brief is that alignment for the sections the set gates. Missing heading
        # strings are not a block once the brief states the behavior.
        align = spec_alignment.for_design_set(db, ds)
        if align["approved_to_build"]:
            lines = [f"## Design\n\nDesign set: {ds.id} (aligned to {align['linked_prd']})",
                     f"PRD hash: {ds.prd_hash}", f"Preamble hash: {ds.preamble_hash}",
                     f"Constraints hash: {ds.constraints_hash}", "", "Screens:"]
            for sc in ds.screens:
                lines.append(f"- {sc.screen} ({sc.tier}): prompt {sc.prompt_hash or 'none'}, "
                             f"canvas {sc.canvas_hash or 'none'}")
            return {"blocked": False, "blocker": "", "revision_id": "",
                    "text": "\n".join(lines)}
        gaps = ", ".join(align["gaps"]) or "none"
        why = ("it links no PRD" if align["linked_prd"] is None
               else f"{align['linked_prd']} has no baseline" if not align["prd_passed"]
               else f"missing PRD headings: {gaps}")
        return {"blocked": True,
                "blocker": f"{_BLOCK_PREFIX}design set {ds.id} is not approved to build",
                "text": f"## Design\n\nDesign set {ds.id} is `{ds.status}` and not approved to "
                        f"build: {why}. The PRD section alone is not sufficient to build from."}
    if rev is None:
        return {"blocked": True, "blocker": f"{_BLOCK_PREFIX}design set {ds.id} is {ds.status}",
                "text": f"## Design\n\nThe design revision is not accepted: design set {ds.id} "
                        f"is `{ds.status}`. The PRD section alone is not sufficient to build "
                        "from; wait for an accepted revision."}
    lines = [f"## Design\n\n{REVISION_MARK}{rev.id}", f"Design set: {ds.id}",
             f"PRD hash: {ds.prd_hash}", f"Preamble hash: {ds.preamble_hash}",
             f"Constraints hash: {ds.constraints_hash}", "", "Screens:"]
    for sc in ds.screens:
        lines.append(f"- {sc.screen} ({sc.tier}): prompt {sc.prompt_hash}, "
                     f"canvas {sc.canvas_hash or 'none'}")
    lines += ["", _review_record(db, ds)]
    return {"blocked": False, "blocker": "", "revision_id": rev.id, "text": "\n".join(lines)}


def _block_citing_items(db: Session, ds: DesignSet, reason: str) -> None:
    """A set going stale tells the open items that cite its revision: they block and say why."""
    from app.models import Item

    revs = [r.id for r in db.scalars(select(Document).where(
        Document.set_id == ds.id, Document.kind == "design_review"))]
    if not revs:
        return
    for it in db.scalars(select(Item).where(
            Item.project_id == ds.project_id, Item.prd_id == ds.prd_id, Item.status != "done")):
        cited = next((r for r in revs if f"{REVISION_MARK}{r}" in (it.description or "")), None)
        if cited is None:
            continue
        it.status = "blocked"
        it.blocker = f"{_BLOCK_PREFIX}revision {cited} is stale ({reason})"
        it.description = (it.description or "") + (
            f"\n\n> **Design stale:** revision {cited} stopped governing ({reason} moved). "
            "Wait for a new accepted revision or for this section to leave the gated list.")


def _unblock_removed(db: Session, ds: DesignSet, removed: set[str]) -> None:
    """Removing a section from the gated list releases the items the design blocked."""
    from app.models import Item

    if not removed:
        return
    db.flush()
    for it in db.scalars(select(Item).where(
            Item.project_id == ds.project_id, Item.prd_id == ds.prd_id, Item.status == "blocked",
            Item.prd_section.in_(sorted(removed)))):
        if (it.blocker or "").startswith(_BLOCK_PREFIX):
            it.status, it.blocker = "backlog", ""


# ---- Named design pages (GRPH-1692) ----------------------------------------------------------
# A design that lives outside a compiled screen: a link plus page names, written in the
# section or registered on the set from an external artifact. `gating_set` does not read
# this. An unaccepted gate blocks the build; a page name must not.

_FENCE_LINE = re.compile(r"^(?:`{3,}|~{3,})")
_DESIGN_PAGES_LINE = re.compile(
    r"^design pages\s*\(\s*artifact\s+(https?://\S+?)\s*\)\s*:?\s*(.*)$", re.IGNORECASE)
_DESIGN_LINE = re.compile(
    r"^(?:design(?:\s+artifact)?|design\s+pages)\s*:\s*(https?://\S+?)\s*$", re.IGNORECASE)
_PAGES_LINE = re.compile(r"^pages\s*:\s*(.*)$", re.IGNORECASE)
_UI_MENTION = re.compile(r"\bUI\b|user interface", re.IGNORECASE)
_URL = re.compile(r"^https?://\S+$")


def mentions_ui(text: str) -> bool:
    """The body talks about a UI. Broader than a design page: a mention with no page is the gap."""
    return _UI_MENTION.search(text or "") is not None


def _clean_url(raw: str) -> str:
    return raw.strip().rstrip(").,")


def _page_name(raw: str) -> str:
    name = raw.strip().strip("*_`").strip()
    name = re.sub(r"^\*\*(.+)\*\*$", r"\1", name).strip()
    return name.strip(".,;")


def _names_on_line(stripped: str) -> list[str]:
    bolds = re.findall(r"\*\*(.+?)\*\*", stripped)
    parts = bolds or re.split(r"[,;]", stripped)
    names: list[str] = []
    for part in parts:
        name = _page_name(part)
        if name and name.lower() not in {"pages", "design", "design pages"} and name not in names:
            names.append(name)
    return names


def _pages_from_lines(lines: list[str]) -> list[str]:
    """Page names from a page line and any bullets under it. The next prose line stops it."""
    pages: list[str] = []
    started = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if started:
                break
            continue
        if stripped.startswith("#"):
            break
        if stripped.startswith(("- ", "* ")):
            name = _page_name(stripped[2:])
            if name and name not in pages:
                pages.append(name)
            started = True
            continue
        if started:
            break
        for name in _names_on_line(stripped):
            if name not in pages:
                pages.append(name)
        started = True
    return pages


def _ungfenced(text: str) -> list[str]:
    lines: list[str] = []
    in_fence = False
    for line in (text or "").splitlines():
        if _FENCE_LINE.match(line.strip()):
            in_fence = not in_fence
            continue
        if not in_fence:
            lines.append(line)
    return lines


def parse_inline_design(text: str) -> dict | None:
    """A link plus page names written in a section, or None when either half is missing.

    Two shapes, both outside fenced code:

        Design: https://example.test/artifact
        Pages: Fix Dialog, Tracker - File a Fix

        Design pages (artifact https://example.test/artifact):
        **Fix Dialog**, **Tracker - File a Fix**
    """
    lines = _ungfenced(text)
    for i, line in enumerate(lines):
        prose = _DESIGN_PAGES_LINE.match(line.strip())
        if prose:
            url = _clean_url(prose.group(1))
            rest = prose.group(2).strip()
            chunk = ([rest] if rest else []) + lines[i + 1:i + 8]
            pages = _pages_from_lines(chunk)
            if url and pages:
                return {"url": url, "pages": pages}
            continue
        named = _DESIGN_LINE.match(line.strip())
        if not named:
            continue
        url = _clean_url(named.group(1))
        for j in range(i + 1, min(i + 6, len(lines))):
            if lines[j].strip().startswith("#"):
                break
            pages_line = _PAGES_LINE.match(lines[j].strip())
            if pages_line is None:
                continue
            rest = pages_line.group(1).strip()
            chunk = ([rest] if rest else []) + lines[j + 1:j + 8]
            pages = _pages_from_lines(chunk)
            if url and pages:
                return {"url": url, "pages": pages}
            break
    return None


def design_block(ref: dict) -> str:
    """The `## Design` block decompose copies onto an item: the link, then the page names."""
    lines = ["## Design", "", ref["url"], ""]
    lines += [f"- {name}" for name in ref["pages"]]
    return "\n".join(lines)


def _live_set(db: Session, prd_id: str, *, project_id: str | None = None) -> DesignSet | None:
    return db.scalars(select(DesignSet).where(
        *_of_prd(prd_id, project_id), DesignSet.status != "frozen")
        .order_by(DesignSet.created_at.desc())).first()


def _external_pages(db: Session, prd_id: str, section: str, *,
                    project_id: str | None = None) -> dict | None:
    ds = _live_set(db, prd_id, project_id=project_id)
    art = ds.external_artifact if ds is not None else None
    if not art:
        return None
    url = str(art.get("url") or "").strip()
    pages = art.get("pages") or {}
    names = pages.get(section)
    if names is None:
        wanted = section.strip()
        names = next((val for key, val in pages.items() if str(key).strip() == wanted), None)
    cleaned = [str(n).strip() for n in (names or []) if str(n).strip()]
    if not url or not cleaned:
        return None
    return {"url": url, "pages": cleaned}


def named_design(db: Session, prd_id: str, section: str, body: str, *,
                 project_id: str | None = None) -> dict | None:
    """The design pages for one section: the section's own lines, else the set's artifact.

    Inline wins. A section that names its pages is not overwritten by a set registered
    for a different reading of the same heading.
    """
    inline = parse_inline_design(body or "")
    if inline is not None:
        return inline
    return _external_pages(db, prd_id, section, project_id=project_id)


def register_external_artifact(
    db: Session, project_id: str, prd_id: str, url: str,
    pages: dict[str, list[str]], created_by: str = "",
) -> dict:
    """Record an external artifact's pages on this PRD's design set.

    Opens the set when the PRD has none. Does not add the sections to the gate list:
    `gating_set` would then block an unaccepted set, and the pages would never reach
    the item. `pages` is `{section title: [page name, ...]}`.
    """
    url = (url or "").strip()
    if _URL.match(url) is None:
        raise errors.Validation(
            "url must be an http(s) link",
            hint="the external artifact's URL, plus the page names per section")
    cleaned: dict[str, list[str]] = {}
    for section, names in (pages or {}).items():
        title = str(section).strip()
        got: list[str] = []
        for raw in names or []:
            name = str(raw).strip()
            if name and name not in got:
                got.append(name)
        if title and got:
            cleaned[title] = got
    if not cleaned:
        raise errors.Validation(
            "no design pages",
            hint="pass pages as {section title: [page name, ...]} and a link")
    prd = prd_svc.get_prd(db, prd_id, project_ids=[project_id])
    if prd is None or prd.project_id != project_id:
        raise errors.NotFound(f"prd not found in this project: {prd_id}")
    if prd.status == "closed":
        raise errors.Validation(f"{prd.id} is closed", hint="a closed PRD takes no design set")
    ds = _live_set(db, prd.id, project_id=project_id)
    if ds is None:
        opened = open_design(db, project_id, prd.id, created_by=created_by)
        ds = db.get(DesignSet, opened["id"])
    ds.external_artifact = {"url": url, "pages": cleaned}
    db.commit()
    return to_dict(db, ds)
