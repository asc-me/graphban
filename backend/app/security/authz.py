"""Authorization boundary — who may touch which project.

Authentication (security/deps.py) proves identity; this module decides
authority. Enforcement lives at the boundaries (the MCP dispatcher and REST
routers); services stay principal-free so domain logic keeps one owner.

Semantics (the Membership model the app always had, now enforced):

- ``Membership.access``: ``"write"`` | ``"read"`` | ``"none"`` (explicit denial).
  A user may read projects where access != "none" and write where access ==
  "write". No membership row means no access.
- An agent API key is bounded by BOTH its declared ``scopes`` (read/write/sync/gate) and
  its owner's memberships — a key can never out-rank the user who minted it.
  A project-scoped key (``project_id`` set) is further bounded to that project.

MCP maps :class:`Forbidden` to an ``unauthorized`` tool error; REST uses
:func:`require_readable` / :func:`require_writable`, which raise existence-hiding
404s so non-members can't probe which projects or resources exist.
"""
from __future__ import annotations

from typing import NoReturn

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.errors import Refused
from app.models import Agent, ApiKey, Item, Membership, OrgMembership, Prd, Project


WRITE_MEMBERSHIP_RULE = "project_links.write_membership"


class Forbidden(Exception):
    """Authenticated but not authorized for the attempted operation.

    `hint` is the machine-readable next step (AL-47), so a refused agent can branch without
    parsing prose — "your work moves to review; a reviewer takes it from there" is actionable
    in a way that a message alone is not. Optional, so every existing `raise Forbidden(msg)`
    is unchanged; PRD-17 D2 asked for the hint without a new error class or a new code, and
    this is the whole of that.
    """

    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


# ---- Organization authority (hosted-only, AL-74b) ------------------------------
# The project gate above answers "which projects may this user touch". These answer
# "which orgs is this user in, and at what rank" — the authority behind the org
# router (create projects under an org, invite members, manage seats). Roles are
# ordered owner > admin > member; owner is the org creator and can never be demoted
# out of existence here (that's a billing/transfer concern, deferred to AL-75).

_ORG_RANK = {"member": 0, "admin": 1, "owner": 2}


def org_ids_for_user(db: Session, user_id: str) -> list[str]:
    """Every org the user holds a seat in."""
    return list(
        db.execute(select(OrgMembership.org_id).where(OrgMembership.user_id == user_id)).scalars()
    )


def org_role(db: Session, user_id: str, org_id: str) -> str | None:
    """The user's role in the org, or None if they hold no seat."""
    return db.scalar(
        select(OrgMembership.role).where(
            OrgMembership.org_id == org_id, OrgMembership.user_id == user_id
        )
    )


def require_org_member(db: Session, user_id: str, org_id: str) -> str:
    """Guard: the user must hold a seat in the org. 404 (not 403) hides existence so
    a non-member can't probe which orgs exist. Returns the caller's role."""
    role = org_role(db, user_id, org_id)
    if role is None:
        raise HTTPException(404, "organization not found")
    return role


def org_admin_rank(role: str | None) -> bool:
    """True when `role` is admin or owner. A GET uses this instead of require_org_admin
    so a member is not 403'd for reading."""
    return _ORG_RANK.get(role or "", 0) >= _ORG_RANK["admin"]


def require_org_admin(db: Session, user_id: str, org_id: str) -> str:
    """Guard for org administration (invite/revoke/manage). Needs owner or admin;
    a plain member gets an honest 403 (they can already see the org)."""
    role = require_org_member(db, user_id, org_id)
    if not org_admin_rank(role):
        raise HTTPException(403, "requires an owner or admin role in this organization")
    return role


def _member_project_ids(db: Session, user_id: str, levels: tuple[str, ...]) -> list[str]:
    q = (
        select(Membership.project_id)
        .join(Project, Project.id == Membership.project_id)
        .where(Membership.user_id == user_id, Membership.access.in_(levels))
    )
    if settings.hosted_mode:
        # Hosted-only second gate (AL-74): the project must belong to an org the
        # caller is a member of. A per-project Membership alone is not enough, so a
        # project can never be reached from outside its tenant org. Self-host
        # (hosted_mode off) skips this entirely — behavior is unchanged.
        user_orgs = select(OrgMembership.org_id).where(OrgMembership.user_id == user_id)
        q = q.where(Project.org_id.in_(user_orgs))
    q = q.order_by(Project.name)  # deterministic default-project resolution
    return list(db.execute(q).scalars())


def readable_project_ids(db: Session, user_id: str) -> list[str]:
    return _member_project_ids(db, user_id, ("read", "write"))


def writable_project_ids(db: Session, user_id: str) -> list[str]:
    return _member_project_ids(db, user_id, ("write",))


def key_readable_ids(db: Session, key: ApiKey) -> list[str]:
    """Projects this key may read: its scope project (if the owner can read it),
    else all projects the owner can read."""
    readable = readable_project_ids(db, key.user_id)
    if key.project_id:
        return [key.project_id] if key.project_id in readable else []
    return readable


def key_writable_ids(db: Session, key: ApiKey) -> list[str]:
    """Projects this key may write: requires the 'write' scope on the key AND
    write access for the key's owner (a key never out-ranks its minter)."""
    if "write" not in (key.scopes or []):
        return []
    writable = writable_project_ids(db, key.user_id)
    if key.project_id:
        return [key.project_id] if key.project_id in writable else []
    return writable


#: The rule a call through a project link is decided under (GRPH-2577, GRPH-P130).
LINK_REACH_RULE = "project_links.reach"

#: Reads a key scoped to A may make in B when a live link A→B exists. Nothing else
#: except filing, and the edit window on an item or a PRD A filed (`linked_item_write`,
#: `linked_prd_write`): claim, review, sign-off, a status change, a grill, a decompose
#: and an edit of any other PRD stay on B's own key.
LINKED_READ_TOOLS = frozenset({
    "get_item_details", "search_items", "get_backlog", "related_work",
    "get_prd", "prd_coverage", "prd_acceptance",
    "get_document", "search_docs",
})

#: What files something on the other project. Refused with the gone sentence once the
#: link is removed, and hinted when a link is missing.
LINKED_FILING_TOOLS = frozenset({"create_item", "create_prd"})

#: Arguments that name the call, not a change to the item.
_LINK_CALL_ARGS = frozenset({"id", "agent_id", "idempotency_key", "project_id"})
#: What A may change on an item it filed, until B claims it. Acceptance is the
#: `## Acceptance` list inside `description`; there is no second field.
_LINK_TEXT_ARGS = frozenset({"description", "touchpoints", "touchpoints_remove"})


def _refuse_link(home: str, target: str, tool: str, hint: str) -> NoReturn:
    raise Refused(
        403,
        f"a link from {home} to {target} does not allow {tool}",
        rule_id=LINK_REACH_RULE,
        hint=hint,
    )


