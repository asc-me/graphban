"""Who took part in a merged change: agent independence beside person independence (GRPH-P97 §2).

A deterministic READ over data Graphban already stores. It decides no control's state and
refuses nothing: no sign-off, merge or close consults it (the PRD's non-goal "no gate").

Two results, side by side, because they answer different questions:

- **Agent independence** is today's `independent_review`: the reviewer agent is not the
  agent in `built_by`. A solo operator running two agents passes it.
- **Person independence** asks whether a second PERSON acted on the change. Every actor is
  resolved to a user through `agent.api_key_id -> api_keys.user_id` (seat keys belong to the
  planner who minted them, so a solo fleet is one person and reads `no_second_person`).

Person independence has exactly four results, and only `second_person` is a pass:

- `second_person`, naming the user and what they did;
- `no_second_person`, every actor resolved to the builder's user;
- `person_unresolvable`, an actor that matters has no `api_key_id`, or its key has no user
  (the key is gone, or its user was deleted);
- `builder_unrecorded`, the item has no `built_by`.

A key resolves to the user who owns it whether or not that person is still active: a revoked
key, or a person who left the project, still names who acted then. A result that cannot be
worked out is never reported as a pass. That is the "absence reads as clean" defect class.
"""
# area: rules
from __future__ import annotations

import re
from typing import Iterable

from sqlalchemy.orm import Session

from app.models import Agent, ApiKey, Item, User
from app.services import handles
from app.services import items as items_svc

SECOND_PERSON = "second_person"
NO_SECOND_PERSON = "no_second_person"
PERSON_UNRESOLVABLE = "person_unresolvable"
BUILDER_UNRECORDED = "builder_unrecorded"
RESULTS = (SECOND_PERSON, NO_SECOND_PERSON, PERSON_UNRESOLVABLE, BUILDER_UNRECORDED)

PR_APPROVALS_UNRECORDED_NOTE = (
    "GitHub pull request approvals were not recorded for this change, so a second person "
    "who approved it on GitHub would not show here")

# `items.owner_close` writes the closer as `<handle> (<user id>)` in its `owner_close`
# predicate's detail: "closed by alex (u_1), not a model sign-off" or "merge recorded by
# alex (u_1) on an item that was already done". The id is the JWT user, so it is the person.
_CLOSER = re.compile(r"(?:closed by|merge recorded by) (?P<handle>\S+) \((?P<uid>[^()\s]+)\)")


def _user_of_key(db: Session, key_id: str | None) -> User | None:
    """The user who owns `key_id`, active or not. None when the key or its user is gone."""
    if not key_id:
        return None
    key = db.get(ApiKey, key_id)
    if key is None or not key.user_id:
        return None
    return db.get(User, key.user_id)


def resolve_agent(db: Session, agent_id: str | None) -> tuple[User | None, str]:
    """`(user, why)` for an agent id. `why` explains a None user and is empty otherwise."""
    if not agent_id:
        return None, "no agent recorded"
    agent = db.get(Agent, agent_id)
    if agent is None:
        return None, f"{agent_id} is not a registered agent"
    if not agent.api_key_id:
        return None, f"{agent_id} has no api_key_id"
    key = db.get(ApiKey, agent.api_key_id)
    if key is None:
        return None, f"{agent_id}'s key {agent.api_key_id} no longer exists"
    user = _user_of_key(db, key.id)
    if user is None:
        return None, f"{agent_id}'s key {key.id} has no user (its user was deleted)"
    return user, ""


def _owner_closers(item: Item) -> list[str]:
    """User ids of everyone who owner-closed the item, from its sound `owner.close` receipts."""
    out: list[str] = []
    for att in items_svc.valid_attestations(item.evidence):
        if att.get("adapter") != items_svc.OWNER_CLOSE_ADAPTER:
            continue
        for q in att.get("predicates") or []:
            if not isinstance(q, dict) or q.get("name") != "owner_close":
                continue
            m = _CLOSER.search(str(q.get("detail") or ""))
            if m and m.group("uid") not in out:
                out.append(m.group("uid"))
    return out


