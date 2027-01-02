"""Project resolution helpers — shared by MCP and public endpoints.

After the seeded ``core`` project went away, no write may assume a fixed project
id. These helpers pick a sensible project so single-project deploys "just work"
while multi-project callers can still be explicit.
"""
# area: core
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app import tagging
from app.models import (
    BenchRun,
    Agent,
    Event,
    Installation,
    InstallationGrant,
    Item,
    LegacyEntityKey,
    Membership,
    Project,
    ProjectTagHistory,
    Request,
    utcnow,
)


# Tile fill only. `accent` stays the one solid colour for chips, nodes, borders and text.
TILE_PATTERNS = (
    "none", "speckled", "crosshatch", "chevron",
    "herringbone", "stripes", "paisley", "bubbles",
)
_HEX_COLOUR = re.compile(r"^#[0-9a-f]{6}$")


def normalize_hex(value: str, *, field: str) -> str:
    """`#rrggbb` only. Stored lowercase so an equal pair cannot hide behind case."""
    text = value.strip().lower()
    if _HEX_COLOUR.fullmatch(text) is None:
        raise ValueError(f"{field} must be #rrggbb")
    return text


def normalize_pattern(value: str) -> str:
    if value not in TILE_PATTERNS:
        raise ValueError(f"pattern must be one of: {', '.join(TILE_PATTERNS)}")
    return value


def normalize_second_colour(colour: str, second: str | None, *, field: str = "avatar2") -> str | None:
    """The ombre second colour: validated `#rrggbb`, stored null when it equals `colour`."""
    if second is None:
        return None
    second = normalize_hex(second, field=field)
    return None if second == colour.lower() else second


def apply_tile_fill(project: Project, changed: dict) -> None:
    """Write accent / accent2 / pattern from a create or PATCH dump.

    `accent2` null clears the ombre. A second colour equal to `accent`
    (case-insensitive) is stored as null, so an ombre never quietly renders
    solid. `pattern` null is not a clear — the column is not nullable.
    """
    accent = project.accent
    if "accent" in changed:
        raw = changed["accent"]
        if raw is None:
            raise ValueError("accent must be #rrggbb")
        accent = normalize_hex(raw, field="accent")
        project.accent = accent

    if "accent2" in changed:
        raw2 = changed["accent2"]
        accent2 = None if raw2 is None else normalize_hex(raw2, field="accent2")
    else:
        accent2 = project.accent2

    if accent2 is not None and accent2.lower() == accent.lower():
        accent2 = None
    if "accent2" in changed or accent2 != project.accent2:
        project.accent2 = accent2

    if "pattern" in changed:
        raw_pattern = changed["pattern"]
        if not isinstance(raw_pattern, str):
            raise ValueError(f"pattern must be one of: {', '.join(TILE_PATTERNS)}")
        project.pattern = normalize_pattern(raw_pattern)