def _link_args_sent(args: dict) -> set[str]:
    """Fields this call is actually trying to change.

    Empty touchpoints, empty evidence and `withdraw: false` are not changes:
    the update verb already treats an empty list as no write.
    """
    sent: set[str] = set()
    for key, value in args.items():
        if key in _LINK_CALL_ARGS or value is None:
            continue
        if key == "withdraw":
            if value is True:
                sent.add(key)
            continue
        if key in ("touchpoints", "touchpoints_remove", "evidence") and value == []:
            continue
        if key in ("clear_branch", "ack_section_drift") and value is False:
            continue
        sent.add(key)
    return sent


def _link_notes_only(evidence) -> bool:
    if not isinstance(evidence, list) or not evidence:
        return False
    return all(
        isinstance(row, dict) and row.get("kind") == "note" and str(row.get("detail") or "").strip()
        for row in evidence
    )


#: What may edit a PRD through a link, and how (GRPH-2914, GRPH-3115).
LINKED_PRD_EDIT_HINT = (
    f"{LINK_REACH_RULE}: over a live project link, in either direction, the project that "
    "filed a PRD, or a project whose own PRD is joined to it by an accepted PRD link, may "
    "edit its title and body until it is approved. Once the receiving project has taken it "
    "up (left draft, a grill started, or an item filed), a body edit names one `section` "
    "and carries the current `base_hash` from get_prd. Only the filing project withdraws, "
    "and only before it is taken up. Nobody across the link sets status, grills, approves, "
    "decomposes, closes or calls request_rebaseline: the receiving project does"
)


#: The hint a call back across a link carries (GRPH-2806, GRPH-2914). A link A→B lets B
#: file a fix or a draft PRD on A; nothing else of A's is reached from B.
REVERSE_FIX_HINT = (
    f"{LINK_REACH_RULE}: a project link lets either side file a fix (kind=fix) or a "
    "draft PRD (create_prd) on the other. The linked side may read back and add a note to "
    "a fix it filed, and edit or withdraw it until the linking project claims it. It may "
    "read back a PRD it filed or one its own PRD is joined to by an accepted PRD link, and "
    "edit it until it is approved. It does not read the linking project's other items, "
    "PRDs or specs, and does not file a feature or a chore there: work bigger than a fix "
    "is a PRD. " + LINKED_PRD_EDIT_HINT
)


def filed_kind(args: dict) -> str:
    """The kind `create_item` will store for these args: sent, else `fix` for a bug tag."""
    kind = args.get("kind")
    if kind is not None:
        return str(kind)
    tags = args.get("tags") or []
    if any(isinstance(t, str) and t.strip().lower() == "bug" for t in tags):
        return "fix"
    return ""


def _through_reverse(db: Session, back, home: str, target: str, tool: str,
                     kind: str | None) -> str | None:
    """What a link target→home lets a key on `home` do in `target` (GRPH-2806).

    The linked side files a fix back (`file`), reads an item it filed
    (`read_filed` — `_scoped_item` checks the item), and edits, withdraws or
    notes that item (`edit` — `linked_item_write` checks the field). A draft PRD
    files back the same way (GRPH-2914): `get_prd` is `read_filed` and `update_prd`
    is `edit`, and `linked_prd_write` checks the row and the field. A removed
    link refuses a filing and a read with the gone sentence. Anything else on a
    live link is refused naming the rule.
    """
    from app.services import project_links as project_links_svc

    if back.removed_at is not None:
        if tool in LINKED_READ_TOOLS or tool in LINKED_FILING_TOOLS:
            raise Refused(
                403, project_links_svc.filing_block(db, target, home) or "",
                rule_id=LINK_REACH_RULE,
            )
        return None
    if tool == "create_item":
        if (kind or "") != "fix":
            raise Refused(
                403,
                f"a link from {target} to {home} lets {home} file only a fix on "
                f"{target} (kind is {kind or 'empty'!r})",
                rule_id=LINK_REACH_RULE,
                hint=REVERSE_FIX_HINT,
            )
        return "file"
    if tool == "create_prd":
        return "file"
    if tool in ("get_item_details", "get_prd"):
        return "read_filed"
    if tool in ("update_item", "update_prd"):
        return "edit"
    raise Refused(
        403,
        f"a link from {target} to {home} does not allow {tool} from {home}",
        rule_id=LINK_REACH_RULE,
        hint=REVERSE_FIX_HINT,
    )


_LINK_HOME_TOOLS = LINKED_READ_TOOLS | LINKED_FILING_TOOLS | frozenset(
    {"update_item", "update_prd"})


def _org_holds_home(db: Session, key: ApiKey, home: str) -> bool:
    """Whether the org that owns this key still holds `home` (`Project.org_id`)."""
    if not key.owner_id:
        return False
    project = db.get(Project, home)
    return project is not None and project.org_id == key.owner_id


def _require_home_access(db: Session, key: ApiKey, home: str, target: str,
                         tool: str) -> None:
    """A link gives reach only while the key's owner still has access to `home`.

    Session, person and unowned keys use the minter's membership: read needs
    read access; filing or editing needs write access. An org-owned key uses
    the organization's own hold on `home` (`project.org_id == key.owner_id`).
    Checked at the time of the call. Access to the target is not checked here.
    """
    reading = tool in LINKED_READ_TOOLS
    if key.owner_kind == "org":
        if _org_holds_home(db, key, home):
            return
        raise Refused(
            403,
            f"a link from {home} to {target} is not used: the key's organization "
            f"no longer holds {home}",
            rule_id=LINK_REACH_RULE,
        )
    ok = (can_read if reading else can_write)(db, key.user_id, home)
    if not ok:
        raise Refused(
            403,
            f"a link from {home} to {target} is not used: the key's person no "
            f"longer has {'read' if reading else 'write'} access to {home}",
            rule_id=LINK_REACH_RULE,
        )


