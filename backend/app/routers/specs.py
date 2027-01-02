"""Specs REST (GRPH-P66).

`GET /library` is the Specs list (GRPH-1318). The other routes are the Spec reader
(GRPH-1319), with `GET /documents/{doc_id}` its read of a reference document (GRPH-2998). Reads come from `services/specs.py`. Writes go to the services that own each
record — `design_sets.put_preamble`, `design_sets.accept_set_constraints`,
`design_sets.compile_prompts`, `documents.put_idea`, `documents.put_document` (drafts),
`documents.link_spec`, `documents.unlink_spec`, `documents.accept_spec` and
`diagram_edit.start_flow`.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app import errors
from app.errors import Refused
from app.db import get_db
from app.models import ApiKey, DesignSet, User
from app.security import authz
from app.security.deps import get_current_user, get_user_or_agent_key
from app.services import design_sets as design_svc
from app.services import diagram_edit as diagram_svc
from app.services import documents as docs_svc
from app.services import prds as prd_svc
from app.services import spec_checks as checks_svc
from app.services import spec_causes as causes_svc
from app.services import spec_evidence as evidence_svc
from app.services import spec_reviews as reviews_svc
from app.services import specs as specs_svc

router = APIRouter(prefix="/specs", tags=["specs"])


def _call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except errors.NotFound as e:
        raise HTTPException(404, str(e)) from e
    except errors.Validation as e:
        raise HTTPException(422, str(e) + (f" — {e.hint}" if e.hint else "")) from e


def _set_project(db: Session, user: User, set_id: str, write: bool) -> str:
    ds = db.get(DesignSet, set_id)
    if ds is None:
        raise HTTPException(404, "design set not found")
    (authz.require_writable if write else authz.require_readable)(db, user.id, ds.project_id)
    return ds.project_id


def _person(user: User) -> str:
    return (user.name or user.email or user.handle).strip()


@router.get("/library")
def library(project_id: str, db: Session = Depends(get_db),
            user: User = Depends(get_current_user)):
    """One list: PRDs, the preamble or null, design-set documents, `documents_other`
    (reference documents and live-link contracts), `ideas` (system specs with no PRD),
    and `specs` (each locked or drafted system spec with its live and newer versions).
    Idea and spec rows carry `diagram_type` (`diagrams.diagram_type`: one type per
    document, the drawing first). A spec's `newer` holds one draft per PRD. No bodies.

    The text filter on the Specs page is not this endpoint. `conflict_ids` counts rows
    whose sync state is conflict, not a failed export and not a file that could not be read.
    """
    authz.require_readable(db, user.id, project_id)
    return _call(specs_svc.library, db, project_id)


@router.get("/search")
def search(project_id: str, q: str, kinds: str | None = None, status: str | None = None,
           top_k: int = 20, db: Session = Depends(get_db),
           user: User = Depends(get_current_user)):
    """The REST form of `search_docs` (GRPH-3000), read by the Specs page search box.

    `kinds` is comma-separated (`prd`, `draft`, `design`, `preamble`, `reference`,
    `contract`) and defaults to `prd,draft`. Every hit names its `kind`. An empty query or an
    unknown kind is a 422.
    """
    authz.require_readable(db, user.id, project_id)
    return _call(specs_svc.search, db, project_id, q, kinds=kinds, status=status,
                 top_k=top_k)


@router.get("/prds/{prd_id}")
def prd_facts(prd_id: str, project_id: str, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id, "prd")
    facts = _call(specs_svc.prd_facts, db, project_id, prd_id)
    # Document ids for the versions an approval recorded, so the editor can open a
    # superseded version and never looks a linked project's slug up in this library.
    facts["specs"] = [
        {**s, "id": (
            docs_svc.spec_document_id(db, s["project"], s["slug"], s.get("version"))
            if s["project"] == project_id or prd_svc._live_link(db, project_id, s["project"])
            else None
        )}
        for s in facts.get("specs") or []
    ]
    return facts


@router.get("/preamble")
def get_preamble(project_id: str, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id)
    out = specs_svc.preamble_view(db, project_id)
    if out is None:
        raise HTTPException(404, "no preamble in this project")
    return out


@router.get("/documents/{doc_id}")
def get_reference_document(doc_id: str, project_id: str, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    """One reference document or system-spec idea for the reader: `body_state`, the body
    when it hashes to its row (null otherwise, never an empty string), the row's sections,
    and the versions of its title or slug. Read-only. 404 for an id that is not a reference
    document or idea of this project."""
    authz.require_readable(db, user.id, project_id)
    return _call(specs_svc.reference_view, db, project_id, doc_id)


class IdeaIn(BaseModel):
    project_id: str
    slug: str
    title: str
    body: str
    # The spec version this save was edited from (GRPH-3261). A stale one is refused
    # naming the newer version; empty continues the version that is there.
    base: str = ""
    # Always a new idea (GRPH-3272): a taken slug becomes slug-2, slug-3, ….
    create: bool = False


@router.put("/ideas")
def put_idea(body: IdeaIn, db: Session = Depends(get_db),
             user: User = Depends(get_current_user)):
    """Create or edit a system-spec idea as the signed-in person. No PRD."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(docs_svc.put_document, db, project_id=body.project_id, kind="system_spec",
                 body=body.body, prd_id=None, title=body.title, slug=body.slug,
                 base=body.base, created_by=f"user:{user.id}", create=body.create)


