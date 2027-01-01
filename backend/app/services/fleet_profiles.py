"""Harness preferences and fleet policy (PRD-37 D3, D4, D9, D14).

The server STORES and SERVES. It never resolves: the matrix of what runs where is a file in
the supervisor's repository, and the supervisor holds the machine the harness must be
installed on. So this module validates shapes, answers "whose profile applies" (the API
key's owner, with a project override winning over the default) and hands the result to the
two payloads a supervisor already reads — `fleet_status` and `get_item_details.brief`.
"""
# area: fleet
from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import FleetProfile, Project, utcnow

AXES: tuple[str, ...] = ("cost", "quality", "latency", "locality")
POLICY_KEYS: tuple[str, ...] = ("local_only", "reviewer_cross_vendor", "allowed_harnesses", "caps",
                                 "cluster_ceiling", "ladder", "routing_mode", "rung_preference",
                                 "subscription_order", "tie_break", "when_exhausted")
ROUTING_MODES: tuple[str, ...] = ("next_available", "custom_hierarchy")
#: GRPH-1505: the router's LAST sort key. Availability, the ladder rung and the subscription
#: order still decide first; this only breaks what they leave tied. `soonest_reset` is S4's.
TIE_BREAKS: tuple[str, ...] = ("soonest_reset", "most_headroom", "cheapest")
DEFAULT_TIE_BREAK = "soonest_reset"
#: GRPH-1505: when nothing on the ladder's top rung has headroom, fall to the next rung (S4) or
#: hold the item until a stated reset.
WHEN_EXHAUSTED: tuple[str, ...] = ("fall_through", "hold_until_reset")
DEFAULT_WHEN_EXHAUSTED = "fall_through"
#: Capacity-routing rungs (PRD-62 D6), in the default order: a subscription with headroom, then
#: an org API key within its stated budget, then a local model. `cloud` entitlements ride the
#: `api_key` rung (both are metered by a handle the runner resolves).
LADDER_RUNGS: tuple[str, ...] = ("subscription", "api_key", "local")
DEFAULT_LADDER: tuple[str, ...] = LADDER_RUNGS
#: Lanes a `cluster_ceiling` may name — `delegation.lane_for`'s values.
CEILING_LANES: tuple[str, ...] = ("frontend", "backend", "mixed")
#: The ceiling a project that set none still gets (GRPH-948). One web item per claim: the
#: reported branch that carried four web items was 19 files and ~2,500 lines, merged before
#: review, and needed four fix PRs.
DEFAULT_CLUSTER_CEILING: dict[str, int] = {"frontend": 1}
CAP_KEYS: tuple[str, ...] = (
    "per_attempt_tokens", "per_item_tokens", "per_period_tokens", "period",
)
PERIODS: tuple[str, ...] = ("day", "week", "month")
MAX_NAMES = 32


class ProfileInvalid(ValueError):
    """A profile or policy that says something it may not — refused before the write."""


# ---- validation --------------------------------------------------------------------------