def through_link(db: Session, key: ApiKey, tool: str,
                 target_project_id: str | None, *,
                 kind: str | None = None) -> str | None:
    """What a live outbound link lets `tool` do in `target_project_id`.

    ``None`` when this key has no home project, the target is that home, or
    there is no row. The caller then keeps today's scope refusal, so a missing
    link and a project the key was never aimed at stay one sentence.

    A removed row, for a read or a filing, raises the gone sentence (`filing_block`).
    ``update_item`` and ``update_prd`` on a live link return ``edit``;
    `linked_item_write` and `linked_prd_write` then decide the row and the field.
    With no live row this way but a link target→home, the reverse reach decides
    (`_through_reverse`, GRPH-2806): a fix (`kind`) or a draft PRD files back, and
    only what home filed is read or edited. Any other tool on a live link raises
    naming the link and the tool. Direct only: a link A→B does not reach what B links to. Membership
    of the target was checked when the link was created and is not checked again.
    """
    home = key.project_id
    target = target_project_id.strip() if isinstance(target_project_id, str) else ""
    if not home or not target or target == home:
        return None
    from app.services import project_links as project_links_svc

    row = project_links_svc.find(db, home, target)
    back = None
    if row is None or row.removed_at is not None:
        back = project_links_svc.find(db, target, home)
    if (row is not None or back is not None) and tool in _LINK_HOME_TOOLS:
        _require_home_access(db, key, home, target, tool)
    if row is None or row.removed_at is not None:
        if back is not None and (row is None or back.removed_at is None):
            return _through_reverse(db, back, home, target, tool, kind)
    if row is None:
        return None
    if row.removed_at is not None:
        if tool in LINKED_READ_TOOLS or tool in LINKED_FILING_TOOLS:
            raise Refused(
                403, project_links_svc.filing_block(db, home, target) or "",
                rule_id=LINK_REACH_RULE,
            )
        return None
    if tool in LINKED_READ_TOOLS:
        refuse_if_narrowed(db, row, "read")
        return "read"
    if tool in LINKED_FILING_TOOLS:
        refuse_if_narrowed(db, row, "file")
        return "file"
    if tool in ("update_item", "update_prd"):
        # The specific act (edit, withdraw, note) is checked in `linked_item_write`
        # and `linked_prd_write`.
        # Refusing "edit" here would also refuse a note the rule still allows.
        return "edit"
    _refuse_link(
        home, target, tool,
        f"{LINK_REACH_RULE}: a link allows reading items, PRDs and specs, "
        "filing an item, a dependency from one of your own items, and — until "
        "the linked project claims an item this project filed — editing its "
        "description, acceptance and touchpoints, withdrawing it, or adding a note. "
        "A fix can be filed in either direction: the linked project may file a "
        "fix back on the linking project. A draft PRD can be filed in either direction "
        "too (create_prd). " + LINKED_PRD_EDIT_HINT,
    )


def missing_link_hint(db: Session, key: ApiKey, tool: str,
                      target_project_id: str | None, *,
                      link_type: str | None = None) -> str | None:
    """The hint for a scope refusal that a project link would have admitted (GRPH-2657).

    ``None`` — today's refusal, unchanged — unless all of these hold: the key has a
    home project, the target is another project, `tool` is one a link allows (a
    linked read, a filing, or a dependency ``link_items``), no link row
    exists, and the key's OWNER already has write membership on the target. That
    last condition is the point: `through_link` keeps a missing link and a project
    the key was never aimed at as one sentence so a refusal does not reveal which
    projects exist. Naming the link to someone who can already write the target
    reveals nothing new; everyone else keeps the bare sentence.

    This sentence is the whole hint when the caller's key was minted with the tier
    that lists `create_project_link`. When it was not, the MCP edge appends which
    tier that is and that an authorised call still dispatches
    (`tool_tiers.annotate_refusal_hint`). The sentence here stays the repair.
    """
    home = key.project_id
    target = target_project_id.strip() if isinstance(target_project_id, str) else ""
    if not home or not target or target == home:
        return None
    from app.services import project_links as project_links_svc

    # GRPH-2896: a live link target→home already lets this key file a fix in
    # `target`, so the caller knows the link exists. Saying "there is no project
    # link" here contradicts the filing it just made; name the link and what it
    # reaches instead.
    if project_links_svc.find(db, home, target) is None:
        back = project_links_svc.find(db, target, home)
        if back is not None and back.removed_at is None:
            return (
                f"{LINK_REACH_RULE}: the project link from {target} to {home} lets "
                f"{home} file a fix or a draft PRD on {target} and read back or edit only "
                f"what {home} filed there, or a PRD joined to one of {home}'s by an "
                f"accepted PRD link; {tool} on anything else of {target} needs a "
                f"link from {home} to {target}, which a planner on {home} creates with "
                f"create_project_link(to_project_id={target!r})"
            )
    if tool == "link_items":
        if (link_type or "dependency") != "dependency":
            return None
    elif tool not in LINKED_READ_TOOLS and tool not in LINKED_FILING_TOOLS:
        return None
    if target not in writable_project_ids(db, key.user_id):
        return None
    if project_links_svc.find(db, home, target) is not None:
        return None
    return (
        f"{LINK_REACH_RULE}: there is no project link from {home} to {target}. "
        f"A one-way link {home} → {target} allows {tool} with this key; a planner "
        f"on {home} creates it with create_project_link(to_project_id={target!r}) "
        f"(planner-only, called with a key on {home})"
    )


def refuse_if_narrowed(db: Session, link, act: str) -> None:
    """Refuse `act` when an adopted link rule on this direction excludes it.

    No rule leaves the default sentences in `through_link` to decide. A rule
    names itself and the acts it still allows.
    """
    from app.services import project_links as project_links_svc

    found = project_links_svc.narrowed(db, link, act)
    if found is None:
        return
    rule_id, hint = found
    # The adopted rule's id is dynamic, so the ratchet cannot resolve it. The
    # message and meta name that rule; the keyword is the link-reach constant.
    raise Refused(
        403,
        f"{rule_id}: a link from {link.from_project_id} to {link.to_project_id} "
        f"does not allow {act}",
        rule_id=LINK_REACH_RULE,
        meta={"narrowed_by": rule_id, "act": act},
        hint=hint,
    )


def linked_item_write(db: Session, key: ApiKey, item: Item, args: dict) -> str:
    """What this `update_item` may do to an item reached through a live link.

    ``text`` — description, acceptance (inside the description) and touchpoints,
    while nobody in the linked project holds the item and it is still backlog
    or next. ``withdraw`` — that same window, taking the item back. ``note`` —
    appending notes, which is also the only write once the item has been claimed
    or has left that queue. A release that clears the hold and returns the item
    to backlog or next opens the window again: it follows the row's current
    state, not a latch set at the first claim. Anything else raises the same
    sentence `through_link` uses for a tool the link does not allow, so a status
    change and an edit of an item this project did not file stay one refusal.

    The whole call is refused. A description sent beside a status is not applied.
    """
    home = key.project_id or ""
    target = item.project_id
    sent = _link_args_sent(args)
    hint_closed = (
        f"{LINK_REACH_RULE}: once the linked project claims the item, the "
        "linking project can only add notes, and it never sets status"
    )
    hint_open = (
        f"{LINK_REACH_RULE}: until the linked project claims an item this "
        "project filed, the linking project may edit its description, acceptance "
        "and touchpoints, withdraw it, or add a note. It never sets status"
    )
    if item.filed_from_project_id != home:
        _refuse_link(
            home, target, "update_item",
            f"{LINK_REACH_RULE}: a link does not allow editing an item this "
            "project did not file",
        )
    if "status" in sent:
        _refuse_link(home, target, "update_item", hint_closed)
    if "evidence" in sent and not _link_notes_only(args.get("evidence")):
        _refuse_link(
            home, target, "update_item",
            f"{LINK_REACH_RULE}: through a link, evidence on the filed item "
            "may only be a note",
        )
    window = (
        item.claimed_by is None
        and item.review_claimed_by is None
        and item.status in ("backlog", "next")
    )
    text = sent & (_LINK_TEXT_ARGS | {"withdraw"})
    other = sent - _LINK_TEXT_ARGS - {"withdraw", "evidence"}
    if other or (text and not window):
        _refuse_link(home, target, "update_item", hint_closed if not window else hint_open)
    if "withdraw" in sent:
        act = "withdraw"
    elif text:
        act = "edit"
    else:
        act = "note"
    from app.services import project_links as project_links_svc

    row = project_links_svc.find(db, home, target)
    if row is not None and row.removed_at is None:
        refuse_if_narrowed(db, row, act)
    if act == "withdraw":
        return "withdraw"
    if act == "edit":
        return "text"
    return "note"