def unique_slug(db: Session, name: str) -> str:
    """A free project id derived from the name. Ids are frozen at creation and every
    entity key renders from the project's TAG, not this — so a suffixed slug is only
    ever cosmetic (PRD-13)."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32] or "project"
    slug, n = base, 2
    while db.get(Project, slug) is not None:
        slug = f"{base}-{n}"
        n += 1
    return slug


#: GRPH-3505: the review-key level a NEW project starts at. Existing projects are stored at
#: `advise` (column default and migration) and are not touched by this.
REVIEW_KEY_RULE_FOR_NEW_PROJECTS = "enforce"
NEW_PROJECT_REVIEW_KEY_RULE = REVIEW_KEY_RULE_FOR_NEW_PROJECTS


def create_project(
    db: Session,
    *,
    name: str,
    owner_user_id: str,
    tag: str | None = None,
    accent: str = "",
    description: str = "",
    org_id: str | None = None,
    accent2: str | None = None,
    pattern: str = "none",
) -> Project:
    """Create a project and make `owner_user_id` its owner.

    One code path for all three callers — the REST router, first-run provisioning
    (AL-283), and agent-side creation (AL-284) — because a project that skipped the
    owner Membership would be invisible to its own creator, and three implementations
    is three chances to skip it.

    An explicit tag is validated and refused on conflict; an omitted one is derived.
    Deriving rather than rejecting matters for bootstrapping: creating a project must
    not fail over a missing four-character string, and the result is visible and
    changeable immediately (PRD-13).

    PRD-43 D8: assigns a random public_path_id on creation. Free keeps it random;
    pro/team/enterprise may claim a custom one.
    """
    from app.services.platform import random_slug, get_config

    name = name.strip()
    if not name:
        raise ValueError("project name is required")
    if tag:
        available, reason = tag_available(db, tag)
        if not available:
            raise ValueError(f"tag {tag!r} is not available: {reason}")
        resolved_tag = tagging.normalize(tag)
    else:
        resolved_tag = unique_tag(db, name)

    project = Project(
        id=unique_slug(db, name),
        tag=resolved_tag,
        name=name,
        accent="#c6f24e",
        description=description or "",
        org_id=org_id,
        pattern="none",
        # GRPH-3505: a NEW project starts at enforce; every existing one stays at advise
        # (the column default and the migration's server default).
        review_key_rule=NEW_PROJECT_REVIEW_KEY_RULE,
    )
    apply_tile_fill(project, {
        "accent": accent or "#c6f24e",
        "accent2": accent2,
        "pattern": pattern,
    })
    db.add(project)
    db.flush()
    # PRD-43 D8: assign random public_path_id via platform_config.
    cfg = get_config(db, project.id)
    cfg.public_path_id = random_slug()
    db.add(Membership(user_id=owner_user_id, project_id=project.id, role="owner", access="write"))
    db.commit()
    db.refresh(project)

    # PRD-43 D4: inherit org feedback defaults so new projects match the org posture.
    if org_id:
        from app.models import Organization
        from app.services.platform import get_config
        org = db.get(Organization, org_id)
        if org is not None and org.feedback_default_on:
            cfg = get_config(db, project.id)
            cfg.intake_enabled = True
            cfg.public_form_enabled = True
            cfg.public_share_enabled = True
            db.commit()

    return project


def tag_available(db: Session, tag: str) -> tuple[bool, str]:
    """Is ``tag`` free on THIS deployment? Returns ``(available, reason)``.

    Three instance-local conditions make a tag unavailable — no reserved-word list ships
    in the product, so a fresh self-host starts with the whole namespace open, including
    ``AL`` and ``PRD``:

    1. **currently held** by a project
    2. **previously held** — in tag history. Reuse would make a key rendered under the
       old tag ambiguous the moment the new holder had an entity with the same number.
    3. **present as a pre-tag prefix** in the legacy table. This is the one that is easy
       to miss: ``PRD`` was never a project *tag*, so history cannot express it, but
       ``PRD-12`` is a legal rendering of item 12 in a project tagged ``PRD``. Letting a
       project claim it would collide with a legacy id that must resolve forever.

    ``R`` excludes itself by failing the two-character minimum.
    """
    try:
        tag = tagging.validate(tag)
    except ValueError as e:
        return False, str(e)

    if db.scalar(select(Project).where(Project.tag == tag)) is not None:
        return False, "already in use by another project"
    if db.get(ProjectTagHistory, tag) is not None:
        return False, "previously used on this deployment; tags are never reused"
    if db.scalar(select(LegacyEntityKey).where(LegacyEntityKey.old_key.like(f"{tag}-%"))):
        return False, "reserved by ids issued before project tags existed"
    return True, ""


def unique_tag(db: Session, name: str) -> str:
    """A free tag derived from ``name``, mirroring the ``_unique_slug`` convention.

    Derivation must always succeed rather than reject: every project needs a tag, and an
    agent bootstrapping one shouldn't fail over a missing four-character string. The
    result is visible and changeable immediately.
    """
    for candidate in tagging.variants(tagging.derive(name)):
        if tag_available(db, candidate)[0]:
            return candidate
    raise ValueError(f"could not derive a free tag for {name!r}")


def default_project_id(db: Session, allowed_ids: list[str] | None = None) -> str | None:
    """The first project by name, or None if the database has no projects yet.

    Pass ``allowed_ids`` (the caller's readable projects) so a single-project deploy
    "just works" without the fallback ever crossing into another tenant's project
    (AL-71). ``None`` means unscoped (legacy / trusted internal callers)."""
    stmt = select(Project).order_by(Project.name)
    if allowed_ids is not None:
        if not allowed_ids:
            return None
        stmt = stmt.where(Project.id.in_(allowed_ids))
    p = db.scalars(stmt).first()
    return p.id if p else None


def resolve_project_id(
    db: Session, project_id: str | None, allowed_ids: list[str] | None = None
) -> str | None:
    """Return ``project_id`` if it names an existing project, the default if it was
    OMITTED, and ``None`` if it was named and does not exist.

    A named-but-existing project is returned as-is; authorization is the caller's
    job (``require_readable``/``require_writable``) so a named-but-forbidden id is
    rejected there, not silently swapped. Only the *fallback* is bounded by
    ``allowed_ids`` — the caller's own projects — so an omitted id never resolves to
    another tenant's first-by-name project (AL-71).

    **A named-but-nonexistent id is not a fallback** (GRPH-427). It used to be, and the
    result was that ``?project_id=does-not-exist`` returned HTTP 200 carrying the caller's
    default project's health — an authoritative-looking answer about unrelated data, with
    nothing to tell the caller a substitution had happened. The caller said which project
    they meant; a typo must not become a confident answer about another one.

    ``None`` rather than an exception, because every caller already treats it as not-found
    and does so with the right status: ``require_readable`` documents that it fails closed
    on ``None``, the key path's ``pid not in readable`` catches it, and the public route
    falls through to its 404. Raising here would have to be caught in five places, one of
    which (``routers/public``) has no handler and would have turned a typo into a 500.

    Empty string counts as OMITTED, not named: ``?project_id=`` is how a client with no
    project selected actually calls these routes, and 404-ing it would break the commonest
    request in the product."""
    if not project_id:
        return default_project_id(db, allowed_ids)
    return project_id if db.get(Project, project_id) is not None else None


def retag_project(db: Session, project_id: str, new_tag: str) -> Project:
    """Move a project's tag. One UPDATE on one row, plus one history row (PRD-13).

    This is the operation the whole design exists to make cheap. Because keys are
    *rendered* rather than stored, nothing else in the database moves: not the twelve
    columns that hold an entity id, not the audit trail, not code-graph state already
    pushed to a cloud tenant, and not any in-flight agent claim. A test asserts exactly
    that — zero rows changed across all ten other tables.

    The history row and the tag move commit together. A tag that moved without its
    history row would silently break every key ever rendered under the old one, with no
    way to recover the mapping afterwards.
    """
    project = db.get(Project, project_id)
    if project is None:
        raise ValueError(f"unknown project: {project_id!r}")

    tag = tagging.validate(new_tag)
    if tag == project.tag:
        return project  # a no-op must not write a history row and retire its own tag

    available, reason = tag_available(db, tag)
    if not available:
        raise ValueError(f"tag {tag!r} is not available: {reason}")

    # Chain the interval to the previous entry so history reads as a timeline rather
    # than a bag of retired tags.
    previous = db.scalars(
        select(ProjectTagHistory)
        .where(ProjectTagHistory.project_id == project_id)
        .order_by(ProjectTagHistory.held_until.desc())
    ).first()

    db.add(
        ProjectTagHistory(
            tag=project.tag,
            project_id=project_id,
            held_from=previous.held_until if previous is not None else None,
            held_until=utcnow(),
        )
    )
    project.tag = tag
    db.commit()
    db.refresh(project)
    return project


# What the app shell renders as badge numbers. The nav wanted four integers and was fetching
# four full collections to call `.length` on them (GRPH-431): 765 KB of items, 740 KB of memory
# shards and 621 KB of candidates on EVERY route, to draw three badges and a stat. The page
# whose data is 2.8 KB was moving 2.1 MB, and nginx logged three "upstream response is buffered
# to a temporary file" warnings serving one view of it.
#
# TWO STRATEGIES HERE ON PURPOSE, and the split is the interesting part.
#
# `items` and `requests` are counted in SQL, because `items.list_items` and
# `requests.list_requests` are pure `select` — no Python-side filtering — so `count(*)` over the
# same predicate is provably the same number.
#
# `review` is NOT counted in SQL. `memory.list_shards` drops expired candidates in Python
# (`age_state`) and may fold in global shards depending on the project, so a hand-written
# `count(*)` would be a SECOND definition of the review queue and would quietly disagree with
# the list it labels. A badge that says 4 above a list of 7 is worse than a slow badge. So the
# service is reused and its result counted: same rows loaded server-side as before, but they
# stop crossing the wire, which is the cost that was actually being paid.
#
# Making `review` a SQL count later is a real optimization, and its precondition is stated so
# nobody does it by eye: move the expiry rule and the global-shard inclusion into the query
# first, and keep `test_counts_match_the_collections_they_replace` as the pin.
#
# `triage_new` and `lessons_published` are the Project Home Jump-to populations
# (GRPH-1064). They are one COUNT each, over the predicates the Triage and Lessons
# views already use (`requests.untriaged_clause`, `memory.published_lessons_where`).
# A second copy would drift, and loading the rows to call len() is the cost GRPH-431
# removed. The statement count does not grow with the queue.
#
# The sidebar badges (GRPH-1132, PRD-P59 §D4) each restate the population of the page they
# sit on, so each is defined by that page and not by a fresh reading of the word:
#   items_open          Tracker — every status except `done`.
#   requests_untriaged  Requests — `requests.untriaged_count`, the triage queue's own rule.
#   code_nodes          Code graph — `code_graph.count_nodes`, the map's own total.
#   mcp_tools           MCP Tools — `len(TOOLS)`, what `/mcp/tools` lists. Instance-wide by
#                       nature (the catalog has no project), so it is the one non-zero
#                       field a scoped call shares with every project.
#   fleet_agents        Fleet — roster rows not dismissed (FleetView's `kept`, Live's total).
#   outposts            Outposts — distinct hosts among those rows, grouped the way
#                       `groupOutposts` does it, unspecified hosts as one bucket.
#   live_agents         Live — those rows not offline: seen inside the presence TTL on a
#                       credential that is not revoked (`fleet.list_agents`' rule, in SQL).
def shell_counts(db: Session, project_id: str | None, *,
                 include: tuple[str, ...] | frozenset[str] = ()) -> dict:
    """The integers the shell draws, without the collections it used to draw them from.

    `include` names the measures in `ON_REQUEST_FIELDS`: defined here like every other, but
    priced like a page render rather than a COUNT, so they are computed only for a caller that
    asks. The plain read stays one statement per figure whatever the project holds (GRPH-431).
    Home and the sidebar ask for `triage_waiting` (GRPH-2143, GRPH-2352), which is held
    between changes so the shell's per-route read stays bounded with it included.
    A field not asked for is absent, never 0 or null — null means a source failed.
    """
    from app.services import memory as mem_svc
    from app.services import requests as req_svc

    if not project_id:
        # No project resolved means no scope. Zeroes, not the whole instance — asking bare
        # is how a nav badge ends up counting every project on the box.
        return {
            "items": 0, "items_in_progress": 0, "requests": 0, "review": 0,
            "triage_new": 0, "lessons_published": 0,
            **{k: 0 for k in BADGE_FIELDS},
            **{k: 0 for k in MEASURE_FIELDS},
        }

    def _count(model, **where) -> int:
        stmt = select(func.count()).select_from(model).where(model.project_id == project_id)
        for col, val in where.items():
            stmt = stmt.where(getattr(model, col) == val)
        return db.scalar(stmt) or 0

    # The reviewer's real backlog is candidates PLUS anything auto-published without them
    # (AL-287) — counting only candidates reads as "no work" on a project whose agents publish
    # directly, which is exactly when there is most to look at. Mirrors the nav's own filter.
    candidates = mem_svc.list_shards(db, project_id=project_id, status="candidate")
    auto = mem_svc.auto_triaged_shards(db, project_id=project_id)
    review = len(candidates) + sum(1 for s in auto if s.scoring_source in ("trusted", "agent"))

    from app.models import MemoryShard
    from app.services import triage as triage_svc

    in_progress = _count(Item, status="in_progress")
    badges = badge_counts(db, project_id)
    on_request: dict = {}
    if "triage_waiting" in include:
        # The Triage page's own `all` count. Home and the sidebar's Triage badge ask for it,
        # and the sidebar reads on every route (GRPH-2352), so the blocker and collision part
        # — the page's reads, which grow with the item count — is held per project while
        # nothing it is computed from changes, for at most the polling interval. A hit is two
        # statements whatever the project holds.
        on_request["triage_waiting"] = triage_svc.held_waiting_count(db, project_id)
    return {
        "items": _count(Item),
        "items_in_progress": in_progress,
        "requests": _count(Request),
        "review": review,
        "triage_new": req_svc.untriaged_count(db, project_id),
        "lessons_published": mem_svc.count_published_lessons(db, project_id),
        **badges,
        # The canonical measures (GRPH-2143). Every surface that shows one of these reads it
        # here, so two pages cannot disagree about it; a surface showing a scoped variant
        # names the scope in its label.
        "agents_online": badges["live_agents"],
        **on_request,
        "blocked": _count(Item, status="blocked"),
        "in_progress": in_progress,
        # The Memory page's "Needs a decision" queue, row for row (GRPH-2209):
        # `memory.score_candidates` scores every live candidate that has an embedding, one row
        # each, and `queue_counts["needs_decision"]` is that length. `review` above also folds
        # in recent auto-actions (AL-287), a population no Memory queue shows, so a badge
        # reading it said 230 above a page saying 227.
        "memory_to_review": sum(1 for s in candidates if s.embedding is not None),
        # Every shard not rejected — the set Usage's per-project "shards" counts (GRPH-2209).
        "shards": db.scalar(select(func.count()).select_from(MemoryShard).where(
            MemoryShard.project_id == project_id, MemoryShard.status != "rejected")) or 0,
    }


#: The canonical measures GRPH-2143 defines once for every surface that shows them.
MEASURE_FIELDS = ("agents_online", "triage_waiting", "blocked", "in_progress",
                  "memory_to_review", "shards")

#: Measures computed only when a caller names them in `include` (the read's `?include=`):
#: each costs a page render, not a COUNT, and the shell fetches this read on every route.
ON_REQUEST_FIELDS = frozenset({"triage_waiting"})

#: The fields GRPH-1132 added for the sidebar badges, in the order the nav draws them.
BADGE_FIELDS = ("items_open", "requests_untriaged", "code_nodes", "mcp_tools",
                "fleet_agents", "outposts", "live_agents")

# `groupOutposts` (web/src/features/fleet/outposts.ts): a label like `opus @ mac:wt-2`.
# The colon of the documented `host:worktree` form is kept in the capture: it says the word
# before it was written as a host.
_LABEL_HOST = re.compile(r"@\s*([^:\s]+:?)")
# GRPH-3348: a worktree or line name after `@` (`qwen4-max @ line-86 GRPH-3344`) is not a
# machine. The label fallback keeps the documented `model @ host[:worktree]` form and reads
# these as unspecified instead of inventing an outpost per checkout. Kept in step with
# `outpostHost` in web/src/features/fleet/outposts.ts.
# gbfleet also names reviewer worktrees review-<item key>-<slot>, e.g. review-GRPH-3336-1.
_WORKTREE_TOKEN = re.compile(r"^(?:line|wt|review-[A-Za-z][A-Za-z0-9]{1,3}-\d+)-\d+$")
# The folder an agent registered from: the last part of `Agent.worktree`, either separator.
# The shapes above are only the names gbfleet used when this was written. Its default wave
# is `wave` (`wave-1`), a watcher's is `watch-<event>-<id>`, a bounce is `line-89-bounce`,
# and a person names a checkout anything. The folder itself is the general test.
_WORKTREE_NAME = re.compile(r"([^/\\]+)[/\\]*$")


def worktree_name(worktree: object) -> str:
    """The folder name of a registered worktree path; "" when there is none."""
    match = _WORKTREE_NAME.search(worktree) if isinstance(worktree, str) else None
    return match.group(1) if match else ""


def outpost_host(capabilities_host: object, label: str | None, worktree: object = None) -> str:
    """The host an agent is grouped under on the Outposts page; "" is unspecified.

    A recorded host wins. Otherwise the word after `@` in the label, unless it names a
    checkout: a gbfleet worktree shape, or the folder this agent registered from
    (`worktree`). `opus @ mac:wt-2` is the documented form and its `mac` is a host whatever
    the folder is called.
    """
    if isinstance(capabilities_host, str) and capabilities_host.strip():
        return capabilities_host.strip()
    match = _LABEL_HOST.search(label or "")
    written = match.group(1) if match else ""
    token = written.rstrip(":")
    if _WORKTREE_TOKEN.match(token):
        return ""
    if token and not written.endswith(":") and token == worktree_name(worktree):
        return ""
    return token


def badge_counts(db: Session, project_id: str) -> dict[str, int]:
    """The Build/Observe badge numbers (GRPH-1132). One statement each, none per row."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import or_

    from app.mcp_server import LIVE_TOOL_COUNT
    from app.models import Agent, ApiKey
    from app.services import code_graph as code_svc
    from app.services import fleet as fleet_svc
    from app.services import requests as req_svc

    roster = (Agent.project_id == project_id, Agent.dismissed_at.is_(None))
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=fleet_svc.presence_ttl_seconds())
    live = db.scalar(
        select(func.count()).select_from(Agent)
        .outerjoin(ApiKey, ApiKey.id == Agent.api_key_id)
        .where(*roster, Agent.last_seen_at >= cutoff, Agent.state != "quarantined",
               or_(ApiKey.id.is_(None), ApiKey.revoked.is_(False)))
    ) or 0

    # Outposts are grouped by a host that may live in a JSON capability OR be parsed out of
    # the label, which no portable SQL expression does on both engines. So the database
    # collapses rows to their distinct (host, label) pairs and Python applies the page's
    # rule to those: still one statement, and it reads pairs rather than agents. A count
    # written as `count(distinct host)` would drop the label-derived and unspecified
    # buckets and disagree with the page it links to.
    #
    # On Postgres the label's host is cut out in SQL with the same pattern (GRPH-3063), so the
    # pairs are (host, label host): one per outpost-ish, not one per distinctly-labelled agent.
    # A box of 60,000 agents with unique labels read and parsed 60,000 pairs here per route.
    #
    # GRPH-3348: a label host that is the agent's own worktree folder is dropped in the same
    # statement, with the same two patterns, so every worktree does not become a pair. The
    # documented `host:worktree` form keeps its colon in the capture and so never equals a
    # folder name.
    if db.get_bind().dialect.name == "postgresql":
        label_host = func.substring(Agent.label, _LABEL_HOST.pattern)
        folder = func.substring(Agent.worktree, _WORKTREE_NAME.pattern)
        kept = case((label_host == folder, None), else_=label_host)
        pairs = db.execute(
            select(Agent.capabilities["host"].as_string(), kept).where(*roster).distinct()
        ).all()
        hosts = {outpost_host(host, f"@{lh}" if lh else "") for host, lh in pairs}
    else:
        rows = db.execute(
            select(Agent.capabilities["host"].as_string(), Agent.label, Agent.worktree)
            .where(*roster).distinct()
        ).all()
        hosts = {outpost_host(host, label, worktree) for host, label, worktree in rows}

    return {
        "items_open": db.scalar(
            select(func.count()).select_from(Item)
            .where(Item.project_id == project_id, Item.status != "done")
        ) or 0,
        "requests_untriaged": req_svc.untriaged_count(db, project_id),
        "code_nodes": code_svc.count_nodes(db, project_id),
        "mcp_tools": LIVE_TOOL_COUNT,
        "fleet_agents": db.scalar(select(func.count()).select_from(Agent).where(*roster)) or 0,
        "outposts": len(hosts),
        "live_agents": live,
    }