class DraftIn(BaseModel):
    project_id: str
    slug: str
    title: str
    body: str
    prd_id: str
    base: str = ""


@router.put("/drafts")
def put_draft(body: DraftIn, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    """Save a system-spec draft of one PRD as the signed-in person (GRPH-3273). Same
    write as `put_document` with a `prd_id`. `base` is the `major.minor` edited from."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(docs_svc.put_document, db, project_id=body.project_id, kind="system_spec",
                 body=body.body, prd_id=body.prd_id, title=body.title, slug=body.slug,
                 base=body.base, created_by=f"user:{user.id}")


class LinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str
    slug: str
    prd_id: str


@router.post("/link")
def link_spec(body: LinkIn, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    """Link an idea to a PRD as the signed-in person (GRPH-3273): it becomes a draft
    and keeps text, number and history. Same write permission as saving an idea."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(docs_svc.link_spec, db, project_id=body.project_id, slug=body.slug,
                 prd_id=body.prd_id, created_by=f"user:{user.id}")


class StartFlowIn(BaseModel):
    project_id: str
    doc_id: str
    branch: str
    kind: str
    slug: str = ""
    title: str = ""


@router.post("/ideas/start-flow")
def start_flow(body: StartFlowIn, db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    """Start a user flow, logic flow or architecture diagram from a mind map branch or a
    board section (GRPH-3255): a new idea that cites the source document with `@doc:`.
    The source is read, never written. Same write permission as saving an idea."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(diagram_svc.start_flow, db, project_id=body.project_id, doc_id=body.doc_id,
                 branch=body.branch, kind=body.kind, created_by=f"user:{user.id}",
                 slug=body.slug, title=body.title)


class UnlinkIn(BaseModel):
    # A body sent with unlink is refused, not dropped (GRPH-3299) — the MCP tool
    # refuses the same combination.
    model_config = ConfigDict(extra="forbid")
    project_id: str
    slug: str
    prd_id: str


@router.post("/unlink")
def unlink_spec(body: UnlinkIn, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """Unlink one PRD's live drafts of one system spec (GRPH-3293): they are ideas again,
    with text, number and history unchanged. Another PRD's drafts and every locked version
    stay as they are. Same write permission as saving an idea. Extra fields are refused
    (422): a `body` sent with unlink is the same combination the MCP tool refuses
    (GRPH-3299)."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(docs_svc.unlink_spec, db, project_id=body.project_id, slug=body.slug,
                 prd_id=body.prd_id)


class AcceptIn(BaseModel):
    project_id: str
    slug: str
    commit: str


