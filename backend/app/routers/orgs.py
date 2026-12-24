"""Organization REST — hosted-only (AL-74b).

Mounted in ``main.py`` ONLY when ``settings.hosted_mode`` is on, so self-host never
exposes an org surface. Everything here sits above the project layer: an org owner
creates the org, invites teammates by email, and manages seats; projects are then
created under the org (see ``routers/projects.create_project``) and the AL-74 authz
gate keeps them inside it.

The invite-accept and invite-preview routes address an invite by its unguessable
token: preview is intentionally unauthenticated (so the accept page can render "join
{org}" before the invitee logs in), while accept requires a logged-in user whose
email matches the invitation.
"""
from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.errors import NotFound, Validation
from app.db import get_db
from app.models import (
    Event,
    Membership,
    OrgInvite,
    OrgMembership,
    Organization,
    Project,
    Team,
    TeamGrant,
    TeamMember,
    User,
)
from app.schemas import (
    GitopsPatch,
    GitopsView,
    InviteAcceptIn,
    InviteCreate,
    InviteOut,
    InvitePreviewOut,
    MyInviteOut,
    OrgCreate,
    GrantRevokedOut,
    MemberRemovedOut,
    MemberRoleIn,
    OrgMemberOut,
    OrgProjectAccessOut,
    ProjectAccessIn,
    TeamCreate,
    TeamGrantIn,
    TeamGrantOut,
    TeamOut,
    OrgHandleIn,
    OrgOut,
    OrgRequestCreate,
    OrgWatcherOptInWrite,
    OrgRequestOut,
    UserOut,
)
from app.security import authz
from app.security.deps import get_current_user
from app.services import entitlements as entitlements_svc
from app.services import events as events_svc
from app.services import galaxy as galaxy_svc
from app.services import gitops
from app.services import handles as handles_svc
from app.services import orgs as orgs_svc
from app.services import platform as platform_svc
from app.services import sync_storage as sync_storage_svc
from app.services import quotas
from app.services import teams as teams_svc


def require_hosted() -> None:
    """Gate the whole org surface behind HOSTED_MODE. With it off (self-host), every
    org/invite route 404s — the feature is effectively absent, matching the "orgs are
    SaaS-only" constraint — while a hosted deploy gets the full router."""
    if not settings.hosted_mode:
        raise HTTPException(404, "Not Found")


router = APIRouter(tags=["orgs"], dependencies=[Depends(require_hosted)])


def _invite_out(invite: OrgInvite) -> InviteOut:
    out = InviteOut.model_validate(invite)
    out.accept_url = f"{settings.app_base_url.rstrip('/')}/invite/{invite.token}"
    return out