# ---- project switcher summaries (GRPH-1131 / PRD-P59 D3) -----------------------------------

def _aware(dt: datetime | None) -> datetime | None:
    # SQLite hands back naive datetimes, Postgres aware ones; both are UTC here.
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def project_summaries(db: Session, readable_ids: list[str],
                      include_archived: bool = False) -> list[dict]:
    """One switcher row per readable project, from grouped aggregates (GRPH-1131).

    The caller passes the authz-resolved readable ids and every query is filtered by them, so
    a project outside the list is neither returned nor counted. The statement count is fixed —
    one per source, never one per project or item — because fetching each project's
    collections to count them is the GRPH-431 hang.

    - `agent_count` is the roster `list_agents` shows: every agent not dismissed.
    - `live_agents` is fleet presence: heartbeat inside the presence TTL, not quarantined.
    - `last_activity_at` is the latest item change or audit event; null when there is none.
    """
    from app.services import fleet as fleet_svc
    from app.services import gitops

    if not readable_ids:
        return []
    q = select(Project).where(Project.id.in_(readable_ids))
    if not include_archived:  # GRPH-1955: the switcher leaves archived projects out
        q = q.where(Project.archived_at.is_(None))
    projects = list(db.scalars(q.order_by(Project.name)).all())
    if not projects:
        return []
    ids = [p.id for p in projects]

    items = {pid: (n, latest) for pid, n, latest in db.execute(
        select(Item.project_id, func.count(), func.max(Item.updated_at))
        .where(Item.project_id.in_(ids)).group_by(Item.project_id))}

    live_cutoff = datetime.now(timezone.utc) - timedelta(seconds=fleet_svc.presence_ttl_seconds())
    is_live = (Agent.last_seen_at >= live_cutoff) & (Agent.state != "quarantined")
    agents = {pid: (n, live or 0) for pid, n, live in db.execute(
        select(Agent.project_id, func.count(), func.sum(case((is_live, 1), else_=0)))
        .where(Agent.project_id.in_(ids), Agent.dismissed_at.is_(None))
        .group_by(Agent.project_id))}

    events = dict(db.execute(
        select(Event.project_id, func.max(Event.ts))
        .where(Event.project_id.in_(ids)).group_by(Event.project_id)).all())

    benchmarks = set(db.scalars(
        select(BenchRun.project_id).where(BenchRun.project_id.in_(ids))
        .group_by(BenchRun.project_id)))

    branches = gitops.base_branches(db, projects)

    out = []
    for p in projects:
        item_count, item_latest = items.get(p.id, (0, None))
        agent_count, live = agents.get(p.id, (0, 0))
        stamps = [t for t in (_aware(item_latest), _aware(events.get(p.id))) if t is not None]
        out.append({
            "id": p.id,
            "name": p.name,
            "tag": p.tag,
            "accent": p.accent,
            "item_count": item_count,
            "agent_count": agent_count,
            "live_agents": int(live),
            "default_branch": branches.get(p.id),
            "last_activity_at": max(stamps) if stamps else None,
            "archived_at": p.archived_at,
            "is_benchmark": p.id in benchmarks,
        })
    return out


