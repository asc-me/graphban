"""The Fleet view's server half (GRPH-336 / PRD-17 D5).

One read that answers the view's whole question — who is out there, what is waiting for a
second pair of eyes, and which clusters are held back and why — plus the two writes that make
a wave: mint a role-narrowed credential, and end the wave.

Most routes are session-authenticated, unlike the MCP surface beside it. The caller here is
a human deciding how to spend a fleet. `POST /keys` also accepts an API key and copies that
key's owner onto the mint (GRPH-2779).
"""
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Agent, ApiKey, Enrolment, User
from app.security import authz
from app.security.apikey import is_api_key
from app.security.deps import get_agent_key, get_current_user, get_user_or_agent_key
from app.models import Project
from app.schemas import ReservationDiff
from app.services import events as events_svc
from app.services import fleet as fleet_svc
from app.services import fleet_matrix
from app.services import fleet_profiles
from app.services import harness as harness_svc
from app.services import harness_models as harness_models_svc
from app.services import delegation as delegation_svc

_PREFIX = "/fleet"


def _presented_api_key(authorization: str | None, x_api_key: str | None) -> str:
    """The API key a request presents, read the way `get_agent_key` reads it: `X-API-Key`,
    else an `Authorization: Bearer` that is a key and not a session token. "" for none."""
    if x_api_key:
        return x_api_key
    if authorization and authorization.lower().startswith("bearer "):
        candidate = authorization.split(" ", 1)[1]
        if is_api_key(candidate):
            return candidate
    return ""


async def _request_body(request: Request) -> bytes:
    return await request.body()


def _prd_key_gate(request: Request, raw_body: bytes, key: ApiKey, db: Session) -> None:
    """The one check in front of every route of this router that an API key can
    authenticate: a key limited to one PRD reaches only the routes, and names only the ids,
    that `authz.PRD_KEY_FLEET_ROUTES` lists for its PRD.

    It runs inside the three dependencies below, which are the only way a route of this
    router takes a key, so it has refused before any handler runs. An unlimited key passes
    through. The body is the JSON the handler's model is built from, so the ids judged here
    are the ids the handler acts on.
    """
    if not key.prd_id:
        return
    try:
        body = json.loads(raw_body) if raw_body else None
    except ValueError:
        body = None  # not JSON: the handler's own validation refuses it
    # The path under the API prefix, which is how the table names a route. None of the
    # listed routes takes a path parameter, so the request's path is the route's.
    path = request.url.path
    at = path.find(_PREFIX + "/")
    authz.require_prd_key_route(db, key, request.method, path[at:] if at >= 0 else path,
                                query=request.query_params, body=body)


def _fleet_key(
    request: Request,
    raw_body: bytes = Depends(_request_body),
    key: ApiKey = Depends(get_agent_key),
    db: Session = Depends(get_db),
) -> ApiKey:
    """The API key of a route of this router. `get_agent_key`, then the PRD check."""
    _prd_key_gate(request, raw_body, key, db)
    return key


def _fleet_user_or_key(
    request: Request,
    raw_body: bytes = Depends(_request_body),
    who: User | ApiKey = Depends(get_user_or_agent_key),
    db: Session = Depends(get_db),
) -> User | ApiKey:
    """A session or an API key, for a read both make. A key gets the PRD check."""
    if isinstance(who, ApiKey):
        _prd_key_gate(request, raw_body, who, db)
    return who


router = APIRouter(prefix=_PREFIX, tags=["fleet"])