def _person(db: Session, user: User, project_id: str | None) -> dict:
    return {"user_id": user.id, "handle": handles.project_handle(db, user, project_id),
            "name": user.name}


def agent_independence(item: Item) -> dict:
    """Today's `independent_review`: the reviewer agent differs from `built_by`."""
    if not item.built_by or not item.reviewed_by:
        return {"passed": False, "compared": False, "builder": item.built_by,
                "reviewer": item.reviewed_by,
                "detail": ("no built_by recorded" if not item.built_by
                           else "no reviewer recorded")}
    passed = item.reviewed_by != item.built_by
    return {"passed": passed, "compared": True, "builder": item.built_by,
            "reviewer": item.reviewed_by,
            "detail": (f"reviewed by {item.reviewed_by}, built by {item.built_by}" if passed
                       else f"{item.built_by} reviewed its own work")}


def person_independence(db: Session, item: Item,
                        pr_approvals: Iterable[dict] | None = None) -> dict:
    """Whether a person other than the builder's acted on `item`.

    `pr_approvals` is what the box has RECORDED of GitHub approvals on this change, each
    `{"login": ..., "user_id": ...}`; None means none were recorded, which is not the same
    as "there were none" and is said so in the note. An approval counts only through a
    `user_id` that resolves; a bare login names nobody this box can compare.
    """
    if not item.built_by:
        return {"result": BUILDER_UNRECORDED, "passed": False, "person": None,
                "acted": None, "builder_user_id": None, "notes": [],
                "detail": f"{item.key} has no built_by, so there is no builder to compare"}
    builder, why = resolve_agent(db, item.built_by)
    if builder is None:
        return {"result": PERSON_UNRESOLVABLE, "passed": False, "person": None,
                "acted": None, "builder_user_id": None, "notes": [],
                "detail": f"builder {why}"}

    unresolved: list[str] = []
    seconds: list[tuple[User, str]] = []

    if item.reviewed_by:
        user, why = resolve_agent(db, item.reviewed_by)
        if user is None:
            unresolved.append(f"reviewer {why}")
        elif user.id != builder.id:
            seconds.append((user, f"reviewed it as agent {item.reviewed_by}"))

    for uid in _owner_closers(item):
        user = db.get(User, uid)
        if user is None:
            unresolved.append(f"owner close by {uid}, a user that no longer exists")
        elif user.id != builder.id:
            seconds.append((user, "closed it as project owner"))

    recorded = pr_approvals is not None
    for approval in pr_approvals or ():
        uid = str((approval or {}).get("user_id") or "").strip()
        login = str((approval or {}).get("login") or "").strip() or "unknown login"
        user = db.get(User, uid) if uid else None
        if user is None:
            unresolved.append(f"PR approval by {login} resolves to no user")
        elif user.id != builder.id:
            seconds.append((user, f"approved the pull request as {login}"))

    notes = [] if recorded else [PR_APPROVALS_UNRECORDED_NOTE]
    if seconds:
        user, acted = seconds[0]
        person = _person(db, user, item.project_id)
        return {"result": SECOND_PERSON, "passed": True, "person": person,
                "acted": acted, "builder_user_id": builder.id, "notes": notes,
                "detail": f"{person['handle']} {acted}; the builder's person is "
                          f"{handles.project_handle(db, builder, item.project_id)}"}
    if unresolved:
        return {"result": PERSON_UNRESOLVABLE, "passed": False, "person": None,
                "acted": None, "builder_user_id": builder.id, "notes": notes,
                "detail": "; ".join(unresolved)}
    return {"result": NO_SECOND_PERSON, "passed": False, "person": None, "acted": None,
            "builder_user_id": builder.id, "notes": notes,
            "detail": "every recorded actor resolves to "
                      f"{handles.project_handle(db, builder, item.project_id)}"}


def participation(db: Session, item: Item, pr_approvals: Iterable[dict] | None = None) -> dict:
    """Both results for one merged change, side by side."""
    return {"item": item.key,
            "agent_independence": agent_independence(item),
            "person_independence": person_independence(db, item, pr_approvals)}