# ---- archive (GRPH-1955) ---------------------------------------------------------------------
# A soft, reversible put-away for a finished walk or test project. Not a delete: a delete would
# cascade through items, events and attestations, and free the tag, which retag forbids (a
# retired tag is never reclaimed). An archived project keeps everything readable by id; it
# leaves the default lists, refuses work writes, and its custom and adopted rules stop holding
# and recording.

#: The refusal every work write on an archived project raises.
ARCHIVED_RULE = "project.archived_refuses_writes"
#: Archive and unarchive are a person's act: an agent key is refused with this, never a 401.
ARCHIVE_PERSON_ONLY_RULE = "project.archive_person_only"
#: ... and an owner's or admin's, not any writer's.
ARCHIVE_NEEDS_ADMIN_RULE = "project.archive_needs_admin"
ARCHIVE_REASON_MAX = 500


def is_archived(db: Session, project_id: str | None) -> bool:
    if not project_id:
        return False
    return db.scalar(select(Project.archived_at).where(Project.id == project_id)) is not None


def archived_ids(db: Session) -> set[str]:
    return set(db.scalars(select(Project.id).where(Project.archived_at.is_not(None))))


def refuse_if_archived(db: Session, project_id: str | None, what: str = "this write") -> None:
    """Refuse a work write — claim, delegate, create or update an item — on an archived project.

    A 409 that names the archived state and the way back, so an agent reads why rather than an
    empty board. Raised before anything is written."""
    if not is_archived(db, project_id):
        return
    project = db.get(Project, project_id)
    from app.errors import Refused
    raise Refused(
        409,
        f"project {project.tag} ({project.id}) is archived: {what} is refused. An archived "
        "project's items, events and history stay readable, and nothing is written to it.",
        rule_id=ARCHIVED_RULE,
        hint="a project owner or admin unarchives it in Settings",
    )


def set_archived(db: Session, project: Project, *, archived: bool, actor_user_id: str,
                 reason: str = "") -> Project:
    """Archive (with a reason) or unarchive. Idempotent: archiving an archived project keeps
    its first stamp. The caller checks who may; this records what was decided."""
    if archived:
        reason = (reason or "").strip()
        if not reason:
            raise ValueError("archiving a project needs a reason")
        if len(reason) > ARCHIVE_REASON_MAX:
            raise ValueError(f"the reason is at most {ARCHIVE_REASON_MAX} characters")
        if project.archived_at is None:
            project.archived_at = utcnow()
            project.archived_reason = reason
            project.archived_by = actor_user_id
    else:
        project.archived_at = None
        project.archived_reason = ""
        project.archived_by = None
    db.commit()
    db.refresh(project)
    return project


# ---- release ref (GRPH-1109 / PRD-P57 S2) ----------------------------------------------------

RELEASE_REF_LITERAL = "release_ref stores one literal ref, not a pattern"