#: Why a PRD edit through a link is refused once the PRD has frozen intent (GRPH-3115).
LINKED_PRD_FROZEN_HINT = (
    f"{LINK_REACH_RULE}: through a project link, a PRD is edited only until it is "
    "approved. An approved or closed PRD, a withdrawn one, or one reopened by "
    "request_rebaseline is read only from the other project: file a fix (kind=fix) or a "
    "new PRD (create_prd) for further intent"
)

def linked_prd_editor(db: Session, home: str, prd: Prd) -> str | None:
    """Why `home` may edit `prd` across a link: ``filed`` or ``prd_link``, else ``None``.

    ``filed`` — `home` filed it through the link. ``prd_link`` — a PRD of `home`'s own is
    joined to it by an accepted PRD link (GRPH-3115). A pending, declined or unlinked PRD
    link gives nothing. Whether a live project link joins the two is `through_link`'s.
    """
    if not home:
        return None
    if prd.filed_from_project_id == home:
        return "filed"
    from app.services import links as links_svc

    if links_svc.accepted_prd_link_with(db, prd.id, home) is not None:
        return "prd_link"
    return None


def linked_prd_write(db: Session, key: ApiKey, prd: Prd, args: dict) -> str:
    """What this `update_prd` may do to a PRD reached through a live link.

    Who (`linked_prd_editor`): the project that filed it, or a project whose PRD is joined
    to it by an accepted PRD link. When: until it is approved — an approved or closed PRD,
    or one with a baseline (reopened by `request_rebaseline`), is refused naming a fix or
    a new PRD. What: ``text`` — title and body. Once the receiving project has taken it up
    (`prds.taken_up`) a body edit names one `section` and carries `base_hash`.
    ``withdraw`` — the filing project only, before it is taken up. Never a status, grill,
    approval, decompose or close. The whole call is refused, so a body sent beside a
    status is not applied (GRPH-2914, GRPH-3115).
    """
    from app.services import prds as prd_svc
    from app.services import project_links as project_links_svc

    home = key.project_id or ""
    target = prd.project_id
    editor = linked_prd_editor(db, home, prd)
    if editor is None:
        _refuse_link(
            home, target, "update_prd",
            f"{LINK_REACH_RULE}: a link does not allow editing a PRD this project did not "
            "file and is not joined to by an accepted PRD link",
        )
    sent = _link_args_sent(args) - {"prd_id", "base_hash"}
    if sent - {"title", "body", "section", "withdraw"}:
        _refuse_link(
            home, target, "update_prd",
            f"{LINK_REACH_RULE}: through a link a PRD's title and body may be edited, and "
            "a PRD this project filed withdrawn. It never sets status: the receiving project "
            "grills, approves, decomposes and closes it, and only it calls request_rebaseline",
        )
    if prd_svc.intent_frozen(db, prd):
        _refuse_link(home, target, "update_prd", LINKED_PRD_FROZEN_HINT)
    taken = prd_svc.taken_up(db, prd)
    if "withdraw" in sent and (editor != "filed" or taken):
        _refuse_link(
            home, target, "update_prd",
            f"{LINK_REACH_RULE}: only the project that filed a PRD withdraws it, and only "
            "before the receiving project takes it up (leaves draft, starts a grill or "
            "files an item on it)",
        )
    if taken and "body" in sent and ("section" not in sent or not args.get("base_hash")):
        _refuse_link(
            home, target, "update_prd",
            f"{LINK_REACH_RULE}: the receiving project has taken this PRD up, so a body "
            "edit through the link names one `section` and carries the current `base_hash` "
            "from get_prd. A whole-body replace is refused",
        )
    act = "withdraw" if "withdraw" in sent else "edit"
    row = project_links_svc.find(db, home, target)
    if row is not None and row.removed_at is None:
        refuse_if_narrowed(db, row, act)
    return "withdraw" if act == "withdraw" else "text"


def key_sync_ids(db: Session, key: ApiKey) -> list[str]:
    """Projects this key may SYNC a code graph into (AL-137): requires the 'sync' scope
    AND write access for the key's owner. This is the server-side resolution of the ingest
    target — the push lands in the key's OWN project, never a client-supplied one, so a sync
    can't cross into another tenant's workspace (the isolation invariant, AL-76/AL-95)."""
    if "sync" not in (key.scopes or []):
        return []
    writable = writable_project_ids(db, key.user_id)
    if key.project_id:
        return [key.project_id] if key.project_id in writable else []
    return writable


def key_gate_ids(db: Session, key: ApiKey) -> list[str]:
    """Projects this key may ATTEST completion in (GRPH-541): requires the 'gate' scope AND
    write access for the key's owner.

    The point of a separate scope is that an ordinary agent key does not carry it, so an
    agent cannot manufacture the proof that its own work is finished. Completion stops
    depending on agents behaving and starts depending on what their credential can express.

    Shaped exactly like `key_sync_ids` above rather than as a new pattern: same bounding by
    the owner's memberships, so a gate key still cannot out-rank the human who minted it,
    and same project pinning, so an attestation cannot be written into another tenant's
    workspace.
    """
    if "gate" not in (key.scopes or []):
        return []
    writable = writable_project_ids(db, key.user_id)
    if key.project_id:
        return [key.project_id] if key.project_id in writable else []
    return writable


def can_read(db: Session, user_id: str, project_id: str | None) -> bool:
    return project_id is not None and project_id in readable_project_ids(db, user_id)


def can_write(db: Session, user_id: str, project_id: str | None) -> bool:
    return project_id is not None and project_id in writable_project_ids(db, user_id)


