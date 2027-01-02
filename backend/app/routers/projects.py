import re
from datetime import datetime, timezone

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, undefer

from app import tagging
from app.config import settings
from app.db import get_db
from app.errors import NotFound, Refused, Validation
from app.models import ApiKey, Membership, Project, ProjectLink, User
from app.schemas import (
    AreasWrite, GitopsPatch, GitopsView, MemberOut, MemoryWriteModeWrite, ProjectArchiveIn, ProjectCreate, PublishToOrgWrite, ProjectOut, ProjectRetagIn, ReviewKeyRuleWrite, WatcherOptInOnApprovalWrite,
    ProjectSummaryOut, ProjectUpdate, UserOut,
)
from app.security import authz
from app.security.apikey import is_api_key
from app.security.deps import get_agent_key, get_current_user
from app.services import areas as areas_svc
from app.services import audit_export as audit_export_svc
from app.services import code_sync
from app.services import contract_signing as contract_signing_svc
from app.services import contributions as contributions_svc
from app.services import events as events_svc
from app.services import gitops
from app.services import handles
from app.services import memory as memory_svc
from app.services import platform as platform_svc
from app.services import project_links as project_links_svc
from app.services import projects as projects_svc
from app.services import quotas
from app.services import rulings as rulings_svc
from app.services import setup as setup_svc
from app.services import triage as triage_svc

router = APIRouter(prefix="/projects", tags=["projects"])