@router.post("/accept")
def accept_spec(body: AcceptIn, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """Accept a system-spec idea as built as the signed-in person (GRPH-3269): the next
    major version, locked and live at once, with the person and the commit the spec was
    written against recorded. An agent cannot accept: the MCP form (`put_document` with
    `accept=true`) refuses a call with no person named, and the person named must be a
    real member with write on the project. Same write permission as saving an idea."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(docs_svc.accept_spec, db, project_id=body.project_id, slug=body.slug,
                 accepted_by=f"user:{user.id}", at_commit=body.commit,
                 actor=f"user:{user.id}")


@router.post("/review")
def review_spec(body: AcceptIn, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """Record "still correct at this commit" on the live version as the signed-in person
    (GRPH-3459). No new version, text untouched; clears `changed` and `overdue`. Same
    person-only rule as accepting."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(evidence_svc.review_spec, db, project_id=body.project_id, slug=body.slug,
                 reviewed_by=f"user:{user.id}", at_commit=body.commit, actor=f"user:{user.id}")


def _require_access(db: Session, who: User | ApiKey, project_id: str, write: bool) -> None:
    """A person, or the project's API key: the CLI that has the repository is a key."""
    if isinstance(who, ApiKey):
        ids = authz.key_writable_ids(db, who) if write else authz.key_readable_ids(db, who)
        if project_id not in ids:
            raise HTTPException(404, "project not found")
        return
    (authz.require_writable if write else authz.require_readable)(db, who.id, project_id)


@router.get("/evidence")
def spec_evidence(project_id: str, db: Session = Depends(get_db),
                  who: User | ApiKey = Depends(get_user_or_agent_key)):
    """Who wrote each live system spec, who approved it, and against which commit
    (GRPH-3457). One row per live spec with its `status`: `unreadable`, `unknown`,
    `by_author`, `commit_unverified` or `verified`. Reports only; nothing is refused."""
    _require_access(db, who, project_id, write=False)
    return {"specs": evidence_svc.live_specs(db, project_id)}


@router.get("/design-summary")
def spec_design_summary(project_id: str, db: Session = Depends(get_db),
                        who: User | ApiKey = Depends(get_user_or_agent_key)):
    """The counts the console is sent (GRPH-3463) and each live spec's things to do
    (GRPH-3464). Reports only; reading writes nothing."""
    _require_access(db, who, project_id, write=False)
    return evidence_svc.design_summary(db, project_id)


@router.get("/{slug}/evidence")
def spec_design_evidence(slug: str, project_id: str, db: Session = Depends(get_db),
                         who: User | ApiKey = Depends(get_user_or_agent_key)):
    """The Evidence tab of a live spec (GRPH-3464): approval, currency, match, labels and
    rules with every gap by name, and the list of things to do. 404 without a live spec."""
    _require_access(db, who, project_id, write=False)
    got = evidence_svc.design_evidence(db, project_id, slug)
    if got is None:
        raise HTTPException(404, "no live spec with that slug")
    return got


@router.get("/match")
def spec_match(project_id: str, db: Session = Depends(get_db),
               who: User | ApiKey = Depends(get_user_or_agent_key)):
    """Does the live design agree with the Stack map (GRPH-3460)? `status` is `measured`,
    `no_map`, `map_stale` or `incomplete`; only `measured` carries counts. Reports only."""
    _require_access(db, who, project_id, write=False)
    return evidence_svc.match(db, project_id)


@router.get("/causes")
def spec_causes(project_id: str, db: Session = Depends(get_db),
                who: User | ApiKey = Depends(get_user_or_agent_key)):
    """The trail behind each gap the live specs have with the Stack map (GRPH-3732): the
    ticket that added the part, its PRD section at the version built from, and the
    instructions its agent received. `counts.with_missing_step` is how many trails name a
    step the ledger could not prove. Calls no model and no network; reading writes nothing."""
    _require_access(db, who, project_id, write=False)
    got = causes_svc.summary(db, project_id)
    return got | {"undecided": causes_svc.undecided(db, project_id, got)}


class CauseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str
    kind: str
    key: str


class CauseDecisionIn(CauseIn):
    decision: str


class CauseFileIn(CauseIn):
    local: bool = False


class CauseReportIn(CauseIn):
    title: str
    detail: str = ""