def normalize_repo_url(raw: str | None) -> str | None:
    """`host/owner/name` — one spelling for every way a remote is written. None/blank clears.

    `https://github.com/Acme/App.git`, `git@github.com:acme/app` and `ssh://git@github.com:22/acme/app/`
    are the same repository. Credentials, scheme, port, a trailing `.git` and case are dropped.
    cli/src/gban/setup.py:normalize_remote is the same rule (a separate distribution cannot import
    this); a test on each side pins the same table.
    """
    value = (raw or "").strip()
    if not value:
        return None
    m = re.match(r"^(?:[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)(?::\d*)?|(?:[^@/]*@)?([^/:]+):?)/?(.+)$",
                 value, re.IGNORECASE)
    path = m.group(3).strip("/") if m else ""
    if path.endswith(".git"):
        path = path[:-4]
    if not m or any(ch.isspace() for ch in value) or "/" not in path:
        raise ValueError(f"repo_url {value!r} must look like host/owner/name")
    return f"{m.group(1) or m.group(2)}/{path}".lower()


#: GRPH-2872 (P136 Origin). The host a `repo_url` names is the source of truth the person
#: chose. `cursor.com/…` is Origin; `github.com/…` is GitHub, even for a repository Origin
#: mirrors from GitHub. The box never works out a mirror on its own.
ORIGIN_HOST = "cursor.com"
GITHUB_HOST = "github.com"


def repo_host(repo_url: str | None) -> str:
    """The host of a `repo_url`, lowercased; "" when there is none or it is not a remote."""
    try:
        norm = normalize_repo_url(repo_url)
    except ValueError:
        return ""
    return norm.split("/", 1)[0] if norm else ""


def is_origin_repo(repo_url: str | None) -> bool:
    """True when `repo_url` names Origin. Such a repository is never read through GitHub
    or `gh`: the box does not call GitHub for it, whatever a pull-request link says."""
    return repo_host(repo_url) == ORIGIN_HOST


def set_repos(project: Project, raw: list[str] | None) -> list[str]:
    """Replace the project's repositories (GRPH-2689). Each normalized; duplicates dropped,
    first spelling's position kept; `repo_url` becomes the first entry (None when empty), so
    a client that reads only `repo_url` still sees the project's primary repository.
    `ValueError` names the first entry that is not a remote — nothing is written then."""
    out: list[str] = []
    for value in raw or []:
        norm = normalize_repo_url(str(value) if value is not None else None)
        if norm and norm not in out:
            out.append(norm)
    project.repos = out
    project.repo_url = out[0] if out else None
    from app.services.repo_visibility import forget_unowned

    forget_unowned(project)
    return out


def set_repo_url(project: Project, raw: str | None) -> str | None:
    """The older one-string write (GRPH-1365), kept in step with `repos` (GRPH-2689): a value
    becomes the FIRST repository (moved there if already listed); null clears only that first
    entry, so the project's other repositories are not lost to a client that never knew them."""
    norm = normalize_repo_url(raw)
    rest = list(project.repos or [])
    if norm is None:
        set_repos(project, rest[1:])
    else:
        set_repos(project, [norm] + [r for r in rest if r != norm])
    return project.repo_url


def normalize_release_ref(raw: str | None) -> str | None:
    """`None` or blank clears; anything else must be ONE literal branch name.

    Globs are refused with the same metacharacters gitops refuses on its branch literals
    (`gitops.GLOB_METACHARS`), and so are naming tokens and whitespace: this column stores
    the one ref the merge rule watches, so `release/*` has no single answer to give.
    """
    from app.services.gitops import GLOB_METACHARS

    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    if any(ch in value for ch in GLOB_METACHARS) or "{" in value or "}" in value:
        raise ValueError(f"{RELEASE_REF_LITERAL}: {value!r} is a pattern")
    if any(ch.isspace() for ch in value):
        raise ValueError(f"{RELEASE_REF_LITERAL}: {value!r} contains whitespace")
    return value


def set_release_ref(db: Session, project: Project, raw: str | None) -> str | None:
    """Store (or clear) the project's release ref. Caller commits.

    No linked-box check, on purpose: the gitops PATCH refusal on a linked box guards the
    org's delivery contract, and this is a fact about this box's own repository.
    """
    project.release_ref = normalize_release_ref(raw)
    return project.release_ref


def release_ref_view(db: Session, project_id: str | None) -> dict:
    """`{ref, source}` for a reader that must not mistake unset for `main`.

    `source` is `project` when set and `unmeasured` when not — the gitops word for the
    same state, so a supervisor never has to treat a bare null as an answer. A missing
    project is `unknown`: nobody could look, which is not the same as nothing set.
    """
    project = db.get(Project, project_id) if project_id else None
    if project is None:
        return {"ref": None, "source": "unknown"}
    if project.release_ref:
        return {"ref": project.release_ref, "source": "project"}
    return {"ref": None, "source": "unmeasured"}


#: Each switch a project has for what a linked box sends the console. `stack_health` (the scan
#: health report, GRPH-P155 S2) is NOT in the box push's `publishing` object
#: (`box_push._publishing`): the console refuses a whole box push carrying a key it does not know.
PUBLISH_FLAGS = {"specs": "publish_specs", "item_digests": "publish_item_digests",
                 "stack_health": "publish_stack_health"}


def set_publish_to_org(db: Session, project: Project, flags: dict[str, bool], *, actor) -> dict[str, bool]:
    """Apply publish-to-org flags (GRPH-1674); returns `{flag: new_value}` for the ones that CHANGED.

    Each change records a `publish_to_org` activity event naming who changed which flag, and
    commits. Owner/admin is the caller's check (the REST route). Turning a flag off is what the
    spec / digest publishers (GRPH-1676 / GRPH-1678) purge on; they ask `box_push.publish_enabled`.
    """
    from app.services import events as events_svc

    changed: dict[str, bool] = {}
    for name, value in flags.items():
        col = PUBLISH_FLAGS[name]
        if bool(getattr(project, col)) != value:
            setattr(project, col, value)
            changed[name] = value
    db.commit()
    for name, value in changed.items():
        events_svc.record_user(db, actor, action="publish_to_org", target_type="project",
                               target_id=project.id, project_id=project.id,
                               meta={"flag": name, "value": value, "by": actor.id})
    return changed


def set_watcher_opt_in_on_approval(db: Session, project: Project, on: bool | None, *,
                                   actor) -> bool:
    """Set the project's "new approvals start opted in to the standing watcher" override
    (GRPH-2406, GRPH-2726): True on, False off, None back to inheriting the org default.
    Returns whether it changed. Owner/admin is the caller's check (the REST route).

    Changes no PRD: it is read only when a PRD reaches `approved`
    (`prds.apply_watcher_opt_in_on_approval`), so a PRD approved before it changed stays as it
    is, and turning it off leaves every opted-in PRD opted in."""
    from app.services import events as events_svc

    value = None if on is None else bool(on)
    if project.watcher_opt_in_on_approval == value:
        return False
    project.watcher_opt_in_on_approval = value
    db.commit()
    events_svc.record_user(db, actor, action="watcher_opt_in_on_approval", target_type="project",
                           target_id=project.id, project_id=project.id,
                           meta={"value": value, "by": actor.id})
    return True


def set_review_key_rule(db: Session, project: Project, level: str, *, actor) -> bool:
    """Set the project's review-key level, `advise` or `enforce` (GRPH-3504). Returns whether
    it changed. Owner/admin, and a person, is the caller's check (the REST route). An item
    already in review keeps its place: nothing here touches items, the rule is read when a
    reviewer claims or signs off."""
    from app.services import events as events_svc
    from app.services.fleet import REVIEW_KEY_RULE_LEVELS

    if level not in REVIEW_KEY_RULE_LEVELS:
        raise ValueError("review_key_rule must be advise or enforce")
    if project.review_key_rule == level:
        return False
    before = project.review_key_rule
    project.review_key_rule = level
    db.commit()
    events_svc.record_user(db, actor, action="review_key_rule", target_type="project",
                           target_id=project.id, project_id=project.id,
                           meta={"from": before, "to": level, "by": actor.id})
    return True