def require_readable(db: Session, user_id: str, project_id: str | None, what: str = "project") -> None:
    """REST guard: 404 (not 403) so non-members can't probe resource existence.
    A None/omitted project_id fails closed (no cross-tenant "list everything")."""
    if not can_read(db, user_id, project_id):
        raise HTTPException(404, f"{what} not found")


def require_write_membership(db: Session, user_id: str, project_id: str) -> None:
    """The person who minted the calling key must be able to write this project.

    A key never outranks its minter (GRPH-2576). The target project has already
    been found, so this is a membership refusal and names the project — not a
    404, which would hide a project the caller was allowed to name.
    """
    if can_write(db, user_id, project_id):
        return
    raise Refused(
        403, f"missing membership: write on project {project_id}",
        rule_id=WRITE_MEMBERSHIP_RULE,
    )


def require_writable(db: Session, user_id: str, project_id: str | None, what: str = "project") -> None:
    """REST guard for mutations. 404 hides existence; a read-only member gets the
    honest 403 (they can already see the resource)."""
    if can_write(db, user_id, project_id):
        return
    if can_read(db, user_id, project_id):
        raise HTTPException(403, f"read-only access to this {what}'s project")
    raise HTTPException(404, f"{what} not found")


def project_role(db: Session, user_id: str, project_id: str | None) -> str | None:
    """The caller's `Membership.role` on this project, or None if they hold no seat."""
    if not project_id:
        return None
    return db.scalar(
        select(Membership.role).where(
            Membership.user_id == user_id, Membership.project_id == project_id
        )
    )


def require_project_owner(db: Session, user_id: str, project_id: str | None,
                          what: str = "item") -> None:
    """Writable is not enough — the caller must be this project's owner (GRPH-1030).

    Owner-close is a human act that must not be available to an admin with write, or to
    an agent key wearing its minter's memberships. 404 hides existence the same way
    `require_writable` does; a writer who is not the owner gets an honest 403.
    """
    require_writable(db, user_id, project_id, what)
    if project_role(db, user_id, project_id) != "owner":
        raise HTTPException(403, "requires the project owner")


# ---- A key limited to one PRD (GRPH-1973, P96 "Key") ------------------------------------
# A drain's key may claim only its PRD's work, so a leaked one cannot claim other work. The
# bound is the one a scoped seat already carries (`items.seat_scope`), read through the KEY
# the claiming agent registered on, so it holds for a key with no seat at all.

PRD_KEY_RULE = "keys.prd_limited"
# The self-claim tools. Each resolves the claimer from a self-declared `agent_id`, so a
# PRD-limited key must name one of its own agents there — never none, never another key's.
PRD_KEY_CLAIM_TOOLS = frozenset({"claim_next", "claim_cluster", "next_cluster", "claim_review"})


# A PRD-limited key is an allowlist, like the review-seat and arbiter keys: every tool that
# writes is on exactly one of these two lists, and the test in test_prd_key_allowlist.py
# fails for a new writing tool on neither. A read-only tool is not listed here.
PRD_KEY_ALLOWED_WRITES = frozenset({
    # Its own agent: register, heartbeat and the self-claim tools.
    "register_agent", "heartbeat", "claim_next", "claim_cluster", "next_cluster",
    "claim_review", "release_item",
    # Build, review and finish its own PRD's items (the item bound is in PRD_KEY_ITEM_WRITES).
    "update_item", "create_item", "bounce", "sign_off", "link_items", "unlink_items",
    "link_code", "unlink_code",
    # describe_code writes the project's code graph after a drain changes paths: the next
    # child of this drain reads that record, so it is a record the drain needs.
    "describe_code",
    # The records its drain needs for them.
    "delegate", "mint_enrolment", "add_to_drain", "remove_from_drain",
    # add_memory writes a candidate shard the drain's next child searches; item_id, when
    # sent, is bound in PRD_KEY_ITEM_WRITES. answer_wait and extract_lessons name an item.
    "add_memory", "answer_wait", "report_entitlement_event",
    "extract_lessons", "report_graphban_issue",
    # Edits only its own PRD (PRD_KEY_PRD_EDITS).
    "update_prd",
    # Plan reads the tracker marks as writes.
    "collision_clusters", "propose_allocation", "get_document", "get_design_set",
    "search_docs",
})
PRD_KEY_REFUSED_WRITES = frozenset({
    "create_project", "create_prd", "create_line", "close_prd", "decompose_prd",
    "answer_grill", "request_rebaseline", "submit_verdict", "assign_role", "retire_wave",
    "bench", "report_utilization", "set_entitlement", "put_preamble", "put_document",
    "put_contract", "create_project_link", "remove_project_link", "request_prd_link",
    "decide_prd_link", "propose_rule", "publish_memory", "reject_memory",
    "review_recommendation", "recommend_ruling", "file_finding", "file_suggested_item",
    "resolve_finding", "record_scan", "open_design", "put_canvas", "put_set_constraints",
    "compile_prompts", "confirm_tier",
    # A PRD drain does not file an outside-review item (request_review names no PRD) or
    # post on a PRD-link thread (post_comment names a two-project link).
    "request_review", "post_comment",
})
#: Tools that name a PRD to edit, and the arg naming it.
PRD_KEY_PRD_EDITS: dict[str, str] = {"update_prd": "prd_id"}


def require_prd_key_tool(db: Session, key: ApiKey, tool: str, writes: bool, args: dict) -> None:
    """Refuse a PRD-limited key a writing tool that is not on its allowlist, by name."""
    if not key.prd_id or not writes:
        return
    if tool not in PRD_KEY_ALLOWED_WRITES:
        raise Refused(
            403, f"api key {key.name!r} is limited to PRD {key.prd_id}; {tool} is not a tool "
            "that key may call", rule_id=PRD_KEY_RULE,
            hint="this key builds, reviews and answers for its own PRD only")
    arg = PRD_KEY_PRD_EDITS.get(tool)
    if arg is None:
        return
    from app.services import keys as keys_svc

    asked = args.get(arg)
    resolved = (keys_svc.resolve_prd(db, asked) or asked) if isinstance(asked, str) else asked
    if resolved != key.prd_id:
        raise Refused(
            403, f"api key {key.name!r} is limited to PRD {key.prd_id} and cannot {tool} "
            f"{asked!r}", rule_id=PRD_KEY_RULE, hint="this key edits only its own PRD")


