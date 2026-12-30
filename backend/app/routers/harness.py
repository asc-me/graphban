"""The Harness page's server half (PRD-38 PR 2).

One read that answers the page's whole question — how each vendor x model x capability x size
band has actually turned out, week by week, with the sample count, the sampling skew, the cost
proxy, the capability enum and the derivation's coverage attached to every number.

Session-authenticated, like the Fleet view beside it: the caller is a person deciding whether
to change a preference, not an agent working inside one. The supervisor's own view of the same
facts is `fleet_status.measured`, which it already reads, and `gbfleet doctor` prints.
"""
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.security import authz
from app.security.deps import get_agent_key, get_current_user, get_user_or_agent_key
from app.services import events as events_svc
from app.services import fleet_profiles as fleet_profiles_svc
from app.services import items as items_svc
from app.services import routing as routing_svc
from app.services import harness as harness_svc
from app.services import harness_rules
from app.services import headroom as headroom_svc
from app.services import impact as impact_svc
from app.services import quotas
from app.services import harness_surface as surface_svc

router = APIRouter(prefix="/harness", tags=["harness"])


@router.get("")
def harness_report(project_id: str | None = None, org_id: str | None = None,
                   window_days: int | None = None,
                   versions: str = Query("current", pattern="^(current|all)$"),
                   db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """Every cell in the window, with its weekly series.

    `versions=current` (the default) keeps the newest binary version per vendor+model and the
    previous one when both exist (PRD-41 D13); `versions=all` returns every version as its own
    cell, because two versions of one harness are two things and pooling them would hide a
    regression inside an average. The payload also carries `capability_set` (the §5 enum and
    family map) and `coverage` (attempts with ≥1 leaf / attempts).
    """
    if window_days is not None and (window_days < 1 or window_days > 1000):
        raise HTTPException(422, "window_days must be between 1 and 1000")
    if org_id:
        # D12: org scope is for org ADMINS. A member sees the projects they can read, one at a
        # time, which is what project scope already is.
        authz.require_org_admin(db, user.id, org_id)
        return harness_svc.org_report(db, org_id, window_days=window_days, versions=versions)
    if not project_id:
        raise HTTPException(422, "name a project_id or an org_id")
    authz.require_readable(db, user.id, project_id)
    return harness_svc.report(db, project_id, window_days=window_days, versions=versions,
                              overlay=True)


@router.get("/capacity")
def harness_capacity(project_id: str, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """PRD-62 S5: per-entitlement headroom, this week's tokens and projected exhaustion, plus
    the org rollup, for the org this project belongs to. 402 off team/enterprise."""
    authz.require_readable(db, user.id, project_id)
    org_id = quotas.org_id_for_project(db, project_id)
    quotas.require_capacity_routing(db, org_id)
    return headroom_svc.capacity(db, org_id)


@router.get("/capacity/replay")
def harness_capacity_replay(project_id: str, tie_break: str | None = None,
                            when_exhausted: str | None = None, ladder: str | None = None,
                            routing_mode: str | None = None,
                            subscription_order: str | None = None,
                            api_key_order: str | None = None, local_order: str | None = None,
                            subscription_tie_break: str | None = None,
                            api_key_tie_break: str | None = None,
                            local_tie_break: str | None = None,
                            days: int = Query(routing_svc.REPLAY_DAYS, ge=1, le=90),
                            db: Session = Depends(get_db),
                            user: User = Depends(get_current_user)):
    """GRPH-1712: re-rank this project's routing decisions of the last `days` under a draft
    policy, from the candidates each decision recorded. `ladder` and the rung orders
    (`subscription_order`, `api_key_order`, `local_order`, GRPH-1713) are comma-separated;
    `<rung>_tie_break` sets one rung's own tie-break. Rows recorded before candidates were stored come back `not_replayable`."""
    authz.require_readable(db, user.id, project_id)
    quotas.require_capacity_routing(db, quotas.org_id_for_project(db, project_id))

    def _list(v: str | None) -> list[str] | None:
        return [p for p in v.split(",") if p] if v is not None else None

    try:
        proposal = routing_svc.replay_proposal(
            tie_break=tie_break, when_exhausted=when_exhausted, ladder=_list(ladder),
            routing_mode=routing_mode, subscription_order=_list(subscription_order),
            rung_order={r: o for r, o in (("api_key", _list(api_key_order)),
                                          ("local", _list(local_order))) if o},
            rung_tie_break={r: t for r, t in (("subscription", subscription_tie_break),
                                              ("api_key", api_key_tie_break),
                                              ("local", local_tie_break)) if t})
    except fleet_profiles_svc.ProfileInvalid as e:
        raise HTTPException(422, str(e))
    return routing_svc.replay(db, project_id, proposal, days=days)


@router.get("/ladder")
def harness_ladder(project_id: str, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """The ladder in force for the caller: `policy` (rungs, removed ones marked), `override`
    (their profile ladder or null), `effective` and `refused`. Writes: PUT /api/fleet/profile."""
    authz.require_readable(db, user.id, project_id)
    return fleet_profiles_svc.ladder_read(db, project_id, user.id)


@router.get("/routing/{item_id}")
def harness_routing(item_id: str, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """Why one item was routed where it was: attempts in order and the latest verdict."""
    item = items_svc.get_item(db, item_id)
    if item is None:
        raise HTTPException(404, "item not found")
    authz.require_readable(db, user.id, item.project_id, "item")
    return routing_svc.routing_reason(db, item)


@router.get("/guidance")
def harness_guidance(project_id: str | None = None, window_days: int | None = None,
                     db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """PRD-47 S12 — routing per function and band, grading rules, generation stamp, and the
    verbatim `fleet_status` text the supervisor receives. Nothing here is invented on the client."""
    if window_days is not None and (window_days < 1 or window_days > 1000):
        raise HTTPException(422, "window_days must be between 1 and 1000")
    if not project_id:
        raise HTTPException(422, "name a project_id")
    authz.require_readable(db, user.id, project_id)
    return harness_svc.guidance(db, project_id, caller_user_id=user.id, window_days=window_days)


class SurfaceIn(BaseModel):
    project_id: str
    host: str
    harnesses: list[dict]


@router.post("/surface")
def post_surface(body: SurfaceIn, db: Session = Depends(get_db),
                 key=Depends(get_agent_key)):
    """Names of the skills and MCP servers a child on this machine would load.

    The supervisor posts this from `gbfleet surface` / `gbfleet doctor`. The body is
    names and source types; `record` drops anything else, and a list marked complete
    but omitted is stored as unknown rather than as empty. 404, never 403, when this
    key cannot write the project.
    """
    if body.project_id not in authz.key_writable_ids(db, key):
        raise HTTPException(404, "no such project")
    try:
        stored = surface_svc.record(
            db, project_id=body.project_id, host=body.host, harnesses=body.harnesses)
    except surface_svc.SurfaceRefused as exc:
        raise HTTPException(422, str(exc)) from exc
    db.commit()
    return stored


@router.get("/grid")
def harness_grid(project_id: str, window_days: int | None = None,
                 db: Session = Depends(get_db), who=Depends(get_user_or_agent_key)):
    """The grid's cells for `gbfleet harness grid` (GRPH-1862). Same payload as the page
    reads, with each cell's `baseline` beside its natural and probe numbers.

    Either credential: a person may already read every cell here from `GET /api/harness`, so
    the agent-key path widens nothing. A user is gated by `require_readable`; a key by the
    projects it can write. 404 either way for a project the caller cannot reach.
    """
    if window_days is not None and (window_days < 1 or window_days > 1000):
        raise HTTPException(422, "window_days must be between 1 and 1000")
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "no such project")
    out = harness_svc.report(db, project_id, window_days=window_days)
    db.commit()
    return out


@router.get("/savings")
def harness_savings(project_id: str, window_days: int | None = None,
                    db: Session = Depends(get_db), who=Depends(get_user_or_agent_key)):
    """GRPH-P117 — what tier routing saved over the window, routed against the holdout.

    Both groups' n, sign-off rates, wall seconds and tokens per sign-off, and the estimated
    cheap failures avoided and sign-offs forgone. Below the floor in either group the figures
    come back with `below_floor: true` and must never be shown as a saving. Same credential
    rule as `/grid`: a user reads what they can read, a key the projects it can write.
    """
    if window_days is not None and (window_days < 1 or window_days > 1000):
        raise HTTPException(422, "window_days must be between 1 and 1000")
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "no such project")
    return harness_svc.savings(db, project_id, window_days=window_days)


@router.get("/impact")
def harness_impact(project_id: str, start: date | None = Query(None, alias="from"),
                   end: date | None = Query(None, alias="to"),
                   db: Session = Depends(get_db), who=Depends(get_user_or_agent_key)):
    """GRPH-P126 — the console's five impact groups for one project, computed on the box.

    Caught before merge, rule effect, fixed without you, delivery speed and human attention,
    over the ISO weeks whose Monday falls in [`from`, `to`] (default: the 12 weeks to today).
    A value nobody reported is unavailable with its reason, never 0. Same credential rule as
    `/savings`: a user reads what they can read, a key the projects it can write.
    """
    end = end or datetime.now(timezone.utc).date()
    start = start or end - timedelta(weeks=12)
    if start > end:
        raise HTTPException(422, "from must be on or before to")
    if (end - start).days > 1000:
        raise HTTPException(422, "the range may span at most 1000 days")
    if isinstance(who, User):
        authz.require_readable(db, who.id, project_id)
    elif project_id not in authz.key_writable_ids(db, who):
        raise HTTPException(404, "no such project")
    return impact_svc.impact(db, project_id, start=start, end=end)


@router.get("/recommendations")
def recommendations(project_id: str | None = None, org_id: str | None = None,
                    window_days: int | None = None,
                    include_seen: bool = False,
                    db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """Cards the four rules produce, with what this caller has already seen (D7).

    A card the caller accepted or dismissed at THIS evidence is hidden unless `include_seen`;
    when its numbers move its `evidence_hash` moves with them and it returns as a new card,
    saying what changed. That is how an accepted recommendation whose evidence later reverses
    gets back in front of the person who accepted it.

    Reading also drafts lesson candidates for cells that have just crossed the sample floor
    (D8). A candidate enters the review inbox and nothing here publishes one.
    """
    if org_id:
        authz.require_org_admin(db, user.id, org_id)
        report = harness_svc.org_report(db, org_id, window_days=window_days, versions="all")
        drafted = 0
        cards = harness_rules.cards(db, org_id=org_id, window_days=window_days)
        marks = harness_svc.marks_for(db, user_id=user.id, scope="org", scope_id=org_id)
        scope, scope_id = "org", org_id
    else:
        if not project_id:
            raise HTTPException(422, "name a project_id or an org_id")
        authz.require_readable(db, user.id, project_id)
        report = harness_svc.report(db, project_id, window_days=window_days, versions="all")
        drafted = harness_svc.lessons_for_crossings(db, project_id, report)
        cards = harness_rules.cards(db, project_id, window_days=window_days)
        marks = harness_svc.marks_for(db, user_id=user.id, scope="project", scope_id=project_id)
        scope, scope_id = "project", project_id
    db.commit()

    out = []
    for card in cards:
        mark = marks.get(card.key)
        seen = mark is not None and mark.evidence_hash == card.evidence_hash
        state = "new"
        if mark is not None:
            state = "accepted" if mark.accepted_at else "dismissed"
        payload = card.as_dict()
        payload["state"] = state if seen else "new"
        payload["previously"] = (
            {"state": "accepted" if mark.accepted_at else "dismissed",
             "at": (mark.accepted_at or mark.dismissed_at).isoformat(),
             "evidence_changed": not seen}
            if mark is not None else None)
        if seen and not include_seen:
            continue
        out.append(payload)
    payload = {"cards": out, "rules": list(harness_rules.RULES),
               "lessons_drafted": drafted,
               "window_days": report["window_days"], "floor": report["floor"],
               "scope": scope}
    if scope == "org":
        payload["org_id"] = scope_id
        payload["projects"] = report.get("projects") or []
    else:
        payload["project_id"] = scope_id
    return payload


class MarkIn(BaseModel):
    project_id: str
    card_key: str
    evidence_hash: str
    action: str  # accept | dismiss


@router.post("/recommendations/mark")
def mark_recommendation(body: MarkIn, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """Record that this person accepted or dismissed a card at this evidence.

    **Applies nothing.** R1 and R2 accept by producing text for a commit somebody makes; R3
    and R4 accept by the caller PUTting the profile or policy through the PRD-37 routes. This
    endpoint moves no preference and edits no matrix — it only stops the card nagging until
    its numbers move.
    """
    authz.require_readable(db, user.id, body.project_id)
    try:
        row = harness_svc.mark_card(db, user_id=user.id, scope="project",
                                    scope_id=body.project_id, card_key=body.card_key,
                                    evidence_hash=body.evidence_hash, action=body.action)
    except harness_svc.AttemptRefused as e:
        raise HTTPException(e.status, str(e))
    lesson = None
    if body.action == "accept":
        # D8: an accepted card is a judgement worth keeping, so it drafts a candidate the same
        # way a floor crossing does. The text is built from the card's own cells rather than
        # from its key — a lesson reading "R1:gbagent:qwen3.6 was accepted" would teach an
        # agent nothing it could act on. A human still publishes it.
        card = next((c for c in harness_rules.cards(db, body.project_id)
                     if c.key == body.card_key), None)
        if card is not None:
            lesson = harness_svc.draft_lesson(
                db, body.project_id, text=harness_rules.lesson_text(card),
                provenance={"card": card.key, "why": "accepted"}, origin=f"user:{user.id}")
    events_svc.record_user(db, user, action=f"{body.action}_harness_recommendation",
                           target_type="recommendation", target_id=body.card_key,
                           project_id=body.project_id, meta={"rule": body.card_key.split(":")[0]})
    db.commit()
    return {"card_key": row.card_key, "state": "accepted" if row.accepted_at else "dismissed",
            "evidence_hash": row.evidence_hash, "lesson_drafted": lesson}


class ShareIn(BaseModel):
    org_id: str | None = None
    telemetry_share: bool


@router.put("/platform/share")
def set_telemetry_share(body: ShareIn, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """Opt into (or out of) the platform average (D13 / D11).

    Hosted: org admin, `org_id` required. Self-hosted: the instance toggle, posted over
    the deployment-sync credential; opting out stops posting and the hosted recompute
    drops the contributor.
    """
    from app.config import settings
    from app.models import Organization

    if not settings.hosted_mode:
        out = harness_svc.set_instance_share(db, body.telemetry_share)
        events_svc.record_user(db, user, action="set_telemetry_share", target_type="instance",
                               target_id="sync_link",
                               meta={"telemetry_share": out["telemetry_share"]})
        db.commit()
        return out
    if not body.org_id:
        raise HTTPException(422, "org_id is required on a hosted service")
    authz.require_org_admin(db, user.id, body.org_id)
    org = db.get(Organization, body.org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    org.telemetry_share = bool(body.telemetry_share)
    db.flush()
    rows = harness_svc.platform_roll(db)
    events_svc.record_user(db, user, action="set_telemetry_share", target_type="org",
                           target_id=body.org_id,
                           meta={"telemetry_share": org.telemetry_share, "cells": rows})
    db.commit()
    return {"org_id": org.id, "telemetry_share": org.telemetry_share,
            "platform_cells": rows}


def _require_harness_write(db: Session, key) -> None:
    """Instance-wide jobs have no project argument. Require a key with write reach."""
    if not authz.key_writable_ids(db, key):
        raise HTTPException(403, "write access on the project is required for harness jobs")


@router.post("/contribute")
def contribute(db: Session = Depends(get_db), key=Depends(get_agent_key)):
    """Nightly self-hosted contribution. Posts D11 rollups over the sync credential."""
    _require_harness_write(db, key)
    out = harness_svc.post_contributions(db)
    db.commit()
    return out


@router.post("/snapshot/fetch")
def fetch_snapshot(db: Session = Depends(get_db), key=Depends(get_agent_key)):
    """Pull the hosted capability snapshot into capability_priors."""
    _require_harness_write(db, key)
    out = harness_svc.fetch_snapshot(db)
    db.commit()
    return out


@router.post("/platform/snapshot")
def roll_snapshot(db: Session = Depends(get_db), key=Depends(get_agent_key)):
    """Nightly capability_snapshot after the platform roll. Hosted only."""
    from app.config import settings

    if not settings.hosted_mode:
        raise HTTPException(404, "the platform snapshot is a hosted-service feature")
    _require_harness_write(db, key)
    harness_svc.platform_roll(db)
    out = harness_svc.publish_snapshot(db)
    db.commit()
    return out


_PROBE_RETIRED = {
    "detail": "the probe panel is retired (GRPH-P98); run `gbfleet bench run` instead",
    "use": "gbfleet bench run",
}


@router.get("/probe/candidates")
def probe_candidates(user: User = Depends(get_current_user)):
    """Retired: the probe panel is folded into the bench baseline (GRPH-P98 §9)."""
    return JSONResponse(status_code=410, content=_PROBE_RETIRED)


@router.post("/probe/runs")
def start_probe_run(user: User = Depends(get_current_user)):
    """Retired: the probe panel is folded into the bench baseline (GRPH-P98 §9)."""
    return JSONResponse(status_code=410, content=_PROBE_RETIRED)


@router.post("/review-checks/run")
def run_review_checks(project_id: str | None = None, db: Session = Depends(get_db),
                      key=Depends(get_agent_key)):
    """Recompute review checks over the 14-day window. The nightly job's entry point (D6)."""
    pid = project_id or getattr(key, "project_id", None)
    if not pid:
        raise HTTPException(422, "name a project_id")
    if pid not in authz.key_writable_ids(db, key):
        raise HTTPException(404, "project not found")
    rows = harness_svc.check_reviews(db, pid)
    db.commit()
    return {"checks": rows}


@router.post("/platform/roll")
def roll_platform(db: Session = Depends(get_db), key=Depends(get_agent_key)):
    """Recompute the platform rollups. The nightly job's entry point (D13).

    API-key authenticated like `POST /api/learning/run`, because the caller is a scheduler.
    It reads only orgs that opted in and writes only aggregates.
    """
    from app.config import settings

    if not settings.hosted_mode:
        raise HTTPException(404, "the platform average is a hosted-service feature")
    _require_harness_write(db, key)
    rows = harness_svc.platform_roll(db)
    db.commit()
    return {"cells": rows}