# Confirming, rejecting, filing and reporting a cause are acts of a signed-in person
# (GRPH-3736, GRPH-P176 D2): `get_current_user` refuses every access key, so an agent gets a
# 401 however the request is made, not only a hidden button.
@router.post("/causes/decide")
def decide_cause(body: CauseDecisionIn, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Confirm a possible cause, or say "That's not the cause" (reject hides the tag until
    the trail changes). Needs write on the project."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(causes_svc.decide_cause, db, body.project_id, body.kind, body.key,
                 body.decision, f"user:{user.id}")


@router.post("/causes/file")
def file_cause(body: CauseFileIn, db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    """File a confirmed prompt issue on the maintenance line with its trail, or get the report
    to Graphban offered for the person to read first."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(causes_svc.file_prompt_issue, db, body.project_id, body.kind, body.key,
                 f"user:{user.id}", local=body.local)


@router.post("/causes/file-prd")
def file_prd_gap(body: CauseIn, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """File a confirmed PRD gap: a ticket on the PRD section, or, when the PRD is closed, a
    fix on the maintenance line that names it."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(causes_svc.file_prd_gap, db, body.project_id, body.kind, body.key,
                 f"user:{user.id}")


@router.post("/causes/report")
def report_cause(body: CauseReportIn, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Send the report to Graphban with the exact text the person read."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(causes_svc.send_report, db, body.project_id, body.kind, body.key,
                 f"user:{user.id}", title=body.title, detail=body.detail)


@router.get("/labels")
def spec_labels(project_id: str, db: Session = Depends(get_db),
                who: User | ApiKey = Depends(get_user_or_agent_key)):
    """Boundary crossings and stores on the live architecture diagrams, and how many carry
    security labels (GRPH-3461). Reports only."""
    _require_access(db, who, project_id, write=False)
    return evidence_svc.labels(db, project_id)


@router.get("/stack-ids")
def spec_stack_ids(project_id: str, db: Session = Depends(get_db),
                   who: User | ApiKey = Depends(get_user_or_agent_key)):
    """The Stack ids a box can be linked to with `%% stack <box>: <id>`."""
    _require_access(db, who, project_id, write=False)
    return {"ids": evidence_svc.stack_ids(db, project_id)}


class CommitCheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str
    slug: str
    spec_version: str
    commit: str
    # verified | not_found | not_on_default — what the CLI found in the repository.
    result: str
    reason: str = ""


@router.post("/commit-check")
def commit_check(body: CommitCheckIn, db: Session = Depends(get_db),
                 who: User | ApiKey = Depends(get_user_or_agent_key)):
    """Record the CLI's check of a version's accepted commit against the repository."""
    _require_access(db, who, body.project_id, write=True)
    return _call(evidence_svc.record_commit_check, db, project_id=body.project_id,
                 slug=body.slug, spec_version=body.spec_version, commit=body.commit,
                 result=body.result, reason=body.reason)


class PreambleIn(BaseModel):
    project_id: str
    body: str
    cites_prd_id: str


@router.put("/preamble")
def put_preamble(body: PreambleIn, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, body.project_id)
    # A signed-in person is stamped `user:<id>`, the repo's provenance for a person. Not
    # `key:` — that names an API-key credential, and `key:<name>` resolves by key name.
    _call(design_svc.put_preamble, db, body.project_id, body.body, body.cites_prd_id,
          created_by=f"user:{user.id}")
    return specs_svc.preamble_view(db, body.project_id)


