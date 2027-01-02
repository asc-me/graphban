"""Security reviews of system specs (GRPH-3470, P165).

A review is a record tied to a spec version and a code commit, shown as the last section of
the spec ("Security review"). It is not spec text: recording one makes no new version.
This module holds the "Checked and found sound" / "Not checked" lists; a review missing
either list is refused, so "reviewed" is never read as "secure"."""
# area: core
import hashlib
import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.models import (Agent, Document, Item, SpecChangeVerdict, SpecFinding, SpecReview,
                        SpecReviewLevel, SpecReviewSetting, SpecVerdictAcceptance)
from app.services import citations as cites
from app.services import documents as docs
from app.services import items as items_svc

SEVERITIES = ("critical", "high", "medium", "low")
AUTO_FILED = ("critical", "high")
CONFIRMATIONS = ("test", "reading", "not confirmed")
MAX_CRITICAL_HIGH_DAYS = 90


class NotPermitted(Exception):
    """The caller may not end a finding this way (REST answers 403)."""


def _utc(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _section_hashes(body: str) -> dict[str, str]:
    """Hash of each `## ` section's text, keyed by heading ("" is the text before the first)."""
    parts: dict[str, list[str]] = {"": []}
    head = ""
    for line in (body or "").splitlines():
        m = re.match(r"^##\s+(.*?)\s*$", line)
        if m:
            head = m.group(1)
            parts.setdefault(head, [])
            continue
        parts[head].append(line)
    return {h: hashlib.sha256("\n".join(v).strip().encode()).hexdigest()[:16]
            for h, v in parts.items() if h or any(x.strip() for x in v)}


def _not_true(value) -> list[dict]:
    out = []
    for v in value or []:
        if isinstance(v, str):
            v = {"statement": v}
        statement = str(v.get("statement") or "").strip()
        if not statement:
            raise errors.Validation("a statement that is not true must be quoted")
        out.append({"statement": statement, "item_id": (v.get("item_id") or None)})
    return out


def _items(name: str, value) -> list[str]:
    items = [str(v).strip() for v in (value or []) if str(v).strip()]
    if not items:
        raise errors.Validation(
            f"a review needs a non-empty {name} list",
            hint="list what was checked and found sound, and what was not checked")
    return items


#: Tiers a spec review may run on (GRPH-3467): frontier or the hardest-task tier. Never cheap.
REVIEW_TIERS = ("frontier", "s")


def _shares_standing(agent: Agent, other: Agent | None, caps: dict) -> bool:
    """True when `other` shares a key, or a vendor and model, with `agent`."""
    if other is None:
        return False
    oc = other.capabilities if isinstance(other.capabilities, dict) else {}
    return bool(
        (other.api_key_id and other.api_key_id == agent.api_key_id) or (
            oc.get("vendor") and oc.get("vendor") == caps.get("vendor")
            and oc.get("model") == caps.get("model")))


def _cited_items(db: Session, project_id: str, slug: str) -> list[Item]:
    """Items this spec cites (`@item:`), the builders of the code the review checks."""
    found: list[Item] = []
    seen: set[str] = set()
    for row in docs._spec_rows(db, project_id, slug):
        for rec in cites.citation_rows(docs.body_text(row)):
            if rec["target_kind"] != "item":
                continue
            item = items_svc.get_item(db, rec["target_ref"])
            if item is None or item.project_id != project_id or item.id in seen:
                continue
            seen.add(item.id)
            found.append(item)
    return found


def _key_conflict(db: Session, agent: Agent, authors: set, builders: set,
                  cited: list[Item]) -> bool:
    """True when the reviewer is the same agent or shares an access key with an author or
    builder. Sharing only a vendor and model is not a conflict (GRPH-3796)."""
    for other in (db.get(Agent, a) for a in authors | builders):
        if other is not None and (other.id == agent.id or (
                other.api_key_id and other.api_key_id == agent.api_key_id)):
            return True
    if agent.api_key_id:
        for item in cited:
            recorded = item.author_keys if isinstance(item.author_keys, dict) else {}
            if agent.api_key_id in recorded.values():
                return True
    return False


def _counts_as_review(db: Session, r: SpecReview) -> bool:
    """A review counts as the required one when it is independent, or shares only the vendor
    and model with the author or builder (shown as not independent, still counts)."""
    if r.independent:
        return True
    agent = db.get(Agent, r.reviewer) if r.reviewer else None
    if agent is None:
        return False
    authors = {x.created_by for x in docs._spec_rows(db, r.project_id, r.slug) if x.created_by}
    cited = _cited_items(db, r.project_id, r.slug)
    builders = {i.built_by for i in cited if i.built_by}
    return not _key_conflict(db, agent, authors, builders, cited)


# GRPH-3796: the three answers to "does this version have the review its setting asks for".
COUNTS, NOT_INDEPENDENT, NOT_REVIEWED = "counts", "not independent", "not reviewed"


def review_standing(db: Session, *, project_id: str, slug: str, version: str) -> str:
    """Whether `version` of the spec has a review that counts as the required one (GRPH-3796).

    The one answer `approval_holds`, `waiting`, the Evidence tab and the `current` count sent
    to the console all read, so none of them calls a spec reviewed while another holds it.
    `counts` when any review of that version counts (a newer one that does not never hides
    it), `not independent` when it has reviews and none counts, `not reviewed` when it has
    none. It does not read the project's level: advise refuses nothing, and the review is
    still wanted."""
    found = db.scalars(select(SpecReview).where(
        SpecReview.project_id == project_id, SpecReview.slug == slug,
        SpecReview.spec_version == version
    ).order_by(SpecReview.independent.desc(), SpecReview.created_at.desc())).all()
    if not found:
        return NOT_REVIEWED
    return COUNTS if any(_counts_as_review(db, r) for r in found) else NOT_INDEPENDENT


def _reviewer_standing(db: Session, *, project_id: str, slug: str, agent: Agent) -> tuple[str, bool]:
    """`(model, independent)` for a review recorded by `agent` (GRPH-3467).

    Refused (`Refused` 403/422) when the agent is on the cheap tier or declared none, when it
    wrote the spec, or when it built an item the spec cites. Stored as NOT independent when it
    shares a key, or a vendor and model, with an agent that wrote the spec or built an item
    the spec cites: the review says so.
    """
    caps = agent.capabilities if isinstance(agent.capabilities, dict) else {}
    tier = str(caps.get("tier") or "").strip().lower()
    if tier not in REVIEW_TIERS:
        raise errors.Refused(
            422, f"a spec review runs on the frontier or hardest-task tier, not "
                 f"{tier or 'an undeclared tier'!r}",
            rule_id="spec_review.tier", hint="register the reviewer with tier frontier or s")
    authors = {r.created_by for r in docs._spec_rows(db, project_id, slug) if r.created_by}
    if agent.id in authors:
        raise errors.Refused(
            403, "the agent that wrote a spec does not review it",
            rule_id="spec_review.not_the_author", hint="another agent takes this review")
    cited = _cited_items(db, project_id, slug)
    builders = {item.built_by for item in cited if item.built_by}
    if agent.id in builders:
        raise errors.Refused(
            403, "the agent that built the code does not review it",
            rule_id="spec_review.not_the_builder", hint="another agent takes this review")
    independent = not _key_conflict(db, agent, authors, builders, cited)
    if independent:
        for other in (db.get(Agent, a) for a in authors | builders):
            if _shares_standing(agent, other, caps):
                independent = False
    return str(caps.get("model") or ""), independent


def named_spec(db: Session, project_id: str, slug: str) -> str | None:
    """The checked slug of an existing system spec in the project, or None."""
    try:
        name = docs._spec_slug(slug)
    except errors.Validation:
        return None
    return name if docs._spec_rows(db, project_id, name) else None


def record_review(db: Session, *, project_id: str, slug: str, commit: str,
                  sound: list[str] | None, not_checked: list[str] | None,
                  reviewer: str = "", findings: list[dict] | None = None,
                  model: str = "", independent: bool = False,
                  not_true: list | None = None, decisions: list[str] | None = None,
                  agent: Agent | None = None) -> dict:
    slug = docs._spec_slug(slug)
    if agent is not None:
        # GRPH-3467: an agent's review is judged on what the server knows of it, not on what
        # it says of itself.
        model, independent = _reviewer_standing(db, project_id=project_id, slug=slug,
                                                agent=agent)
        reviewer = agent.id
    sound_items = _items("sound", sound)
    unchecked = _items("not_checked", not_checked)
    if not (commit or "").strip():
        raise errors.Validation("a review names the commit it read",
                                hint="pass commit with the revision reviewed")
    rows = docs._spec_rows(db, project_id, slug)
    if not rows:
        raise errors.NotFound(f"system spec not found: {slug}")
    row = SpecReview(
        id=f"SR-{uuid.uuid4().hex[:12]}", project_id=project_id, slug=slug,
        spec_version=docs.spec_label(rows[-1]), commit=commit.strip(), reviewer=reviewer,
        sound=sound_items, not_checked=unchecked, model=(model or "").strip(),
        independent=bool(independent), not_true=_not_true(not_true),
        decisions=[str(d).strip() for d in (decisions or []) if str(d).strip()],
        section_hashes=_section_hashes(docs.body_text(rows[-1])))
    parsed = _findings(findings)
    row.submitted_fingerprints = [_fingerprint(f["severity"], f["summary"]) for f in parsed]
    db.add(row)
    # Flush so the review row exists before findings reference it.
    db.flush()
    for f in parsed:
        fp = _fingerprint(f["severity"], f["summary"])
        seen = db.scalars(select(SpecFinding).where(
            SpecFinding.project_id == project_id, SpecFinding.slug == slug,
            SpecFinding.fingerprint == fp)).first()
        if seen is not None:
            continue  # the same finding recorded again: nothing new
        finding = SpecFinding(
            id=f"SF-{uuid.uuid4().hex[:12]}", project_id=project_id, slug=slug,
            review_id=row.id, severity=f["severity"], summary=f["summary"],
            details=f["details"], fingerprint=fp,
            spec_part=f["spec_part"], confirmation=f["confirmation"],
            recommendation=f["recommendation"])
        db.add(finding)
        db.flush()
        if f["severity"] in AUTO_FILED:
            _file_fix(db, finding)
    db.commit()
    return {**_view(row), **_read_scope(db, row)}


def _finding_scope_row(f: SpecFinding, *, version_read: str | None = None) -> dict:
    row = {"id": f.id, "severity": f.severity, "summary": f.summary,
           "state": effective_state(f)}
    if version_read is not None:
        row["version_read"] = version_read
    return row


def _read_scope(db: Session, r: SpecReview) -> dict:
    """What a review read and carried (GRPH-3469). With no earlier review every section was
    read. After one, it read the sections whose text changed since that review plus every
    finding still open. Open findings go in `rechecked`; only closed ones are carried
    forward, marked with the version last read. A finding this review recorded again
    (same fingerprint) is not carried."""
    prev = db.scalars(select(SpecReview).where(
        SpecReview.project_id == r.project_id, SpecReview.slug == r.slug,
        SpecReview.created_at < r.created_at, SpecReview.id != r.id
    ).order_by(SpecReview.created_at.desc())).first()
    now = r.section_hashes or {}
    empty = {"sections_read": sorted(h or "(introduction)" for h in now),
             "rechecked": [], "carried_forward": [], "previous_version": None}
    if prev is None:
        return empty
    then = prev.section_hashes or {}
    read = sorted(h or "(introduction)" for h in set(now) | set(then)
                  if now.get(h) != then.get(h))
    older = db.scalars(select(SpecFinding).where(
        SpecFinding.project_id == r.project_id, SpecFinding.slug == r.slug,
        SpecFinding.review_id != r.id, SpecFinding.created_at <= r.created_at
    ).order_by(SpecFinding.created_at, SpecFinding.id)).all()
    submitted = set(r.submitted_fingerprints or [])
    rechecked, carried = [], []
    for f in older:
        again = f.fingerprint in submitted
        if effective_state(f) == "open" or again:
            rechecked.append(_finding_scope_row(f))
        else:
            carried.append(_finding_scope_row(f, version_read=prev.spec_version))
    return {"sections_read": read, "rechecked": rechecked, "carried_forward": carried,
            "previous_version": prev.spec_version}


def _fingerprint(severity: str, summary: str) -> str:
    return hashlib.sha256(f"{severity}\n{summary.lower()}".encode()).hexdigest()[:24]


def _findings(value) -> list[dict]:
    out = []
    for f in value or []:
        summary = str(f.get("summary") or "").strip()
        severity = str(f.get("severity") or "").strip().lower()
        if not summary:
            raise errors.Validation("a finding needs a summary")
        if severity not in SEVERITIES:
            raise errors.Validation(
                f"a finding's severity is one of {', '.join(SEVERITIES)}")
        confirmation = str(f.get("confirmation") or "not confirmed").strip().lower()
        if confirmation not in CONFIRMATIONS:
            raise errors.Validation(
                f"a finding's confirmation is one of {', '.join(CONFIRMATIONS)}")
        out.append({"summary": summary, "severity": severity,
                    "details": str(f.get("details") or "").strip(),
                    "spec_part": str(f.get("spec_part") or "").strip(),
                    "confirmation": confirmation,
                    "recommendation": str(f.get("recommendation") or "").strip()})
    return out


def _file_fix(db: Session, finding: SpecFinding) -> None:
    """File the finding as a fix on the maintenance line. The ticket states what must be true
    (the summary) and never how to exploit the problem (the details)."""
    from app.services import items as items_svc
    from app.services import lines as lines_svc

    line = lines_svc.get_line(db, finding.project_id) or lines_svc.create_line(
        db, finding.project_id)
    item = items_svc.create_item(
        db, title=f"Security ({finding.severity}): {finding.summary}"[:200],
        description=(f"A security review of spec {finding.slug} found a {finding.severity} "
                     f"problem: {finding.summary}\n\nThe details are kept on the box, in "
                     f"the spec's Security review (finding {finding.id}), for people who "
                     "can write to the project.\n\n## Acceptance\n- The statement in the "
                     f"finding's summary is true and a test asserts it: {finding.summary}"),
        project_id=finding.project_id, kind="fix", line_id=line.key, commit=False)
    finding.item_id = item.key


def file_finding(db: Session, *, project_id: str, slug: str, finding_id: str) -> dict:
    """One action by a person: file a finding that was not filed automatically."""
    finding = db.get(SpecFinding, finding_id)
    if finding is None or finding.project_id != project_id or finding.slug != docs._spec_slug(slug):
        raise errors.NotFound(f"finding not found: {finding_id}")
    if finding.item_id is None:
        _file_fix(db, finding)
        db.commit()
    return finding_view(finding)


def effective_state(f: SpecFinding, now: datetime | None = None) -> str:
    """An accepted risk returns to open once its end date has passed."""
    if f.state == "accepted":
        until = _utc(f.accepted_until)
        if until is None or until <= (now or datetime.now(timezone.utc)):
            return "open"
    return f.state or "open"


def finding_view(f: SpecFinding, *, details: bool = False) -> dict:
    out = {"id": f.id, "severity": f.severity, "summary": f.summary, "item_id": f.item_id,
           "spec_part": f.spec_part, "confirmation": f.confirmation,
           "recommendation": f.recommendation, "state": effective_state(f),
           "fixed_by_item": f.fixed_by_item, "rating": f.rating, "accepted_by": f.accepted_by,
           "accepted_reason": f.accepted_reason,
           "accepted_until": f.accepted_until.isoformat() if f.accepted_until else None}
    if details:
        out["details"] = f.details
    return out


def finding_details(db: Session, *, project_id: str, slug: str, finding_id: str) -> dict:
    """The details of one finding. The router allows this only to someone who can write."""
    f = db.get(SpecFinding, finding_id)
    if f is None or f.project_id != project_id or f.slug != docs._spec_slug(slug):
        raise errors.NotFound(f"finding not found: {finding_id}")
    return finding_view(f, details=True)


def set_finding_state(db: Session, *, project_id: str, slug: str, finding_id: str,
                      state: str, actor: str, role: str | None, item_id: str = "",
                      reason: str = "", until: datetime | None = None) -> dict:
    """A person ends a finding: fixed (with the item), spec corrected, or risk accepted.

    Accepting is for the project's owner or an admin only, never an agent, and needs a reason
    and an end date; for a critical or high finding the end date is at most 90 days away."""
    f = db.get(SpecFinding, finding_id)
    if f is None or f.project_id != project_id or f.slug != docs._spec_slug(slug):
        raise errors.NotFound(f"finding not found: {finding_id}")
    if (actor or "").startswith(("agent:", "key:")):
        raise NotPermitted("an agent cannot fix, correct or accept a finding: only a person does")
    if state == "fixed":
        if not item_id.strip():
            raise errors.Validation("a fixed finding names the item that fixed it")
        f.fixed_by_item = item_id.strip()
    elif state == "corrected":
        pass
    elif state == "accepted":
        if role not in ("owner", "admin"):
            raise NotPermitted("only the project's owner or an admin accepts a risk")
        if not reason.strip():
            raise errors.Validation("an accepted risk needs a reason")
        now = datetime.now(timezone.utc)
        until = _utc(until)
        if until is None or until <= now:
            raise errors.Validation("an accepted risk needs an end date in the future")
        if f.severity in AUTO_FILED and until > now + timedelta(days=MAX_CRITICAL_HIGH_DAYS):
            raise errors.Validation(
                f"a {f.severity} finding's end date is at most {MAX_CRITICAL_HIGH_DAYS} days away")
        f.accepted_by, f.accepted_reason, f.accepted_until = actor, reason.strip(), until
    else:
        raise errors.Validation("state is one of fixed, corrected, accepted")
    f.state = state
    db.commit()
    return finding_view(f)


def _changed_sections(db: Session, project_id: str, slug: str, r: SpecReview) -> list[str]:
    rows = docs._spec_rows(db, project_id, slug)
    if not rows or not r.section_hashes:
        return []
    now = _section_hashes(docs.body_text(rows[-1]))
    then = r.section_hashes
    return sorted(h or "(introduction)" for h in set(now) | set(then) if now.get(h) != then.get(h))


def _view(r: SpecReview) -> dict:
    return {"model": r.model, "independent": bool(r.independent),
            "not_true": list(r.not_true or []), "decisions": list(r.decisions or []),
            "reviewed_at": r.created_at.isoformat() if r.created_at else None,
            **_base_view(r)}


def _base_view(r: SpecReview) -> dict:
    return {"id": r.id, "slug": r.slug, "spec_version": r.spec_version, "commit": r.commit,
            "reviewer": r.reviewer, "sound": list(r.sound), "not_checked": list(r.not_checked),
            "created_at": r.created_at.isoformat() if r.created_at else None}


def security_review(db: Session, *, project_id: str, slug: str,
                    include_details: bool = False) -> dict:
    """The Security review section: the newest review, or "Not reviewed".

    The details of a finding are left out unless `include_details` is set, which only the
    on-box view for a person who can write sets. Exports, publishing, tickets and the console
    report all use the default, so none of them can carry a detail."""
    slug = docs._spec_slug(slug)
    row = db.scalars(select(SpecReview).where(
        SpecReview.project_id == project_id, SpecReview.slug == slug
    ).order_by(SpecReview.created_at.desc())).first()
    if row is None:
        return {"title": "Security review", "status": "Not reviewed"}
    found = db.scalars(select(SpecFinding).where(
        SpecFinding.project_id == project_id, SpecFinding.slug == slug
    ).order_by(SpecFinding.created_at, SpecFinding.id)).all()
    rows = docs._spec_rows(db, project_id, slug)
    changed = (_changed_sections(db, project_id, slug, row)
               if rows and docs.spec_label(rows[-1]) != row.spec_version else [])
    return {"title": "Security review", "status": "Reviewed", **_view(row), **_read_scope(db, row),
            "current_version": docs.spec_label(rows[-1]) if rows else row.spec_version,
            "changed_sections": changed,
            "findings": [finding_view(f, details=include_details) for f in found],
            "final_check": _final_check(db, project_id, slug)}


def _final_check(db: Session, project_id: str, slug: str) -> dict | None:
    from app.services import spec_checks as checks

    return checks.final_check_for_spec(db, project_id=project_id, slug=slug)


def public_section(db: Session, *, project_id: str, slug: str) -> dict:
    """The section as exports, published specs and the console report carry it: no details."""
    return security_review(db, project_id=project_id, slug=slug, include_details=False)


# GRPH-3465 (P165): which specs are reviewed — the `security review` setting.
_AREAS = {
    "sign-in": r"sign[- ]?in|log[- ]?in|authenticat|password|session|oauth|sso|\bmfa\b",
    "permissions": r"permission|authori[sz]|\brole\b|\bacl\b|access control|admin",
    "keys or secrets": r"\bsecrets?\b|api[- ]?keys?|\btokens?\b|credential|private key|encrypt",
    "personal or payment data": r"personal data|\bpii\b|\bgdpr\b|email address|payment|credit card|billing",
    "separation between organizations": r"tenan|multi[- ]?org|organi[sz]ation isolation|cross[- ]org",
    "running outside code": r"plugin|webhook|sandbox|untrusted|third[- ]party code|\beval\b|subprocess|user[- ]supplied code",
    "reachable from the internet": r"internet|public endpoint|public api|\bcors\b|\bhttps?://|inbound|ingress",
}
_MIN_WORDS = 15


def _cited_paths(text: str) -> list[str]:
    return [m for m in re.findall(r"`([^`\s]+)`", text) if "/" in m or "." in m]


def _diagram_matches(text: str) -> tuple[list[str], bool]:
    """What the spec's architecture diagrams label: sensitive data classes and whether a
    boundary is crossed. The second value is True when a diagram could not be read."""
    from app.services import diagrams as dg
    matched, unreadable = [], False
    for fence in dg._fences(text):
        if fence.lang != "mermaid":
            continue
        d = dg.read_diagram(fence.inner)
        if d.problems or d.unread:
            unreadable = True
            continue
        if d.type_tag != "architecture":
            continue
        for box, classes in d.data.items():
            for c in classes:
                if c in ("personal", "credentials", "payment"):
                    matched.append(f"data label: {c} ({box})")
    return matched, unreadable


def propose(db: Session, *, project_id: str, slug: str) -> dict:
    """The proposed setting, from the spec's text, its data labels and the code it cites.

    `matched` names what decided it. A spec that matches nothing is proposed as not required
    only when it has enough text to judge; one too short or unreadable is proposed as
    required, because Graphban cannot tell."""
    slug = docs._spec_slug(slug)
    rows = docs._spec_rows(db, project_id, slug)
    if not rows:
        raise errors.NotFound(f"system spec not found: {slug}")
    text = docs.body_text(rows[-1]) or ""
    matched: list[str] = []
    lowered = text.lower()
    for area, pattern in _AREAS.items():
        if re.search(pattern, lowered):
            matched.append(f"text: {area}")
    for path in _cited_paths(text):
        for area, pattern in _AREAS.items():
            if re.search(pattern, path.lower()):
                matched.append(f"cited code: {path} ({area})")
                break
    labelled, unreadable = _diagram_matches(text)
    matched += labelled
    if matched:
        return {"required": True, "basis": "matched", "matched": matched}
    if unreadable or len(text.split()) < _MIN_WORDS:
        return {"required": True, "basis": "cannot tell", "matched": []}
    return {"required": False, "basis": "none matched", "matched": []}


def _setting_row(db: Session, project_id: str, slug: str) -> SpecReviewSetting | None:
    return db.scalars(select(SpecReviewSetting).where(
        SpecReviewSetting.project_id == project_id, SpecReviewSetting.slug == slug)).first()


def review_setting(db: Session, *, project_id: str, slug: str) -> dict:
    slug = docs._spec_slug(slug)
    proposal = propose(db, project_id=project_id, slug=slug)
    row = _setting_row(db, project_id, slug)
    if row is None:
        return {"slug": slug, "required": proposal["required"], "source": "proposed",
                "proposal": proposal, "reason": "", "set_by": None, "set_at": None}
    return {"slug": slug, "required": row.required, "source": "person", "proposal": proposal,
            "reason": row.reason, "set_by": row.set_by,
            "set_at": row.set_at.isoformat() if row.set_at else None}


def set_review_required(db: Session, *, project_id: str, slug: str, required: bool,
                        reason: str = "", actor: str) -> dict:
    """A person sets the setting. Turning it off needs a reason; asking for a review
    (required) needs none and can be done at any time."""
    slug = docs._spec_slug(slug)
    reason = (reason or "").strip()
    if not required and not reason:
        raise errors.Validation("turning the security review off needs a reason",
                                hint="pass reason: why this spec needs no security review")
    if not docs._spec_rows(db, project_id, slug):
        raise errors.NotFound(f"system spec not found: {slug}")
    row = _setting_row(db, project_id, slug)
    if row is None:
        row = SpecReviewSetting(id=f"SRS-{uuid.uuid4().hex[:12]}", project_id=project_id,
                                slug=slug)
        db.add(row)
    row.required = bool(required)
    row.reason = "" if required else reason
    row.set_by = actor
    row.set_at = datetime.now(timezone.utc)
    db.commit()
    return review_setting(db, project_id=project_id, slug=slug)


def waiting(db: Session, *, project_id: str) -> dict:
    """The specs whose security review is required and whose newest version has no review
    that counts (GRPH-3468, GRPH-3796): what `gban fleet until --on spec-review` starts a
    reviewer for.

    `{wanted: [{slug, spec_version}]}`, by slug. A spec is waiting when its newest version has
    no review, or only reviews that are not independent by agent or access key
    (`review_standing`): the same answer that holds its approval at enforce, so a held
    approval always has a reviewer on the way."""
    slugs = sorted(set(db.scalars(select(Document.slug).where(
        Document.project_id == project_id, Document.kind == docs.SYSTEM_SPEC,
        Document.slug.is_not(None)))))
    wanted: list[dict] = []
    for slug in slugs:
        rows = docs._spec_rows(db, project_id, slug)
        if not rows or not review_setting(db, project_id=project_id, slug=slug)["required"]:
            continue
        version = docs.spec_label(rows[-1])
        if review_standing(db, project_id=project_id, slug=slug, version=version) != COUNTS:
            wanted.append({"slug": slug, "spec_version": version})
    return {"wanted": wanted}


# GRPH-3476 (P165): advise first, then block.
LEVELS = ("off", "advise", "enforce")
RATINGS = ("right", "wrong", "not useful")
HOLDING = ("critical", "high")
MISSING_REVIEW_HOLD = (
    "the required security review has not been made on this version "
    "(not reviewed — a review that failed or had no model is not a pass)")
NOT_INDEPENDENT_HOLD = (
    "the required security review on this version is not independent "
    "(the reviewer is the spec's author or builder, or shares their key): "
    "another agent reviews it")
# The holds a required review that does not count puts on approval. The Evidence tab
# shows either as its one "Get the security review done" row (GRPH-3795, GRPH-3796).
REVIEW_HOLDS = (MISSING_REVIEW_HOLD, NOT_INDEPENDENT_HOLD)


def _is_person(actor: str) -> bool:
    return bool(actor) and not actor.startswith(("agent:", "key:"))


def review_level(db: Session, project_id: str) -> str:
    """The project's level. Without a row it is `advise`: nothing is refused."""
    row = db.scalars(select(SpecReviewLevel).where(
        SpecReviewLevel.project_id == project_id)).first()
    return row.level if row is not None else "advise"


def rating_counts(db: Session, project_id: str) -> dict:
    """How often the reviewer was right, by a person's marks: what the choice to enforce rests on."""
    counts = {"right": 0, "wrong": 0, "not useful": 0, "unrated": 0}
    for rating in db.scalars(select(SpecFinding.rating).where(
            SpecFinding.project_id == project_id)):
        counts[rating if rating in RATINGS else "unrated"] += 1
    return counts


def level_view(db: Session, project_id: str) -> dict:
    row = db.scalars(select(SpecReviewLevel).where(
        SpecReviewLevel.project_id == project_id)).first()
    return {"level": row.level if row is not None else "advise",
            "source": "person" if row is not None else "default",
            "set_by": row.set_by if row is not None else None,
            "set_at": row.set_at.isoformat() if row is not None and row.set_at else None,
            "ratings": rating_counts(db, project_id)}


def set_review_level(db: Session, *, project_id: str, level: str, actor: str,
                     role: str | None) -> dict:
    """A person of the project's owner or admin role sets off, advise or enforce."""
    if level not in LEVELS:
        raise errors.Validation(f"level is one of {', '.join(LEVELS)}")
    if not _is_person(actor):
        raise NotPermitted("an agent cannot set the security review level: only a person does")
    if role not in ("owner", "admin"):
        raise NotPermitted("only the project's owner or an admin sets the security review level")
    row = db.scalars(select(SpecReviewLevel).where(
        SpecReviewLevel.project_id == project_id)).first()
    if row is None:
        row = SpecReviewLevel(id=f"SRL-{uuid.uuid4().hex[:12]}", project_id=project_id)
        db.add(row)
    row.level, row.set_by, row.set_at = level, actor, datetime.now(timezone.utc)
    db.commit()
    return level_view(db, project_id)


def rate_finding(db: Session, *, project_id: str, slug: str, finding_id: str, rating: str,
                 actor: str) -> dict:
    """A person marks a finding right, wrong or not useful. An agent cannot."""
    f = db.get(SpecFinding, finding_id)
    if f is None or f.project_id != project_id or f.slug != docs._spec_slug(slug):
        raise errors.NotFound(f"finding not found: {finding_id}")
    if not _is_person(actor):
        raise NotPermitted("an agent cannot rate a finding: only a person does")
    if rating not in RATINGS:
        raise errors.Validation(f"rating is one of {', '.join(RATINGS)}")
    f.rating, f.rated_by = rating, actor
    db.commit()
    return finding_view(f)


def _approval_holds_at_enforce(db: Session, *, project_id: str, slug: str) -> list[str]:
    """The approval holds with the level taken as enforce. `approval_holds` and the
    enforce preview both read this, so the question before enforce cannot disagree
    with the refusal (GRPH-3795)."""
    slug = docs._spec_slug(slug)
    holds: list[str] = []
    for f in db.scalars(select(SpecFinding).where(
            SpecFinding.project_id == project_id, SpecFinding.slug == slug,
            SpecFinding.severity.in_(HOLDING))):
        if effective_state(f) == "open":
            holds.append(f"open {f.severity} finding {f.id}: {f.summary}")
    if review_setting(db, project_id=project_id, slug=slug)["required"]:
        rows = docs._spec_rows(db, project_id, slug)
        standing = review_standing(db, project_id=project_id, slug=slug,
                                   version=docs.spec_label(rows[-1])) if rows else COUNTS
        if standing == NOT_REVIEWED:
            holds.append(MISSING_REVIEW_HOLD)
        elif standing == NOT_INDEPENDENT:
            holds.append(NOT_INDEPENDENT_HOLD)
    return holds


def approval_holds(db: Session, *, project_id: str, slug: str) -> list[str]:
    """What holds approving this spec. Empty unless the project is at enforce.

    An open critical or high finding holds it; so does a required review that was not made on
    the newest version, because a review that failed, timed out or had no model is never a
    pass. Medium and low findings hold nothing; an accepted risk is not open."""
    if review_level(db, project_id) != "enforce":
        return []
    return _approval_holds_at_enforce(db, project_id=project_id, slug=slug)


def require_approval_clear(db: Session, *, project_id: str, slug: str) -> None:
    holds = approval_holds(db, project_id=project_id, slug=slug)
    if holds:
        raise errors.Refused(
            409, f"approving {docs._spec_slug(slug)} is held at enforce: " + "; ".join(holds),
            rule_id="spec_review.approval_held",
            hint="fix or correct the finding, or the project's owner or an admin accepts the "
                 "risk with a reason and an end date")


def _accepted(db: Session, project_id: str, slug: str, rule: str, now: datetime) -> bool:
    for a in db.scalars(select(SpecVerdictAcceptance).where(
            SpecVerdictAcceptance.project_id == project_id, SpecVerdictAcceptance.slug == slug,
            SpecVerdictAcceptance.rule == rule)):
        until = _utc(a.until)
        if until is not None and until > now:
            return True
    return False


def accept_verdict_risk(db: Session, *, project_id: str, slug: str, rule: str, reason: str,
                        until: datetime | None, actor: str, role: str | None) -> dict:
    """The owner or an admin goes ahead past a rule that differs, whichever of spec and code
    is wrong. Needs a reason and an end date; never an agent."""
    if not _is_person(actor):
        raise NotPermitted("an agent cannot accept a risk: only a person does")
    if role not in ("owner", "admin"):
        raise NotPermitted("only the project's owner or an admin accepts a risk")
    if not (reason or "").strip() or not (rule or "").strip():
        raise errors.Validation("an accepted risk names the rule and gives a reason")
    now = datetime.now(timezone.utc)
    until = _utc(until)
    if until is None or until <= now:
        raise errors.Validation("an accepted risk needs an end date in the future")
    if until > now + timedelta(days=MAX_CRITICAL_HIGH_DAYS):
        raise errors.Validation(f"an end date is at most {MAX_CRITICAL_HIGH_DAYS} days away")
    db.add(SpecVerdictAcceptance(
        id=f"SVA-{uuid.uuid4().hex[:12]}", project_id=project_id,
        slug=docs._spec_slug(slug), rule=rule.strip(), accepted_by=actor,
        reason=reason.strip(), until=until))
    db.commit()
    return {"slug": docs._spec_slug(slug), "rule": rule.strip(), "accepted_by": actor,
            "reason": reason.strip(), "until": until.isoformat()}


def _newest_per_rule(rows) -> list[tuple[str, dict]]:
    """Only the newest stored verdict for a spec and rule counts. An older `differs` does not
    hold once the spec was corrected and the same commit was checked again as a match."""
    newest: dict[tuple[str, str], tuple[datetime, dict, str]] = {}
    for row in rows:
        at = _utc(row.created_at) or datetime.min.replace(tzinfo=timezone.utc)
        for v in row.verdicts or []:
            key = (row.slug, v.get("rule", ""))
            if key not in newest or at >= newest[key][0]:
                newest[key] = (at, v, row.slug)
    return [(slug, v) for _, v, slug in newest.values()]


def _differs_holds(db: Session, project_id: str, rows, now: datetime) -> list[str]:
    holds: list[str] = []
    for slug, v in _newest_per_rule(rows):
        if v.get("verdict") == "differs" and not _accepted(
                db, project_id, slug, v.get("rule", ""), now):
            holds.append(f"{slug}: rule {v.get('rule')!r} differs "
                         f"({v.get('wrong')} is wrong) at {v.get('code_location')}")
    return holds


def differing_rules(db: Session, *, project_id: str, slug: str, commit: str | None) -> list[str]:
    """The rules of `slug` whose newest verdict at `commit` differs and is not an accepted risk:
    the ones a person can choose to accept (GRPH-3795)."""
    named = (commit or "").strip()
    if not named:
        return []
    now = datetime.now(timezone.utc)
    slug = docs._spec_slug(slug)
    rows = [row for row in db.scalars(select(SpecChangeVerdict).where(
        SpecChangeVerdict.project_id == project_id, SpecChangeVerdict.slug == slug))
        if items_svc.same_commit(row.commit, named)]
    return sorted({v.get("rule", "") for s, v in _newest_per_rule(rows)
                   if v.get("verdict") == "differs" and v.get("rule")
                   and not _accepted(db, project_id, s, v.get("rule", ""), now)})


NAME_THE_COMMIT = ("sign-off at enforce names the reviewed commit: pass the commit that was "
                   "checked, so differences from other commits are not held against this one")


def _signoff_holds_at_enforce(db: Session, *, project_id: str, commit: str | None) -> list[str]:
    """The sign-off holds with the level taken as enforce. `signoff_holds` and the
    enforce preview both read this (GRPH-3795)."""
    named = (commit or "").strip()
    if not named:
        return [NAME_THE_COMMIT]
    now = datetime.now(timezone.utc)
    rows = [row for row in db.scalars(select(SpecChangeVerdict).where(
        SpecChangeVerdict.project_id == project_id)) if items_svc.same_commit(row.commit, named)]
    return _differs_holds(db, project_id, rows, now)


def signoff_holds(db: Session, *, project_id: str, commit: str | None) -> list[str]:
    """What holds signing off a change at `commit`: the newest stored verdict for each spec
    and rule at that commit is `differs`, with no accepted risk. Empty unless the project is
    at enforce. `not verified` holds nothing here.

    Commits are compared with `same_commit`, so a 12-character SHA matches a stored 40-character
    one. A sign-off that names no commit is refused with a request to name it: omitting the
    revision must not read as a clean sign-off, and differences from commits that are not under
    review are never listed."""
    if review_level(db, project_id) != "enforce":
        return []
    return _signoff_holds_at_enforce(db, project_id=project_id, commit=commit)


def enforce_would_hold(db: Session, project_id: str) -> dict:
    """What setting the project to enforce would hold now, for every live spec.

    Worked out by the same code as `approval_holds` and `signoff_holds`, with the level
    taken as enforce, so the question before a person picks enforce cannot say nothing
    would be held when a missing review or another spec would hold (GRPH-3795). Each
    line names the spec. Sign-off holds are read at the project's head commit, as the
    Evidence tab does; with no head they are omitted rather than listed as a missing
    commit."""
    from app.services import stack as stack_svc

    slugs = [d.slug for d in db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == docs.SYSTEM_SPEC,
        Document.status == docs.LOCKED, Document.governing.is_(True),
        Document.slug != docs.STACK_SLUG).order_by(Document.slug)).all() if d.slug]
    holds: list[str] = []
    for slug in slugs:
        for h in _approval_holds_at_enforce(db, project_id=project_id, slug=slug):
            holds.append(f"{slug}: {h}")
    head = stack_svc.project_head_sha(db, project_id)
    if head:
        holds.extend(_signoff_holds_at_enforce(db, project_id=project_id, commit=head))
    return {"holds": holds}


def require_signoff_clear(db: Session, *, project_id: str, item_key: str,
                          commit: str | None) -> None:
    holds = signoff_holds(db, project_id=project_id, commit=commit)
    if holds:
        raise errors.Refused(
            409, f"{item_key} is held at enforce: " + "; ".join(holds),
            rule_id="spec_review.signoff_held",
            hint="the project's owner or an admin accepts the risk with a reason and an end "
                 "date, or the code or the spec is corrected")