@router.get("/tag-suggestion")
def tag_suggestion(name: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """A free tag derived from a project name, for prefilling the creation form.

    Derivation lives server-side on purpose: duplicating it in TypeScript would give the
    UI and the API two implementations to drift apart, and the one that matters is the
    one that actually assigns the tag.
    """
    return {"tag": projects_svc.unique_tag(db, name)}


@router.get("/tag-check")
def tag_check(tag: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Validity + availability for a tag the user typed, for live form feedback."""
    available, reason = projects_svc.tag_available(db, tag)
    return {"tag": tagging.normalize(tag), "available": available, "reason": reason}


def _resolve_org_id(db: Session, user: User, requested: str | None) -> str | None:
    """Pick the org a new project belongs to (hosted mode only, AL-74b).

    Self-host: always None — projects have no org. Hosted: the project MUST land in an
    org the creator belongs to, otherwise the AL-74 authz gate would make it instantly
    unreachable (org_id NULL ∉ the caller's orgs) and lock the creator out. A single-org
    user needs no choice; anyone in multiple orgs must name one."""
    if not settings.hosted_mode:
        return None
    orgs = authz.org_ids_for_user(db, user.id)
    if requested is not None:
        authz.require_org_member(db, user.id, requested)  # 404 if not a member
        return requested
    if len(orgs) == 1:
        return orgs[0]
    if not orgs:
        raise HTTPException(403, "create or join an organization before creating a project")
    raise HTTPException(422, "org_id is required: you belong to more than one organization")


@router.get("", response_model=list[ProjectOut])
def list_projects(include_archived: bool = False, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """Every project this user can read. An archived one (GRPH-1955) is left out unless
    `include_archived`; it is still readable by id, and its row carries `archived_at`."""
    readable = set(authz.readable_project_ids(db, user.id))
    rows = db.scalars(select(Project).options(undefer(Project.is_benchmark))
                      .order_by(Project.name)).all()
    return [p for p in rows if p.id in readable
            and (include_archived or p.archived_at is None)]


@router.get("/summaries", response_model=list[ProjectSummaryOut])
def project_summaries(include_archived: bool = False, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """The project switcher's rows — counts, branch, presence and last activity for every
    project this user can read, in one request of fixed cost (GRPH-1131). Archived projects
    are left out unless `include_archived` (GRPH-1955)."""
    return projects_svc.project_summaries(db, authz.readable_project_ids(db, user.id),
                                          include_archived=include_archived)


@router.post("", response_model=ProjectOut, status_code=201)
def create_project(
    body: ProjectCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    org_id = _resolve_org_id(db, user, body.org_id)
    quotas.enforce_project_quota(db, org_id)  # hosted plan cap (no-op self-host)
    try:
        project = projects_svc.create_project(
            db, name=body.name, owner_user_id=user.id, tag=body.tag,
            accent=body.accent, description=body.description, org_id=org_id,
            accent2=body.accent2, pattern=body.pattern,
        )
    except ValueError as e:
        raise HTTPException(422, str(e))
    events_svc.record_user(db, user, action="create_project", target_type="project",
                           target_id=project.id, project_id=project.id, meta={"name": project.name})
    return project


class ProjectLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to_project_id: str
    # GRPH-3667: what each side's agents may do in the other project, and whether
    # the two sides agree a contract. Left out gives all eight, and yes.
    forward_actions: list[str] | None = None
    back_actions: list[str] | None = None
    agree_contract: bool | None = None


class ProjectLinkChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    forward_actions: list[str] | None = None
    back_actions: list[str] | None = None
    agree_contract: bool | None = None


class LinkAcceptIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    forward_actions: list[str] | None = None
    back_actions: list[str] | None = None


@router.post("/{project_id}/links")
def create_project_link(
    project_id: str,
    body: ProjectLinkIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """One-way link from this project to another on this deployment (GRPH-2575).

    Writable on the source first, so a stranger is 404 before the target is looked
    up. The caller must also have write membership on the target (GRPH-2576); that
    refusal names the membership. A repeat of a live direction returns the existing
    row and writes no second audit.
    """
    authz.require_writable(db, user.id, project_id)
    try:
        to_id = project_links_svc.assert_ends(db, project_id, body.to_project_id)
        authz.require_write_membership(db, user.id, to_id)
        link, created = project_links_svc.create(
            db, from_project_id=project_id, to_project_id=to_id,
            user_id=user.id, forward_actions=body.forward_actions,
            back_actions=body.back_actions, agree_contract=body.agree_contract,
        )
    except NotFound as e:
        raise HTTPException(404, str(e)) from e
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    payload = project_links_svc.as_dict(link)
    if created:
        events_svc.record_project_link(
            db, link, surface="rest", user=user,
            action=("request_project_link" if link.consent == "requested"
                    else "create_project_link"),
            project_ids=(link.from_project_id, link.to_project_id),
        )
    return JSONResponse(payload, status_code=201 if created else 200)


@router.patch("/{project_id}/links/{link_id}")
def change_project_link_request(
    project_id: str,
    link_id: str,
    body: ProjectLinkChangeIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The asker changes a request's action lists or contract choice until it is
    answered (GRPH-3667). Withdrawing it is the DELETE on this route."""
    authz.require_writable(db, user.id, project_id)
    link = db.get(ProjectLink, link_id)
    if link is None or link.from_project_id != project_id:
        raise HTTPException(404, "link not found")
    try:
        project_links_svc.change_request(
            db, link, user_id=user.id, forward_actions=body.forward_actions,
            back_actions=body.back_actions, agree_contract=body.agree_contract)
    except PermissionError as e:
        raise Refused(403, str(e), rule_id="project_links.actions_owner_only") from e
    except ValueError as e:
        raise Refused(409, str(e), rule_id="project_links.actions_link_gone") from e
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    return project_links_svc.as_dict(link)


@router.get("/{project_id}/link-targets")
def list_link_targets(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Projects this person can pick to link to, each saying they own it, its
    owner will be asked, or why it cannot be picked (GRPH-3667)."""
    authz.require_readable(db, user.id, project_id)
    return {"results": project_links_svc.link_targets(db, project_id, user.id)}


@router.delete("/{project_id}/links/{link_id}")
def remove_project_link(
    project_id: str,
    link_id: str,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Remove a link this project is an end of (GRPH-2576).

    A person on either project may remove it, including a read-only member.
    A stranger is 404, and so is a link that does not touch this project.
    A repeat is 200 and writes no second audit. Items already in the target
    stay there; this does not move them.
    """
    authz.require_readable(db, user.id, project_id)
    link = db.get(ProjectLink, link_id)
    if link is None or project_id not in (link.from_project_id, link.to_project_id):
        raise HTTPException(404, "link not found")
    try:
        link, removed = project_links_svc.remove(
            db, from_project_id=link.from_project_id, to_project_id=link.to_project_id,
            user_id=user.id, defer=background.add_task,
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    payload = project_links_svc.as_dict(link)
    if removed:
        events_svc.record_project_link(
            db, link, surface="rest", user=user, action="remove_project_link",
            project_ids=(link.from_project_id, link.to_project_id),
        )
    # One link for both directions: removing it removes the other row too (GRPH-3667).
    other = project_links_svc.find(db, link.to_project_id, link.from_project_id)
    if other is not None:
        try:
            other, other_removed = project_links_svc.remove(
                db, from_project_id=other.from_project_id, to_project_id=other.to_project_id,
                user_id=user.id, defer=background.add_task)
        except Validation as e:
            raise HTTPException(422, str(e)) from e
        if other_removed:
            events_svc.record_project_link(
                db, other, surface="rest", user=user, action="remove_project_link",
                project_ids=(other.from_project_id, other.to_project_id),
            )
    return JSONResponse(payload, status_code=200)


@router.get("/{project_id}/links")
def list_project_links(
    project_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Links this project is an end of. `direction` is `out` or `in`. Not transitive.

    An empty `results` means this project has no links. A project the caller cannot
    read is 404, the same answer as a project that is not there.
    """
    authz.require_readable(db, user.id, project_id)
    if db.get(Project, project_id) is None:
        raise HTTPException(404, "project not found")
    rows = project_links_svc.list_merged(db, project_id, user_id=user.id)
    # Only a signed-in owner of a project that has yet to agree answers (GRPH-3496, GRPH-3740).
    owner = authz.project_role(db, user.id, project_id) == "owner"
    for row in rows:
        row["can_answer"] = bool(
            owner and row["removed_at"] is None
            and (project_id in row["waiting_for_project_ids"]
                 or (row["direction"] == "in" and row["made_before_owners_asked"])))
    return {"results": rows}


@router.patch("/{project_id}", response_model=ProjectOut)
def update_project(
    project_id: str,
    body: ProjectUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    authz.require_writable(db, user.id, project_id)
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    changed = body.model_dump(exclude_unset=True)
    fill = {k: changed.pop(k) for k in ("accent", "accent2", "pattern") if k in changed}
    if fill:
        # Through the service so accent2 == accent is stored as null, on this path
        # and on create. A setattr of the raw body would keep a second colour that
        # matches the first and quietly render solid.
        try:
            projects_svc.apply_tile_fill(project, fill)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    mode_reason = changed.pop("memory_write_mode_reason", None)
    if changed.get("memory_write_mode") is not None:
        # Through the service so the change lands in the rule's history (GRPH-1497).
        try:
            memory_svc.set_write_mode(db, project, changed["memory_write_mode"], actor=user,
                                      reason=mode_reason, require_reason=False)
        except Validation as e:
            raise HTTPException(422, str(e)) from e
    if "release_ref" in changed:
        # Null clears, so it cannot ride the skip-None loop below. Not gated on the box
        # being linked: that refusal belongs to the gitops PATCH, not to this field.
        try:
            projects_svc.set_release_ref(db, project, changed.pop("release_ref"))
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        changed["release_ref"] = project.release_ref
    if "repos" in changed or "repo_url" in changed:
        # Through the service, which keeps `repo_url == repos[0]` (GRPH-2689). The whole list
        # wins over the one string when a client sends both; null `repos` is "no change".
        try:
            if changed.get("repos") is not None:
                projects_svc.set_repos(project, changed["repos"])
            elif "repo_url" in changed:
                projects_svc.set_repo_url(project, changed["repo_url"])
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    for k, v in changed.items():
        if v is not None and k not in ("release_ref", "repo_url", "repos"):
            setattr(project, k, v)
    db.commit()
    db.refresh(project)
    events_svc.record_user(db, user, action="update_project", target_type="project",
                           target_id=project_id, project_id=project_id,
                           meta={"fields": sorted(set(changed) | set(fill))})
    return project


@router.put("/{project_id}/memory-write-mode", response_model=ProjectOut)
def set_memory_write_mode(
    project_id: str,
    body: MemoryWriteModeWrite,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The Rules page's change of `memory.write_mode`: a person, with a reason."""
    authz.require_writable(db, user.id, project_id)
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    try:
        memory_svc.set_write_mode(db, project, body.mode, actor=user, reason=body.reason)
    except Validation as e:
        raise HTTPException(422, str(e) + (f" — {e.hint}" if e.hint else "")) from e
    db.refresh(project)
    return project


@router.put("/{project_id}/publish-to-org", response_model=ProjectOut)
def set_publish_to_org(
    project_id: str,
    body: PublishToOrgWrite,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Turn what a linked box publishes to the org on or off (GRPH-1674). Owner or admin."""
    authz.require_writable(db, user.id, project_id)
    if authz.project_role(db, user.id, project_id) not in ("owner", "admin"):
        raise Refused(403, "changing publish to org requires the project owner or an admin",
                      rule_id="sync.publish_to_org_needs_admin")
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    flags = body.model_dump(exclude_none=True)
    projects_svc.set_publish_to_org(db, project, flags, actor=user)
    db.refresh(project)
    return project


@router.put("/{project_id}/watcher-opt-in-on-approval", response_model=ProjectOut)
def set_watcher_opt_in_on_approval(
    project_id: str,
    body: WatcherOptInOnApprovalWrite,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """"New approvals start opted in to the standing watcher" (GRPH-2406), the project's own
    override of the org default (GRPH-2726): `on` true/false, or null to inherit. A person's
    act: `get_current_user` resolves a person's session only, so an agent credential cannot
    reach this. Owner or admin; anyone else gets 403. Changes no PRD that already exists."""
    authz.require_writable(db, user.id, project_id)
    if authz.project_role(db, user.id, project_id) not in ("owner", "admin"):
        raise Refused(403, "changing the watcher opt-in on approval requires the project owner "
                           "or an admin", rule_id="project.watcher_opt_in_on_approval_needs_admin")
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    projects_svc.set_watcher_opt_in_on_approval(db, project, body.on, actor=user)
    db.refresh(project)
    return project


@router.get("/{project_id}/review-key")
def get_review_key(project_id: str, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """The review-key level and the last 14 days' counts (GRPH-3504)."""
    authz.require_readable(db, user.id, project_id)
    from app.services import fleet as fleet_svc

    return {"level": fleet_svc.review_key_rule(db, project_id),
            **fleet_svc.review_key_counts(db, project_id)}


@router.put("/{project_id}/review-key")
def set_review_key(project_id: str, body: ReviewKeyRuleWrite, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """Switch the review-key level. A person's act (an agent credential cannot reach it),
    owner or admin only."""
    authz.require_writable(db, user.id, project_id)
    if authz.project_role(db, user.id, project_id) not in ("owner", "admin"):
        raise Refused(403, "changing the review-key rule requires the project owner or an admin",
                      rule_id="project.review_key_rule_needs_admin")
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    projects_svc.set_review_key_rule(db, project, body.level, actor=user)
    from app.services import fleet as fleet_svc

    return {"level": fleet_svc.review_key_rule(db, project_id),
            **fleet_svc.review_key_counts(db, project_id)}


#: GRPH-3110. Turning the arbiter on or off is a signed-in owner's or admin's act.
ARBITER_PERSON_RULE = "project.arbiter_person_only"


class ArbiterWrite(BaseModel):
    #: Either or both; a field left out is left as it is.
    on: bool | None = None
    #: GRPH-3424: `follow`, `on` or `off`. An `on` sent alone stores On or Off.
    mode: Literal["follow", "on", "off"] | None = None
    #: GRPH-3200: "Look up industry standards" — may the default arbiter child web-search.
    standards: bool | None = None


class ArbiterTryIn(BaseModel):
    wait: str
    model: str = ""
    #: GRPH-3347: the harness (adapter/CLI) the watcher launched the child on. Absent (an older
    #: watcher): not recorded, never guessed.
    harness: str = ""
    ended: str
    detail: str = ""
    #: The version of the question the child ran on, from `wanted` (bounce of GRPH-3110).
    #: Absent (an older watcher): the version the question has when the try is recorded.
    question_version: str = ""
    #: GRPH-3347: the launched child's agent id, when known. With neither agent nor seat,
    #: only a sole registered arbiter on this question can be identified.
    agent_id: str = ""
    #: The id of the seat the watcher minted for this one child (GRPH-3351), never its code. A
    #: start stores it so that only that child's agent turns the status to writing. An ending
    #: uses it to match the ruling's author before filling a missing model or harness.
    seat: str = ""


def _bearer(authorization: str | None) -> str:
    return authorization.split(" ", 1)[1] if authorization and \
        authorization.lower().startswith("bearer ") else ""


def _arbiter_person(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    """A signed-in person; an API key is refused by name, before any project is looked up."""
    bearer = _bearer(authorization)
    if x_api_key or (bearer and is_api_key(bearer)):
        raise Refused(403, "turning the arbiter on or off is a person's act: an API key cannot "
                      "do it", rule_id=ARBITER_PERSON_RULE,
                      hint="a project owner or admin does it from the project's Triage page")
    return get_current_user(request=request, authorization=authorization, db=db)


def _arbiter_reader(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """A person's session (the Triage page) or an agent key (the `ruling-wanted` watcher).
    An arbiter key is refused here by `get_agent_key`: it reaches `/api/mcp` only."""
    bearer = _bearer(authorization)
    if bearer and not is_api_key(bearer) and not x_api_key:
        return get_current_user(request=request, authorization=authorization, db=db)
    return get_agent_key(request=request, authorization=authorization, x_api_key=x_api_key,
                         db=db)


def _arbiter_project(db: Session, project_id: str) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    return project


@router.get("/{project_id}/arbiter")
def get_arbiter(project_id: str, db: Session = Depends(get_db), who=Depends(_arbiter_reader)):
    """The arbiter switch (GRPH-3110) and, while on, the questions an arbiter may be started
    for now (`rulings.wanted`). `can_change` is true only for a signed-in owner or admin."""
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
        can_change = authz.project_role(db, who.id, project_id) in ("owner", "admin")
    else:
        if project_id not in authz.key_readable_ids(db, who):
            raise HTTPException(404, "project not found")
        can_change = False
    return rulings_svc.arbiter_state(db, _arbiter_project(db, project_id), can_change=can_change)


@router.get("/{project_id}/rulings/summary")
def get_rulings_summary(project_id: str, db: Session = Depends(get_db),
                        who=Depends(_arbiter_reader)):
    """The agreement numbers (GRPH-3112): per question kind, what was done with the arbiter's
    recommendations. Counts only. A person needs read access; an API key only for a project it
    can read (404 otherwise)."""
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
    elif project_id not in authz.key_readable_ids(db, who):
        raise HTTPException(404, "project not found")
    _arbiter_project(db, project_id)
    return rulings_svc.summary(db, project_id)


@router.put("/{project_id}/arbiter")
def set_arbiter(project_id: str, body: ArbiterWrite, db: Session = Depends(get_db),
                user: User = Depends(_arbiter_person)):
    """Turn the arbiter on or off (GRPH-3110), and its "Look up industry standards" switch
    (`standards`, GRPH-3200). Owner or admin of the project; an API key and any other member
    are refused (`project.arbiter_person_only`). Both are off by default."""
    authz.require_writable(db, user.id, project_id)
    if authz.project_role(db, user.id, project_id) not in ("owner", "admin"):
        raise Refused(403, "turning the arbiter on or off requires the project owner or an admin",
                      rule_id=ARBITER_PERSON_RULE)
    project = _arbiter_project(db, project_id)
    if body.on is None and body.mode is None and body.standards is None:
        raise HTTPException(422, "send `mode`, `on`, `standards` or any of them")
    was, was_standards = project.arbiter_mode, bool(project.arbiter_standards)
    new_mode = body.mode or (None if body.on is None else ("on" if body.on else "off"))
    if new_mode is not None:
        project.arbiter_mode = new_mode
    if body.standards is not None:
        project.arbiter_standards = bool(body.standards)
    db.commit()
    if new_mode is not None and was != new_mode:
        events_svc.record_user(db, user, action="set_arbiter", target_type="project",
                               target_id=project_id, project_id=project_id,
                               meta={"from": was, "to": new_mode})
    if body.standards is not None and was_standards != bool(body.standards):
        events_svc.record_user(db, user, action="set_arbiter_standards", target_type="project",
                               target_id=project_id, project_id=project_id,
                               meta={"from": was_standards, "to": bool(body.standards)})
    return rulings_svc.arbiter_state(db, project, can_change=True)


@router.post("/{project_id}/arbiter/tries", status_code=201)
def record_arbiter_try(project_id: str, body: ArbiterTryIn, db: Session = Depends(get_db),
                       key: ApiKey = Depends(get_agent_key)):
    """The `ruling-wanted` watcher records one arbiter child on its question (GRPH-3110): the
    model, how it ended, and — after the last try left nothing — why it is left to the person.
    With the watcher's own key; a project this key cannot write answers 404."""
    if project_id not in authz.key_writable_ids(db, key):
        raise HTTPException(404, "project not found")
    try:
        return rulings_svc.record_try(db, project_id, body.wait, model=body.model,
                                      harness=body.harness, ended=body.ended, detail=body.detail,
                                      question_version=body.question_version,
                                      agent_id=body.agent_id, seat=body.seat)
    except rulings_svc.ArbiterTryRefused as e:
        raise HTTPException(422, str(e)) from e


@router.post("/{project_id}/retag", response_model=ProjectOut)
def retag(
    project_id: str,
    body: ProjectRetagIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Change a project's tag. Same gate as any other project setting — no new tier."""
    authz.require_writable(db, user.id, project_id)
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    was = project.tag
    try:
        project = projects_svc.retag_project(db, project_id, body.tag)
    except ValueError as e:
        raise HTTPException(422, str(e))
    events_svc.record_user(db, user, action="retag_project", target_type="project",
                           target_id=project_id, project_id=project_id,
                           meta={"from": was, "to": project.tag})
    return project


def get_person(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    """A signed-in person, and an agent key told so by name (GRPH-1955).

    `get_current_user` alone answers an agent key with a 401 "invalid token", which reads as
    a broken credential rather than a boundary. Archive is a person's act, so a key presented
    either way is refused with a 403 naming the rule, before any project is looked up."""
    bearer = authorization.split(" ", 1)[1] if authorization and \
        authorization.lower().startswith("bearer ") else ""
    if x_api_key or (bearer and is_api_key(bearer)):
        raise Refused(403, "archiving, unarchiving or deleting a project is a person's act: an agent "
                      "API key cannot do it", rule_id="project.archive_person_only",
                      hint="a project owner or admin does it from Settings")
    return get_current_user(request=request, authorization=authorization, db=db)


def _require_archive_admin(db: Session, user: User, project_id: str) -> Project:
    authz.require_writable(db, user.id, project_id)  # 404 for another tenant's project
    if authz.project_role(db, user.id, project_id) not in ("owner", "admin"):
        raise Refused(403, "archiving or unarchiving a project requires its owner or an admin",
                      rule_id="project.archive_needs_admin")
    return _load_project(db, project_id)


def _require_delete_admin(db: Session, user: User, project_id: str) -> Project:
    """Permanent delete is an admin's act (GRPH-2500): the project's owner who is not one is
    refused and pointed at archive, which keeps the id and tag the project's own."""
    authz.require_writable(db, user.id, project_id)  # 404 for another tenant's project
    if authz.project_role(db, user.id, project_id) not in ("owner", "admin"):
        raise Refused(403, "deleting a project requires its owner or an admin",
                      rule_id="project.delete_needs_admin")
    project = _load_project(db, project_id)
    # A seat on the project is not enough: the deployment's (or org's) admin, too.
    if not projects_svc.may_delete_permanently(db, user, project):
        raise Refused(403, "permanently deleting a project is an admin's act: it wipes the data "
                      "and lets its id and tag be issued again. Archive the project instead — "
                      "it is reversible and the tag stays its own",
                      rule_id="project.delete_needs_admin",
                      hint=f"POST /api/projects/{project_id}/archive, or Settings → Archive")
    return project


@router.post("/{project_id}/archive", response_model=ProjectOut)
def archive_project(project_id: str, body: ProjectArchiveIn, db: Session = Depends(get_db),
                    user: User = Depends(get_person)):
    """Put a project away (GRPH-1955): out of the default lists, refusing work writes, its
    custom and adopted rules no longer holding. Reversible; its tag stays its own."""
    project = _require_archive_admin(db, user, project_id)
    was = project.archived_at is not None
    try:
        project = projects_svc.set_archived(db, project, archived=True, actor_user_id=user.id,
                                            reason=body.reason)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if not was:
        events_svc.record_user(db, user, action="archive_project", target_type="project",
                               target_id=project_id, project_id=project_id,
                               meta={"reason": project.archived_reason})
    return project


@router.post("/{project_id}/unarchive", response_model=ProjectOut)
def unarchive_project(project_id: str, db: Session = Depends(get_db),
                      user: User = Depends(get_person)):
    """Bring an archived project back (GRPH-1955). Same gate as archive."""
    project = _require_archive_admin(db, user, project_id)
    was = project.archived_at is not None
    project = projects_svc.set_archived(db, project, archived=False, actor_user_id=user.id)
    if was:
        events_svc.record_user(db, user, action="unarchive_project", target_type="project",
                               target_id=project_id, project_id=project_id, meta={})
    return project


@router.delete("/{project_id}")
def delete_project(project_id: str, db: Session = Depends(get_db),
                   user: User = Depends(get_person)):
    """Permanently delete a project and everything scoped to it (GRPH-2421): a person's act,
    for an admin only (GRPH-2500) — the project's owner who is not one archives instead. The
    data is wiped, not reversible unlike archive, and the project's id and tag can be issued
    again to a new project. The event is recorded on no project, since the project it is about
    is gone.

    `cloud_project_id` is null for a project that was never mapped to a linked console. When it
    is set, the console still holds its copy: the delete is local and does not reach it."""
    project = _require_delete_admin(db, user, project_id)
    info = projects_svc.delete_project(db, project)
    events_svc.record_user(db, user, action="delete_project", target_type="project",
                           target_id=info["id"], project_id=None, meta=info)
    return {"deleted": True, "id": info["id"], "tag": info["tag"],
            "cloud_project_id": info["cloud_project_id"]}


@router.get("/{project_id}/counts")
def project_counts(project_id: str, include: str | None = None,
                   db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """The badge numbers the app shell renders — a few integers instead of the four full
    collections it used to fetch on every route (GRPH-431). `triage_new` and
    `lessons_published` are the Project Home Jump-to populations (GRPH-1064); the rest of
    the sidebar's badges ride along as `projects.BADGE_FIELDS` (GRPH-1132).

    `projects.MEASURE_FIELDS` (GRPH-2143) are the measures more than one surface shows —
    `agents_online`, `triage_waiting`, `blocked`, `in_progress`, `memory_to_review`,
    `shards`, plus `code_nodes` — each defined here once, so Home, the sidebar and the page a
    number links to read the same integer. `triage_waiting` is null when a triage source
    failed: unread, not zero. `memory_to_review` is the Memory page's "Needs a decision"
    count and `shards` excludes rejected shards, as Usage's per-project figure does
    (GRPH-2209).

    `triage_waiting` costs the Triage page's blocker and collision reads, so it is returned
    only for `?include=triage_waiting`. Home and the sidebar's Triage badge ask (GRPH-2352);
    that part is held per project between changes, so the shell's per-route read stays
    bounded. An unknown name in `include` is a 422, not silently nothing."""
    authz.require_readable(db, user.id, project_id)
    wanted = frozenset(n.strip() for n in (include or "").split(",") if n.strip())
    unknown = wanted - projects_svc.ON_REQUEST_FIELDS
    if unknown:
        raise HTTPException(422, f"unknown include: {', '.join(sorted(unknown))}; "
                                 f"known: {', '.join(sorted(projects_svc.ON_REQUEST_FIELDS))}")
    return projects_svc.shell_counts(db, project_id, include=wanted)


class SetupConfirmIn(BaseModel):
    """The human decisions guided setup stores; unknown fields are refused.

    `model` clears an Offline choice that is in effect (GRPH-3320). With `use_default`,
    the project also returns to inheritance.
    """
    model_config = ConfigDict(extra="forbid")
    decision: Literal["workspace", "offline", "server", "model"]
    use_default: bool = False
    where: Literal["this_computer", "dedicated_server"] | None = None
    address: str = ""


@router.get("/{project_id}/setup")
def project_setup(project_id: str, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """The quick-start checklist (steps ⓪–⑥) plus the caller's UI progress. Ticks are server state.
    `established_at` (GRPH-2342) is set once, the first time the established thresholds hold."""
    authz.require_readable(db, user.id, project_id)
    return {**setup_svc.checklist(db, project_id, user.id), "onboarding": user.onboarding,
            "chat": platform_svc.chat_reading(db, project_id)}


@router.get("/{project_id}/waiting-on-you")
def project_waiting_on_you(project_id: str, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    """Home's "Waiting on you" entries the counts read does not carry (GRPH-2342):
    `review_unsigned`, `rule_proposals` and `stalled_drains` ({count, drains, watcher}). `count` and `drains` are
    null when the stuck watcher is not reporting — unknown, not zero."""
    authz.require_readable(db, user.id, project_id)
    return setup_svc.waiting_on_you(db, project_id)


@router.post("/{project_id}/setup/confirm")
def project_setup_confirm(project_id: str, body: SetupConfirmIn, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, project_id)
    prior = setup_svc._decisions(db, project_id)
    # Re-confirming a stored workspace, or clearing Offline when it is not in effect,
    # changes nothing, so neither writes an event.
    already = (
        (body.decision == "workspace" and bool(prior.get("workspace_confirmed_at")))
        or (body.decision == "model" and not body.use_default and not setup_svc.offline_in_effect(prior))
    )
    try:
        setup_svc.confirm(db, project_id, body.decision, where=body.where, address=body.address,
                          use_default=body.use_default)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if not already:
        events_svc.record_user(db, user, action="setup_confirm", target_type="project",
                               target_id=project_id, project_id=project_id,
                               meta={"decision": body.decision, "where": body.where,
                                     "address": body.address if body.where == "dedicated_server" else "",
                                     **({"use_default": True} if body.use_default else {})})
    return project_setup(project_id, db, user)


@router.get("/{project_id}/triage")
def project_triage(project_id: str, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """One inbox: requests, blockers and collisions, blockers first, with per-tab counts.

    A source that fails is named in `failed_sources` and the others are still returned — an
    empty `rows` with a non-empty `failed_sources` means "could not look", not "nothing
    waiting"."""
    authz.require_readable(db, user.id, project_id)
    return triage_svc.feed(db, project_id, user)


def _load_project(db: Session, project_id: str) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    return project


def _require_gitops_read(db: Session, user: User, project: Project) -> None:
    if settings.hosted_mode:
        if not project.org_id:
            raise HTTPException(404, "project not found")
        authz.require_org_member(db, user.id, project.org_id)
        return
    authz.require_readable(db, user.id, project.id)


@router.get("/{project_id}/gitops", response_model=GitopsView)
def get_gitops(project_id: str, db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    project = _load_project(db, project_id)
    _require_gitops_read(db, user, project)
    view = gitops.resolve(db, project_id)
    return gitops.fill_writable(view, db, user.id)


@router.patch("/{project_id}/gitops", response_model=GitopsView)
def patch_gitops(project_id: str, body: GitopsPatch, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    project = _load_project(db, project_id)
    try:
        changed = gitops.stage_patch(db, user, project,
                                     {k: getattr(body, k) for k in body.model_fields_set})
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    db.refresh(project)
    events_svc.record_user(
        db, user, action="update_gitops", target_type="project", target_id=project_id,
        project_id=project_id, meta={"fields": changed},
    )
    view = gitops.resolve(db, project_id)
    return gitops.fill_writable(view, db, user.id)


#: GRPH-3555, P170. Changing a repository's contribution method is a signed-in owner's
#: or admin's act; an agent API key can read it and cannot write it.
CONTRIBUTION_RULE = "project.contribution_owner_or_admin"


class ContributionWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str
    method: str = "own"
    target_repo: str | None = None
    target_branch: str | None = None
    auto_merge: bool | None = None
    never_sent_paths: list[str] | None = None


def _contribution_person(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    """A signed-in person; an API key is refused by name before any project is looked up."""
    bearer = _bearer(authorization)
    if x_api_key or (bearer and is_api_key(bearer)):
        raise Refused(
            403,
            "changing a contribution setting is a person's act: a signed-in owner or admin "
            "can change it, and an API key cannot",
            rule_id=CONTRIBUTION_RULE,
            hint="a signed-in owner or admin changes it from Settings → Project",
        )
    return get_current_user(request=request, authorization=authorization, db=db)


#: GRPH-3567, P170. Sending a prepared contribution to its target is a signed-in writer's
#: act; an agent or API key cannot press Send.
CONTRIBUTION_SEND_RULE = "project.contribution_send_person_only"
CONTRIBUTION_SEND_CURRENT_RULE = "project.contribution_send_preview_current"


def _contribution_sender(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    """A signed-in person writer; an API key is refused by name before any project lookup."""
    bearer = _bearer(authorization)
    if x_api_key or (bearer and is_api_key(bearer)):
        raise Refused(
            403,
            "sending a contribution to its target is a person's act: a signed-in project "
            "writer presses Send on the preview, and an API key cannot",
            rule_id=CONTRIBUTION_SEND_RULE,
            hint="a signed-in writer presses Send on the Contributions page",
        )
    return get_current_user(request=request, authorization=authorization, db=db)


def _contribution_reader(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """A person's session or an agent API key: both may read a contribution setting."""
    bearer = _bearer(authorization)
    if bearer and not is_api_key(bearer) and not x_api_key:
        return get_current_user(request=request, authorization=authorization, db=db)
    return get_agent_key(request=request, authorization=authorization, x_api_key=x_api_key,
                         db=db)


@router.get("/{project_id}/contributions")
def get_contributions(
    project_id: str,
    repo: str | None = None,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """Read a project's repository contribution methods (GRPH-3555, P170).

    A signed-in project reader or an agent API key may read. With `?repo=` the reply holds
    that repository's setting (no row reads as `own`); without it, every stored setting.
    A project the key cannot read is 404.
    """
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
    elif project_id not in authz.key_readable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        if repo is not None and repo.strip():
            rows = [contributions_svc.read(db, project_id, repo)]
        else:
            rows = contributions_svc.list_for_project(db, project_id)
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    return {"contributions": rows}


@router.get("/{project_id}/contributions/ready")
def get_ready_contributions(
    project_id: str,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """Finished tickets the target does not have yet, grouped by PRD or line (GRPH-3565).

    Only `done` tickets that are `not_sent` and build in a repository whose method sends
    work to a target (`fork` or `shared`) appear; not done, already sent, or `own`/`follow`
    repositories are left out. A signed-in project reader or an agent API key may read.
    """
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
    elif project_id not in authz.key_readable_ids(db, who):
        raise HTTPException(404, "project not found")
    return {"groups": contributions_svc.ready_groups(db, project_id)}


class ContributionRequestCreate(BaseModel):
    """A person picks finished tickets to prepare for the target (GRPH-3566, P170)."""

    model_config = ConfigDict(extra="forbid")
    repo: str
    items: list[str]


@router.get("/{project_id}/contributions/requests")
def get_contribution_requests(
    project_id: str,
    repo: str | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """Contribution requests and their prepared previews (GRPH-3566, P170).

    A signed-in project reader or an agent API key may read. The watcher asks for
    `?status=requested` and only prepares those; the page reads every request for its
    repository. A project the caller cannot read is 404.
    """
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
    elif project_id not in authz.key_readable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        rows = contributions_svc.list_contributions(
            db, project_id, repo=repo, status=status)
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    return {"requests": rows}


@router.post("/{project_id}/contributions/requests")
def create_contribution_request(
    project_id: str,
    body: ContributionRequestCreate,
    db: Session = Depends(get_db),
    user: User = Depends(_contribution_person),
):
    """Pick finished tickets to prepare for the target (GRPH-3566, P170).

    A signed-in project writer picks them; an API key is refused as not a person. Only
    tickets `ready_groups` lists in this sending repository may be picked. The watcher
    builds the branch and reports its preview to the preview route below.
    """
    authz.require_writable(db, user.id, project_id)
    try:
        saved = contributions_svc.request_contribution(
            db, project_id, body.repo, body.items, requested_by=user.id,
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    return saved


class ContributionSend(BaseModel):
    """The person sends one exact prepared preview (GRPH-3567, P170)."""

    model_config = ConfigDict(extra="forbid")
    repo: str
    commit: str = Field(min_length=1)
    preview_id: str = Field(min_length=1)


@router.post("/{project_id}/contributions/requests/{contribution_id}/send")
def send_contribution_request(
    project_id: str,
    contribution_id: str,
    body: ContributionSend,
    db: Session = Depends(get_db),
    user: User = Depends(_contribution_sender),
):
    """A signed-in writer presses Send on one prepared contribution preview (GRPH-3567).

    Stores the approved branch, prepared commit, target commit, title, description,
    target branch and preview id. The body names the commit and preview id the person saw;
    when either differs from the preview the server holds the press is refused 409 and the
    page reloads the preview. The repository must have a setting that sends to a target
    (fork or shared), or the press is 422. An API key or agent is refused as not a person
    before any project lookup. The watcher opens exactly this preview; a later preview
    that differs needs Send again.
    """
    authz.require_writable(db, user.id, project_id)
    try:
        saved = contributions_svc.approve_contribution(
            db, project_id, contribution_id, repo=body.repo, commit=body.commit,
            preview_id=body.preview_id, approved_by=user.id,
        )
    except contributions_svc.ContributionPreviewChanged as e:
        raise Refused(
            409, str(e), rule_id=CONTRIBUTION_SEND_CURRENT_RULE,
            hint="reload the preview and press Send on the commit now shown",
        ) from e
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    return saved


class ContributionOpenedReport(BaseModel):
    """The target pull request the watcher opened for an approved preview (GRPH-3567)."""

    model_config = ConfigDict(extra="forbid")
    repo: str
    preview_id: str = Field(min_length=1)
    pr_number: int = Field(ge=1)
    pr_url: str


@router.post("/{project_id}/contributions/requests/{contribution_id}/opened")
def report_contribution_opened(
    project_id: str,
    contribution_id: str,
    body: ContributionOpenedReport,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """The watcher confirms the target PR it opened for an approved contribution (GRPH-3567).

    Marks the contribution `opened` with its PR number and link in the same transaction, so
    its file versions count as sent. Refuses an unapproved preview or one that changed since
    Send: press Send again. A repeated report for the same Send preserves the first.
    """
    if isinstance(who, User):
        authz.require_writable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        saved = contributions_svc.record_contribution_opened(
            db, project_id, contribution_id, repo=body.repo, preview_id=body.preview_id,
            pr_number=body.pr_number, pr_url=body.pr_url,
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    return saved


class ContributionPreviewReport(BaseModel):
    """The branch and preview the watcher built for a contribution request (GRPH-3566)."""

    model_config = ConfigDict(extra="forbid")
    repo: str
    branch: str
    commit: str
    target_commit: str
    target_repo: str = ""
    target_branch: str = ""
    files: list[dict] = Field(default_factory=list)
    size: int = Field(default=0, ge=0)
    title: str
    description: str = ""
    dependencies: list[dict] | None = None
    file_versions: dict[str, str] | None = None
    prepared_at: datetime | None = None


@router.post("/{project_id}/contributions/requests/{contribution_id}/preview")
def report_contribution_preview(
    project_id: str,
    contribution_id: str,
    body: ContributionPreviewReport,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """The watcher reports the branch and preview it prepared (GRPH-3566, P170).

    The preview carries the target repository and branch the watcher really built from,
    the branch's own commit id, the file list, its size, and the plain-language title and
    description, never ticket ids or links to this box. Each file's exact version is
    stored with the contribution. An API key with write reach or a signed-in writer may
    report.
    """
    if isinstance(who, User):
        authz.require_writable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        saved = contributions_svc.record_contribution_preview(
            db, project_id, contribution_id, repo=body.repo, branch=body.branch,
            commit=body.commit, target_commit=body.target_commit,
            target_repo=body.target_repo, target_branch=body.target_branch,
            files=body.files, size=body.size, title=body.title,
            description=body.description, dependencies=body.dependencies,
            file_versions=body.file_versions, prepared_at=body.prepared_at,
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    return saved


class ContributionOpeningProblemReport(BaseModel):
    """Why the watcher could not open an approved contribution's target PR (GRPH-3567)."""

    model_config = ConfigDict(extra="forbid")
    repo: str
    problem: str


@router.post("/{project_id}/contributions/requests/{contribution_id}/opening-problem")
def report_contribution_opening_problem(
    project_id: str,
    contribution_id: str,
    body: ContributionOpeningProblemReport,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """The watcher reports why the approved preview's target PR did not open (GRPH-3567).

    The contribution stays `prepared` and keeps its approval; the page shows the plain
    problem instead of waiting for ever. A successful `/opened` report or a new preview
    clears it. An API key with write reach or a signed-in writer may report.
    """
    if isinstance(who, User):
        authz.require_writable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        saved = contributions_svc.record_contribution_opening_problem(
            db, project_id, contribution_id, repo=body.repo, problem=body.problem,
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    return saved


class ContributionFailureReport(BaseModel):
    """The watcher could not prepare a contribution, with a plain reason (GRPH-3566)."""

    model_config = ConfigDict(extra="forbid")
    repo: str
    reason: str


@router.post("/{project_id}/contributions/requests/{contribution_id}/failure")
def report_contribution_failure(
    project_id: str,
    contribution_id: str,
    body: ContributionFailureReport,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """The watcher reports that a contribution could not be prepared (GRPH-3566, P170).

    Marks the request `failed` with a plain reason, so the page stops saying it is waiting
    and the watcher does not retry for ever. An API key with write reach or a signed-in
    writer may report.
    """
    if isinstance(who, User):
        authz.require_writable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        saved = contributions_svc.record_contribution_failure(
            db, project_id, contribution_id, repo=body.repo, reason=body.reason,
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    return saved


@router.put("/{project_id}/contributions")
def set_contribution(
    project_id: str,
    body: ContributionWrite,
    db: Session = Depends(get_db),
    user: User = Depends(_contribution_person),
):
    """Store one repository's contribution method (GRPH-3555, P170).

    A signed-in project owner or admin only; an API key is refused by name, another member
    is refused, and both refusals name `project.contribution_owner_or_admin`.
    """
    authz.require_writable(db, user.id, project_id)
    if authz.project_role(db, user.id, project_id) not in ("owner", "admin"):
        raise Refused(
            403,
            "changing a contribution setting requires the project owner or an admin; "
            "a signed-in owner or admin can change it",
            rule_id=CONTRIBUTION_RULE,
        )
    try:
        saved = contributions_svc.set_contribution(
            db, project_id, body.repo, method=body.method, target_repo=body.target_repo,
            target_branch=body.target_branch, auto_merge=body.auto_merge,
            never_sent_paths=body.never_sent_paths,
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    events_svc.record_user(
        db, user, action="update_contribution", target_type="project", target_id=project_id,
        project_id=project_id, meta={"repo": saved["repo"], "method": saved["method"]},
    )
    return saved


class ContributionBranchCount(BaseModel):
    """One target branch and how many PRs merged into it in the last 30 days."""

    model_config = ConfigDict(extra="forbid")
    name: str
    merged_count: int = Field(ge=0)


class ContributionTargetReport(BaseModel):
    """What the watcher read of a target, and when. Never the GitHub login.

    `target_repo` is the target that read happened against. A report about a different
    target than the one now stored is refused, so a late report cannot mark the new target.
    `can_open_pr` and `branches` are optional so an older watcher keeps working.
    """

    model_config = ConfigDict(extra="forbid")
    repo: str
    target_repo: str
    readable: bool
    checked_at: datetime | None = None
    can_open_pr: bool | None = None
    branches: list[ContributionBranchCount] | None = None


@router.post("/{project_id}/contributions/target-report")
def report_contribution_target(
    project_id: str,
    body: ContributionTargetReport,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """A watcher reports whether it could read a repository's target (GRPH-3556, P170).

    The target is read on the watcher's machine with that person's GitHub login; the request
    carries the target that was read, the outcome and its time, never the login. A report
    whose target is not the one now stored is 422 and leaves the stored state and time.
    An API key with write reach for the project may report, as may a signed-in writer.
    The reply is the stored setting.
    """
    if isinstance(who, User):
        authz.require_writable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        saved = contributions_svc.record_target_report(
            db, project_id, body.repo, target_repo=body.target_repo,
            readable=body.readable, checked_at=body.checked_at,
            can_open_pr=body.can_open_pr,
            branches=([entry.model_dump() for entry in body.branches]
                      if body.branches is not None else None),
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    return saved


class ContributionLookReport(BaseModel):
    """The watcher's last look at a target branch (GRPH-3720, P170).

    The body names the target and branch it looked at, when, whether it failed, commits
    behind, whether a trial merge conflicts and how many files, the target commit and a
    short fixed failure phrase. Git's own output, file contents and the GitHub login are
    never sent.
    """

    model_config = ConfigDict(extra="forbid")
    repo: str
    target_repo: str
    target_branch: str = ""
    looked_at: datetime | None = None
    failed: bool
    behind: int | None = Field(default=None, ge=0)
    conflict: bool | None = None
    conflict_count: int | None = Field(default=None, ge=0)
    target_commit: str = ""
    reason: str = ""


@router.post("/{project_id}/contributions/look-report")
def report_contribution_look(
    project_id: str,
    body: ContributionLookReport,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """A watcher reports its last look at a repository's target branch (GRPH-3720).

    A look at a target or branch that is not the stored one is 422 and leaves the stored
    look as it was. A failed look carries its time and a short fixed phrase, never a
    commits-behind number. An API key with write reach for the project may report, as may
    a signed-in writer. The reply is the stored setting.
    """
    if isinstance(who, User):
        authz.require_writable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        saved = contributions_svc.record_look(
            db, project_id, body.repo, target_repo=body.target_repo,
            target_branch=body.target_branch, looked_at=body.looked_at,
            failed=body.failed, behind=body.behind, conflict=body.conflict,
            conflict_count=body.conflict_count, target_commit=body.target_commit,
            reason=body.reason,
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    return saved


@router.get("/{project_id}/contributions/sent-files")
def get_contribution_sent_files(
    project_id: str,
    repo: str,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """The versions of files sent for one repository (GRPH-3563, P170).

    The watcher reads this before resolving a target squash conflict: a conflicting file
    whose target version is exactly the version we sent keeps our version. A repository
    with no sent rows returns an empty mapping. Readable by a signed-in project reader or
    an agent API key, like the setting itself.
    """
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
    elif project_id not in authz.key_readable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        files = contributions_svc.sent_files(db, project_id, repo)
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    return {"files": files}


class ContributionUpdateProblem(BaseModel):
    """An update that needs work: conflicting files or failing tests (GRPH-3563, P170)."""

    model_config = ConfigDict(extra="forbid")
    repo: str
    target_repo: str
    target_branch: str = ""
    target_commit: str
    conflict_files: list[str] = Field(default_factory=list)
    failing_tests: list[str] = Field(default_factory=list)


@router.post("/{project_id}/contributions/update-problem")
def report_contribution_update_problem(
    project_id: str,
    body: ContributionUpdateProblem,
    db: Session = Depends(get_db),
    who=Depends(_contribution_reader),
):
    """The watcher files or updates one maintenance ticket for an update that needs work.

    A conflicting file or a failing test names the target commit, each conflicting file or
    failing test, and the finished tickets here that last changed those files, all as
    material to check. A second report while the ticket is open updates it instead of
    filing another. An API key with write reach or a signed-in writer may report.
    """
    if isinstance(who, User):
        authz.require_writable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "project not found")
    try:
        result = contributions_svc.file_update_problem(
            db, project_id, body.repo, target_repo=body.target_repo,
            target_branch=body.target_branch, target_commit=body.target_commit,
            conflict_files=body.conflict_files, failing_tests=body.failing_tests,
        )
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    return result


@router.get("/{project_id}/areas")
def get_areas(project_id: str, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    """The project's area list (GRPH-3486); empty when it has none."""
    authz.require_readable(db, user.id, project_id)
    return {"areas": [areas_svc.view(a) for a in areas_svc.list_areas(db, project_id)]}


@router.put("/{project_id}/areas")
def put_areas(project_id: str, body: AreasWrite, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    """Replace the area list. Tasks keep an area that is no longer listed."""
    authz.require_writable(db, user.id, project_id)
    try:
        rows = areas_svc.replace_areas(db, project_id, [a.model_dump() for a in body.areas])
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    events_svc.record_user(
        db, user, action="update_areas", target_type="project", target_id=project_id,
        project_id=project_id, meta={"count": len(rows)},
    )
    return {"areas": [areas_svc.view(a) for a in rows]}


@router.get("/{project_id}/members", response_model=list[MemberOut])
def list_members(project_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id)
    rows = db.scalars(select(Membership).where(Membership.project_id == project_id)).all()
    out = []
    for m in rows:
        user = db.get(User, m.user_id)
        if user is not None:
            out.append(MemberOut(user=UserOut.model_validate(user), role=m.role, access=m.access))
    return out


def _export_time(raw: str, name: str) -> datetime:
    text = (raw or "").strip()
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        raise HTTPException(422, f"{name} must be an ISO 8601 time, e.g. 2026-12-01T00:00:00Z") \
            from None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


@router.get("/{project_id}/audit-export")
def get_audit_export(project_id: str, start: str, end: str,
                     format: Literal["json", "csv"] = "json",
                     db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Auditor export (GRPH-P97 §4): every change merged in `[start, end)`, by merge time,
    plus the merged changes whose merge time the box never recorded. JSON or CSV.

    Owner or admin only (GRPH-3131): a member who is not is refused with an honest 403, and a
    caller who cannot read the project gets the usual 404."""
    authz.require_readable(db, user.id, project_id)
    if authz.project_role(db, user.id, project_id) not in ("owner", "admin"):
        raise Refused(403, "downloading the auditor export requires the project owner or an admin",
                      rule_id="audit_export.needs_admin")
    _load_project(db, project_id)
    try:
        export = audit_export_svc.build(db, project_id, _export_time(start, "start"),
                                        _export_time(end, "end"))
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    if format == "csv":
        return Response(audit_export_svc.to_csv(export), media_type="text/csv",
                        headers={"Content-Disposition":
                                 f'attachment; filename="audit-export-{project_id}.csv"'})
    return JSONResponse(export)


links_router = APIRouter(prefix="/project-links", tags=["project-links"])


def _link_for_person(db: Session, user: User, link_id: str) -> ProjectLink:
    """The link, or 404 when the person can read neither end."""
    link = db.get(ProjectLink, link_id)
    if link is None or not (
        authz.can_read(db, user.id, link.from_project_id)
        or authz.can_read(db, user.id, link.to_project_id)
    ):
        raise HTTPException(404, "link not found")
    return link


class ContractIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str


class SignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contract_hash: str


class SendBackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str


class TurnOnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: str
    action: str


class ClauseAnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clause_id: int | None = None
    option: str | None = None
    text: str | None = None
    accept_ruling: int | None = None
    turn_on: TurnOnIn | None = None


def _negotiation_for_person(db: Session, user: User, link_id: str):
    """The link's open negotiation, or the latest one; 404 when there is none."""
    from sqlalchemy import select

    from app.models import ContractNegotiation

    link = _link_for_person(db, user, link_id)
    neg = db.scalar(select(ContractNegotiation).where(
        ContractNegotiation.link_id == link.id).order_by(
        ContractNegotiation.created_at.desc(), ContractNegotiation.id.desc()).limit(1))
    if neg is None:
        raise HTTPException(404, "no negotiation on this link")
    return link, neg


def _signing_call(db: Session, user: User, link_id: str, action: str, fn):
    link, neg = _negotiation_for_person(db, user, link_id)
    try:
        out = fn(neg.id)
    except contract_signing_svc.NotOwner as e:
        raise HTTPException(403, str(e)) from e
    except NotFound as e:
        raise HTTPException(404, str(e)) from e
    except Validation as e:
        raise HTTPException(409, str(e)) from e
    for pid in (link.from_project_id, link.to_project_id):
        events_svc.record_user(
            db, user, action=action, target_type="project_link", target_id=link.id,
            project_id=pid, meta={"negotiation_id": neg.id, "state": out["state"]})
    return out


@links_router.get("/{link_id}")
def get_project_link(
    link_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The link's page (GRPH-3678): to a person who can read either project; 404 otherwise."""
    from app.services import negotiations as negotiations_svc

    return negotiations_svc.link_page(db, _link_for_person(db, user, link_id))


@links_router.get("/{link_id}/negotiation")
def get_link_negotiation(
    link_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The negotiation's clauses, state, signatures and what changed since an owner signed."""
    _, neg = _negotiation_for_person(db, user, link_id)
    return contract_signing_svc.read(db, neg.id)


@links_router.post("/{link_id}/negotiation/sign")
def sign_link_contract(
    link_id: str,
    body: SignIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """A signed-in owner signs the contract text they were shown (its hash)."""
    return _signing_call(
        db, user, link_id, "sign_contract",
        lambda nid: contract_signing_svc.sign(
            db, negotiation_id=nid, user_id=user.id, contract_hash_shown=body.contract_hash))


@links_router.post("/{link_id}/negotiation/send-back")
def send_back_link_contract(
    link_id: str,
    body: SendBackIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """A signed-in owner opens the negotiation again, with a note both agents get."""
    return _signing_call(
        db, user, link_id, "send_back_contract",
        lambda nid: contract_signing_svc.send_back(
            db, negotiation_id=nid, user_id=user.id, note=body.note))


@links_router.post("/{link_id}/negotiation/answer")
def answer_link_clause(
    link_id: str,
    body: ClauseAnswerIn,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """A signed-in owner of either project answers the question the agents stopped on: a clause
    question (GRPH-3672) with `clause_id`, or the failed-turn question with no `clause_id`
    (GRPH-3771), whose one option is `Try again`. An option, their own words, or the arbiter's
    recommendation, and optionally the action the clause needs turned on. Keys and agents
    never reach it."""
    from app.services import negotiation_questions as nq

    _, neg = _negotiation_for_person(db, user, link_id)
    try:
        return nq.answer(
            db, user=user, neg_id=neg.id, clause_id=body.clause_id, option=body.option,
            text=body.text, accept_ruling=body.accept_ruling,
            turn_on=body.turn_on.model_dump() if body.turn_on else None,
            defer=background.add_task)
    except nq.NotOwner as e:
        raise Refused(403, str(e), rule_id="project_links.clause_answer_owner_only") from e
    except PermissionError as e:
        raise Refused(403, str(e), rule_id="project_links.actions_owner_only") from e
    except NotFound as e:
        raise HTTPException(404, str(e)) from e
    except (Validation, rulings_svc.RulingRefused) as e:
        raise HTTPException(422, str(e)) from e


def _decide_link(db: Session, user: User, link_id: str, accept: bool,
                 forward_actions: list[str] | None = None,
                 back_actions: list[str] | None = None):
    """Only a signed-in owner of a project that has yet to agree answers (GRPH-3496, GRPH-3740).

    A link goes live once an owner of each project has agreed; either owner's decline
    ends the request. A person who cannot read either end gets 404. An admin or a writer,
    or an owner of a project that has already agreed, gets 403. API keys never reach this route: it takes a person's
    sign-in only.
    """
    link = _link_for_person(db, user, link_id)
    sides = project_links_svc.answering_sides(db, link, user.id)
    if not sides:
        if link.removed_at is not None or link.consent != "requested":
            raise HTTPException(409, project_links_svc.filing_state(link))
        raise HTTPException(
            403, "only an owner of a project that has not yet agreed can answer a link request")
    if not accept and link.consent != "requested":
        raise Refused(409, project_links_svc.filing_state(link),
                      rule_id="project_links.actions_link_gone")
    try:
        decided = project_links_svc.decide(
            db, link, user_id=user.id, accept=accept,
            forward_actions=forward_actions, back_actions=back_actions, sides=sides)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if decided:
        events_svc.record_project_link(
            db, link, surface="rest", user=user,
            action="accept_project_link" if accept else "decline_project_link",
            project_ids=(link.from_project_id, link.to_project_id),
            extra=({"turned_off_words": project_links_svc.turned_off_words(link)}
                   if accept else None),
        )
    return project_links_svc.as_dict(link)


@links_router.post("/{link_id}/accept")
def accept_project_link(
    link_id: str,
    body: LinkAcceptIn | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The owner of the linked project agrees to a request; the link goes live.

    An optional list for either direction turns actions off. Naming one that was
    not asked for is refused (GRPH-3667)."""
    body = body or LinkAcceptIn()
    return _decide_link(db, user, link_id, True, body.forward_actions, body.back_actions)


@links_router.post("/{link_id}/decline")
def decline_project_link(
    link_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The owner of the linked project declines; the asker may ask again after 7 days."""
    return _decide_link(db, user, link_id, False)


class LinkActionsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: str
    actions: list[str]


@links_router.put("/{link_id}/actions")
def put_link_actions(
    link_id: str,
    body: LinkActionsIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Save the whole list of actions for one direction (GRPH-3666). Only a signed-in
    person: the owner of the project the agents act in turns actions on or off, the
    owner of the agents' own project only off. Keys and agents never reach this route."""
    link = _link_for_person(db, user, link_id)
    if link.removed_at is not None:
        raise Refused(409, project_links_svc.filing_state(link),
                      rule_id="project_links.actions_link_gone")
    flag_was_set = bool(link.back_fixes_only)
    try:
        added, removed = project_links_svc.change_actions(
            db, link, user_id=user.id, direction=body.direction, actions=body.actions)
    except PermissionError as e:
        raise Refused(403, str(e), rule_id="project_links.actions_owner_only") from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if added or removed or (flag_was_set and not link.back_fixes_only):
        db.commit()
        if added or removed:
            events_svc.record_project_link(
                db, link, surface="rest", user=user, action="change_link_actions",
                project_ids=(link.from_project_id, link.to_project_id),
                extra={"changed_by_user_id": user.id, "direction": body.direction,
                       "turned_on": added, "turned_off": removed})
    out = project_links_svc.as_dict(link)
    out["actions"] = project_links_svc.action_state(db, link, user.id)
    return out


@links_router.get("/{link_id}/contract")
def get_link_contract(
    link_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """What `get_contract` returns, to a person who can read either end."""
    link = _link_for_person(db, user, link_id)
    # The owning side is not a read through the link, so a person who can read
    # it is never refused by a link rule that drops `read`.
    home = (link.to_project_id if authz.can_read(db, user.id, link.to_project_id)
            else link.from_project_id)
    other = link.to_project_id if home == link.from_project_id else link.from_project_id
    try:
        return project_links_svc.contract_between(db, home, other, link.id)
    except NotFound as e:
        raise HTTPException(404, str(e)) from e
    except Validation as e:
        raise HTTPException(422, str(e)) from e


@links_router.put("/{link_id}/contract")
def put_link_contract(
    link_id: str,
    body: ContractIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """A person who can write the owning project stores a version; one who can
    write only the linking project files the text as a fix on the owner."""
    link = _link_for_person(db, user, link_id)
    if authz.can_write(db, user.id, link.to_project_id):
        home, other = link.to_project_id, link.from_project_id
    elif authz.can_write(db, user.id, link.from_project_id):
        home, other = link.from_project_id, link.to_project_id
    else:
        authz.require_writable(db, user.id, link.to_project_id, "link")
        raise HTTPException(404, "link not found")
    try:
        result = project_links_svc.put_contract(
            db, home_project_id=home, counterparty_project_id=other,
            body=body.body, link_id=link.id, user_id=user.id,
            reporter={"name": user.name, "avatar": user.avatar,
                      "handle": handles.project_handle(db, user, home)},
        )
    except NotFound as e:
        raise HTTPException(404, str(e)) from e
    except (Validation, ValueError) as e:
        raise HTTPException(422, str(e)) from e
    if result.get("audit"):
        events_svc.record_user(
            db, user, action=result["audit_action"], target_type="project_link",
            target_id=link.id, project_id=home,
            meta={"from": result["audit_from"], "to": result["audit_to"],
                  "link_id": link.id})
    return {k: v for k, v in result.items() if not k.startswith("audit")}