def require_prd_key_drain(db: Session, key: ApiKey, drain_ref: str = "",
                          scope_ref: str = "", project_ids=None) -> None:
    """Refuse a PRD-limited key a drain route naming another PRD or a drain without its PRD.

    An unlimited key returns at once. A scope must be the key's PRD; a drain must hold it.
    A route naming neither is refused, so it cannot reach "the" drain by default.
    """
    if not key.prd_id:
        return
    from app.models import Drain, DrainScope
    from app.services import drains as drains_svc

    def refuse(what: str):
        raise Refused(403, f"api key {key.name!r} is limited to PRD {key.prd_id}; {what}",
                      rule_id=PRD_KEY_RULE,
                      hint="this key reaches only the drain holding its own PRD")

    scope_ref, drain_ref = (scope_ref or "").strip(), (drain_ref or "").strip()
    if not scope_ref and not drain_ref:
        refuse("name its own PRD's drain or scope")
    if scope_ref:
        try:
            kind, target = drains_svc._resolve_scope(db, scope_ref, project_ids)
        except Exception:
            refuse(f"scope {scope_ref!r} is not its PRD")
        if kind != "prd" or target.id != key.prd_id:
            refuse(f"scope {scope_ref!r} is not its PRD")
    if drain_ref:
        prd = db.get(Prd, key.prd_id)
        drain = drains_svc.find(db, prd.project_id, drain_ref) if prd is not None else None
        if drain is None:
            drain = db.get(Drain, drain_ref)
        held = drain is not None and db.scalar(select(DrainScope.id).where(
            DrainScope.drain_id == drain.id, DrainScope.prd_id == key.prd_id)) is not None
        if not held:
            refuse(f"drain {drain_ref!r} does not hold its PRD")


def require_prd_key_items(db: Session, key: ApiKey, refs, what: str) -> None:
    """Refuse a PRD-limited key a drain route naming an item outside its PRD.

    An unlimited key returns at once. A ref that names no item is the route's to answer, the
    way it answers any unknown item.
    """
    if not key.prd_id:
        return
    from app.services import keys as keys_svc

    for ref in refs or ():
        ref = str(ref or "").strip()
        if not ref:
            continue
        item = db.get(Item, keys_svc.resolve_item(db, ref) or ref)
        if item is not None and item.prd_id != key.prd_id:
            raise Refused(
                403, f"api key {key.name!r} is limited to PRD {key.prd_id}; item {ref!r} is "
                f"outside it, so {what} is refused", rule_id=PRD_KEY_RULE,
                hint="this key writes only its own PRD's items")


def prd_key_reaches_attempt(db: Session, key: ApiKey, target) -> bool:
    """Whether an attempt's seat or delegation is inside a PRD-limited key's PRD.

    True for an unlimited key. A seat is inside when it was minted for that PRD or is bound
    to one of its items; a delegation when its item is one.
    """
    if not key.prd_id:
        return True
    seat, delegation = target.seat, target.delegation
    if seat is not None and seat.prd_id == key.prd_id:
        return True
    item_id = (seat.item_id if seat is not None else None) or (
        delegation.item_id if delegation is not None else None)
    item = db.get(Item, item_id) if item_id else None
    return item is not None and item.prd_id == key.prd_id


def require_not_prd_key(key: ApiKey, what: str) -> None:
    """Refuse a PRD-limited key a standing watcher's record.

    A watcher starts work across a project and cannot run on one PRD's drain, so none of its
    notices, reports or unstick seats is a record that PRD's drain needs.
    """
    if key.prd_id:
        raise Refused(
            403, f"api key {key.name!r} is limited to PRD {key.prd_id}; {what} is a standing "
            "watcher's record, which that key does not write", rule_id=PRD_KEY_RULE,
            hint="run the watcher on a key that is not limited to one PRD")


def _read_only_tools() -> frozenset:
    from app.mcp_server import _READ_ONLY
    return frozenset(_READ_ONLY)


def agent_key_prd(db: Session, agent_id: str | None) -> str:
    """The PRD the key this agent registered on is limited to, or "" for an unlimited key."""
    if not agent_id:
        return ""
    agent = db.get(Agent, agent_id)
    if agent is None or not agent.api_key_id:
        return ""
    key = db.get(ApiKey, agent.api_key_id)
    return (key.prd_id or "") if key is not None else ""


def require_prd_key_caller(db: Session, key: ApiKey, tool: str, agent_id,
                           args: dict | None = None) -> None:
    """Refuse a PRD-limited key acting as an agent that is not its own.

    Without this the bound is a promise: `caller_identity` takes `agent_id` as given, so the
    key could name an agent registered on its owner's unlimited key, or name none and claim
    as the bare credential, which no agent's key limits.
    """
    if not key.prd_id:
        return
    require_prd_key_tool(db, key, tool, tool not in _read_only_tools(), args or {})
    if isinstance(agent_id, str) and agent_id:
        agent = db.get(Agent, agent_id)
        if agent is None or agent.api_key_id != key.id:
            raise Refused(
                403, f"api key {key.name!r} is limited to PRD {key.prd_id} and agent "
                f"{agent_id!r} was not registered on it", rule_id=PRD_KEY_RULE,
                hint="register_agent with this key and pass the agent_id it returns")
    elif tool in PRD_KEY_CLAIM_TOOLS:
        raise Refused(
            403, f"api key {key.name!r} is limited to PRD {key.prd_id}; {tool} needs the "
            "agent_id this key registered", rule_id=PRD_KEY_RULE,
            hint="register_agent with this key and pass the agent_id it returns")
    require_prd_key_item_write(db, key, tool, args or {})


# Item-targeting writes and the args naming the item(s) they write. Bounding claims alone is
# not enough: with any of these a PRD-limited key could act on another PRD's item directly,
# and `update_item(prd_id=<its own PRD>)` would re-home that item so `claim_next` hands it
# out (the reviewer's two-call escape on GRPH-1973).
PRD_KEY_ITEM_WRITES: dict[str, tuple[str, ...]] = {
    "update_item": ("id",),
    "bounce": ("id",),
    "sign_off": ("id",),
    "release_item": ("id",),
    "heartbeat": ("id",),
    "link_items": ("a", "b"),
    # GRPH-1985: the writes that still reached outside the PRD around the GRPH-1973 bound.
    "unlink_items": ("a", "b"),
    "link_code": ("ref_id",),
    "unlink_code": ("ref_id",),
    "delegate": ("id",),
    "mint_enrolment": ("item",),
    "create_item": ("blocks", "found_during"),
    # GRPH-3422: these write an item and were on the allowlist with no PRD bound.
    "answer_wait": ("wait",),
    "extract_lessons": ("id",),
    "add_memory": ("item_id",),
    # GRPH-2394: these name no item, only a PRD or line (PRD_KEY_PRD_ARGS below).
    "add_to_drain": (),
    "remove_from_drain": (),
}
# Writes that NAME a PRD — an item's home, a seat's claim scope — and the arg naming it. An
# item created with no `prd_id`, or a seat minted with no `scope`, is not bound to the key's
# PRD, so leaving the arg out is outside it too (GRPH-1985).
PRD_KEY_PRD_ARGS: dict[str, str] = {
    "update_item": "prd_id",
    "create_item": "prd_id",
    "delegate": "scope",
    "mint_enrolment": "scope",
    # GRPH-2394: a drain's supervisor mints seats for every scope in its record, so putting
    # another PRD (or a line) in a drain is a write outside this key's PRD by another key's
    # hand. Taking one out stops that PRD's work, which is the same reach.
    "add_to_drain": "scope",
    "remove_from_drain": "scope",
}