# ---- delete (GRPH-2421) ----------------------------------------------------------------------

# Foreign keys into `projects` that point at ANOTHER project's row from a row that is not the
# doomed project's to lose. Only these are set to NULL on delete; every other column into
# `projects` scopes its row to the project, so the row goes with it. NULL is never the answer
# for a scoping column: on api_keys, memory_shards, custom_rules, rule_toggles, fleet_profiles
# and events NULL reads as "global", so nulling one would widen what the row reaches.
_CROSS_PROJECT_REFS = frozenset({("memory_shards", "attributed_project_id")})


def _purge_rows(db: Session, table, condition, path: frozenset = frozenset()) -> None:
    """Delete the rows of `table` matching `condition`, children first.

    A direct foreign key into `projects` takes its row with it unless it is listed in
    _CROSS_PROJECT_REFS. Below that, a nullable foreign key into a doomed row is set to NULL
    (the referencing row is not this project's to lose) and a required one takes the row with it.
    `path` holds the edges on the way down, so a cycle of foreign keys stops instead of
    recursing forever; it is per path, not global, so an edge reached again under a different
    condition is still emptied."""
    from sqlalchemy import delete, update
    is_projects = table.name == Project.__table__.name
    for child in table.metadata.sorted_tables:
        for fk in child.foreign_keys:
            edge = (child.name, fk.parent.name, table.name)
            if fk.column.table is not table or edge in path:
                continue
            keys = select(fk.column).where(condition)
            if is_projects:
                nullable = (child.name, fk.parent.name) in _CROSS_PROJECT_REFS
            else:
                nullable = fk.parent.nullable and not fk.parent.primary_key
            if nullable:
                db.execute(update(child).where(fk.parent.in_(keys)).values({fk.parent.name: None}))
            else:
                _purge_rows(db, child, fk.parent.in_(keys), path | {edge})
    db.execute(delete(table).where(condition))


# Where a project's id is held in a plain column, with no foreign key for _purge_rows to follow
# from `projects`. These rows are the project's own and go with it. A project id is a slug of
# the name, so a project re-created under the same name gets the same id and would otherwise
# find them waiting: the old project's baseline chunks as its own search hits, a code-sync
# manifest saying its graph is already pushed, a cloud mapping it never made.
_UNLINKED_PROJECT_REFS = (
    ("alerts", "project_id"),
    ("code_sync_state", "project_id"),
    ("document_chunks", "project_id"),
    # A grant onto a project that is gone grants nothing; the installation itself stays, it is
    # the org's (GRPH-2845). No foreign key: a pulled catalog can name a project this box lacks.
    ("installation_grants", "project_id"),
    ("prd_link_messages", "project_id"),
    # No foreign key at all: the append-only old→new map would outlive its project.
    ("prd_renumbers", "project_id"),
    # A pin of a spec in a linked project (GRPH-3264) records its home project here. With
    # that project gone there is no spec to rely on, so the pin goes; the PRD that cited it
    # keeps its text and the token reads as unresolved. The PRD's own project is
    # `prd_specs.project_id`, a real foreign key the walk follows.
    ("prd_specs", "spec_project"),
    ("remote_spec", "project_id"),
    ("sync_manifest", "project_id"),
    ("sync_outbox", "project_id"),
    ("sync_project", "local_project_id"),
    ("sync_proposal", "project_id"),
    ("touch_predictions", "project_id"),
    ("watcher_reports", "project_id"),
)
# grill_turns, grill_dimensions, prd_versions, verdicts and prd_request_links also hold a
# project_id, but on a composite foreign key into prds (GRPH-2537): the walk from projects
# reaches them through prds and takes them with it, so they are not unlinked and not listed.

# Columns that name a project and that delete leaves alone, each with why. Together with
# _UNLINKED_PROJECT_REFS and _SCRUBBED_PROJECT_REFS this accounts for every such column that
# has no foreign key: test_project_delete fails on one that is on none of the three.
_KEPT_PROJECT_REFS = {
    ("llm_call_spans", "project_id"):
        "cost history outlives the project it was billed to (GRPH-225, the model says so)",
    ("spec_publish", "project_id"):
        "the row is what the next sync reads to withdraw the published spec from the console, "
        "and that sync drops it (GRPH-1676); deleting it here would leave the copy published",
    ("spec_publish", "project_name"): "the name that withdrawal sends; goes with the row above",
    ("remote_spec", "project_name"): "a name, on a row removed by its project_id",
    ("sync_project", "cloud_project_id"):
        "the console's id for the project, not this box's; the row goes by local_project_id",
    ("sync_project", "cloud_project_tag"): "the console's tag, on the same row",
    ("items", "filed_from_project_id"):
        "provenance of an item filed through a link: the linking project can be deleted "
        "and the filed item keeps where it came from (GRPH-2577)",
    ("prds", "filed_from_project_id"):
        "provenance of a PRD filed through a link, kept for the same reason (GRPH-2914)",
}

# JSON columns keyed by project id: _purge_unlinked removes the key and the row stays (it is a
# person's machine, not the project's).
_SCRUBBED_PROJECT_REFS = frozenset({("machines", "projects")})


def _purge_unlinked(db: Session, project_id: str) -> None:
    """Remove what holds the project's id without a foreign key. Runs before the walk from
    `projects`, while the project's PRDs can still be listed."""
    from sqlalchemy import delete
    from app.models import DecomposeJob, Machine, Prd, RecommendationMark

    tables = Project.__table__.metadata.tables
    for name, column in _UNLINKED_PROJECT_REFS:
        _purge_rows(db, tables[name], tables[name].c[column] == project_id)
    # A recommendation card a person marked on this project: the id sits in `scope_id`.
    db.execute(delete(RecommendationMark).where(RecommendationMark.scope == "project",
                                                RecommendationMark.scope_id == project_id))
    # Keyed by PRD id, with no foreign key to the PRD: a decompose call that may still be
    # running.
    prd_ids = select(Prd.id).where(Prd.project_id == project_id)
    db.execute(delete(DecomposeJob).where(DecomposeJob.prd_id.in_(prd_ids)))
    # machines.projects (_SCRUBBED_PROJECT_REFS): the latest doctor report per project id.
    for machine in db.scalars(select(Machine)):
        if project_id in (machine.projects or {}):
            # Reassigned: a mutated JSON dict is not change-tracked.
            machine.projects = {k: v for k, v in machine.projects.items() if k != project_id}
    db.flush()


def may_delete_permanently(db: Session, user, project: Project) -> bool:
    """Who may wipe a project for good (GRPH-2500): an admin, never just its owner.

    A delete frees the project's id and tag for reuse, so references rendered under them
    (`TAG-1`, `TAG-P1`) can come to name another project's work. Archive keeps both and is the
    owner's act; the permanent delete is kept for an admin who really needs the data gone.

    Hosted: an owner or admin of the project's org, or a platform operator. Self-host, where
    there are no orgs: the box admin (`code_sync.is_box_admin` — the operator, or someone the
    operator made owner/admin of a project the operator owns)."""
    from app.config import settings
    from app.security import authz
    from app.services import code_sync, quotas

    if settings.hosted_mode:
        if quotas.is_platform_admin(user):
            return True
        return bool(project.org_id) and authz.org_admin_rank(
            authz.org_role(db, user.id, project.org_id))
    return code_sync.is_box_admin(db, user)