def _names(value: Any, what: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ProfileInvalid(f"{what} must be a list of harness names")
    out: list[str] = []
    for v in value:
        if not isinstance(v, str) or not v.strip():
            raise ProfileInvalid(f"{what} entries must be non-empty strings")
        name = v.strip()
        if name in out:
            raise ProfileInvalid(f"{what} lists {name!r} twice")
        out.append(name)
    if len(out) > MAX_NAMES:
        raise ProfileInvalid(f"{what} lists more than {MAX_NAMES} names")
    return out


def _weights(value: Any) -> dict[str, float]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ProfileInvalid("weights must be an object of axis -> 0..1")
    out: dict[str, float] = {}
    for k, v in value.items():
        if k not in AXES:
            raise ProfileInvalid(f"unknown weight axis {k!r}; axes are {list(AXES)}")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ProfileInvalid(f"weight {k} must be a number between 0 and 1")
        if not 0.0 <= float(v) <= 1.0:
            raise ProfileInvalid(f"weight {k} must be between 0 and 1, got {v}")
        out[k] = float(v)
    return out


def _budget_tokens(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProfileInvalid("budget_tokens must be a positive integer or null")
    n = int(value)
    if n != value or n < 1:
        raise ProfileInvalid("budget_tokens must be a positive integer or null")
    return n


def _mix(value: Any, *, defaults: list[str], excludes: list[str]) -> dict[str, float] | None:
    """Harness → share. Empty / null is no mix. {} stores null, not a zeroed map.

    Shares are normalised to 1. A zero share is dropped (it is not a name in the mix).
    All-zero after that is a refusal, because it is not empty — it is a mix that names
    nobody. Mix keys outside a non-empty defaults, or in excludes, cannot spawn and
    would look like a distribution while being a no-op.
    """
    if value is None or value == "" or value == {}:
        return None
    if not isinstance(value, dict):
        raise ProfileInvalid("mix must be an object of harness -> share")
    out: dict[str, float] = {}
    for key, raw in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ProfileInvalid("mix keys must be non-empty harness names")
        name = key.strip()
        if ":" in name:
            # Launch counts are per harness, so a model key would name a share nothing can
            # measure. Refused rather than read as its harness (GRPH-977).
            raise ProfileInvalid(f"mix is per harness; {name!r} names a model — "
                                 f"use {name.split(':')[0]!r}")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ProfileInvalid(f"mix {name} must be a number")
        share = float(raw)
        if share < 0:
            raise ProfileInvalid(f"mix {name} must be ≥ 0")
        if share == 0:
            continue
        if name in out:
            raise ProfileInvalid(f"mix lists {name!r} twice")
        out[name] = share
    if not out:
        raise ProfileInvalid("mix must name at least one harness with a share > 0")
    total = sum(out.values())
    out = {k: v / total for k, v in out.items()}
    blocked = sorted(set(out) & set(excludes))
    if blocked:
        raise ProfileInvalid(f"{blocked} are in mix and excludes")
    if defaults:
        # A `harness:model` default admits its harness to the mix (GRPH-977).
        outside = sorted(set(out) - {d.split(":")[0] for d in defaults})
        if outside:
            raise ProfileInvalid(f"mix names {outside} which are not in defaults")
    return out


def _caps(value: Any) -> dict | None:
    """D20: a FILTER. Null / empty is no cap. Unknown keys are refused."""
    if value is None or value == {}:
        return None
    if not isinstance(value, dict):
        raise ProfileInvalid("caps must be an object")
    for k in value:
        if k not in CAP_KEYS:
            raise ProfileInvalid(f"unknown cap key {k!r}; keys are {list(CAP_KEYS)}")
    out: dict = {}
    for key in ("per_attempt_tokens", "per_item_tokens", "per_period_tokens"):
        raw = value.get(key)
        if raw is None:
            continue
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or int(raw) != raw or int(raw) < 1:
            raise ProfileInvalid(f"{key} must be a positive integer or null")
        out[key] = int(raw)
    period = value.get("period")
    if period is not None and period != "":
        if period not in PERIODS:
            raise ProfileInvalid(f"period must be one of {list(PERIODS)}")
        out["period"] = period
    if "per_period_tokens" in out and "period" not in out:
        raise ProfileInvalid("per_period_tokens needs a period (day, week, or month)")
    return out or None


def normalise_policy(raw: Any) -> dict | None:
    """The stored shape, or None when nothing constrains. Unknown keys are refused rather
    than kept: a misspelt `local_onyl` that stored silently would read as no constraint."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProfileInvalid("policy must be an object")
    for k in raw:
        if k not in POLICY_KEYS:
            raise ProfileInvalid(f"unknown policy key {k!r}; keys are {list(POLICY_KEYS)}")
    local_only = raw.get("local_only", False)
    cross = raw.get("reviewer_cross_vendor", False)
    if not isinstance(local_only, bool) or not isinstance(cross, bool):
        raise ProfileInvalid("local_only and reviewer_cross_vendor must be booleans")
    allowed = _names(raw.get("allowed_harnesses"), "allowed_harnesses")
    caps = _caps(raw.get("caps"))
    ceiling = _ceiling(raw.get("cluster_ceiling"))
    ladder = _ladder(raw.get("ladder"))
    routing_mode = _routing_mode(raw.get("routing_mode"))
    subscription_order = _subscription_order(raw.get("subscription_order"))
    rung_preference = _rung_preference(raw.get("rung_preference"),
                                       keep_order=routing_mode == "custom_hierarchy")
    tie_break = _choice(raw.get("tie_break"), "tie_break", TIE_BREAKS, DEFAULT_TIE_BREAK)
    when_exhausted = _choice(raw.get("when_exhausted"), "when_exhausted", WHEN_EXHAUSTED,
                             DEFAULT_WHEN_EXHAUSTED)
    if (not local_only and not cross and not allowed and not caps and not ceiling and not ladder
            and routing_mode == "next_available" and not subscription_order
            and not rung_preference and tie_break == DEFAULT_TIE_BREAK and when_exhausted == DEFAULT_WHEN_EXHAUSTED):
        return None
    out = {"local_only": local_only, "reviewer_cross_vendor": cross, "allowed_harnesses": allowed}
    if caps:
        out["caps"] = caps
    if ceiling:
        out["cluster_ceiling"] = ceiling
    if ladder:
        out["ladder"] = ladder
    if routing_mode == "custom_hierarchy":
        out["routing_mode"] = routing_mode
        if subscription_order:
            out["subscription_order"] = subscription_order
    if rung_preference:
        out["rung_preference"] = rung_preference
    # Defaults are not stored, like `routing_mode`: a policy that never chose reads as today's.
    if tie_break != DEFAULT_TIE_BREAK:
        out["tie_break"] = tie_break
    if when_exhausted != DEFAULT_WHEN_EXHAUSTED:
        out["when_exhausted"] = when_exhausted
    return out


def _choice(value: Any, key: str, allowed: tuple[str, ...], default: str) -> str:
    if value is None or value == "":
        return default
    if value not in allowed:
        raise ProfileInvalid(f"{key} must be one of {list(allowed)}")
    return value


def tie_break_of(db: Session, project_id: str | None) -> str:
    policy = policy_of(db, project_id) or {}
    value = policy.get("tie_break") if isinstance(policy, dict) else None
    return value if value in TIE_BREAKS else DEFAULT_TIE_BREAK


def rung_tie_breaks_of(db: Session, project_id: str | None) -> dict[str, str]:
    """GRPH-1713: the tie-break in force on each ladder rung — the rung's own from
    `rung_preference`, else the project's `tie_break`, else the default."""
    policy = policy_of(db, project_id) or {}
    pref = policy.get("rung_preference") if isinstance(policy, dict) else None
    base = tie_break_of(db, project_id)
    out = {}
    for rung in LADDER_RUNGS:
        own = (pref or {}).get(rung, {}).get("tie_break") if isinstance(pref, dict) else None
        out[rung] = own if own in TIE_BREAKS else base
    return out


def rung_orders_of(db: Session, project_id: str | None) -> dict[str, list[str]]:
    """GRPH-1713: the explicit order in force within each rung, only under custom hierarchy:
    the subscription rung's is `subscription_order`, the api_key and local rungs' are
    `rung_preference.<rung>.order`. A rung with no order is absent. The ladder itself is never
    reordered here: an order ranks entitlements among that rung's candidates only."""
    if not project_id or routing_mode_of(db, project_id) != "custom_hierarchy":
        return {}
    policy = policy_of(db, project_id) or {}
    out: dict[str, list[str]] = {}
    sub = policy.get("subscription_order")
    if isinstance(sub, list) and sub:
        out["subscription"] = [str(e) for e in sub]
    pref = policy.get("rung_preference")
    for rung in ORDERABLE_RUNGS:
        order = (pref or {}).get(rung, {}).get("order") if isinstance(pref, dict) else None
        if isinstance(order, list) and order:
            out[rung] = [str(e) for e in order]
    return out


#: Rungs whose order lives in `rung_preference`; the subscription rung's is `subscription_order`.
ORDERABLE_RUNGS: tuple[str, ...] = ("api_key", "local")


def _rung_preference(value: Any, *, keep_order: bool) -> dict | None:
    """GRPH-1713: `{rung: {"order": [entitlement ids], "tie_break": ...}}` — a preference WITHIN
    each ladder rung. It never moves a rung: the ladder order stays the ladder's. An order is
    kept only under custom hierarchy (as `subscription_order` is); the subscription rung's order
    is `subscription_order`, so `rung_preference.subscription.order` is refused, not merged."""
    if value is None or value == {}:
        return None
    if not isinstance(value, dict):
        raise ProfileInvalid("rung_preference must be an object keyed by ladder rung")
    out: dict[str, dict] = {}
    for rung, pref in value.items():
        if rung not in LADDER_RUNGS:
            raise ProfileInvalid(f"unknown rung_preference rung {rung!r}; rungs are "
                                 f"{list(LADDER_RUNGS)}")
        if pref is None:
            continue
        if not isinstance(pref, dict):
            raise ProfileInvalid(f"rung_preference.{rung} must be an object")
        for k in pref:
            if k not in ("order", "tie_break"):
                raise ProfileInvalid(f"unknown rung_preference.{rung} key {k!r}; keys are "
                                     "['order', 'tie_break']")
        entry: dict = {}
        order = pref.get("order")
        if order not in (None, "", []):
            if rung == "subscription":
                raise ProfileInvalid("the subscription rung's order is subscription_order, not "
                                     "rung_preference.subscription.order")
            if not isinstance(order, list):
                raise ProfileInvalid(f"rung_preference.{rung}.order must be a list of "
                                     "entitlement ids")
            names = _names(order, f"rung_preference.{rung}.order")
            if keep_order and names:
                entry["order"] = names
        tie = pref.get("tie_break")
        if tie not in (None, ""):
            entry["tie_break"] = _choice(tie, f"rung_preference.{rung}.tie_break", TIE_BREAKS,
                                         DEFAULT_TIE_BREAK)
        if entry:
            out[rung] = entry
    return out or None


def when_exhausted_of(db: Session, project_id: str | None) -> str:
    policy = policy_of(db, project_id) or {}
    value = policy.get("when_exhausted") if isinstance(policy, dict) else None
    return value if value in WHEN_EXHAUSTED else DEFAULT_WHEN_EXHAUSTED


def _routing_mode(value: Any) -> str:
    if value is None or value == "":
        return "next_available"
    if value not in ROUTING_MODES:
        raise ProfileInvalid(f"routing_mode must be one of {list(ROUTING_MODES)}")
    return value


def routing_mode_of(db: Session, project_id: str | None) -> str:
    policy = policy_of(db, project_id) or {}
    return policy.get("routing_mode") or "next_available"


def _subscription_order(value: Any) -> list[str] | None:
    if value is None or value == "" or value == []:
        return None
    if not isinstance(value, list):
        raise ProfileInvalid("subscription_order must be a list of entitlement ids")
    return _names(value, "subscription_order")


def _ladder(value: Any) -> list[str] | None:
    """D6: the rungs capacity routing may use, in order. Null keeps `DEFAULT_LADDER`; a rung
    left out is never routed to. An empty list is refused, not read as "no rungs": it would
    switch routing off by accident."""
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise ProfileInvalid(f"ladder must be a non-empty list of rungs from {list(LADDER_RUNGS)}")
    out: list[str] = []
    for v in value:
        if v not in LADDER_RUNGS:
            raise ProfileInvalid(f"unknown ladder rung {v!r}; rungs are {list(LADDER_RUNGS)}")
        if v in out:
            raise ProfileInvalid(f"ladder lists {v!r} twice")
        out.append(v)
    return out


def ladder_of(db: Session, project_id: str | None, user_id: str | None = None) -> list[str]:
    """The rungs in force: the user's profile `ladder` (D14 resolution: project override, else
    default), then the project policy's, then the PRD order. The profile only reorders or drops
    rungs the policy allows — a rung the policy removed stays removed. A profile that keeps none
    of the policy's rungs cannot be honoured, and the policy's ladder applies: a preference
    never switches routing off."""
    policy = policy_of(db, project_id) or {}
    set_ = policy.get("ladder") if isinstance(policy, dict) else None
    allowed = (list(set_) if isinstance(set_, list) and set_ and all(r in LADDER_RUNGS for r in set_)
               else list(DEFAULT_LADDER))
    profile = effective(db, user_id, project_id)
    mine = [r for r in (profile or {}).get("ladder") or [] if r in allowed]
    return mine or allowed


RUNG_INFO: dict[str, dict[str, str]] = {
    "subscription": {"label": "Subscription",
                     "description": "A person's own plan, used while it has headroom."},
    "api_key": {"label": "API key",
                "description": "An org API key, used within its stated budget."},
    "local": {"label": "Local",
              "description": "A local model, used when the rungs above are spent."},
}


def _rung(name: str, *, removed: bool = False) -> dict:
    info = RUNG_INFO[name]
    return {"rung": name, "label": info["label"], "description": info["description"],
            "removed": removed}


def ladder_read(db: Session, project_id: str, user_id: str | None) -> dict:
    """The Ladder page's read: the policy's rungs (plus the ones it removed, marked), the
    caller's own ladder or null, what `ladder_of` resolves, and the profile rungs the policy
    removed ("Can't add back"). `effective` IS `ladder_of`, not a second resolution."""
    policy = policy_of(db, project_id) or {}
    set_ = policy.get("ladder") if isinstance(policy, dict) else None
    allowed = (list(set_) if isinstance(set_, list) and set_ and all(r in LADDER_RUNGS for r in set_)
               else list(DEFAULT_LADDER))
    profile = effective(db, user_id, project_id)
    mine = (profile or {}).get("ladder") or None
    effective_ = ladder_of(db, project_id, user_id)
    return {
        "project_id": project_id,
        "policy": [_rung(r) for r in allowed]
                  + [_rung(r, removed=True) for r in LADDER_RUNGS if r not in allowed],
        "override": [_rung(r) for r in mine] if mine else None,
        "effective": [_rung(r) for r in effective_],
        "refused": [_rung(r, removed=True) for r in (mine or []) if r not in allowed],
    }


def _ceiling(value: Any) -> dict | None:
    """GRPH-948: the most items one `claim_cluster` may lease, per lane. A CEILING on the
    caller's `max_items`, never a floor. Null / empty keeps `DEFAULT_CLUSTER_CEILING`."""
    if value is None or value == {}:
        return None
    if not isinstance(value, dict):
        raise ProfileInvalid("cluster_ceiling must be an object")
    out: dict = {}
    for lane, raw in value.items():
        if lane not in CEILING_LANES:
            raise ProfileInvalid(f"unknown cluster_ceiling lane {lane!r}; lanes are {list(CEILING_LANES)}")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise ProfileInvalid(f"cluster_ceiling.{lane} must be a positive integer")
        out[lane] = raw
    return out


def cluster_ceiling(db: Session, project_id: str | None, lane: str) -> int | None:
    """How many items one cluster claim may lease in `lane` on this project, or None for no
    ceiling. The project's policy overrides the default lane by lane; nothing the CALLER
    passes is consulted, which is the point."""
    policy = policy_of(db, project_id) or {}
    ceilings = dict(DEFAULT_CLUSTER_CEILING)
    set_ = policy.get("cluster_ceiling") if isinstance(policy, dict) else None
    if isinstance(set_, dict):
        ceilings.update({k: v for k, v in set_.items() if isinstance(v, int) and v >= 1})
    return ceilings.get(lane)


# ---- profiles ----------------------------------------------------------------------------

def _find(db: Session, user_id: str, project_id: str | None) -> FleetProfile | None:
    stmt = select(FleetProfile).where(FleetProfile.user_id == user_id)
    stmt = stmt.where(FleetProfile.project_id == project_id) if project_id else stmt.where(FleetProfile.project_id.is_(None))
    return db.scalars(stmt).first()


def summary(row: FleetProfile) -> dict:
    return {
        "user": row.user_id,
        "project_id": row.project_id,
        "scope": "project" if row.project_id else "default",
        "defaults": list(row.defaults or []),
        "weights": dict(row.weights or {}),
        "excludes": list(row.excludes or []),
        "budget_tokens": row.budget_tokens,
        "mix": dict(row.mix) if row.mix else None,
        "ladder": list(row.ladder) if row.ladder else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def effective(db: Session, user_id: str | None, project_id: str | None) -> dict | None:
    """The profile that RESOLVES for this user in this project (D14): the project override
    when one exists, else the default, else None — and None is what the payload says, so a
    supervisor never mistakes "no taste recorded" for "prefers nothing"."""
    if not user_id:
        return None
    row = (_find(db, user_id, project_id) if project_id else None) or _find(db, user_id, None)
    return summary(row) if row is not None else None


def both(db: Session, user_id: str, project_id: str | None) -> dict:
    """What the Fleet view edits: the default and the override side by side, plus which one
    is in force."""
    default = _find(db, user_id, None)
    override = _find(db, user_id, project_id) if project_id else None
    return {
        "default": summary(default) if default else None,
        "override": summary(override) if override else None,
        "profile": effective(db, user_id, project_id),
    }


def set_profile(db: Session, *, user_id: str, project_id: str | None, defaults: Any,
                weights: Any, excludes: Any, budget_tokens: Any = None,
                mix: Any = None, ladder: Any = None) -> FleetProfile:
    names = _names(defaults, "defaults")
    w = _weights(weights)
    ex = _names(excludes, "excludes")
    budget = _budget_tokens(budget_tokens)
    shares = _mix(mix, defaults=names, excludes=ex)
    rungs = _ladder(ladder)
    overlap = sorted(set(names) & set(ex))
    if overlap:
        raise ProfileInvalid(f"{overlap} are both in defaults and excludes")
    row = _find(db, user_id, project_id)
    if row is None:
        row = FleetProfile(id=str(uuid4()), user_id=user_id, project_id=project_id)
        db.add(row)
    row.defaults, row.weights, row.excludes = names, w, ex
    row.budget_tokens, row.mix, row.ladder, row.updated_at = budget, shares, rungs, utcnow()
    db.commit()
    db.refresh(row)
    return row


def clear_profile(db: Session, *, user_id: str, project_id: str | None) -> bool:
    row = _find(db, user_id, project_id)
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


# ---- policy ------------------------------------------------------------------------------

def policy_of(db: Session, project_id: str | None) -> dict | None:
    if not project_id:
        return None
    project = db.get(Project, project_id)
    if project is None:
        return None
    try:
        return normalise_policy(project.fleet_policy)
    except ProfileInvalid:
        # A row written by hand outside the API: still served, so the operator sees it.
        return project.fleet_policy


def set_policy(db: Session, project: Project, raw: Any) -> dict | None:
    project.fleet_policy = normalise_policy(raw)
    db.commit()
    db.refresh(project)
    return project.fleet_policy


def attach(db: Session, payload: dict, *, user_id: str | None, project_id: str | None) -> dict:
    """Put `profile` and `policy` on a result payload (D9). Both keys are always present so
    their absence can never be mistaken for a transport that dropped them."""
    payload["profile"] = effective(db, user_id, project_id)
    payload["policy"] = policy_of(db, project_id)
    return payload