def require_prd_key_item_write(db: Session, key: ApiKey, tool: str, args: dict) -> None:
    """Refuse a PRD-limited key writing an item outside its PRD, or moving one out of it.

    An unlimited key returns at once. An arg that names no item (a PRD or request end of a
    link, a heartbeat with no `id`) is not this check's to judge; the tool's own path is.
    """
    if not key.prd_id or tool not in PRD_KEY_ITEM_WRITES:
        return
    from app.services import keys as keys_svc

    for arg in PRD_KEY_ITEM_WRITES[tool]:
        ref = args.get(arg)
        if not isinstance(ref, str) or not ref:
            continue
        item = db.get(Item, keys_svc.resolve_item(db, ref) or ref)
        if item is None:
            continue
        if item.prd_id != key.prd_id:
            raise Refused(
                403, f"api key {key.name!r} is limited to PRD {key.prd_id}; item {ref!r} is "
                f"outside it, so {tool} is refused", rule_id=PRD_KEY_RULE,
                hint="this key writes only its own PRD's items")
    if tool not in PRD_KEY_PRD_ARGS:
        return
    arg = PRD_KEY_PRD_ARGS[tool]
    asked = args.get(arg)
    if not asked:
        # update_item: naming no PRD at all leaves the item where it is; naming an empty one
        # moves it out. Everywhere else an empty scope is outside the PRD, except a delegate
        # that opens no seat (the item, already checked above, is then the whole bound).
        if tool == "update_item" and arg not in args:
            return
        if tool == "delegate" and (not args.get("seat") or args.get("withdraw")):
            return
    resolved = (keys_svc.resolve_prd(db, asked) or asked) if isinstance(asked, str) else asked
    if resolved != key.prd_id:
        if tool == "update_item":
            what = f"move an item to PRD {asked!r}"
        elif tool == "create_item":
            what = (f"create an item in PRD {asked!r}" if asked
                    else "create an item outside any PRD")
        else:
            what = (f"{tool} with scope {asked!r}" if asked
                    else f"{tool} a seat without scope={key.prd_id}")
        raise Refused(
            403, f"api key {key.name!r} is limited to PRD {key.prd_id} and cannot {what}",
            rule_id=PRD_KEY_RULE,
            hint="this key writes only its own PRD; pass its PRD or ask the PRD's owner")


# ── Review-seat keys (GRPH-3087, P149 "Running code from outside") ──────────────────────
#
# A key bound to ONE review-only enrolment and ONE item, for a reviewer running next to
# outside code. If that code is hostile, the most it can take is the seat and the model
# credential, and both can be revoked. So the key registers only on its own seat and then
# makes only a reviewer's calls on its own item; every other tool is refused by name here,
# whether or not the manifest advertises it.

REVIEW_SEAT_KEY_RULE = "keys.review_seat_limited"

#: Reads `gbfleet up` makes before a child exists. All three are answered from this key's
#: own seat only (`mcp_server._review_seat_answer`).
REVIEW_SEAT_KEY_ROSTER = frozenset({"fleet_status", "propose_allocation"})
REVIEW_SEAT_KEY_STARTUP = REVIEW_SEAT_KEY_ROSTER | {"get_context"}
#: A reviewer's reads, each limited to its own item (or that item's PRD).
REVIEW_SEAT_KEY_READS = frozenset({"get_item_details", "get_prd"})
#: A reviewer's acts. Each needs the agent this key registered on its seat.
REVIEW_SEAT_KEY_ACTS = frozenset({"claim_review", "heartbeat", "sign_off", "bounce",
                                  "report_entitlement_event"})
REVIEW_SEAT_KEY_TOOLS = (REVIEW_SEAT_KEY_STARTUP | REVIEW_SEAT_KEY_READS
                         | REVIEW_SEAT_KEY_ACTS | {"register_agent"})


def _review_refused(key: ApiKey, why: str, hint: str | None = None) -> NoReturn:
    raise Refused(403, f"api key {key.name!r} is limited to one review seat and one item; "
                  f"{why}", rule_id=REVIEW_SEAT_KEY_RULE,
                  hint=hint or "this key reviews only its own item, on its own seat")


def review_seat_agent(db: Session, key: ApiKey, agent_id: str | None) -> Agent | None:
    """The agent this review-seat key registered on its own seat, if `agent_id` names it."""
    if not agent_id:
        return None
    agent = db.get(Agent, agent_id)
    if (agent is None or agent.api_key_id != key.id
            or agent.enrolment_id != key.review_seat_id):
        return None
    return agent


def require_review_seat_key_call(db: Session, key: ApiKey, tool: str, args: dict,
                                 agent_id: str | None) -> None:
    """Refuse any MCP call a review-seat key may not make. An ordinary key returns at once.

    `agent_id` is the caller as the dispatcher resolved it (the explicit `agent_id`, else
    the single live agent on the connection). An explicit `agent_id` naming any other
    agent is refused, so the key cannot act as an agent registered elsewhere.
    """
    if not key.review_seat_id:
        return
    from app.services import keys as keys_svc

    if tool not in REVIEW_SEAT_KEY_TOOLS:
        _review_refused(key, f"{tool} is not a reviewer's call on that item")
    named = args.get("agent_id")
    if isinstance(named, str) and named and review_seat_agent(db, key, named) is None:
        _review_refused(key, f"agent {named!r} is not the agent this key registered on "
                        "its seat", hint="pass the agent_id register_agent returned")
    if tool == "register_agent":
        code = args.get("enrolment_code")
        if not isinstance(code, str) or not code.strip():
            _review_refused(key, "register_agent needs this key's enrolment_code",
                            hint="register_agent with the seat this key was minted for")
        from app.models import Enrolment
        from app.services.fleet import _hash_code

        seat = db.scalar(select(Enrolment).where(Enrolment.code_hash == _hash_code(code)))
        if seat is None or seat.id != key.review_seat_id:
            _review_refused(key, "that enrolment code is not this key's seat",
                            hint="register_agent with the seat this key was minted for")
        return
    if tool in REVIEW_SEAT_KEY_STARTUP:
        return
    item = db.get(Item, key.review_item_id) if key.review_item_id else None
    if tool == "get_prd":
        ref = args.get("prd_id")
        stored = (keys_svc.resolve_prd_in(db, ref, item.project_id)
                  if item is not None and isinstance(ref, str) and ref else None)
        if item is None or not item.prd_id or stored != item.prd_id:
            _review_refused(key, "get_prd reads only the PRD of the item this key reviews")
        return
    if tool in REVIEW_SEAT_KEY_ACTS and review_seat_agent(db, key, agent_id) is None:
        _review_refused(key, f"{tool} needs the agent this key registered on its seat",
                        hint="register_agent with this key's seat and pass the agent_id it "
                             "returns")
    if tool in ("claim_review", "report_entitlement_event"):
        # claim_review narrows itself to this key's item (`fleet.claim_review`).
        return
    ref = args.get("id")
    if tool == "heartbeat" and not ref:
        return
    stored = keys_svc.resolve_item(db, ref) or ref if isinstance(ref, str) and ref else None
    if item is None or stored != item.id:
        _review_refused(key, f"{tool} acts only on the item this key reviews"
                        + (f" ({item.key})" if item is not None else ""))