def delete_project(db: Session, project: Project) -> dict:
    """Remove a project and everything scoped to it (GRPH-2421). The caller checks who may.

    Returns the identity of what was removed, so the caller can record the event on nothing
    that is about to vanish. One commit: a refusal midway leaves the project whole.

    Not reached, on purpose: what _KEPT_PROJECT_REFS names; stored bytes, which are
    content-addressed and may be another project's too; and the copy a linked console holds
    (`cloud_project_id` in the reply says there is one), because a delete that waited on
    another machine could not be one commit. Purge that first, from the sync settings."""
    from app.models import SyncProject

    mapping = db.get(SyncProject, project.id)
    info = {"id": project.id, "tag": project.tag, "name": project.name,
            "cloud_project_id": (mapping.cloud_project_id or None) if mapping else None}
    pid = project.id
    table = Project.__table__
    try:
        _purge_unlinked(db, pid)
        _purge_rows(db, table, table.c.id == pid)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.expire_all()
    return info


# ---- installations (GRPH-2845 / GRPH-P136 "The installation") ------------------------------

#: Connectors this version knows. Checked in code, never stored as a flag: a row whose
#: connector is not here is still kept (it came from a newer console) and is never refused on
#: a pull — only a local save refuses it.
KNOWN_CONNECTORS = ("github", "gitlab", "origin", "linear")
SHELVES = ("forge", "tracker", "destination")
HOLDERS = ("box", "org")
REACH_STATES = ("reachable", "unreachable", "unknown")
#: What a field the other side omitted reads as. Never filled in with a guess such as `forge`.
UNKNOWN = "unknown"


#: The label a row carries while its connector is not in `KNOWN_CONNECTORS` (GRPH-2848).
UNSUPPORTED_LABEL = "a connector this version does not support"


class UnknownConnector(ValueError):
    """A local save named a connector this box does not know. The message names it."""

    def __init__(self, connector: str):
        self.connector = connector
        super().__init__(f"unknown connector {connector!r}: this box knows "
                         f"{', '.join(KNOWN_CONNECTORS)}")


class ReadOnlyInstallation(ValueError):
    """A local save named a cached row whose connector this box does not know (GRPH-2848).

    The row is the console's and is shown read-only: the box neither edits it nor turns it
    into an installation of a connector it does know. The message names the connector."""

    def __init__(self, installation_id: str, connector: str):
        self.installation_id, self.connector = installation_id, connector
        super().__init__(f"installation {installation_id!r} is {connector!r}, "
                         f"{UNSUPPORTED_LABEL}: it is shown read-only and this box does not "
                         f"save over it")


def _clean_grants(grants: list[dict] | None, *, strict: bool) -> list[dict]:
    """`{project_id, repo_url, reach}` rows, repo_url normalized, duplicates dropped.

    `strict` (a local save) refuses a missing project or an unknown reach; a catalog row reads
    an omitted or unrecognised reach as `unknown` and keeps the grant.
    """
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for raw in grants or []:
        raw = raw if isinstance(raw, dict) else {}
        project_id = str(raw.get("project_id") or "").strip()
        if not project_id:
            if strict:
                raise ValueError("a grant needs a project_id")
            continue
        repo = raw.get("repo_url")
        try:
            repo_url = normalize_repo_url(str(repo) if repo is not None else None) or ""
        except ValueError:
            if strict:
                raise
            repo_url = str(repo).strip()
        reach = raw.get("reach")
        if reach not in REACH_STATES:
            if strict and reach is not None:
                raise ValueError(f"reach {reach!r} must be one of {', '.join(REACH_STATES)}")
            reach = UNKNOWN
        if (project_id, repo_url) in seen:
            continue
        seen.add((project_id, repo_url))
        out.append({"project_id": project_id, "repo_url": repo_url, "reach": reach})
    return out


def _apply_installation(db: Session, inst: Installation, fields: dict, grants: list[dict]) -> None:
    """Write the fields and bring the grants to `grants`, in place.

    A grant that is still there keeps its row and takes the new reach; one that is gone is
    deleted; a new one is added. Replacing the whole list would insert the kept grants before
    deleting their old rows, and the unique constraint refuses that on the second pull.
    """
    for key, value in fields.items():
        setattr(inst, key, value)
    wanted = {(g["project_id"], g["repo_url"]): g for g in grants}
    for grant in list(inst.grants):
        keep = wanted.pop((grant.project_id, grant.repo_url), None)
        if keep is None:
            inst.grants.remove(grant)
        else:
            grant.reach = keep["reach"]
    for g in wanted.values():
        inst.grants.append(InstallationGrant(**g))
    db.flush()


def save_installation(db: Session, *, connector: str, shelf: str, account_label: str = "",
                      permissions: list[str] | None = None, key_fingerprint: str | None = None,
                      holder: str = "box", holder_deployment_id: str | None = None,
                      local_copy: bool = False, grants: list[dict] | None = None,
                      installation_id: str | None = None) -> Installation:
    """A local save of one installation. Refuses what this box does not know, naming it.

    A connector outside `KNOWN_CONNECTORS` raises `UnknownConnector` and nothing is written —
    it is not stored as a forge. An `installation_id` naming a cached row whose own connector
    this box does not know raises `ReadOnlyInstallation`: that row is read-only here, whatever
    connector the save names. A box holder records the deployment that holds the key (this
    box when none is named). `local_copy` is only meaningful once the org is the holder.
    Flushes; the caller commits.
    """
    connector = (connector or "").strip()
    if connector not in KNOWN_CONNECTORS:
        raise UnknownConnector(connector)
    if shelf not in SHELVES:
        raise ValueError(f"shelf {shelf!r} must be one of {', '.join(SHELVES)}")
    if holder not in HOLDERS:
        raise ValueError(f"holder {holder!r} must be one of {', '.join(HOLDERS)}")
    if local_copy and holder != "org":
        raise ValueError("local_copy is a copy kept after the org became the holder")
    if holder == "box" and not holder_deployment_id:
        from app.services.registration import deployment_id
        holder_deployment_id = deployment_id(db)
    clean = _clean_grants(grants, strict=True)
    inst = db.get(Installation, installation_id) if installation_id else None
    if inst is not None and inst.connector not in KNOWN_CONNECTORS:
        raise ReadOnlyInstallation(inst.id, inst.connector)
    if inst is None:
        inst = Installation(id=installation_id or "ins_" + uuid.uuid4().hex[:12])
        db.add(inst)
    _apply_installation(db, inst, {
        "connector": connector, "shelf": shelf, "account_label": account_label or "",
        "permissions": [str(p) for p in permissions or []],
        "key_fingerprint": key_fingerprint or None, "holder": holder,
        "holder_deployment_id": holder_deployment_id if holder == "box" else None,
        "local_copy": bool(local_copy),
    }, clean)
    return inst