@router.get("/orgs", response_model=list[OrgOut])
def list_orgs(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The orgs the caller holds a seat in, each with their role."""
    seats = db.query(OrgMembership).filter(OrgMembership.user_id == user.id).all()
    out = []
    for seat in seats:
        org = db.get(Organization, seat.org_id)
        if org is not None:
            out.append(OrgOut(id=org.id, name=org.name, plan=org.plan,
                  watcher_opt_in_on_approval=bool(org.watcher_opt_in_on_approval), role=seat.role,
                              handle=seat.handle if seat.handle and seat.handle != user.handle else None))
    return out


@router.post("/orgs", response_model=OrgOut, status_code=201)
def create_org(
    body: OrgCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Every account gets one org; founding another needs a standing plan entitlement or
    # an approved one-time request, which is spent only after the org actually lands (AL-92).
    grant = orgs_svc.require_may_found_org(db, user)
    first_org = not authz.org_ids_for_user(db, user.id)
    org = orgs_svc.create_org(db, user, body.name)
    if grant is not None:
        orgs_svc.consume_org_grant(db, grant)
    # A platform invite may have pre-assigned a plan (e.g. a design partner seeded onto
    # `team`). Apply it only to the FIRST org they found, which is what the invite
    # authorized — no consumed-flag needed, and the invite keeps its provenance (AL-91).
    if first_org:
        preset = orgs_svc.platform_plan_for(db, user)
        if preset in quotas.PLANS:
            org.plan = preset
            db.commit()
            db.refresh(org)
    events_svc.record_user(db, user, action="create_org", target_type="org",
                           target_id=org.id, meta={"name": org.name, "plan": org.plan})
    return OrgOut(id=org.id, name=org.name, plan=org.plan,
                  watcher_opt_in_on_approval=bool(org.watcher_opt_in_on_approval), role="owner")


@router.post("/orgs/requests", response_model=OrgRequestOut, status_code=201)
def request_additional_org(
    body: OrgRequestCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Ask an operator for permission to found an additional organization (AL-92).
    Refused as unnecessary if the caller can already create one."""
    req = orgs_svc.submit_org_request(db, user, body.reason, body.company)
    events_svc.record_user(db, user, action="request_additional_org", target_type="org_request",
                           target_id=req.id, meta={"company": req.company})
    return req


@router.get("/orgs/requests/mine", response_model=OrgRequestOut | None)
def my_org_request(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The caller's most recent additional-org request, so the UI can show its status."""
    return orgs_svc.latest_org_request(db, user)


@router.get("/orgs/{org_id}/deployments")
def org_deployments(org_id: str, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """Which local boxes push into this tenant (PRD-21 D6).

    Everything here is cloud-held. A linked box forwards its claims, leases and heartbeats,
    so who is working on what is a query — nothing is framed, proxied, relayed or tunnelled,
    and the cloud never reaches into a deployment.

    The address a box reports is a **hint**: the same machine answers differently from
    different networks, and this endpoint makes no attempt to verify it.
    """
    authz.require_org_member(db, user.id, org_id)
    return galaxy_svc.deployments(db, org_id)


@router.get("/orgs/{org_id}/gitops", response_model=GitopsView)
def get_org_gitops(org_id: str, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    authz.require_org_member(db, user.id, org_id)
    if db.get(Organization, org_id) is None:
        raise HTTPException(404, "organization not found")
    view = gitops.resolve_org(db, org_id)
    return gitops.fill_writable(view, db, user.id)


@router.patch("/orgs/{org_id}/gitops", response_model=GitopsView)
def patch_org_gitops(org_id: str, body: GitopsPatch, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    authz.require_org_admin(db, user.id, org_id)
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    try:
        changed = gitops.apply_patch(org, {k: getattr(body, k) for k in body.model_fields_set})
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    db.commit()
    db.refresh(org)
    events_svc.record_user(
        db, user, action="update_gitops", target_type="org", target_id=org_id,
        meta={"fields": changed},
    )
    view = gitops.resolve_org(db, org_id)
    return gitops.fill_writable(view, db, user.id)


class DestinationIn(BaseModel):
    """Both fields optional on the wire so a patch can set one. Empty is unconfigured."""
    url: str | None = None
    branch: str | None = None


@router.get("/orgs/{org_id}/destination")
def get_org_destination(org_id: str, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """The URL and branch an org admin saved (GRPH-1761). Any seat can read, including a
    role this server does not rank (a seat named viewer). The console stores the pair; it
    does not reach into a box."""
    authz.require_org_member(db, user.id, org_id)
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    return sync_storage_svc.org_destination(db, org)


@router.patch("/orgs/{org_id}/destination")
def patch_org_destination(org_id: str, body: DestinationIn, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    """Owner or admin only. A member, and a role named viewer, are refused and the stored
    pair is left as it was."""
    authz.require_org_admin(db, user.id, org_id)
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    try:
        out = sync_storage_svc.save_org(
            db, org, url=body.url if "url" in body.model_fields_set else None,
            branch=body.branch if "branch" in body.model_fields_set else None)
    except Validation as e:
        raise HTTPException(422, str(e)) from e
    events_svc.record_user(
        db, user, action="update_destination", target_type="org", target_id=org_id,
        meta={"url": out["url"], "branch": out["branch"], "state": out["state"]})
    return out


@router.get("/orgs/{org_id}/watcher-opt-in-on-approval")
def get_org_watcher_opt_in(org_id: str, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    """The org default for opting approved PRDs in to the standing watcher (GRPH-2726). Any
    seat can read it."""
    authz.require_org_member(db, user.id, org_id)
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    return {"on": bool(org.watcher_opt_in_on_approval)}


@router.put("/orgs/{org_id}/watcher-opt-in-on-approval")
def put_org_watcher_opt_in(org_id: str, body: OrgWatcherOptInWrite,
                           db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    """Turn the org default on or off (GRPH-2726). Owner or admin only; a member is refused.
    Every project without its own override follows it; no PRD already approved changes."""
    authz.require_org_admin(db, user.id, org_id)
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    orgs_svc.set_watcher_opt_in_on_approval(db, org, body.on, actor=user)
    return {"on": bool(org.watcher_opt_in_on_approval)}


@router.get("/orgs/{org_id}/overview")
def org_overview(org_id: str, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Every project in the org at once (PRD-21 D2) — the org's first cross-project read.

    Scope is resolved from **org membership first**, then read project by project, so
    `require_readable`'s fail-closed behaviour on a null project is untouched and the
    "list everything" path is never entered. A non-member gets 404, not 403: the org
    should be indistinguishable from one that does not exist.
    """
    authz.require_org_member(db, user.id, org_id)
    return galaxy_svc.overview(db, org_id, user.id)


@router.get("/orgs/{org_id}/galaxy")
def org_galaxy(org_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The org's repo-level dependency graph (PRD-21 D3).

    Every edge carries the evidence that proves it — the file and the fact found there —
    because that is the whole difference between this graph and a guess. Stale edges are
    included and flagged rather than filtered, so "this dependency went away" and "there
    was never a dependency" do not arrive looking the same.
    """
    authz.require_org_member(db, user.id, org_id)
    return galaxy_svc.galaxy(db, org_id)
# ---- teams (PRD-21 D5) ---------------------------------------------------------
def _team_out(db: Session, team) -> TeamOut:
    members = [
        UserOut.model_validate(db.get(User, uid))
        for (uid,) in db.execute(
            select(TeamMember.user_id).where(TeamMember.team_id == team.id)
        )
        if db.get(User, uid) is not None
    ]
    grants = []
    for g in db.scalars(select(TeamGrant).where(TeamGrant.team_id == team.id)):
        project = db.get(Project, g.project_id)
        reach = teams_svc.materialized_by(db, team.id, g.project_id)
        grants.append(TeamGrantOut(
            project_id=g.project_id,
            tag=project.tag if project else "",
            name=project.name if project else "",
            access=g.access,
            derived_user_ids=reach["derived"],
            direct_user_ids=reach["direct"],
        ))
    return TeamOut(id=team.id, org_id=team.org_id, name=team.name,
                   description=team.description, members=members, grants=grants)


def _require_team_admin(db: Session, team_id: str, user: User):
    team = db.get(Team, team_id)
    if team is None:
        raise HTTPException(404, "team not found")
    authz.require_org_admin(db, user.id, team.org_id)
    return team


@router.get("/orgs/{org_id}/teams", response_model=list[TeamOut])
def list_teams(org_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_org_member(db, user.id, org_id)
    return [
        _team_out(db, t)
        for t in db.scalars(select(Team).where(Team.org_id == org_id).order_by(Team.name))
    ]


@router.post("/orgs/{org_id}/teams", response_model=TeamOut, status_code=201)
def create_team(org_id: str, body: TeamCreate, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    authz.require_org_admin(db, user.id, org_id)
    team = teams_svc.create_team(db, org_id, body.name, body.description)
    events_svc.record_user(db, user, action="create_team", target_type="team",
                           target_id=team.id, meta={"name": team.name})
    return _team_out(db, team)


@router.delete("/teams/{team_id}")
def delete_team(team_id: str, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """Disband a team and recompute. Access held directly, or through another team,
    survives — only what this team alone provided goes away."""
    _require_team_admin(db, team_id, user)
    result = teams_svc.delete_team(db, team_id)
    events_svc.record_user(db, user, action="delete_team", target_type="team",
                           target_id=team_id, meta=result)
    return result


@router.post("/teams/{team_id}/members/{user_id}", response_model=TeamOut, status_code=201)
def add_team_member(team_id: str, user_id: str, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    team = _require_team_admin(db, team_id, user)
    authz.require_org_member(db, user_id, team.org_id)  # a seat in the org comes first
    teams_svc.add_member(db, team_id, user_id)
    events_svc.record_user(db, user, action="add_team_member", target_type="team",
                           target_id=team_id, meta={"user_id": user_id})
    return _team_out(db, db.get(Team, team_id))


@router.delete("/teams/{team_id}/members/{user_id}", response_model=TeamOut)
def remove_team_member(team_id: str, user_id: str, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    _require_team_admin(db, team_id, user)
    teams_svc.remove_member(db, team_id, user_id)
    events_svc.record_user(db, user, action="remove_team_member", target_type="team",
                           target_id=team_id, meta={"user_id": user_id})
    return _team_out(db, db.get(Team, team_id))


@router.put("/teams/{team_id}/grants/{project_id}", response_model=TeamOut)
def set_team_grant(team_id: str, project_id: str, body: TeamGrantIn,
                   db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Grant or change a team's access to a project.

    The grant and every membership it materializes are one transaction: a grant that
    landed while its memberships did not would be a promise authorization never heard."""
    _require_team_admin(db, team_id, user)
    teams_svc.set_grant(db, team_id, project_id, body.access)
    events_svc.record_user(db, user, action="set_team_grant", target_type="team",
                           target_id=team_id, project_id=project_id,
                           meta={"access": body.access})
    return _team_out(db, db.get(Team, team_id))


@router.delete("/teams/{team_id}/grants/{project_id}", response_model=GrantRevokedOut)
def revoke_team_grant(team_id: str, project_id: str, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Revoke, and report what survived — access someone also holds directly or through
    another team is recomputed, not deleted."""
    _require_team_admin(db, team_id, user)
    result = teams_svc.revoke_grant(db, team_id, project_id)
    events_svc.record_user(db, user, action="revoke_team_grant", target_type="team",
                           target_id=team_id, project_id=project_id, meta=result)
    return GrantRevokedOut(**result)


# ---- membership mutations (PRD-21 D8) -----------------------------------------
# Authority actions, so every one lands in the ledger. `test_authority_gates.py` exists to
# assert that authority stays human-adjudicated and audited, and these are exactly that.
@router.patch("/orgs/{org_id}/members/{user_id}", response_model=OrgMemberOut)
def set_member_role(
    org_id: str,
    user_id: str,
    body: MemberRoleIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Change a member's org role. The owner is immutable and nobody promotes themselves."""
    seat = orgs_svc.set_member_role(db, org_id, user_id, body.role, actor=user)
    events_svc.record_user(db, user, action="set_member_role", target_type="org_membership",
                           target_id=f"{org_id}:{user_id}", meta={"role": seat.role})
    member = db.get(User, user_id)
    return OrgMemberOut(user=UserOut.model_validate(member), role=seat.role)


@router.delete("/orgs/{org_id}/members/{user_id}", response_model=MemberRemovedOut)
def remove_member(
    org_id: str,
    user_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Remove a member, cascading their project memberships.

    Returns what was revoked. A removal that left project access behind would be the worst
    kind of quiet — gone from the roster, still able to reach the work.
    """
    result = orgs_svc.remove_member(db, org_id, user_id, actor=user)
    events_svc.record_user(db, user, action="remove_member", target_type="org_membership",
                           target_id=f"{org_id}:{user_id}", meta=result)
    return MemberRemovedOut(**result)


@router.put("/projects/{project_id}/members/{user_id}", response_model=OrgProjectAccessOut)
def set_project_access(
    project_id: str,
    user_id: str,
    body: ProjectAccessIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Grant or change one person's access to one project (`write` / `read` / `none`)."""
    membership = orgs_svc.set_project_access(db, project_id, user_id, body.access, actor=user)
    project = db.get(Project, project_id)
    events_svc.record_user(db, user, action="set_project_access", target_type="membership",
                           target_id=f"{project_id}:{user_id}", project_id=project_id,
                           meta={"access": membership.access})
    return OrgProjectAccessOut(
        project_id=project_id, tag=project.tag, name=project.name, level=membership.access,
    )


@router.get("/orgs/{org_id}/members", response_model=list[OrgMemberOut])
def list_members(org_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_org_member(db, user.id, org_id)
    seats = db.query(OrgMembership).filter(OrgMembership.org_id == org_id).all()
    org_projects = {
        p.id: p for p in db.scalars(select(Project).where(Project.org_id == org_id))
    }
    out = []
    for seat in seats:
        member = db.get(User, seat.user_id)
        if member is None:
            continue
        # Project access is per-membership and lives on `Membership.access`. `none` is
        # an access level meaning "explicitly not this one", so it is filtered out here
        # rather than rendered as a grant.
        access = [
            OrgProjectAccessOut(
                project_id=m.project_id,
                tag=org_projects[m.project_id].tag,
                name=org_projects[m.project_id].name,
                level=m.access,
            )
            for m in db.scalars(select(Membership).where(Membership.user_id == member.id))
            if m.project_id in org_projects and m.access in ("write", "read")
        ]
        last_write = db.scalar(
            select(func.max(Event.ts)).where(
                Event.actor_type == "user", Event.actor_id == member.id
            )
        )
        out.append(OrgMemberOut(
            user=UserOut.model_validate(member), role=seat.role,
            access=access, last_write_at=last_write,
        ))
    return out


@router.get("/orgs/{org_id}/invites", response_model=list[InviteOut])
def list_invites(org_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_org_admin(db, user.id, org_id)
    return [_invite_out(i) for i in orgs_svc.pending_invites(db, org_id)]


@router.post("/orgs/{org_id}/invites", response_model=InviteOut, status_code=201)
def create_invite(
    org_id: str,
    body: InviteCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    authz.require_org_admin(db, user.id, org_id)
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    invite = orgs_svc.create_invite(db, org, body.email, body.role, user)
    events_svc.record_user(db, user, action="create_org_invite", target_type="org_invite",
                           target_id=invite.id, meta={"org_id": org_id, "email": invite.email,
                                                      "role": invite.role})
    return _invite_out(invite)


@router.delete("/orgs/{org_id}/invites/{invite_id}", status_code=204)
def revoke_invite(
    org_id: str,
    invite_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    authz.require_org_admin(db, user.id, org_id)
    invite = db.get(OrgInvite, invite_id)
    if invite is None or invite.org_id != org_id or invite.status != "pending":
        raise HTTPException(404, "invitation not found")
    orgs_svc.revoke_invite(db, invite)
    events_svc.record_user(db, user, action="revoke_org_invite", target_type="org_invite",
                           target_id=invite.id, meta={"org_id": org_id})


@router.get("/me/invites", response_model=list[MyInviteOut])
def my_invites(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Pending, unexpired invitations addressed to the caller's email."""
    out = []
    for i in orgs_svc.my_pending_invites(db, user):
        org = db.get(Organization, i.org_id)
        if org is None:
            continue
        inviter = db.get(User, i.invited_by)
        out.append(MyInviteOut(
            id=i.id, token=i.token, org_id=org.id, org_name=org.name, role=i.role,
            invited_by=(inviter.name or handles_svc.org_handle(db, inviter, org.id)) if inviter else "",
            created_at=i.created_at, expires_at=i.expires_at))
    return out


@router.post("/me/invites/{invite_id}/decline", status_code=204)
def decline_my_invite(invite_id: str, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    invite = orgs_svc.decline_invite(db, invite_id, user)
    events_svc.record_user(db, user, action="decline_org_invite", target_type="org_invite",
                           target_id=invite.id, meta={"org_id": invite.org_id})


@router.delete("/orgs/{org_id}/me", response_model=MemberRemovedOut)
def leave_org(org_id: str, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    """Leave an org. The only owner is refused (409) with a reason to show inline."""
    result = orgs_svc.leave_org(db, org_id, user)
    events_svc.record_user(db, user, action="leave_org", target_type="org_membership",
                           target_id=f"{org_id}:{user.id}", meta=result)
    return MemberRemovedOut(**result)


@router.get("/invites/{token}/preview", response_model=InvitePreviewOut)
def preview_invite(token: str, db: Session = Depends(get_db)):
    """Unauthenticated: what org/email a token invites. Used by the accept page before
    the invitee has logged in. A used/expired/unknown token 404s identically."""
    invite = orgs_svc._validate_pending(orgs_svc.invite_by_token(db, token))
    inviter = db.get(User, invite.invited_by)
    invited_by = (inviter.name or handles_svc.org_handle(db, inviter, invite.org_id)) if inviter else ""
    if invite.kind == "platform":
        # No org yet — the accept page renders the "create your account, then found
        # your organization" flow instead of a join-this-org prompt (AL-91).
        return InvitePreviewOut(
            kind="platform", org_name="", email=invite.email,
            role=invite.role, invited_by=invited_by,
        )
    org = db.get(Organization, invite.org_id)
    if org is None:
        raise HTTPException(404, "invitation not found or already used")
    return InvitePreviewOut(
        kind="org",
        org_name=org.name,
        email=invite.email,
        role=invite.role,
        invited_by=invited_by,
    )


@router.post("/invites/accept", response_model=OrgOut)
def accept_invite(
    body: InviteAcceptIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    org = orgs_svc.accept_invite(db, body.token, user, body.handle)
    role = authz.org_role(db, user.id, org.id) or "member"
    events_svc.record_user(db, user, action="accept_org_invite", target_type="org",
                           target_id=org.id, meta={"role": role})
    seat = db.scalar(select(OrgMembership).where(
        OrgMembership.org_id == org.id, OrgMembership.user_id == user.id))
    handle = seat.handle if seat and seat.handle != user.handle else None
    return OrgOut(id=org.id, name=org.name, plan=org.plan,
                  watcher_opt_in_on_approval=bool(org.watcher_opt_in_on_approval), role=role, handle=handle)


@router.patch("/orgs/{org_id}/me/handle", response_model=OrgOut)
def set_my_org_handle(
    org_id: str,
    body: OrgHandleIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Change your own org-only handle. Same rules as accepting an invite; the old handle is
    held in this org for 30 days. A non-member gets the same 404 as an unknown org."""
    org = db.get(Organization, org_id)
    if org is None or authz.org_role(db, user.id, org_id) is None:
        raise HTTPException(404, "organization not found")
    seat = orgs_svc.set_org_handle(db, org, user, body.handle)
    events_svc.record_user(db, user, action="set_org_handle", target_type="org", target_id=org_id,
                           meta={})
    return OrgOut(id=org.id, name=org.name, plan=org.plan,
                  watcher_opt_in_on_approval=bool(org.watcher_opt_in_on_approval), role=seat.role,
                  handle=seat.handle if seat.handle != user.handle else None)


# ---- PRD-43 D4: org-wide feedback enable-all -------------------------------
@router.post("/orgs/{org_id}/enable-all-feedback")
def org_enable_all_feedback(
    org_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Turn on intake + public form for every project in the org, and set
    feedback_default_on so new projects inherit those two flags. Does NOT
    enable issues, requests, or roadmap — those remain per-project opt-in.
    """
    authz.require_org_admin(db, user.id, org_id)
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    count = platform_svc.org_enable_all_feedback(db, org_id)
    events_svc.record_user(db, user, action="enable_all_feedback", target_type="org",
                           target_id=org_id, meta={"projects_updated": count})
    return {"projects_updated": count, "feedback_default_on": True}


# ---- PRD-62 S2: the entitlement registry (capacity routing) ------------------
# The body is a plain object, not a schema, on purpose: `entitlements.set_entitlement` refuses
# any field it does not know — naming the credential rule when one looks like a secret — and a
# schema would drop such a field before the service ever saw the attempt.
def _entitlement_write(db: Session, user: User, org_id: str, body: dict,
                       entitlement_id: str | None) -> dict:
    authz.require_org_admin(db, user.id, org_id)
    if not isinstance(body, dict):
        raise HTTPException(422, "body must be a JSON object")
    try:
        out = entitlements_svc.set_entitlement(db, org_id, body, entitlement_id=entitlement_id,
                                               actor=user.id)
    except NotFound as e:
        raise HTTPException(404, str(e)) from e
    except Validation as e:
        raise HTTPException(422, str(e) + (f" — {e.hint}" if e.hint else "")) from e
    events_svc.record_user(
        db, user, action="update_entitlement" if entitlement_id else "create_entitlement",
        target_type="org", target_id=org_id,
        meta={"entitlement_id": out["id"], "fields": sorted(body)},
    )
    return out


@router.get("/orgs/{org_id}/entitlements")
def list_org_entitlements(org_id: str, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    """Every entitlement the org holds, each with the runners that DECLARED it — a claim the
    server cannot verify, and every row says so (`declaration`). 402 off team/enterprise."""
    authz.require_org_member(db, user.id, org_id)
    return entitlements_svc.list_entitlements(db, org_id)


@router.post("/orgs/{org_id}/entitlements", status_code=201)
def create_org_entitlement(org_id: str, body: dict = Body(...), db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    return _entitlement_write(db, user, org_id, body, None)


@router.patch("/orgs/{org_id}/entitlements/{entitlement_id}")
def patch_org_entitlement(org_id: str, entitlement_id: str, body: dict = Body(...),
                          db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return _entitlement_write(db, user, org_id, body, entitlement_id)