# ── Arbiter keys (GRPH-3109, P153 "The arbiter's key") ─────────────────────────────────
#
# Each arbiter child holds a key limited to ONE question (a decision wait). The key is an
# ALLOWLIST: it registers on its own seat, reads items, PRDs, published memory and related
# work in the question's project, and recommends an answer to its own question. Every other
# tool — including one added to the manifest later — is refused here by one named rule.
# Once the question is answered or the seat is revoked, the key authenticates no one
# (`apikey.arbiter_key_alive`).

ARBITER_KEY_RULE = "keys.arbiter_limited"

#: Reads, each limited to the question's project.
ARBITER_KEY_READS = frozenset({"get_item_details", "related_work", "search_items",
                               "search_memory", "get_prd"})
#: Acts. Each needs the agent this key registered on its seat.
ARBITER_KEY_ACTS = frozenset({"recommend_ruling", "heartbeat", "report_entitlement_event"})
ARBITER_KEY_TOOLS = (ARBITER_KEY_READS | ARBITER_KEY_ACTS
                     | {"register_agent", "get_context"})


def _arbiter_refused(key: ApiKey, why: str, hint: str | None = None) -> NoReturn:
    raise Refused(403, f"api key {key.name!r} is limited to one question; {why}",
                  rule_id=ARBITER_KEY_RULE,
                  hint=hint or "this key reads its question's project and recommends an "
                               "answer to its own question only")


def arbiter_agent(db: Session, key: ApiKey, agent_id: str | None) -> Agent | None:
    """The agent this arbiter key registered on its own seat, if `agent_id` names it."""
    if not agent_id:
        return None
    agent = db.get(Agent, agent_id)
    if (agent is None or agent.api_key_id != key.id
            or agent.enrolment_id != key.arbiter_seat_id):
        return None
    return agent


def arbiter_project(db: Session, key: ApiKey) -> str | None:
    """The project of the question this arbiter key is bound to."""
    question = db.get(Item, key.arbiter_question_id) if key.arbiter_question_id else None
    return question.project_id if question is not None else None


def require_arbiter_key_call(db: Session, key: ApiKey, tool: str, args: dict,
                             agent_id: str | None) -> None:
    """Refuse any MCP call an arbiter key may not make. An ordinary key returns at once.

    `agent_id` is the caller as the dispatcher resolved it. An explicit `agent_id` naming
    any other agent is refused, so the key cannot act as an agent registered elsewhere.
    """
    if not key.arbiter_seat_id:
        return
    from app.services import keys as keys_svc

    if tool not in ARBITER_KEY_TOOLS:
        _arbiter_refused(key, f"{tool} is not an arbiter's call")
    named = args.get("agent_id")
    if isinstance(named, str) and named and arbiter_agent(db, key, named) is None:
        _arbiter_refused(key, f"agent {named!r} is not the agent this key registered on "
                         "its seat", hint="pass the agent_id register_agent returned")
    if tool == "register_agent":
        code = args.get("enrolment_code")
        if not isinstance(code, str) or not code.strip():
            _arbiter_refused(key, "register_agent needs this key's enrolment_code",
                             hint="register_agent with the seat this key was minted for")
        from app.models import Enrolment
        from app.services.fleet import _hash_code

        seat = db.scalar(select(Enrolment).where(Enrolment.code_hash == _hash_code(code)))
        if seat is None or seat.id != key.arbiter_seat_id:
            _arbiter_refused(key, "that enrolment code is not this key's seat",
                             hint="register_agent with the seat this key was minted for")
        return
    if tool == "get_context":
        return
    project = arbiter_project(db, key)
    if project is None:
        _arbiter_refused(key, "its question no longer exists")
    if tool in ("get_item_details", "related_work"):
        ref = args.get("id")
        stored = keys_svc.resolve_item(db, ref) or ref if isinstance(ref, str) and ref else None
        item = db.get(Item, stored) if stored else None
        if item is None or item.project_id != project:
            _arbiter_refused(key, f"{tool} reads only items in project {project}")
        return
    if tool == "get_prd":
        ref = args.get("prd_id")
        if not (isinstance(ref, str) and ref and keys_svc.resolve_prd_in(db, ref, project)):
            _arbiter_refused(key, f"get_prd reads only PRDs in project {project}")
        return
    if tool in ("search_items", "search_memory"):
        asked = args.get("project_id")
        if asked not in (None, "", project):
            _arbiter_refused(key, f"{tool} reads only project {project}")
        if tool == "search_memory" and args.get("include_candidates"):
            _arbiter_refused(key, "search_memory reads only published memory",
                             hint="call search_memory without include_candidates")
        return
    # An act: it needs the agent this key registered on its seat.
    if arbiter_agent(db, key, agent_id) is None:
        _arbiter_refused(key, f"{tool} needs the agent this key registered on its seat",
                         hint="register_agent with this key's seat and pass the agent_id it "
                              "returns")
    if tool == "report_entitlement_event":
        return
    if tool == "heartbeat":
        if args.get("id"):
            _arbiter_refused(key, "an arbiter holds no item; heartbeat without `id`")
        return
    ref = args.get("wait")
    stored = keys_svc.resolve_item(db, ref) or ref if isinstance(ref, str) and ref else None
    if stored != key.arbiter_question_id:
        _arbiter_refused(key, "recommend_ruling recommends only on this key's own question")


#: Searches an arbiter key makes, pinned to its question's project.
ARBITER_KEY_PINNED = frozenset({"search_items", "search_memory"})


def arbiter_key_args(db: Session, key: ApiKey, tool: str, args: dict) -> dict:
    """The arguments an arbiter key's call runs with (GRPH-3109): a search is pinned to the
    question's project, so a project link cannot widen the read. Others are unchanged."""
    if not key.arbiter_seat_id or tool not in ARBITER_KEY_PINNED:
        return args
    return {**args, "project_id": arbiter_project(db, key)}