def installation_fields_from_catalog(row: dict, *, local_projects: dict[str, str] | None = None,
                                     ) -> tuple[dict, list[dict]]:
    """Read one catalog row from the console into stored fields, inventing nothing.

    The names are the wire's (`docs/installations-contract.md`): `account`, `fingerprint`,
    `holder_deployment`, `base_hash`, and `grants` of `{project, repo, reach}`. This box's own
    column names are read too, the wire's first. `project` is the console's project id;
    `local_projects` maps it to this box's project, and a project this box does not have
    keeps the console's id.

    An omitted `shelf` or `holder` is stored NULL and reads as `unknown` — never `forge`. A
    connector this box does not know is kept as given (the console is newer than this box).
    Omitted reach is `unknown`. An omitted `local_copy` is None, not false. An omitted
    `base_hash` is "": a catalog row whose version the console did not say. Raises
    `ValueError` only for a row with no id or no connector, which cannot name an installation
    at all.
    """
    ins_id = str(row.get("id") or "").strip()
    connector = str(row.get("connector") or "").strip()
    if not ins_id or not connector:
        raise ValueError("a catalog row needs an id and a connector")
    shelf = row.get("shelf")
    holder = row.get("holder")
    base_hash = row.get("base_hash")
    fields = {
        "id": ins_id,
        "connector": connector,
        "shelf": str(shelf) if shelf else None,
        "account_label": str(row.get("account") or row.get("account_label") or ""),
        "permissions": [str(p) for p in row.get("permissions") or []],
        "key_fingerprint": row.get("fingerprint") or row.get("key_fingerprint") or None,
        "holder": str(holder) if holder else None,
        "holder_deployment_id": (row.get("holder_deployment") or row.get("holder_deployment_id")
                                 or None) if holder == "box" else None,
        # None = the row did not say. The copy is this box's own fact, so a pull that is
        # silent about it leaves what the box has (`cache_catalog_row`).
        "local_copy": bool(row["local_copy"]) if row.get("local_copy") is not None else None,
        "base_hash": str(base_hash) if base_hash else "",
    }
    grants = []
    for raw in row.get("grants") or []:
        raw = raw if isinstance(raw, dict) else {}
        project = str(raw.get("project") or raw.get("project_id") or "").strip()
        grants.append({"project_id": (local_projects or {}).get(project, project),
                       "repo_url": raw.get("repo") if raw.get("repo") is not None
                       else raw.get("repo_url"),
                       "reach": raw.get("reach")})
    return fields, _clean_grants(grants, strict=False)


def cache_catalog_row(db: Session, row: dict, *,
                      local_projects: dict[str, str] | None = None) -> Installation:
    """Store (or replace) one pulled catalog row. Never refused for an unknown connector or
    shelf. A row that arrives at another `base_hash` than the one a token pull was stopped at
    lifts the stop: the console's row changed, so the next token pull asks again.

    A row whose last publish the console refused (`publish_conflict`) keeps this box's change:
    the pulled version is not written over it, only its `base_hash` is noted as the console's
    current one (GRPH-2852). Flushes; the caller commits."""
    fields, grants = installation_fields_from_catalog(row, local_projects=local_projects)
    inst = db.get(Installation, fields["id"])
    if inst is not None and inst.publish_conflict:
        seen = inst.publish_current_hash or inst.base_hash or ""
        if inst.token_stop and fields["base_hash"] and fields["base_hash"] != seen:
            # The console's row moved while this box's change was refused: a person consented
            # again, so the stop lifts though the pulled version is not written over the change.
            inst.token_stop, inst.token_stopped_at = None, None
        inst.publish_current_hash = fields["base_hash"] or inst.publish_current_hash
        db.flush()
        return inst
    if inst is None:
        inst = Installation(id=fields["id"])
        db.add(inst)
    elif inst.token_stop and fields["base_hash"] != (inst.base_hash or ""):
        inst.token_stop, inst.token_stopped_at = None, None
    if fields["local_copy"] is None:
        fields["local_copy"] = bool(inst.local_copy)
    # A copy is one kept after the org became the holder; under any other holder it is not one.
    fields["local_copy"] = fields["local_copy"] and fields["holder"] == "org"
    _apply_installation(db, inst, {k: v for k, v in fields.items() if k != "id"}, grants)
    return inst


def iso_utc(dt: datetime | None) -> str | None:
    """ISO 8601 with an offset. SQLite hands a stored UTC time back naive."""
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


#: What the page says once the org has answered that it cannot mint (GRPH-2846).
ORG_SECRET_GONE = ("The org secret is gone. A person starts a new consent on the console; "  # nosec B105 — a message shown to a person, not a credential
                   "this box does not start it.")


def installation_view(inst: Installation) -> dict:
    """The installation as a reader sees it. `supported` is worked out here from the known
    list and never stored, so an upgrade that learns the connector needs no change to the row.
    `holders` names both the org and this box when a person kept a local copy. `token_stop` is
    set once the org answered a token pull with `org_secret_missing` or `unknown_installation`.
    An unsupported row is `read_only` and carries `unsupported_label`: the box shows it, and
    never mints, calls or saves for it (GRPH-2848)."""
    supported = inst.connector in KNOWN_CONNECTORS
    holder = inst.holder or UNKNOWN
    holders = [holder]
    if holder == "org" and inst.local_copy:
        holders = ["org", "box"]
    return {
        "id": inst.id,
        "shelf": inst.shelf or UNKNOWN,
        "connector": inst.connector,
        "supported": supported,
        "read_only": not supported,
        "unsupported_label": None if supported else UNSUPPORTED_LABEL,
        "account_label": inst.account_label or "",
        "permissions": list(inst.permissions or []),
        "key_fingerprint": inst.key_fingerprint,
        "holder": holder,
        "holder_deployment_id": inst.holder_deployment_id,
        "local_copy": bool(inst.local_copy),
        "holders": holders,
        "grants": [{"project_id": g.project_id, "repo_url": g.repo_url,
                    "reach": g.reach or UNKNOWN} for g in inst.grants],
        # None: the console holds no version of this row; it was saved on this box.
        "base_hash": inst.base_hash,
        # None: nothing stopped token pulls. Else the org's own answer and what it means.
        "token_stop": {"reason": inst.token_stop, "detail": ORG_SECRET_GONE,
                       "at": iso_utc(inst.token_stopped_at)}
        if inst.token_stop else None,
        # None: the console has not refused a publish of this row. Else why, and the
        # console's version; both sides are kept until a person decides (GRPH-2852).
        "publish_conflict": {"reason": inst.publish_conflict,
                             "current_hash": inst.publish_current_hash}
        if inst.publish_conflict else None,
    }


def list_installations(db: Session) -> list[Installation]:
    """Every installation on this box, by shelf then connector."""
    return list(db.scalars(select(Installation).order_by(
        Installation.shelf, Installation.connector, Installation.id)))


def project_installations(db: Session, project_id: str, *,
                          connector: str | None = None) -> list[Installation]:
    """The installations granted onto `project_id`, optionally of one connector.

    This is the only answer to "is this project connected to GitHub": an installation with a
    grant onto the project. The per-project `github_connected` / `github_account` /
    `github_repo` strings on `PlatformConfig` are not read — a project that only has those has
    no installation (GRPH-P136 "The installation")."""
    # A subquery, not a join + DISTINCT: Postgres has no equality on the JSON columns.
    granted = select(InstallationGrant.installation_id).where(
        InstallationGrant.project_id == project_id)
    stmt = (select(Installation).where(Installation.id.in_(granted))
            .order_by(Installation.shelf, Installation.connector, Installation.id))
    if connector is not None:
        stmt = stmt.where(Installation.connector == connector)
    return list(db.scalars(stmt))


def project_repo_slug(db: Session, project_id: str, connector: str = "github") -> str | None:
    """`owner/name` of the first repository a `connector` installation grants onto the
    project, or None when no installation of it is granted there."""
    for inst in project_installations(db, project_id, connector=connector):
        for g in inst.grants:
            if g.project_id == project_id and g.repo_url:
                parts = g.repo_url.split("/", 1)
                return parts[1] if len(parts) == 2 else g.repo_url
    return None