@router.get("/design-sets/{set_id}")
def get_design_set(set_id: str, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    pid = _set_project(db, user, set_id, write=False)
    return _call(specs_svc.design_set_view, db, pid, set_id)


@router.post("/design-sets/{set_id}/accept-constraints")
def accept_constraints(set_id: str, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """The person in this session accepts the constraints as written."""
    pid = _set_project(db, user, set_id, write=True)
    _call(design_svc.accept_set_constraints, db, pid, set_id, f"user:{user.id}", _person(user))
    return specs_svc.design_set_view(db, pid, set_id)


class CompileIn(BaseModel):
    screen: str | None = None


@router.post("/design-sets/{set_id}/compile")
def compile_prompts(set_id: str, body: CompileIn, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    pid = _set_project(db, user, set_id, write=True)
    _call(design_svc.compile_prompts, db, pid, set_id, screen=body.screen,
          actor=f"user:{user.id}")
    return specs_svc.design_set_view(db, pid, set_id)


class ReviewIn(BaseModel):
    project_id: str
    commit: str
    sound: list[str] = []
    not_checked: list[str] = []
    findings: list[dict] = []
    model: str = ""
    independent: bool = False
    not_true: list = []
    decisions: list[str] = []


class FindingStateIn(BaseModel):
    project_id: str
    state: str
    item_id: str = ""
    reason: str = ""
    until: datetime | None = None


@router.post("/{slug}/security-review/findings/{finding_id}/state")
def set_security_finding_state(slug: str, finding_id: str, body: FindingStateIn,
                               db: Session = Depends(get_db),
                               user: User = Depends(get_current_user)):
    """End a finding: fixed, spec corrected, or risk accepted (owner or admin only)."""
    authz.require_writable(db, user.id, body.project_id)
    try:
        return _call(reviews_svc.set_finding_state, db, project_id=body.project_id, slug=slug,
                     finding_id=finding_id, state=body.state, actor=f"user:{user.id}",
                     role=authz.project_role(db, user.id, body.project_id),
                     item_id=body.item_id, reason=body.reason, until=body.until)
    except reviews_svc.NotPermitted as e:
        raise HTTPException(403, str(e)) from e


@router.get("/reviews/waiting")
def reviews_waiting(project_id: str, db: Session = Depends(get_db),
                    who: User | ApiKey = Depends(get_user_or_agent_key)):
    """The specs waiting for a security review (GRPH-3468): required, and not reviewed on
    their newest version. Read by `gban fleet until --on spec-review`."""
    _require_access(db, who, project_id, write=False)
    return _call(reviews_svc.waiting, db, project_id=project_id)


@router.get("/reviews/checks")
def reviews_checks(project_id: str, path: list[str] = Query(default=[]), prd_id: str | None = None,
                   db: Session = Depends(get_db),
                   who: User | ApiKey = Depends(get_user_or_agent_key)):
    """The reviewed live specs a change must be checked against (GRPH-3473): it touches
    code a spec cites (`path`, repeated) or its `prd_id` changes the spec."""
    _require_access(db, who, project_id, write=False)
    return _call(checks_svc.checks_for_change, db, project_id=project_id, paths=path,
                 prd_id=prd_id)


class VerdictsIn(BaseModel):
    project_id: str
    verdicts: list[dict]
    slug: str | None = None
    commit: str | None = None
    spec_version: str = ""


@router.post("/reviews/verdicts")
def reviews_verdicts(body: VerdictsIn, db: Session = Depends(get_db),
                     who: User | ApiKey = Depends(get_user_or_agent_key)):
    """Validate and label the verdicts on the rules a change affects (GRPH-3474). Needs write access.
    With `slug` and `commit`, the judged verdicts are stored with hashes at that commit (GRPH-3475)."""
    _require_access(db, who, body.project_id, write=True)
    if body.slug and body.commit:
        who_id = f"user:{who.id}" if isinstance(who, User) else f"agent:{who.name or who.id}"
        return _call(checks_svc.store_change_verdicts, db, project_id=body.project_id,
                     slug=body.slug, commit=body.commit, verdicts=body.verdicts,
                     spec_version=body.spec_version, recorded_by=who_id)
    return _call(checks_svc.judge_verdicts, body.verdicts)


@router.get("/{slug}/security-review")
def get_security_review(slug: str, project_id: str, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """The spec's Security review section (GRPH-3470)."""
    authz.require_readable(db, user.id, project_id)
    # Details of a finding are shown only to people who can write (GRPH-3471).
    return _call(reviews_svc.security_review, db, project_id=project_id, slug=slug,
                 include_details=authz.can_write(db, user.id, project_id))


@router.get("/{slug}/security-review/findings/{finding_id}/details")
def get_finding_details(slug: str, finding_id: str, project_id: str,
                        db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """The details of one finding: refused to a person who can only read."""
    authz.require_writable(db, user.id, project_id)
    return _call(reviews_svc.finding_details, db, project_id=project_id, slug=slug,
                 finding_id=finding_id)


@router.post("/{slug}/security-review/findings/{finding_id}/file")
def file_security_finding(slug: str, finding_id: str, project_id: str,
                          db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    """File a finding that was not filed automatically (medium and low): one action."""
    authz.require_writable(db, user.id, project_id)
    return _call(reviews_svc.file_finding, db, project_id=project_id, slug=slug,
                 finding_id=finding_id)


@router.post("/{slug}/security-review")
def record_security_review(slug: str, body: ReviewIn, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    """Record a review. Refused without both a sound list and a not-checked list."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(reviews_svc.record_review, db, project_id=body.project_id, slug=slug,
                 commit=body.commit, sound=body.sound, not_checked=body.not_checked,
                 findings=body.findings, reviewer=f"user:{user.id}",
                 model=body.model, independent=body.independent, not_true=body.not_true,
                 decisions=body.decisions)


class ReviewSettingIn(BaseModel):
    project_id: str
    required: bool
    reason: str = ""


@router.get("/{slug}/security-review/setting")
def get_review_setting(slug: str, project_id: str, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """The spec's `security review` setting: required or not, what matched, and who turned
    it off and why (GRPH-3465)."""
    authz.require_readable(db, user.id, project_id)
    return _call(reviews_svc.review_setting, db, project_id=project_id, slug=slug)


@router.put("/{slug}/security-review/setting")
def put_review_setting(slug: str, body: ReviewSettingIn, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """A person sets required or not. Off without a reason is refused."""
    authz.require_writable(db, user.id, body.project_id)
    return _call(reviews_svc.set_review_required, db, project_id=body.project_id, slug=slug,
                 required=body.required, reason=body.reason, actor=f"user:{user.id}")


class LevelIn(BaseModel):
    project_id: str
    level: str


@router.get("/reviews/level")
def get_review_level(project_id: str, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """The project's security review level (off, advise, enforce) and the counts of a
    person's marks on findings (GRPH-3476)."""
    authz.require_readable(db, user.id, project_id)
    return _call(reviews_svc.level_view, db, project_id)


@router.get("/reviews/enforce-holds")
def get_enforce_holds(project_id: str, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """What setting the project to enforce would hold now, for every live spec
    (GRPH-3795). Same code as `approval_holds` and `signoff_holds`, level taken as
    enforce. Each line names the spec."""
    authz.require_readable(db, user.id, project_id)
    return _call(reviews_svc.enforce_would_hold, db, project_id)


@router.put("/reviews/level")
def put_review_level(body: LevelIn, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, body.project_id)
    try:
        return _call(reviews_svc.set_review_level, db, project_id=body.project_id,
                     level=body.level, actor=f"user:{user.id}",
                     role=authz.project_role(db, user.id, body.project_id))
    except reviews_svc.NotPermitted as e:
        raise Refused(403, str(e), rule_id="spec_review.person_only") from e


class RatingIn(BaseModel):
    project_id: str
    rating: str


@router.post("/{slug}/security-review/findings/{finding_id}/rating")
def rate_security_finding(slug: str, finding_id: str, body: RatingIn,
                          db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    """Mark a finding right, wrong or not useful (GRPH-3476)."""
    authz.require_writable(db, user.id, body.project_id)
    try:
        return _call(reviews_svc.rate_finding, db, project_id=body.project_id, slug=slug,
                     finding_id=finding_id, rating=body.rating, actor=f"user:{user.id}")
    except reviews_svc.NotPermitted as e:
        raise Refused(403, str(e), rule_id="spec_review.person_only") from e


class VerdictRiskIn(BaseModel):
    project_id: str
    rule: str
    reason: str = ""
    until: datetime | None = None


@router.post("/{slug}/security-review/verdicts/accept")
def accept_verdict_risk(slug: str, body: VerdictRiskIn, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """The owner or an admin accepts the risk of a rule that differs (GRPH-3476)."""
    authz.require_writable(db, user.id, body.project_id)
    try:
        return _call(reviews_svc.accept_verdict_risk, db, project_id=body.project_id,
                     slug=slug, rule=body.rule, reason=body.reason, until=body.until,
                     actor=f"user:{user.id}",
                     role=authz.project_role(db, user.id, body.project_id))
    except reviews_svc.NotPermitted as e:
        raise Refused(403, str(e), rule_id="spec_review.person_only") from e