@router.get("")
def fleet_overview(project_id: str | None = None, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """Roster, review queue, and the cluster board in one call.

    One request rather than three because the view renders them together and a partial fleet
    picture is worse than a slow one — a roster that arrives before the review queue shows an
    idle worker next to review it could already be signing off on.
    """
    authz.require_readable(db, user.id, project_id)
    # Collapsed (GRPH-1229): a project with thousands of dead agents answered 4.5MB in 10s.
    # `fleet_status` stays whole for MCP; only this payload folds offline-and-empty agents
    # into exact counts, listed on demand by `/fleet/agents/collapsed`. `collapsed=True` loads
    # just the agents that stay in the payload and counts the rest in SQL (GRPH-1253), so the
    # build no longer scales with the dead agents either.
    status = fleet_svc.fleet_status(db, project_id, caller_user_id=user.id, collapsed=True)
    return {
        **status,
        "review_queue": fleet_svc.review_queue(db, project_id),
        # GRPH-2844: builds that share a file with a review, and reviews waiting on the hunks
        # of a conflicted rebase. Always present; empty lists mean it looked and found none.
        "review_siblings": fleet_svc.review_siblings(db, project_id),
        "clusters": fleet_svc.cluster_board(db, project_id),
        # Seats ride with the roster because they are read together: "three agents online,
        # one seat still unused" is one question, and two calls would let the page render a
        # half-answer.
        # Only the actionable ones in full; consumed and revoked are counted (GRPH-1237).
        **fleet_svc.collapse_seats(fleet_svc.list_enrolments(db, project_id)),
        # The credentials this project's agents authenticate with. Shown beside the seats
        # because the walk kept asking "which key is that agent on" and the answer lived in a
        # different screen — and because a wave-tagged key is a wave artifact somebody may
        # want to clear without ending anything.
        "credentials": fleet_svc.list_credentials(db, project_id),
        # Only waves that still own something. History is not a thing you can end.
        "waves": fleet_svc.live_waves(db, project_id),
        # GRPH-866: the committed catalog the Fleet page draws. Not a resolve.
        # GRPH-1003: and the tier map drawn over it, which IS this deployment's choice.
        "matrix": fleet_matrix.payload(db, project_id),
        # Recent matrix-launch shares for the mix sliders. n=0 is unmeasured, not 0%.
        "mix": delegation_svc.mix_counts(db, project_id),
    }


@router.get("/agents/collapsed")
def fleet_collapsed_agents(project_id: str | None = None, offset: int = 0, limit: int = 100,
                           kind: str | None = None, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    """A page of the offline agents holding nothing that `/fleet` folds into a count.

    `kind` is `quiet` or `orphaned` (only an orphaned branch left); absent pages both.
    """
    authz.require_readable(db, user.id, project_id)
    return fleet_svc.collapsed_agents(db, project_id, offset=max(offset, 0),
                                      limit=min(max(limit, 1), 500), kind=kind)


class FleetKeyIn(BaseModel):
    project_id: str
    role: str
    # EXTRA roles the credential may be re-tasked into (GRPH-780). Absent means the ceiling
    # is the one role, which stays the default: widening is a decision made for a specific
    # agent, not a default that quietly removes the bound for everyone.
    also: list[str] = []
    wave: str = "wave-1"
    label: str = ""
    # GRPH-3087. A REVIEW-SEAT key: the id of one review-only seat the asking credential
    # minted, and the one item it reviews. Both or neither; role must be `worker`. The key
    # registers only on that seat and makes only a reviewer's calls on that item.
    review_seat: str = ""
    item: str = ""
    # GRPH-3109. An ARBITER key: the id of one review-only seat the asking credential
    # minted, and the one decision wait (question) it recommends on. Both or neither;
    # role must be `worker`. Not with `review_seat`.
    arbiter_seat: str = ""
    question: str = ""
    # GRPH-3467. A SPEC-REVIEW key: one review-only seat and the one system spec it reviews.
    spec_review_seat: str = ""
    spec_slug: str = ""
    # GRPH-3425. What the start record carries about the child it is for. All optional.
    machine: str = ""
    model: str = ""
    harness: str = ""
    # GRPH-3503. A BUILD-ONLY key: a worker key that builds and is refused review.
    # Not with `review_seat` or `arbiter_seat`.
    build_only: bool = False


@router.get("/presence")
def fleet_presence(project_id: str | None = None, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """Which code nodes are under an agent's hands right now (PRD-20 D4).

    **JWT only, and that restriction IS the privacy design rather than a check bolted beside
    it.** This payload says which HUMAN is editing which file, so it is reachable by a project
    member's session and by nothing else. An agent has no use for it — `graph_query` already
    answers what depends on the code it is about to touch, which is the question an agent
    actually has — and shipping this on the MCP surface would put a live map of everyone's
    activity behind every credential in the fleet. `test_cross_tenant.py` exists because this
    codebase has shipped isolation bugs; narrowing the surface removes the class rather than
    guarding it.
    """
    authz.require_readable(db, user.id, project_id)
    return fleet_svc.held_areas(db, project_id)


def _mint_caller(
    request: Request,
    raw_body: bytes = Depends(_request_body),
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> User | ApiKey:
    """JWT session or API key. `get_user_or_agent_key` drops `request`, so a session
    mint would lose `session_id` and write an ownerless key. A key gets the PRD check."""
    if _presented_api_key(authorization, x_api_key):
        key = get_agent_key(request=request, authorization=authorization,
                            x_api_key=x_api_key, db=db)
        _prd_key_gate(request, raw_body, key, db)
        return key
    return get_current_user(request=request, authorization=authorization, db=db)


@router.post("/keys", status_code=201)
def mint_fleet_key(body: FleetKeyIn, request: Request, db: Session = Depends(get_db),
                   caller: User | ApiKey = Depends(_mint_caller)):
    """A credential narrowed to a role — or, with `also`, to several — and tagged to this wave.

    Plaintext is returned ONCE, as everywhere else — keys are stored hashed and cannot be
    recovered, which is a property rather than an oversight.

    A session mint records that session as owner. An API-key mint copies the asking key's
    owner (session, person, or org) and is held inside what that key itself holds: its
    roles, its scopes, its PRD and its expiry. A wave key cannot mint at all. A caller with
    no owner is refused. The rules are `fleet_svc.mint_fleet_key`'s; this only maps them.
    """
    asking_key = caller if isinstance(caller, ApiKey) else None
    session_id = None
    if asking_key is not None:
        if body.project_id not in authz.key_writable_ids(db, asking_key):
            raise HTTPException(404, "project not found")
        user_id = asking_key.user_id
    else:
        authz.require_writable(db, caller.id, body.project_id)
        # A token from before sessions carries no `sid`. It used to mint an ownerless key
        # here. `POST /api/api-keys` already refuses it for a session-owned origin, and
        # this is the same answer (GRPH-2779).
        session_id = getattr(request.state, "session_id", None)
        if not session_id:
            raise HTTPException(422, fleet_svc.MINT_NO_OWNER)
        user_id = caller.id
    try:
        row, plaintext = fleet_svc.mint_fleet_key(
            db, user_id=user_id, project_id=body.project_id, role=body.role,
            wave=body.wave, label=body.label, also=body.also,
            session_id=session_id, asking_key=asking_key,
            review_seat=body.review_seat, review_item=body.item,
            arbiter_seat=body.arbiter_seat, question=body.question,
            spec_review_seat=body.spec_review_seat, spec_slug=body.spec_slug,
            machine=body.machine, model=body.model, harness=body.harness,
            build_only=body.build_only)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except fleet_svc.FleetMintRefused as e:
        # The one handler records the `Refused` event, so a key that asked for more than it
        # holds leaves a row saying so.
        from app.errors import Refused

        raise Refused(403, str(e), rule_id=fleet_svc.FLEET_MINT_RULE, hint=e.hint)
    record = events_svc.record_key if asking_key is not None else events_svc.record_user
    record(db, caller, action="mint_fleet_key", target_type="apikey",
           target_id=row.id, project_id=body.project_id,
           meta={"role": body.role, "wave": body.wave,
                 **({"review_seat": row.review_seat_id} if row.review_seat_id else {}),
                 **({"arbiter_seat": row.arbiter_seat_id} if row.arbiter_seat_id else {}),
                 **({"build_only": True} if row.build_only else {})})
    return {"id": row.id, "plaintext": plaintext, "role": body.role, "roles": row.roles or [],
            "wave": body.wave,
            "review_seat": row.review_seat_id, "item": body.item.strip() or None,
            "spec_review_seat": row.spec_review_seat_id, "spec_slug": row.spec_review_slug,
            "arbiter_seat": row.arbiter_seat_id, "question": row.arbiter_question_id,
            "build_only": bool(row.build_only),
            "expires_at": row.expires_at, "prefix": row.prefix,
            "tool_tiers": row.tool_tiers or []}


class SeatsIn(BaseModel):
    project_id: str
    # ONE ENTRY PER AGENT, repeats included: ["planner", "worker", "worker", "worker"].
    # Two agents on one seat share a session and cannot review each other.
    roles: list[str]
    # Blank means "the next one" — computed server-side, because the client hardcoded wave-1
    # and every wave for weeks landed in the same bucket.
    wave: str = ""


@router.post("/seats", status_code=201)
def issue_seats(body: SeatsIn, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """Issue a wave of seats. Each code is returned ONCE."""
    authz.require_writable(db, user.id, body.project_id)
    if not body.roles:
        raise HTTPException(422, "name at least one role")
    try:
        wave = body.wave or fleet_svc.next_wave(db, body.project_id)
        issued = fleet_svc.issue_wave(db, project_id=body.project_id, roles=body.roles,
                                      wave=wave, issued_by=user.id)
    except ValueError as e:
        raise HTTPException(422, str(e))
    events_svc.record_user(db, user, action="issue_seats", target_type="project",
                           target_id=body.project_id, project_id=body.project_id,
                           meta={"roles": body.roles, "wave": body.wave})
    return {"wave": wave,
            "seats": [{"id": row.id, "role": row.role, "code": code,
                       "expires_at": row.expires_at} for row, code in issued]}


@router.post("/seats/{seat_id}/reissue", status_code=201)
def reissue_seat(seat_id: str, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Replace a spent seat. The dead one stays as the record that something died."""
    row = db.get(Enrolment, seat_id)
    if row is None:
        raise HTTPException(404, "no such seat")
    authz.require_writable(db, user.id, row.project_id)
    fresh, code = fleet_svc.reissue_enrolment(db, enrolment_id=seat_id)
    events_svc.record_user(db, user, action="reissue_seat", target_type="project",
                           target_id=row.project_id, project_id=row.project_id,
                           meta={"replaces": seat_id, "role": fresh.role})
    return {"id": fresh.id, "role": fresh.role, "code": code, "expires_at": fresh.expires_at,
            "reissued_from": seat_id}


class RevokeSeatsIn(BaseModel):
    project_id: str
    wave: str | None = None


@router.post("/seats/revoke-unused")
def revoke_unused_seats(body: RevokeSeatsIn, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """Throw away seats nobody redeemed. Consumed seats are untouched — they record which
    agent took what, and ending the wave is what stops live sessions."""
    authz.require_writable(db, user.id, body.project_id)
    n = fleet_svc.revoke_unused_seats(db, project_id=body.project_id, wave=body.wave)
    events_svc.record_user(db, user, action="revoke_unused_seats", target_type="project",
                           target_id=body.project_id, project_id=body.project_id,
                           meta={"revoked": n, "wave": body.wave})
    return {"revoked": n}


@router.post("/keys/revoke-expired")
def revoke_expired_keys(body: RevokeSeatsIn, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """Revoke credentials that have already expired. Expired only — see the service."""
    authz.require_writable(db, user.id, body.project_id)
    n = fleet_svc.revoke_expired_keys(db, project_id=body.project_id)
    events_svc.record_user(db, user, action="revoke_expired_keys", target_type="project",
                           target_id=body.project_id, project_id=body.project_id,
                           meta={"revoked": n})
    return {"revoked": n}


class DismissIn(BaseModel):
    undo: bool = False


class AgentRoleIn(BaseModel):
    role: str
    reason: str = ""


@router.put("/agents/{agent_id}/role")
def set_agent_role(agent_id: str, body: AgentRoleIn, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """Re-task a live agent, as the human who owns the credential (GRPH-774).

    `assign_role` existed only as a planner-gated MCP tool, so agents could re-task each other
    and the person above all of them could not. A project whose only live agent is a worker was
    then deadlocked: the worker may not promote itself — that containment is PRD-19 E7 and it
    stays — no planner existed to promote it, and there was no button. Measured on Super-Arc,
    where a worker was refused `mint_enrolment` with the project's only planner three days cold.

    **The credential ceiling still applies**, because this delegates to the same
    `fleet_svc.assign_role` an agent calls. A human may move an agent within what its key
    permits and never past it, and an all-in-one posture still refuses. Widening a ceiling
    means minting a different credential, and keeping those two acts apart is the point of
    having a ceiling at all.

    Takes effect on the agent's NEXT POLL, like every other directive — `role_assigned_at >
    role_acked_at` is the whole mechanism.
    """
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(404, "agent not found")
    # The project gate, not a fleet-specific one: re-tasking an agent is a change to how this
    # project's work gets done, so it takes the same write permission every other such change
    # does. 404 rather than 403 for a project the caller cannot see, as everywhere else.
    authz.require_writable(db, user.id, agent.project_id)
    try:
        updated = fleet_svc.assign_role(db, agent_id=agent_id, role=body.role,
                                        reason=body.reason)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except authz.Forbidden as e:
        # The ceiling refusing is not a server error and not the caller's mistake to guess at:
        # it names the credential and what would have to change.
        #
        # THE HINT TRAVELS. `str(e)` alone dropped it, so the same refusal was actionable over
        # MCP — which passes `e.hint` through — and a dead end over REST, which is the surface
        # a HUMAN uses (GRPH-780). The remedy existed in the service the whole time and the
        # API threw it away.
        raise HTTPException(409, {"message": str(e), "hint": e.hint} if e.hint else str(e))
    events_svc.record_user(db, user, action="assign_role", target_type="agent",
                           target_id=agent_id, project_id=agent.project_id,
                           meta={"role": body.role, "reason": body.reason})
    db.commit()
    return {"agent_id": updated.id, "active_role": updated.active_role,
            "assigned_at": updated.role_assigned_at.isoformat()
            if updated.role_assigned_at else None,
            "takes_effect": "on the agent's next poll"}


@router.post("/agents/{agent_id}/dismiss")
def dismiss_agent(agent_id: str, body: DismissIn, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """Hide an agent from the roster. Never deletes — see the model."""
    from app.models import Agent

    row = db.get(Agent, agent_id)
    if row is None:
        raise HTTPException(404, "no such agent")
    authz.require_writable(db, user.id, row.project_id)
    try:
        out = fleet_svc.dismiss_agent(db, agent_id=agent_id, undo=body.undo)
    except ValueError as e:
        raise HTTPException(409, str(e))
    events_svc.record_user(db, user, action="dismiss_agent" if not body.undo else "restore_agent",
                           target_type="agent", target_id=agent_id, project_id=row.project_id)
    return {"id": out.id, "dismissed": out.dismissed_at is not None}


@router.get("/end-wave")
def preview_end_wave(project_id: str | None = None, wave: str | None = None,
                     db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """What ending the wave would destroy, so the confirm can name it.

    A confirm reading "are you sure?" teaches people to click through it. One reading "revoke
    4 keys, release 3 leases?" is a decision.
    """
    authz.require_readable(db, user.id, project_id)
    return fleet_svc.end_wave_preview(db, project_id=project_id, wave=wave)


class EndWaveIn(BaseModel):
    project_id: str | None = None
    wave: str | None = None


@router.post("/end-wave")
def end_wave(body: EndWaveIn, db: Session = Depends(get_db),
             user: User = Depends(get_current_user)):
    """Revoke this wave's keys and release everything they hold. A hard stop.

    Only keys carrying a `fleet_wave` tag are touched — a hand-minted credential is somebody's
    long-lived key and revoking it would be a surprise this button never promised.
    """
    authz.require_writable(db, user.id, body.project_id)
    out = fleet_svc.end_wave(db, project_id=body.project_id, wave=body.wave)
    events_svc.record_user(db, user, action="end_fleet_wave", target_type="project",
                           target_id=body.project_id or "", project_id=body.project_id,
                           meta=out)
    return out


# ---- PRD-37: harness preferences and fleet policy -----------------------------------------
#
# The server stores and serves; the supervisor resolves. These routes exist for the Fleet
# view. A profile is the CALLER's own — there is no route that edits somebody else's taste.
# Policy is a project setting and takes the project's write gate, like every other one.

class ProfileIn(BaseModel):
    project_id: str | None = None
    defaults: list[str] = []
    weights: dict[str, float] = {}
    excludes: list[str] = []
    budget_tokens: int | None = None
    mix: dict[str, float] | None = None
    ladder: list[str] | None = None


class PolicyIn(BaseModel):
    project_id: str
    local_only: bool = False
    reviewer_cross_vendor: bool = False
    allowed_harnesses: list[str] = []
    caps: dict | None = None
    cluster_ceiling: dict | None = None
    ladder: list[str] | None = None
    routing_mode: str = "next_available"
    subscription_order: list[str] | None = None
    #: GRPH-1713: `{rung: {"order": [...], "tie_break": ...}}` — a preference within each rung.
    rung_preference: dict | None = None
    tie_break: str | None = None
    when_exhausted: str | None = None


@router.get("/profile")
def read_profile(project_id: str | None = None, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """The caller's default and project override side by side, plus which one is in force."""
    if project_id:
        authz.require_readable(db, user.id, project_id)
    return fleet_profiles.both(db, user.id, project_id)


@router.put("/profile")
def write_profile(body: ProfileIn, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    if body.project_id:
        authz.require_readable(db, user.id, body.project_id)
    try:
        row = fleet_profiles.set_profile(db, user_id=user.id, project_id=body.project_id,
                                         defaults=body.defaults, weights=body.weights,
                                         excludes=body.excludes,
                                         budget_tokens=body.budget_tokens,
                                         mix=body.mix, ladder=body.ladder)
    except fleet_profiles.ProfileInvalid as e:
        raise HTTPException(422, str(e))
    events_svc.record_user(db, user, action="set_fleet_profile", target_type="fleet_profile",
                           target_id=row.id, project_id=body.project_id,
                           meta={"scope": "project" if body.project_id else "default"})
    return fleet_profiles.summary(row)


@router.delete("/profile")
def delete_profile(project_id: str | None = None, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    if project_id:
        authz.require_readable(db, user.id, project_id)
    cleared = fleet_profiles.clear_profile(db, user_id=user.id, project_id=project_id)
    if cleared:
        events_svc.record_user(db, user, action="clear_fleet_profile", target_type="fleet_profile",
                               target_id=user.id, project_id=project_id,
                               meta={"scope": "project" if project_id else "default"})
    return {"cleared": cleared}


@router.get("/policy")
def read_policy(project_id: str, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id)
    return {"project_id": project_id, "policy": fleet_profiles.policy_of(db, project_id),
            "writable": authz.can_write(db, user.id, project_id)}


@router.put("/policy")
def write_policy(body: PolicyIn, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Full replace: clients send the WHOLE policy, and any key left out is cleared.
    Read it, change what you mean to, and PUT it all back."""
    authz.require_writable(db, user.id, body.project_id)
    project = db.get(Project, body.project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    try:
        policy = fleet_profiles.set_policy(db, project, body.model_dump(exclude={"project_id"}))
    except fleet_profiles.ProfileInvalid as e:
        raise HTTPException(422, str(e))
    events_svc.record_user(db, user, action="set_fleet_policy", target_type="project",
                           target_id=body.project_id, project_id=body.project_id,
                           meta={"policy": policy})
    return {"project_id": body.project_id, "policy": policy}


# ---- GRPH-2394: the drain record ---------------------------------------------------------------
#
# A person reads the project's drains and sets a drain's own caps here. Adding or removing a
# SCOPE is `add_to_drain` / `remove_from_drain` over MCP, planner-only — the refusals
# (unapproved PRD, gaps, another drain, another repo) live in `services/drains.py` either way.

@router.get("/drains")
def list_drains(project_id: str, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id)
    from app.services import drains as drains_svc
    return {"project_id": project_id, "drains": drains_svc.list_drains(db, project_id)}


@router.put("/drains/{drain}")
def write_drain(drain: str, body: dict, project_id: str, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """Create-or-update a drain's own settings: `max_workers`, `spend_cap` (tokens per
    rolling 24h), `merge`, `tiers`, `allows`. Only the fields sent change; an unknown field is
    a 422 naming it, never dropped."""
    authz.require_writable(db, user.id, project_id)
    from app.services import drains as drains_svc
    try:
        out = drains_svc.update_settings(db, project_id=project_id, ref=drain, settings=body,
                                         created_by=user.id)
    except drains_svc.DrainRefused as e:
        raise HTTPException(422, str(e))
    events_svc.record_user(db, user, action="set_drain", target_type="drain",
                           target_id=out["id"], project_id=project_id,
                           meta={"settings": body})
    return out


class MergerLeaseIn(BaseModel):
    """One Merger's ask for its drain's merger lease (GRPH-2398, P122 "Merge and review").

    Names the drain, or the scope the Merger was started on (`--prd` / `--line`); `release`
    gives the lease back. The answer's `held` is whether this agent may merge now."""

    #: The drain's project; omitted, the key's own (a supervisor started without `--project`).
    project_id: str | None = None
    agent_id: str
    drain: str | None = None
    scope: str | None = None
    release: bool = False


@router.post("/merger-lease")
def post_merger_lease(body: MergerLeaseIn, db: Session = Depends(get_db),
                      key: ApiKey = Depends(_fleet_key)):
    """Elect the drain's one merger: grant, renew or release, by one conditional write.

    Authenticated by the key, like `/unstick`: it is the supervisor's coordination with the
    other hosts on its drain, not an agent's act, so not an MCP tool (PRD-22 §4). A project
    this key cannot write answers 404, the same as one that does not exist; an agent that is
    not on this key is a 422, so one key cannot hold the lease in another key's name.
    """
    from app.services import drains as drains_svc

    # The project first: a stranger is a 404 whatever else the body says or leaves out.
    pid = _watcher_project(db, key, body.project_id)
    if not (body.drain or "").strip() and not (body.scope or "").strip():
        raise HTTPException(422, "name the drain, or the scope the merger runs on")
    try:
        agent = fleet_svc.minter_for(db, body.agent_id or "", key)
    except fleet_svc.NotYourAgent as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        # Every project the key may write is its standing for a scope: a drain holds PRDs of
        # sibling projects on one repo, and the scope's drain is elected whichever holds it.
        return drains_svc.merger_lease(db, project_id=pid, agent_id=agent,
                                       drain_ref=body.drain or "", scope_ref=body.scope or "",
                                       release=body.release,
                                       allowed_project_ids=authz.key_writable_ids(db, key))
    except drains_svc.DrainRefused as exc:
        raise HTTPException(422, str(exc)) from exc
    except drains_svc.DrainNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


class ClusterLeaseIn(BaseModel):
    """One host's ask for a cluster of its drain (GRPH-2411, P122 "Outposts").

    `items` is the whole cluster: granted whole or refused whole. `takeover` takes items whose
    holder's lease lapsed with a branch, after the caller checked that branch did not move;
    `hold` (with `reason`) holds them for a person because it did, and `branch` names the moved
    branch so only the items whose lease names it are held (GRPH-2677); `release` gives them
    back."""

    project_id: str | None = None
    agent_id: str
    drain: str
    items: list[str]
    host: str = ""
    takeover: bool = False
    release: bool = False
    hold: bool = False
    reason: str = ""
    branch: str = ""
    #: GRPH-2594. Public scope keys this ask may seat. Empty seats whatever the host
    #: declared; together with a declaration, the limit is the intersection.
    scopes: list[str] = []


@router.post("/cluster-lease")
def post_cluster_lease(body: ClusterLeaseIn, db: Session = Depends(get_db),
                       key: ApiKey = Depends(_fleet_key)):
    """Grant a cluster to one host only, or hold a lapsed one for a person.

    Authenticated by the key, like `/merger-lease`: the supervisor's coordination with the
    other hosts on its drain, not an agent's act (PRD-22 §4). A project this key cannot write
    is 404; an agent that is not on this key is a 422.
    """
    from app.services import drains as drains_svc

    pid = _watcher_project(db, key, body.project_id)
    try:
        agent = fleet_svc.minter_for(db, body.agent_id or "", key)
    except fleet_svc.NotYourAgent as exc:
        raise HTTPException(422, str(exc)) from exc
    allowed = authz.key_writable_ids(db, key)
    try:
        if body.hold:
            return drains_svc.hold_lapsed(db, project_id=pid, agent_id=agent,
                                          drain_ref=body.drain, items=body.items,
                                          reason=body.reason, branch=body.branch,
                                          allowed_project_ids=allowed)
        return drains_svc.cluster_lease(db, project_id=pid, agent_id=agent,
                                        drain_ref=body.drain, items=body.items,
                                        host=body.host, takeover=body.takeover,
                                        release=body.release, allowed_project_ids=allowed,
                                        scopes=body.scopes)
    except drains_svc.DrainRefused as exc:
        raise HTTPException(422, str(exc)) from exc
    except drains_svc.DrainNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


class DrainHostIn(BaseModel):
    """One host's cycle on its drain (GRPH-2411): its capacity, adapters and seats, and the
    leased items it still builds (`{"item", "branch", "head"}`); every other lease of this
    agent on the drain is given back. `host_id` (GRPH-2596) is the id the host saved;
    absent means an older client, which is still one row per hostname.

    `capabilities` is what this cycle measured (adapter names plus `gh` and/or `push`).
    Omit it and the stored list is left as it was. `renew_leases` false writes the host
    row without touching cluster leases. `update_offer` false leaves capacity, adapters
    and seats as stored. `scopes` (GRPH-2594) is replaced every cycle; empty or omitted
    seats the whole record. `reservation_waits` (GRPH-2612) is omitted when this post
    did not measure, so a stamp does not wipe a summary already stored. Name `drain`,
    or `scope` when this key cannot name the drain.
    """

    project_id: str | None = None
    agent_id: str
    drain: str = ""
    scope: str = ""
    host: str
    host_id: str | None = None
    # The secret the last accepted declaration of host_id returned. A restart sends it
    # so the saved id is kept while the old row is still live. Absent: no proof.
    host_proof: str | None = None
    capacity: int | None = None
    adapters: list[str] = []
    seats: int = 0
    keep: list[dict] = []
    #: GRPH-2594. Public scope keys this host may seat. Empty or omitted seats the
    #: whole record, and replaces whatever the previous cycle stored.
    scopes: list[str] = []
    # GRPH-2612. Not typed as `dict`: a bad shape must not 422 the host post. The
    # service skips it, renews the leases, and says the waits were left as they were.
    reservation_waits: Any = None
    # GRPH-2633. The last GitHub rate-limit event per identity this host saw. Omitted
    # when this post did not measure, so a stamp does not wipe a budget already stored.
    # Not typed as `dict`: a bad shape must not 422 the host post.
    github_rate_limits: Any = None
    #: None: the field was omitted. [] is a declaration that measured none.
    capabilities: list[str] | None = None
    renew_leases: bool = True
    update_offer: bool = True


@router.post("/drain-host")
def post_drain_host(body: DrainHostIn, db: Session = Depends(get_db),
                    key: ApiKey = Depends(_fleet_key)):
    """Declare this host on its drain and renew the cluster leases it still builds."""
    from app.services import drains as drains_svc

    pid = _watcher_project(db, key, body.project_id)
    try:
        agent = fleet_svc.minter_for(db, body.agent_id or "", key)
    except fleet_svc.NotYourAgent as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        return drains_svc.declare_host(
            db, project_id=pid, agent_id=agent, drain_ref=body.drain or "",
            scope_ref=body.scope or "", host=body.host, host_id=body.host_id,
            host_proof=body.host_proof, capacity=body.capacity,
            adapters=body.adapters, seats=body.seats, keep=body.keep,
            scopes=body.scopes, reservation_waits=body.reservation_waits,
            github_rate_limits=body.github_rate_limits,
            capabilities=body.capabilities, renew_leases=body.renew_leases,
            update_offer=body.update_offer,
            allowed_project_ids=authz.key_writable_ids(db, key))
    except drains_svc.DrainRefused as exc:
        raise HTTPException(422, str(exc)) from exc
    except drains_svc.DrainNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


class GithubTokenIn(BaseModel):
    """A drain host's ask for a GitHub installation token (GRPH-2632, P134).

    The repository is the drain's own pinned one — a host cannot ask for a repository its
    drain does not cover. `host` is the hostname it declares with; `host_id` the saved id,
    when it has one. Name `drain`, or `scope` when this key cannot name the drain.
    """

    project_id: str | None = None
    agent_id: str
    drain: str = ""
    scope: str = ""
    host: str
    host_id: str | None = None


@router.post("/github-token")
def post_github_token(body: GithubTokenIn, db: Session = Depends(get_db),
                      key: ApiKey = Depends(_fleet_key)):
    """Mint one repository-scoped installation token for this drain host.

    Authenticated by the drain credential, like `/drain-host`: the supervisor's coordination
    with the box, not an agent's act (PRD-22 §4). No credential is a 401; a project this key
    cannot write is a 404; an agent not on this key a 422. A box with no App, or a repository
    the App does not reach, is a 422 naming which. The body's `holder` says whether the host may
    fall back to the person's login: null (no holder at all) is the only answer that lets it;
    a named holder that gave no token means `gh` is not run as the person (GRPH-2874).
    The token is returned to the asking host only and recorded encrypted until it expires.
    """
    from app.services import drains as drains_svc

    pid = _watcher_project(db, key, body.project_id)
    try:
        agent = fleet_svc.minter_for(db, body.agent_id or "", key)
    except fleet_svc.NotYourAgent as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        return drains_svc.grant_github_token(
            db, project_id=pid, agent_id=agent, api_key_id=key.id,
            drain_ref=body.drain or "", scope_ref=body.scope or "", host=body.host,
            host_id=body.host_id, allowed_project_ids=authz.key_writable_ids(db, key))
    except drains_svc.HolderRefused as exc:
        # GRPH-2874. A holder exists and gave no token: `holder` names it, and the host
        # does not fall back to the person's `gh` login.
        return JSONResponse(status_code=422,
                            content={"detail": str(exc), "holder": exc.holder})
    except drains_svc.DrainRefused as exc:
        if str(exc) == drains_svc.NO_GITHUB_HOLDER:
            # No holder at all: `holder: null` is the one answer the host may fall back on.
            return JSONResponse(status_code=422, content={"detail": str(exc), "holder": None})
        raise HTTPException(422, str(exc)) from exc
    except drains_svc.DrainNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/gitlab-token")
def post_gitlab_token(body: GithubTokenIn, db: Session = Depends(get_db),
                      key: ApiKey = Depends(_fleet_key)):
    """The installation holder's GitLab token for this drain host's repository (GRPH-2862).

    Same credential and body as `/github-token`. A repository on no GitLab host, no GitLab
    installation granted on it, or a holder that gives no token (`gitlab_token_missing`,
    `gitlab_token_unavailable`, …) is a 422 naming the holder and why; the host does not fall
    back to `gh`. The token is returned to the asking host only.
    """
    from app.services import drains as drains_svc

    pid = _watcher_project(db, key, body.project_id)
    try:
        agent = fleet_svc.minter_for(db, body.agent_id or "", key)
    except fleet_svc.NotYourAgent as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        return drains_svc.grant_gitlab_token(
            db, project_id=pid, agent_id=agent, api_key_id=key.id,
            drain_ref=body.drain or "", scope_ref=body.scope or "", host=body.host,
            host_id=body.host_id, allowed_project_ids=authz.key_writable_ids(db, key))
    except drains_svc.DrainRefused as exc:
        raise HTTPException(422, str(exc)) from exc
    except drains_svc.DrainNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


class DrainCycleIn(BaseModel):
    """One finished cycle on a host of a drain (GRPH-2627).

    `stalled` is required: omitting it is not a clean cycle. `channel` is `beta`,
    `stable`, or empty when the box has not been set. Versions are the exact strings
    that cycle ran."""

    project_id: str | None = None
    agent_id: str
    drain: str
    host: str
    host_id: str | None = None
    fleet_version: str = ""
    box_version: str = ""
    cli_version: str = ""
    stalled: bool
    channel: str = ""


@router.post("/drain-cycle")
def post_drain_cycle(body: DrainCycleIn, db: Session = Depends(get_db),
                     key: ApiKey = Depends(_fleet_key)):
    """Record a finished cycle: the versions it ran, and whether it stalled."""
    from app.services import drains as drains_svc

    pid = _watcher_project(db, key, body.project_id)
    try:
        fleet_svc.minter_for(db, body.agent_id or "", key)
    except fleet_svc.NotYourAgent as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        return drains_svc.record_cycle(
            db, project_id=pid, drain_ref=body.drain, host=body.host, host_id=body.host_id,
            fleet_version=body.fleet_version, box_version=body.box_version,
            cli_version=body.cli_version, stalled=body.stalled, channel=body.channel)
    except drains_svc.DrainRefused as exc:
        raise HTTPException(422, str(exc)) from exc
    except drains_svc.DrainNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/drain-cycles")
def get_drain_cycles(project_id: str | None = None, db: Session = Depends(get_db),
                     who=Depends(_fleet_user_or_key)):
    """Finished cycles on this project's drains. `governed` is true because this looked.

    An empty list means nothing has been recorded. That is not a clean cycle.

    Same credential split as the other fleet watcher reads (`GET /watchers/paused`):
    a person names `project_id` and needs read on it; a key reads a project it can
    write, defaulting to its own. Either refusal is 404, the same answer as a
    project that does not exist. API-key-only answered 401 to a session, which the
    cross-org read sweep treats as a leak.

    A key limited to one PRD reads only the cycles of the drain holding that PRD, and the
    answer's `scoped_to_prd` names it.
    """
    from app.services import drains as drains_svc

    if isinstance(who, ApiKey):
        pid = _watcher_project(db, who, project_id)
        return drains_svc.list_cycles(db, pid, prd_id=who.prd_id or None)
    if project_id is None:
        raise HTTPException(422, "project_id is required")
    authz.require_readable(db, who.id, project_id)
    return drains_svc.list_cycles(db, project_id)


# ---- GRPH-1003: the tier map -----------------------------------------------------------------
#
# Which model each harness runs when. The design draws this as an editable panel and what
# shipped beside it was a read-only catalog, so the map was retuned by hand in
# `fleet/src/gbfleet/matrix.toml` — package data inside the published wheel, which meant a
# deployment could not retune its own fleet without a release.
#
# These three routes are that release valve, and the packaged matrix stays the DEFAULT: an
# override layers on top of it and clearing one falls back to it, never to empty.

class TierCellIn(BaseModel):
    harness: str
    tier: str
    #: Empty or null CLEARS this cell, which is a different act from omitting it only in that
    #: omitting it clears it too — PUT replaces the map, so what the body does not carry is
    #: what the operator does not want.
    model: str | None = None


class TierMapIn(BaseModel):
    project_id: str
    cells: list[TierCellIn] = []


@router.get("/tier-map")
def read_tier_map(project_id: str, db: Session = Depends(get_db),
                  who=Depends(_fleet_user_or_key)):
    """The harness × tier map: packaged model, stored override, what the fleet will run.

    Its own route rather than only a key on `/fleet` because the panel saves and re-reads the
    map without wanting the roster, the review queue and the cluster board with it.

    Either credential (GRPH-2281): a bench or drain reads each cell's `availability` before it
    spawns, with the fleet's agent key, and that key already reads this map on `fleet_status`.
    A user is gated by `require_readable`; a key by the projects it can write. 404 either way.
    Writing the map stays user-only.
    """
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "no such project")
    return fleet_matrix.payload(db, project_id)


@router.put("/tier-map")
def write_tier_map(body: TierMapIn, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """Save the tier map. Takes the project's WRITE gate: this changes how a wave routes.

    422 names the cell it refuses and writes nothing — a model the catalog does not carry for
    that harness and tier is refused because an override pins a committed row, and inventing
    one here would hand the resolver a model no status describes.
    """
    authz.require_writable(db, user.id, body.project_id)
    try:
        out = fleet_matrix.set_overrides(db, body.project_id,
                                         [c.model_dump() for c in body.cells])
    except fleet_matrix.TierMapInvalid as e:
        raise HTTPException(422, str(e))
    events_svc.record_user(db, user, action="set_tier_map", target_type="project",
                           target_id=body.project_id, project_id=body.project_id,
                           meta={"overridden": out["overridden"],
                                 "cells": sum(1 for c in out["cells"] if c["overridden"])})
    return out


@router.delete("/tier-map")
def clear_tier_map(project_id: str, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """Clear every override. Returns the PACKAGED map, which is never empty.

    The reply is the point: a clear that answered with an empty cell list would tell the
    operator their deployment can now route nothing, and the truth is that it routes exactly
    what the committed matrix says.
    """
    authz.require_writable(db, user.id, project_id)
    out = fleet_matrix.clear_overrides(db, project_id)
    events_svc.record_user(db, user, action="clear_tier_map", target_type="project",
                           target_id=project_id, project_id=project_id, meta={})
    return out


class AttemptIn(BaseModel):
    """The supervisor's post, in either of its two shapes (PRD-38 D3).

    Every field optional because the two shapes share one route: at launch the supervisor
    names the seat and what it resolved; at exit it names the delegation and what the run
    cost. Nothing here is required together with anything else except an address — a post
    that names neither has nowhere to land.
    """

    # --- the address ---
    # A launch post knows the code it is about to hand a child; an exit post knows the seat's
    # ROW id, read off the roster when the child registered, and typically not the delegation.
    enrolment_code: str | None = None
    enrolment_id: str | None = None
    delegation_id: str | None = None
    # --- the launch shape ---
    winner: str | None = None
    runner_up: str | None = None
    source: str | None = None
    adapter: str | None = None
    #: PRD-37 D8's explanation, recorded so a recommendation can replay it (PRD-38 D7).
    resolution: dict | None = None
    # --- the exit shape ---
    binary_version: str | None = None
    turns_used: int | None = None
    turn_budget: int | None = None
    wall_seconds: int | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    #: GRPH-2715. `ledger` or `stream`. Anything else is stored as null, so a typo
    #: cannot become a third source. Absent does not clear a value already stored.
    token_source: str | None = Field(default=None, max_length=16)
    exit_meaning: str | None = None
    #: The supervisor put this attempt's branch on the remote (GRPH-754). Until it does, the
    #: server withholds the item from `claim_review` — an item is not reviewable until its
    #: work is reachable.
    branch_published: bool | None = None
    #: PRD-41 S1: the supervisor's diff against the base, and malformed-tool count when
    #: the adapter can see them. Null is not zero (PRD-38 D3).
    diff_shape: dict | None = None
    tool_errors: int | None = None
    #: GRPH-2449: the adapter's own session id for this child and when its last turn ended,
    #: so a drain restarted between a bounce and the rework resumes that exact session. Read
    #: back on the item's brief as `session`.
    session_id: str | None = Field(default=None, max_length=128)
    last_turn_at: datetime | None = None
    #: GRPH-3101: the saved host id of the machine that ran `session_id`. Read back as
    #: `session.host`; absent from an older `gbfleet`, which reads as not recorded.
    session_host: str | None = Field(default=None, max_length=64)
    #: GRPH-2447: on the LAUNCH shape, the adapter session this child was started to resume.
    #: The item's resume count is read from these, so a drain restart does not reset it.
    resumed_session: str | None = Field(default=None, max_length=128)
    #: GRPH-3731: on the EXIT shape, the text the fleet added when it started the child.
    #: The server adds its brief and removes the access key and the seat token. Absent from
    #: an older `gbfleet`, which reads as not recorded.
    instructions: str | None = Field(default=None, max_length=200_000)
    #: GRPH-2447: on the EXIT shape, the adapter's own "context is full" signal. The rework
    #: after a true one starts fresh.
    context_full: bool | None = None
    #: GRPH-2662. What the vendor's usage record says ran. Beside the declared model,
    #: which this post does not set. Absent is not the request.
    served_model: str | None = Field(default=None, max_length=64)
    #: GRPH-2715. `gbfleet qwen-ledger` sets this so a days-later token fill does not
    #: move `reported_at`. Absent or false is an ordinary exit post.
    backfill: bool | None = None
    #: GRPH-2981. Seconds spent preparing the worktree and running declared tests. Absent
    #: from an older `gbfleet`, which reads as not measured.
    setup_seconds: float | None = Field(default=None, ge=0, le=86400)
    test_seconds: float | None = Field(default=None, ge=0, le=86400)


@router.post("/attempts")
def post_attempt(body: AttemptIn, request: Request, db: Session = Depends(get_db),
                 key: ApiKey = Depends(_fleet_key)):
    """What only the supervisor knows, posted twice per child (PRD-38 D3).

    **Authenticated by the key, not by a session**, because the caller is a supervisor process
    and not a human — the same shape `learning_loop` and the sync routes already use. It wants
    WRITE on the project, since a read-only credential has no business adding measurements to
    somebody's cells.

    There is no ordering requirement against the server's own derivation: whichever arrives
    first creates the row, and `harness.derive` fills its half whenever the outcome lands. A
    post for a delegation this key cannot read answers 404 rather than 403 — a key must not be
    able to learn that an id exists by the shape of its refusal.
    """
    if not (body.enrolment_code or body.enrolment_id or body.delegation_id):
        raise HTTPException(
            422, "an attempt post names an enrolment_code, an enrolment_id or a delegation_id")
    target = harness_svc.target_for(db, enrolment_code=body.enrolment_code,
                                    enrolment_id=body.enrolment_id,
                                    delegation_id=body.delegation_id)
    if target is None or target.project_id not in authz.key_writable_ids(db, key):
        raise HTTPException(404, "no such attempt")
    if key.review_seat_id and (target.seat is None or target.seat.id != key.review_seat_id):
        # GRPH-3087. A review-seat key records only its own child's attempt; any other
        # address answers as one that does not exist.
        raise HTTPException(404, "no such attempt")
    if body.enrolment_code:
        row = harness_svc.record_launch(db, target=target, winner=body.winner,
                                        runner_up=body.runner_up, source=body.source,
                                        adapter=body.adapter, resolution=body.resolution,
                                        resumed_session=body.resumed_session)
    else:
        row = harness_svc.record_exit(db, target=target, values={
            "binary_version": body.binary_version, "turns_used": body.turns_used,
            "turn_budget": body.turn_budget, "wall_seconds": body.wall_seconds,
            "tokens_in": body.tokens_in, "tokens_out": body.tokens_out,
            "token_source": ((body.token_source or "").strip()
                             if (body.token_source or "").strip() in {"ledger", "stream"}
                             else None),
            "exit_meaning": body.exit_meaning, "adapter_launched": body.adapter,
            "branch_published_at": (harness_svc.published_now()
                                    if body.branch_published else None),
            "diff_shape": body.diff_shape, "tool_errors": body.tool_errors,
            "session_id": (body.session_id or "").strip() or None,
            "last_turn_at": harness_svc._aware(body.last_turn_at),
            "session_host": (body.session_host or "").strip() or None,
            "context_full": body.context_full,
            "served_model": (body.served_model or "").strip() or None,
            "setup_seconds": body.setup_seconds, "test_seconds": body.test_seconds,
        }, backfill=bool(body.backfill))
        if (body.instructions or "").strip():
            harness_svc.keep_instructions(
                db, target=target, fleet_text=body.instructions,
                secrets=[request.headers.get("x-api-key"),
                         request.headers.get("authorization")])
    db.commit()
    # 202 means stored but not yet counted, and it is the honest answer to every post that
    # arrives before the outcome does — which a launch post always is. The runtime facts are
    # true whether or not an outcome ever follows; the supervisor must not read "stored" as
    # "in the numbers".
    if row.derived_at is None:
        return JSONResponse(status_code=202, content=harness_svc.row_dict(row))
    return harness_svc.row_dict(row)


@router.get("/spend-limits")
def get_spend_limits(project_id: str | None = None, db: Session = Depends(get_db),
                     who=Depends(_fleet_user_or_key)):
    """The deployment and org ceilings a standing watcher reads once a cycle (GRPH-2746).

    The same two numbers a drain's spend block is bound by (`project_spend_limits`). Null is
    "looked, and none is stated", never "not read" — a failed call is the unread answer, and
    the watcher starts nothing that cycle. This route reads no items: spend in the window
    stays on `/watcher-attempts`. A drain run does not call it; drain limits still ride on
    the drain record.

    Same credential split as `GET /drain-cycles`: a person names `project_id` and needs read
    on it; a key reads a project it can write, defaulting to its own. Either refusal is 404,
    the same answer as a project that does not exist. API-key-only answered 401 to a session,
    which the cross-org read sweep treats as a leak.
    """
    from app.services.drains import project_spend_limits

    if isinstance(who, ApiKey):
        pid = _watcher_project(db, who, project_id)
    else:
        if project_id is None:
            raise HTTPException(422, "project_id is required")
        authz.require_readable(db, who.id, project_id)
        pid = project_id
    got = project_spend_limits(db, pid)
    return {"project_id": pid, "deployment": got["deployment"], "org": got["org"],
            "org_basis": got["org_basis"]}


@router.get("/watcher-attempts")
def get_watcher_attempts(since: datetime, wave_prefix: str, db: Session = Depends(get_db),
                         key: ApiKey = Depends(_fleet_key)):
    """The attempt records of children ONE standing watcher started, since `since`
    (GRPH-2288). The watcher's 24-hour spend window is read from here.

    Only finished children appear, and only ones whose seat's wave starts with `wave_prefix`
    (the tag the watcher stamps on its children; for `watch-stuck-`, also the `unstick:`
    seats this route's sibling `/unstick` mints, GRPH-2309) and was minted by an agent on
    THIS key, so a
    credential cannot read another watcher's spend and a person's own drain on the same key
    does not count against a watcher's cap.
    """
    if not wave_prefix.strip():
        raise HTTPException(422, "wave_prefix names the watcher whose children to read")
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return {"attempts": harness_svc.watcher_attempts(db, key, since, wave_prefix)}


@router.get("/qwen-unreported")
def get_qwen_unreported(since: datetime, db: Session = Depends(get_db),
                        key: ApiKey = Depends(_fleet_key)):
    """qwen-code attempts on this key's project whose token counts are still null,
    reported at or after `since` (GRPH-2715).

    `gbfleet qwen-ledger` reads this and posts the sums through `POST /attempts`.
    A key with no project gets an empty list: this looked, and that key is not
    scoped to a project, which is a different answer from "nothing was unreported"
    only in that nothing is listed. Null tokens stay null here.
    """
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return {"attempts": harness_svc.unreported_qwen_attempts(db, key, since)}


class ObservationIn(BaseModel):
    """Facts about a tree the supervisor cut (GRPH-975). Not an evidence array.

    The server composes the note or the url receipt. Accepting `evidence` here would let
    a child that holds the wave key post an attestation, which is the write this route
    exists to avoid making. `lease` (GRPH-1116) is the keep-alive on this route: the
    agent whose pid is alive, the branch, and an optional commit. `pushed_head`
    (GRPH-973) is still refused — not stored, and not given a second path.
    """

    item_id: str = ""
    kind: str
    branch: str = ""
    base: str | None = None
    url: str | None = None
    commit: str | None = None
    reason: str | None = None
    agent_id: str | None = None
    #: Enrolment codes for `kind="seats"`, the start-up check (GRPH-1648). Nothing written.
    seats: list[str] | None = None
    #: `kind="rule_would_have"` (GRPH-1778): the observing rule and the outcome it would have had.
    rule_id: str | None = None
    outcome: str | None = None
    #: GRPH-2611. The pushed diff. Absent — not empty — means it could not be read.
    diff: ReservationDiff | None = None
    #: `kind="pieces"` (GRPH-2840): attempts at a block's pieces, as `services/pieces.py`
    #: documents them. Idempotent by attempt id.
    pieces: list[dict] | None = None


@router.post("/observations")
def post_observation(body: ObservationIn, db: Session = Depends(get_db),
                     key: ApiKey = Depends(_fleet_key)):
    """A base, a draft PR, a salvage, a withheld proposal, or a lease keep-alive.

    **Authenticated by the key, not by a session**, same as `POST /attempts`. A credential
    that is not a supervisor key is 403: planner must be in its ceiling, and it must carry
    a fleet wave or be the project-scoped key `gban setup` mints. A write about an item
    that key's seats did not cut is 404, the same answer as an item the key cannot see —
    the refusal must not say which.
    """
    try:
        out = fleet_svc.record_observation(
            db, key, item_key=body.item_id, kind=body.kind, branch=body.branch,
            base=body.base, url=body.url, commit=body.commit, reason=body.reason,
            agent_id=body.agent_id, seats=body.seats,
            rule_id=body.rule_id, outcome=body.outcome,
            diff=body.diff.model_dump() if body.diff is not None else None,
            pieces=body.pieces,
        )
    except fleet_svc.ObservationError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    db.commit()
    return out


class SeatLaunchIn(BaseModel):
    """What a supervisor is about to start on one seat (GRPH-3117)."""

    enrolment_code: str
    vendor: str | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=128)
    tier: str | None = Field(default=None, max_length=32)
    effort: str | None = Field(default=None, max_length=32)
    host: str | None = Field(default=None, max_length=128)


@router.post("/seat-launches")
def post_seat_launch(body: SeatLaunchIn, db: Session = Depends(get_db),
                     key: ApiKey = Depends(_fleet_key)):
    """The vendor, model, tier and host `gbfleet` launches on a seat, before its child registers.

    Authenticated by the key, like `/attempts`, and only the key of the seat's minter: any
    other caller gets the 404 an unknown code gets. A seat already registered on is 409.
    """
    if fleet_svc.project_of_enrolment_code(
            db, body.enrolment_code) not in authz.key_writable_ids(db, key):
        raise HTTPException(404, "no such seat")
    try:
        out = fleet_svc.record_seat_launch(
            db, key, code=body.enrolment_code,
            launched=body.model_dump(include=set(fleet_svc.LAUNCH_FIELDS)))
    except fleet_svc.ObservationError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    db.commit()
    return out


class DrainOpenItem(BaseModel):
    item: str
    reason: str = ""


class DrainHeldItem(BaseModel):
    """A ready ticket the drain held back (GRPH-2935): the reason kind and one sentence."""

    item: str
    kind: str = ""
    detail: str = ""


class DrainNoticeIn(BaseModel):
    """A PRD drain's outcome, posted by `until` (GRPH-1913, P99 S3)."""

    #: Required for a drain outcome; absent for a watcher's `cap` notice.
    prd: str | None = None
    outcome: str
    project_id: str | None = None
    #: For `stalled`: the open items and what holds each.
    open_items: list[DrainOpenItem] = []
    #: GRPH-2935. The ready tickets the drain held back this cycle. Absent (an older
    #: gbfleet) is "not reported", which the server keeps apart from `[]`.
    held: list[DrainHeldItem] | None = None
    #: GRPH-2399. The multi-scope drain this PRD is a scope of, when a `--drain` run posts.
    drain: str | None = None
    #: GRPH-3118. A drain's maintenance-line scope, in place of `prd`: a `working` post that
    #: only reports the drain's held set. A line is never drained or stalled, so it writes
    #: no alert.
    line: str | None = None
    #: For `cap` (GRPH-2289): the watcher's wave tag, the condition it posts once per, and
    #: the sentence to show.
    watcher: str | None = None
    condition: str = ""
    text: str = ""


@router.post("/drain-notices")
def post_drain_notice(body: DrainNoticeIn, db: Session = Depends(get_db),
                      key: ApiKey = Depends(_fleet_key)):
    """The drain's `drained` / `stalled` / `working` notice, as an alert for the PRD owner.

    Authenticated by the key, like `/attempts`. The project is the PRD record's own: a PRD that
    does not resolve in a project this key can write answers 404 and alerts no one, the same
    answer as a PRD that does not exist.
    """
    from app.services import alerts as alerts_svc
    from app.services import keys as keys_svc
    from app.services import push as push_svc

    if body.outcome == CAP_OUTCOME:
        return _post_cap_notice(body, db, key)
    if body.outcome == CAPABILITY_OUTCOME:
        return _post_capability_notice(body, db, key)
    if body.outcome == RATE_LIMIT_OUTCOME:
        return _post_rate_limit_notice(body, db, key)
    if body.outcome == REFUSED_OUTCOME:
        return _post_refused_notice(body, db, key)
    if body.outcome in WATCHER_OUTCOMES:
        return _post_watcher_notice(body, db, key)
    if body.outcome not in alerts_svc.DRAIN_OUTCOMES:
        raise HTTPException(422, "outcome is one of " + ", ".join(
            (*alerts_svc.DRAIN_OUTCOMES, CAP_OUTCOME, CAPABILITY_OUTCOME,
             RATE_LIMIT_OUTCOME, REFUSED_OUTCOME, *WATCHER_OUTCOMES)))
    if not (body.prd or "").strip() and (body.line or "").strip():
        return _post_line_held(body, db, key)
    if not (body.prd or "").strip():
        raise HTTPException(422, "prd names the drained PRD")
    writable = authz.key_writable_ids(db, key)
    if body.project_id is not None and body.project_id not in writable:
        raise HTTPException(404, "no such PRD")
    # The caller's projects, not a box-wide get: a console id such as PRD-2 is
    # shared, and db.get(Prd, id) then returns None (GRPH-2718).
    projects = [body.project_id] if body.project_id else list(writable)
    prd = keys_svc.prd_for_ref(db, (body.prd or "").strip(), projects)
    if prd is None or prd.project_id not in writable \
            or (body.project_id is not None and prd.project_id != body.project_id):
        raise HTTPException(404, "no such PRD")
    out = alerts_svc.post_drain_notice(db, prd.project_id, prd, body.outcome,
                                       [o.model_dump() for o in body.open_items],
                                       drain=(body.drain or "").strip()[:200],
                                       held=(None if body.held is None
                                             else [h.model_dump() for h in body.held]))
    # After the commit; best-effort, so a push failure never fails the notice.
    try:
        push_svc.send_for_alerts(db, out["push"])
    except Exception:  # noqa: BLE001
        db.rollback()
    # `changed` is false for a post identical to the server's last notice: the drain's
    # `--on-notify` hook runs only when it is true (GRPH-1912).
    return {"prd": prd.id, "outcome": body.outcome, "alerts": len(out["alerts"]),
            "pushed": len(out["push"]), "changed": out["changed"]}


def _post_line_held(body: DrainNoticeIn, db: Session, key: ApiKey) -> dict:
    """A line scope's notice (GRPH-3118): stores the drain's held set and nothing else.

    A line never finishes, so only `working` is taken, and it writes no drained or stalled
    alert. The line resolves in a project this key can write, else 404, as a PRD does.
    """
    from app.models import Line
    from app.services import hold_reasons as hold_svc
    from app.services import keys as keys_svc

    if body.outcome != "working":
        raise HTTPException(422, "a line scope posts only working: a line is never drained "
                                 "or stalled")
    drain = (body.drain or "").strip()[:200]
    if not drain:
        raise HTTPException(422, "drain names the drain a line scope is in")
    writable = authz.key_writable_ids(db, key)
    line = keys_svc.find(db, (body.line or "").strip(), "line")
    if not isinstance(line, Line) or line.project_id not in writable \
            or (body.project_id is not None and line.project_id != body.project_id):
        raise HTTPException(404, "no such line")
    changed = hold_svc.record_changed(
        db, line.project_id, prd_id=None, drain=drain,
        held=None if body.held is None else [h.model_dump() for h in body.held])
    db.commit()
    return {"line": line.id, "outcome": body.outcome, "alerts": 0, "pushed": 0,
            "changed": changed}


#: A standing watcher's spend-cap notice (GRPH-2289, P115 D2): watcher-scoped, no PRD, and no
#: Response Needed — hitting the cap is the limit working, not a fault.
CAP_OUTCOME = "cap"

#: A record waiting on a capability no live host declares (GRPH-2599). One notice
#: on the drain, not a status change on the items. `condition` is the capability.
CAPABILITY_OUTCOME = "capability"

#: A drain held by a GitHub rate limit (GRPH-2633). One notice on the drain, raised the
#: first time a run is held and cleared when the reset passes. `text` is the wait sentence.
RATE_LIMIT_OUTCOME = "rate_limit"


#: A watcher's start/idle/stuck notices (GRPH-2292, P115 D3), posted as `outcome`.
WATCHER_OUTCOMES = tuple(f"watcher_{e}" for e in ("started", "idle", "stuck"))
_WATCHER_VERBS = {"started": "started work on", "idle": "finished (idle) on",
                  "stuck": "is stuck on"}


def _post_watcher_notice(body: DrainNoticeIn, db: Session, key: ApiKey) -> dict:
    from app.services import alerts as alerts_svc
    from app.services import push as push_svc

    watcher = (body.watcher or "").strip()
    subject = body.condition.strip()  # the PRD or item the work is on
    event = body.outcome.removeprefix("watcher_")
    if not watcher or not subject:
        raise HTTPException(422, "a watcher notice names its watcher and the PRD or item")
    pid = _watcher_project(db, key, body.project_id)
    title = f"watcher {watcher.rstrip('-')} {_WATCHER_VERBS[event]} {subject}"
    out = alerts_svc.post_watcher_notice(db, pid, key.id, watcher, event, subject, title=title,
                                         body=(body.text.strip() or title))
    try:  # after the commit; best-effort, so a push failure never fails the notice
        push_svc.send_for_alerts(db, out["push"])
    except Exception:  # noqa: BLE001
        db.rollback()
    return {"outcome": body.outcome, "watcher": watcher, "subject": subject,
            "alerts": len(out["alerts"]), "pushed": len(out["push"]), "changed": True}


class WatcherPauseIn(BaseModel):
    project_id: str
    #: The watcher's wave tag, as `GET /api/fleet/watchers/paused` and the notices name it.
    watcher: str
    paused: bool = True


@router.put("/watchers/pause")
def put_watcher_pause(body: WatcherPauseIn, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """A person pauses or resumes a watcher from the box UI. A paused watcher starts nothing."""
    from app.services import alerts as alerts_svc

    watcher = body.watcher.strip()
    if not watcher:
        raise HTTPException(422, "watcher names the wave tag to pause")
    authz.require_writable(db, user.id, body.project_id)
    alerts_svc.set_watcher_pause(db, body.project_id, user.id, watcher, body.paused)
    events_svc.record_user(db, user, action="pause_watcher" if body.paused else "resume_watcher",
                           target_type="project", target_id=body.project_id,
                           project_id=body.project_id, meta={"watcher": watcher})
    return {"project_id": body.project_id, "watcher": watcher, "paused": body.paused}


@router.get("/watchers/paused")
def get_paused_watchers(project_id: str | None = None, db: Session = Depends(get_db),
                        actor=Depends(_fleet_user_or_key)):
    """The watcher tags paused in a project. A watcher reads this each cycle (its key's
    projects); the box UI reads it for one project."""
    from app.services import alerts as alerts_svc

    if isinstance(actor, ApiKey):
        ids = authz.key_writable_ids(db, actor)
        if project_id is not None:
            ids = [project_id] if project_id in ids else []
    else:
        if project_id is None:
            raise HTTPException(422, "project_id is required")
        authz.require_readable(db, actor.id, project_id)
        ids = [project_id]
    return {"paused": alerts_svc.paused_watchers(db, ids)}


@router.get("/watchers")
def list_watchers(project_id: str, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """The project's watchers by wave tag, for the box UI's Pause/Resume (GRPH-2307): every tag
    with a notice or a live pause, its latest notice and whether it is paused."""
    from app.services import alerts as alerts_svc

    authz.require_readable(db, user.id, project_id)
    return {"project_id": project_id, "watchers": alerts_svc.project_watchers(db, project_id)}


class WatcherReportIn(BaseModel):
    """One standing watcher cycle (GRPH-2342): its wave tag, event and `--every` seconds."""

    project_id: str | None = None
    watcher: str
    event: str
    every: int


@router.post("/watchers/report")
def post_watcher_report(body: WatcherReportIn, db: Session = Depends(get_db),
                        key: ApiKey = Depends(_fleet_key)):
    """A watcher says it ran a cycle. Home reads the stuck watcher's latest one: older than its
    own interval plus the restart margin and the stalled-drains count is unknown, never 0."""
    from app.services import alerts as alerts_svc

    watcher, event = body.watcher.strip(), body.event.strip()
    if not watcher or not event or len(watcher) > 120 or len(event) > 32:
        raise HTTPException(422, "a watcher report names its watcher tag and event")
    if body.every <= 0:
        raise HTTPException(422, "every is the watcher's interval in seconds, above zero")
    pid = _watcher_project(db, key, body.project_id)
    row = alerts_svc.record_watcher_report(db, pid, watcher, event, body.every)
    return {"project_id": pid, "watcher": watcher, "event": event, "every": row.every_seconds,
            "reported_at": row.reported_at.isoformat()}


def _watcher_project(db: Session, key: ApiKey, project_id: str | None) -> str:
    """The project a watcher notice lands in: the one named, else the key's own. A project this
    key cannot write answers 404, the same as one that does not exist."""
    pid = project_id or getattr(key, "project_id", None)
    if not pid:
        raise HTTPException(422, "project_id names the watcher's project")
    if pid not in authz.key_writable_ids(db, key):
        raise HTTPException(404, "no such project")
    return pid


def _post_capability_notice(body: DrainNoticeIn, db: Session, key: ApiKey) -> dict:
    """One notice on the drain naming the missing capability and who is waiting.

    Empty `open_items` clears it. The items' statuses are not written.
    """
    from app.services import alerts as alerts_svc

    drain = (body.drain or "").strip()
    capability = (body.condition or "").strip()
    if not drain or not capability:
        raise HTTPException(422, "a capability notice names the drain and the capability")
    pid = _watcher_project(db, key, body.project_id)
    items = []
    for row in body.open_items:
        if row.item.strip() and row.item.strip() not in items:
            items.append(row.item.strip())
    out = alerts_svc.post_capability_notice(
        db, pid, drain=drain, capability=capability, open_items=items)
    text = out["text"] or (
        f"drain {drain} no longer waits on {capability}" if not items else "")
    return {"outcome": CAPABILITY_OUTCOME, "drain": drain, "capability": capability,
            "items": items, "alerts": len(out["alerts"]), "cleared": out["cleared"],
            "posted": out["posted"], "text": text}


def _post_rate_limit_notice(body: DrainNoticeIn, db: Session, key: ApiKey) -> dict:
    """One notice on the drain naming the GitHub rate-limit wait (GRPH-2633).

    `text` is the sentence the drain composes from its active holds. Empty `text`
    clears it — the reset passed. The items' statuses are not written.
    """
    from app.services import alerts as alerts_svc

    drain = (body.drain or "").strip()
    if not drain:
        raise HTTPException(422, "a rate-limit notice names the drain")
    pid = _watcher_project(db, key, body.project_id)
    out = alerts_svc.post_rate_limit_notice(db, pid, drain=drain, text=body.text)
    return {"outcome": RATE_LIMIT_OUTCOME, "drain": drain,
            "alerts": len(out["alerts"]), "cleared": out["cleared"],
            "posted": out["posted"], "text": out["text"]}


def _post_cap_notice(body: DrainNoticeIn, db: Session, key: ApiKey) -> dict:
    from app.services import alerts as alerts_svc
    from app.services import push as push_svc

    watcher = (body.watcher or "").strip()
    condition = body.condition.strip()
    if not watcher or not condition or not body.text.strip():
        raise HTTPException(422, "a cap notice names its watcher, condition and text")
    pid = _watcher_project(db, key, body.project_id)
    title = f"watcher {watcher.rstrip('-')} paused at its spend cap"
    out = alerts_svc.post_cap_notice(db, pid, key.id, watcher, condition, title=title,
                                     body=body.text.strip())
    try:  # after the commit; best-effort, so a push failure never fails the notice
        push_svc.send_for_alerts(db, out["push"])
    except Exception:  # noqa: BLE001
        db.rollback()
    return {"outcome": CAP_OUTCOME, "watcher": watcher, "condition": condition,
            "alerts": len(out["alerts"]), "pushed": len(out["push"]), "changed": True}


#: A standing watcher's refused start (GRPH-2290, P115 D2): the server refused a PRD (or the
#: PRD listing) the watcher tried to read. Watcher-scoped and posted to the watcher's own
#: project, because a PRD outside the project resolves in no project the key can write.
REFUSED_OUTCOME = "refused"


def _post_refused_notice(body: DrainNoticeIn, db: Session, key: ApiKey) -> dict:
    from app.services import alerts as alerts_svc
    from app.services import push as push_svc

    watcher = (body.watcher or "").strip()
    text = body.text.strip()
    if not watcher or not text:
        raise HTTPException(422, "a refused notice names its watcher and text")
    pid = _watcher_project(db, key, body.project_id)
    prd = (body.prd or "").strip()
    title = (f"watcher {watcher.rstrip('-')} refused on {prd}" if prd
             else f"watcher {watcher.rstrip('-')} could not list PRDs")
    out = alerts_svc.post_refused_notice(db, pid, key.id, watcher, prd, title=title[:200],
                                         body=text)
    try:  # after the commit; best-effort, so a push failure never fails the notice
        push_svc.send_for_alerts(db, out["push"])
    except Exception:  # noqa: BLE001
        db.rollback()
    return {"outcome": REFUSED_OUTCOME, "watcher": watcher, "prd": prd or None,
            "alerts": len(out["alerts"]), "pushed": len(out["push"]),
            "changed": out["changed"]}


@router.get("/drain-notices/latest")
def get_latest_cap_notice(watcher: str, db: Session = Depends(get_db),
                          key: ApiKey = Depends(_fleet_key)):
    """A watcher's own latest cap notice and whether it has made a start since (GRPH-2289).

    The watcher keeps no memory of its own: before posting a cap notice it reads this, and
    posts only when there is none, the condition changed, or `started_since` is true. Scoped
    to the calling key, so another credential's watcher never silences this one; read across
    the projects that key can write, since the notice's scope already names the key.
    """
    from app.services import alerts as alerts_svc

    watcher = watcher.strip()
    if not watcher:
        raise HTTPException(422, "watcher names the wave tag whose notice to read")
    got = alerts_svc.latest_cap_notice(db, authz.key_writable_ids(db, key), key.id, watcher)
    if got is None:
        return {"watcher": watcher, "condition": None, "posted_at": None, "started_since": False}
    return {"watcher": watcher, "condition": got["condition"],
            "posted_at": got["posted_at"].isoformat(),
            "started_since": harness_svc.watcher_started_since(db, key, got["posted_at"], watcher)}


class UnstickIn(BaseModel):
    """One act of a `--on stuck` watcher on one drain and stuck reason (GRPH-2286, P115 D1).

    `state` reads what the server remembers for the pair; `mint` mints the one unstick seat
    (refused 409 once an attempt is recorded); `alert` posts its Response Needed once;
    `clear` takes the alert down when the reason is gone.
    """

    project_id: str
    action: str
    drain: str
    reason: str
    #: `mint`: the watcher's registered agent, recorded as the seat's minter.
    agent_id: str | None = None
    #: `alert`: the drain's PRD (key or id), when it has one, and what the person must do.
    prd: str | None = None
    text: str = ""


UNSTICK_ACTIONS = ("state", "mint", "alert", "clear")


@router.post("/unstick")
def post_unstick(body: UnstickIn, db: Session = Depends(get_db),
                 key: ApiKey = Depends(_fleet_key)):
    """The server as a stuck watcher's memory: its seat and its alert per drain and reason.

    Authenticated by the key, like `/drain-notices`. A project this key cannot write answers
    404, the same as one that does not exist. Not an MCP tool, for the reason the drain notice
    is not one: it is the supervisor's record, not an agent's act (PRD-22 §4).
    """
    from app.services import alerts as alerts_svc
    from app.services import keys as keys_svc
    from app.services import push as push_svc

    if body.action not in UNSTICK_ACTIONS:
        raise HTTPException(422, f"action is one of {', '.join(UNSTICK_ACTIONS)}")
    if not body.drain.strip() or not body.reason.strip():
        raise HTTPException(422, "drain and reason are required")
    if body.project_id not in authz.key_writable_ids(db, key):
        raise HTTPException(404, "no such project")
    pid, drain, reason = body.project_id, body.drain.strip(), body.reason.strip()
    wave = fleet_svc.unstick_wave(drain, reason)
    if body.action == "state":
        return fleet_svc.unstick_state(db, pid, drain, reason)
    if body.action == "mint":
        try:
            minter = fleet_svc.minter_for(db, body.agent_id or "", key)
        except fleet_svc.NotYourAgent as exc:
            raise HTTPException(422, str(exc)) from exc
        try:
            row, code = fleet_svc.mint_enrolment_as(
                db, minter_id=minter, project_id=pid, role="worker", api_key=key, wave=wave)
        except fleet_svc.UnstickAttemptRecorded as exc:
            return JSONResponse(status_code=409, content={
                "detail": str(exc), **fleet_svc.unstick_state(db, pid, drain, reason)})
        except authz.Forbidden as exc:
            # The credential's role ceiling, the same rule that gates the MCP tools by role.
            from app.errors import Refused

            raise Refused(403, str(exc), rule_id="review.role_gated_tools",
                          hint=getattr(exc, "hint", None)) from exc
        return {"enrolment_code": code, "seat_id": row.id, "wave": wave,
                "expires_at": row.expires_at.isoformat() if row.expires_at else None}
    if body.action == "alert":
        prd_id = None
        if body.prd:
            from app.models import Prd

            sid = keys_svc.resolve_prd_in(db, body.prd, pid)
            prd = db.get(Prd, (pid, sid)) if sid else None
            prd_id = prd.id if prd is not None else None
        text = body.text.strip() or f"{drain} is stuck ({reason})"
        out = alerts_svc.post_stuck_alert(db, pid, wave, title=f"{drain} stuck: {reason}",
                                          body=text, prd_id=prd_id)
        try:
            push_svc.send_for_alerts(db, out["push"])
        except Exception:  # noqa: BLE001 — after the commit; a push never fails the alert
            db.rollback()
        return {"drain": drain, "reason": reason, "posted": out["posted"],
                "alerts": len(out["alerts"]), "alert_open": bool(out["alerts"])}
    return {"drain": drain, "reason": reason,
            "cleared": alerts_svc.clear_stuck_alert(db, pid, wave)}


class ModelInventoryIn(BaseModel):
    """One harness's model listing on one machine (GRPH-2279).

    `models` null is unknown (the harness cannot be asked); `[]` is a harness that listed no
    models. Omitting it is unknown, not empty.
    """

    project_id: str
    machine: str
    harness: str
    binary_version: str = ""
    models: list[str] | None = None
    asked_at: datetime


@router.post("/model-inventory")
def post_model_inventory(body: ModelInventoryIn, db: Session = Depends(get_db),
                         key: ApiKey = Depends(_fleet_key)):
    """Fleet reports what a harness offers. Authenticated by the key, like `/attempts`."""
    if body.project_id not in authz.key_writable_ids(db, key):
        raise HTTPException(404, "no such project")
    try:
        out = harness_models_svc.report(
            db, body.project_id, machine=body.machine, harness=body.harness,
            binary_version=body.binary_version, models=body.models, asked_at=body.asked_at)
    except harness_models_svc.InventoryInvalid as exc:
        raise HTTPException(422, str(exc)) from exc
    db.commit()
    return out


@router.get("/model-inventory")
def read_model_inventory(project_id: str, db: Session = Depends(get_db),
                         user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id)
    return {"project_id": project_id, "inventory": harness_models_svc.inventory(db, project_id)}
