"""Library rule toggles (GRPH-1262 / PRD-P63 §8, S2a): state and params, layered.

A library rule is one with a real primitive behind it and a switch in front of it (D3). This
module holds the switch: per rule id, an on/off state and its params at three scopes. The
effective value resolves **project → org → platform default** (D4) and every read says which
layer it came from, like gitops linking (PRD-31). The platform default is the library's own
declaration (`LIBRARY`); it has no row.

- **A lock fixes the value for projects, not for the org admin** (D4). A project write on a
  locked rule is refused naming `LOCK_RULE`. An org write applies to every project at once and
  is ONE audit event naming the rule, the old and new values, and the projects it changed.
- **A person adopts; nothing else does** (D10). Every write takes the acting `User`; any other
  identity — an API key, the recommendation engine's — is refused naming `PERSON_RULE`. That is
  why no MCP tool writes a toggle: an MCP call is an agent's, and an agent able to switch off
  the rule that reviews it would make the rule decoration.
- **Every change says who and why.** A write without a `reason` is refused.
- **Org-level writes are premium** (D11): `quotas.require_org_rules`, on self-host too.

Templates reach `LIBRARY` through `register` — the signed pack loader (GRPH-1267) calls it;
until a pack is loaded the library is empty and so is every read, which `library_loaded` says
rather than leaving an empty list to read as "no rules".
"""
# area: rules
from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import NotFound, Refused, Validation
from app.models import ApiKey, Project, RuleToggle, User
from app.security import authz
from app.services import events as events_svc
from app.services import quotas

PERSON_RULE = "rules.person_adopts"
LOCK_RULE = "rules.org_lock_holds"
ADMIN_RULE = "rules.toggle_needs_admin"

#: The `source` vocabulary of every resolved value, strongest layer first.
SOURCES = ("project", "org", "platform default")
PROJECT_ADMIN_ROLES = ("owner", "admin")


@dataclass(frozen=True)
class LibraryRule:
    """A library rule as its template declares it, bound to its primitive's level (D3)."""

    id: str
    stage: str
    title: str
    summary: str
    #: What the PRIMITIVE provides (`enforced` | `checked`), never what a template claims.
    enforcement: str
    #: The primitive: `rules.Enforcer`, so the registry draws it like any other rule.
    enforcer: object
    default_on: bool = False
    default_params: dict = field(default_factory=dict)
    #: Set by the pack loader when the template was refused (D12): the rule is drawn
    #: UNMEASURED with this reason and is never half-enforced.
    unmeasured_reason: str = ""

    @property
    def risk(self) -> str | None:
        """The rule's risk mark (GRPH-2367), read from the library's one source of truth —
        `rules.risk_of` — never from the template; None for an id the library does not mark."""
        from app.services import rules  # rules imports this module lazily too
        return rules.risk_of(self.id)


#: rule id -> its declaration. The platform default layer.
LIBRARY: dict[str, LibraryRule] = {}

#: GRPH-1405: where the test suites run is a project decision. Mode -> (label, what it means).
TEST_SCOPE_RULE = "build.test_scope"
TEST_SCOPE_DEFAULT = "agent_and_pr"
#: GRPH-1429: the engines a full local run must cover under `agent_full`.
TEST_SCOPE_ENGINES_DEFAULT = ["postgres", "sqlite"]
TEST_SCOPE_MODES: dict[str, tuple[str, str]] = {
    "agent_full": ("The agent runs CI",
                   "The builder runs the full suites; the PR's CI is not required."),
    "agent_and_pr": ("The agent and the PR run CI",
                     "The builder runs the full suites and the PR's CI runs them again."),
    "agent_targeted": ("The agent runs partial CI, only what changed",
                       "The builder runs the tests it wrote or changed, the module's existing "
                       "tests and the sabotage check; the PR's CI runs the full suites."),
}
#: GRPH-1682: how a bug found while an item is built is handled. The product default, and what
#: an unset, absent, off, empty or unknown value reads (off is not a third policy).
FOUND_BUG_RULE = "build.found_bug"
FOUND_BUG_DEFAULT = "fix_in_build"
FOUND_BUG_MODES: dict[str, tuple[str, str]] = {
    "fix_in_build": ("Fix it in the build",
                     "A bug in the files of the item you hold is fixed on that item; a bug "
                     "outside them is a ticket."),
    "file_ticket": ("File a ticket",
                    "A bug found during the work is a new ticket, including one in the item's "
                    "files; the item waits for review while its diff touches the ticket's paths."),
}
#: GRPH-1425: whether a branch with a file outside every declared touchpoint is held back from
#: a PR or only warned about. The merge-time `covering` check (GRPH-1408) is not this rule's.
UNDECLARED_FILES_RULE = "build.undeclared_files"
UNDECLARED_FILES_DEFAULT = "hold"
UNDECLARED_FILES_MODES: dict[str, tuple[str, str]] = {
    "hold": ("Hold the PR",
             "The PR is held and a wait names the files until the touchpoints are widened."),
    "warn": ("Open the PR and warn",
             "The PR is opened; the files are recorded as a wait and a note on the item, and "
             "the merge still refuses a file no signed-off item covers."),
}

#: GRPH-1423: the paths whose leases are exclusive, because git cannot see two agents collide
#: there. GRPH-2607: the platform default is empty. Migrations were the one default path
#: (`backend/alembic/versions`) because two new files merge cleanly and leave two heads; the
#: merger renumbers them (GRPH-2608), so two items may each add a migration at once. A project
#: sets its own list for any path that must stay single-writer.
EXCLUSIVE_AREAS_RULE = "plan.exclusive_areas"
EXCLUSIVE_AREAS_DEFAULT: tuple[str, ...] = ()
#: The list `plan.exclusive_areas` shipped before GRPH-2607. A pack template that still
#: carries exactly this is that retired default and reads as none. A project or org that
#: set the path keeps it.
RETIRED_EXCLUSIVE_DEFAULT: tuple[str, ...] = ("backend/alembic/versions",)

#: GRPH-1424: generated files the supervisor's undeclared-file hold ignores. Only the
#: supervisor honours it (level `checked`). GRPH-2086: the platform default is EMPTY — the list
#: this used to be named Graphban's own files, and every project inherited it as its value.
#: Graphban's own project carries that list as a project row (migration 0244).
GENERATED_FILES_RULE = "build.generated_files"
GENERATED_FILES_DEFAULT: list[str] = []
#: GRPH-2610: paths that never put two items in one cluster. They stay declared touchpoints
#: and still gate the PR. A project sets its own list; these are the defaults. Generated
#: files from `build.generated_files` are unioned in by `shared_file_patterns`.
SHARED_FILES_RULE = "plan.shared_files"
SHARED_FILES_DEFAULT: tuple[str, ...] = (
    "docs/**", "AGENTS.md", "README.md", "**/uv.lock", "**/pnpm-lock.yaml",
)
#: GRPH-2841: what an item in `review` still holds, because git cannot merge it: a migration (two
#: new heads conflict with no marker), wherever the repo keeps them. While the project has not
#: set its own list, its `build.generated_files` paths are held too (`review_hold_patterns`).
REVIEW_HOLDS_RULE = "plan.review_holds"
REVIEW_HOLDS_DEFAULT: tuple[str, ...] = (
    "**/alembic/versions", "**/alembic/versions/*", "**/migrations", "**/migrations/*",
)
#: GRPH-1971: library rules whose pack-template params are this repository's own paths
#: (`alembic/versions/`, `.agents/skills/`, ...). On another project such a default is not the
#: project's value, so a rules import compares against nothing (`repo_path_default`).
#: GRPH-2086: nor is it the project's effective value — `_default_params` blanks each of these
#: rules' params (a list to `[]`, a string to `""`), whatever the installed pack ships.
ENGINE_EVIDENCE_RULE = "build.engine_evidence"
REPO_PATH_DEFAULT_RULES = frozenset({GENERATED_FILES_RULE, ENGINE_EVIDENCE_RULE})


def repo_path_default(rule_id: str, state: dict) -> bool:
    """True when `state` (a `resolve` result) carries the platform default of a rule whose
    default names this repository's own paths, so the project has no value of its own."""
    return (rule_id in REPO_PATH_DEFAULT_RULES
            and state["params"].get("source") == "platform default")


#: GRPH-1496: the globs the delegation brief reads for its lane and task class. Level
#: `checked`: the brief states what matched and nothing is refused. Defaults are Graphban's
#: own layout, which is what `delegation.PATH_CLASSES_DEFAULT` has always meant.
PATH_CLASSES_RULE = "plan.path_classes"
PATH_CLASSES_DEFAULT: dict[str, list[str]] = {
    "frontend": ["web", "web/**"],
    "migration": ["*alembic/versions*", "*models/__init__*", "*app/models/*"],
    "mcp_tool": ["*mcp_server.py"],
    "docs": ["*.md", "docs/**"],
}
#: GRPH-1603: the project's memory write mode as a library rule, so a strictness level can set
#: it. Its project layer IS `Project.memory_write_mode` — read and written in place, never a
#: `RuleToggle` row — so the project endpoint and the rules view hold one value. `mode` is one of
#: `memory.WRITE_MODES`. The mode is always in force: there is no "off" write mode.
MEMORY_WRITE_MODE_RULE = "memory.write_mode"
MEMORY_WRITE_MODE_DEFAULT = "review"


#: A string param that takes one of a closed set: rule id -> param -> allowed values.
PARAM_CHOICES: dict[str, dict[str, tuple[str, ...]]] = {
    TEST_SCOPE_RULE: {"mode": tuple(TEST_SCOPE_MODES)},
    UNDECLARED_FILES_RULE: {"mode": tuple(UNDECLARED_FILES_MODES)},
    FOUND_BUG_RULE: {"mode": tuple(FOUND_BUG_MODES)},
}


#: GRPH-1426: the predicates a project's `done` needs, over the deployment's floor.
DONE_PREDICATES_RULE = "merge.done_predicates"
#: Required for any item with code: a branch or commit needs a linked PR and the PR needs CI
#: (`items.refuse_if_pr_cooling_down`, GRPH-1633); locked in a set
#: list until GRPH-1059 decides whether it can ever be dropped.
CI_FLOOR_PREDICATE = "suite_green"


#: GRPH-1940: whether `done` needs an independent `fleet.sign_off` at the item's head. On means
#: required. A box whose pack carries no template for it reads ON: the open path to `done` that
#: a planner key with no fleet on it once had was not a rule anyone adopted. A person turns it
#: off (project or org), or applies a profile that pins it off (`exploratory`).
SIGN_OFF_BEFORE_DONE_RULE = "review.sign_off_before_done"

#: GRPH-3053: whether this project reviews pull requests built somewhere else (`request_review`),
#: and the package sites the reviewer's container may reach. Off until a person turns it on:
#: a box whose pack carries no template for it reads OFF, the opposite of the review gates,
#: because what it allows is outside code run on this deployment's machines.
OUTSIDE_REVIEW_RULE = "review.outside_review"

def _choices(rule_id: str, param: str) -> tuple[str, ...] | None:
    if rule_id == MEMORY_WRITE_MODE_RULE and param == "mode":
        from app.services import memory  # memory imports this module lazily; keep it symmetric
        return tuple(memory.WRITE_MODES)
    return PARAM_CHOICES.get(rule_id, {}).get(param)


def _default_params(rule: LibraryRule) -> dict:
    """The rule's platform-default params. `memory.write_mode` always has a `mode`, even when
    its template declares none, so the param is known and typed."""
    if rule.id == MEMORY_WRITE_MODE_RULE:
        return {"mode": MEMORY_WRITE_MODE_DEFAULT, **rule.default_params}
    if rule.id == EXCLUSIVE_AREAS_RULE:
        # GRPH-2607: the platform default no longer lists the migrations directory, even
        # when the installed pack still ships that one path. Any other list is kept.
        params = dict(rule.default_params)
        if tuple(params.get("paths") or ()) == RETIRED_EXCLUSIVE_DEFAULT:
            params["paths"] = []
        return params
    if rule.id in REPO_PATH_DEFAULT_RULES:
        # GRPH-2086: the template's keys and types (so `_check_params` still knows them), none
        # of its values — those name Graphban's own repository, not the project's.
        return {k: (type(v)() if isinstance(v, (str, list, dict)) else v)
                for k, v in rule.default_params.items()}
    return rule.default_params


class _ModeColumn:
    """The project layer of `memory.write_mode`: `Project.memory_write_mode`, not a toggle row.

    It reads like a `RuleToggle` (`on`, `params`, `locked`) so resolution and the audit snapshot
    need no fork, and it is never added to the session: the rule keeps no copy in
    `rule_toggles`. `on` is None — the mode has no off; `_resolve` draws it on."""

    on = None
    locked = False
    updated_by = None

    def __init__(self, project: Project):
        self.project = project

    @property
    def params(self) -> dict:
        return {"mode": self.project.memory_write_mode}


def _mode_layer(db: Session, rule: LibraryRule, row: RuleToggle | None,
                project_id: str | None) -> RuleToggle | _ModeColumn | None:
    """The project layer of `rule`: its toggle row, or for `memory.write_mode` the column. A
    stray toggle row on that rule is ignored, so a second copy could never be read."""
    if rule.id != MEMORY_WRITE_MODE_RULE:
        return row
    p = db.get(Project, project_id) if project_id else None
    return _ModeColumn(p) if p is not None else None


def register(rule: LibraryRule) -> None:
    """Add (or replace) a library rule. Called by the pack loader, and by tests."""
    LIBRARY[rule.id] = rule


#: GRPH-1418: seconds a worker trusts its loaded library before re-reading the installed pack's
#: sha. Each uvicorn worker has its own `LIBRARY`; another worker's install shows up here.
SYNC_TTL = 2.0
_last_sync = 0.0


def sync_library(db: Session) -> None:
    """Reload this worker's `LIBRARY` when another worker installed a different pack.

    Called ONCE, at the start of a request (`app.db.get_db`), before anything reads `LIBRARY`
    — the gates' `RULE not in LIBRARY` guards included. Never mid-request: a reload between a
    guard and the `resolve` behind it would 404 a gate on a rule the new pack dropped. One
    indexed read at most every `SYNC_TTL` seconds; a no-op when no pack is installed."""
    global _last_sync
    now = time.monotonic()
    if now - _last_sync < SYNC_TTL:
        return
    _last_sync = now
    from app.services import rule_pack
    rule_pack.sync(db)


def library_loaded() -> bool:
    return bool(LIBRARY)


def _rule(rule_id: str) -> LibraryRule:
    rule = LIBRARY.get(rule_id)
    if rule is None:
        raise NotFound(f"{rule_id!r} is not a library rule",
                       hint="only rules in the loaded pack have a toggle")
    return rule


def _row(db: Session, rule_id: str, *, org_id: str | None = None,
         project_id: str | None = None) -> RuleToggle | None:
    if org_id is None and project_id is None:
        return None
    q = select(RuleToggle).where(RuleToggle.rule_id == rule_id)
    q = q.where(RuleToggle.org_id == org_id) if org_id else q.where(
        RuleToggle.project_id == project_id)
    return db.scalar(q)


def _org_of(db: Session, project_id: str | None) -> str | None:
    p = db.get(Project, project_id) if project_id else None
    if p is None:
        return None
    if p.org_id:
        return p.org_id
    # A linked box's own projects have no org: the org layer is the cloud's decision it pulled.
    from app.services import rules_org
    return rules_org.pulled_org_id(db)


def _resolve(rule: LibraryRule, proj: RuleToggle | None, org: RuleToggle | None,
             org_id: str | None) -> dict:
    locked = bool(org is not None and org.locked)
    # A lock takes the project layer out of resolution; the project's own row is kept, so
    # unlocking gives the project back what it had set.
    layers = ([] if locked else [("project", proj)]) + [("org", org)]

    def first(attr: str, default):
        for source, row in layers:
            if row is not None and getattr(row, attr) is not None:
                return {"value": copy.deepcopy(getattr(row, attr)), "source": source}
        return {"value": copy.deepcopy(default), "source": "platform default"}

    # GRPH-1631: what a Reset (writing null) would land on — the org's value only when the org
    # has a row that sets that field, else the platform default.
    def inherits(attr: str) -> str:
        return "org" if org is not None and getattr(org, attr) is not None else "platform default"

    # GRPH-1727: the VALUE a Reset would land on, so a client can draw it before it saves —
    # the org row's value when it sets that field, else the platform default.
    def inherited(attr: str, default):
        if org is not None and getattr(org, attr) is not None:
            return copy.deepcopy(getattr(org, attr))
        return copy.deepcopy(default)

    # Kept beside `on`/`params`, not inside them, so their `{value, source}` shape is unchanged.
    out = {"rule_id": rule.id, "on": first("on", rule.default_on),
           "params": first("params", _default_params(rule)),
           "inherits": {"on": inherits("on"), "params": inherits("params")},
           "inherited": {"on": inherited("on", rule.default_on),
                         "params": inherited("params", _default_params(rule))},
           "locked": locked, "locked_by": org_id if locked else None}
    if rule.id == MEMORY_WRITE_MODE_RULE:
        # GRPH-1603: a write mode is always in force; only its `mode` is a choice.
        out["on"], out["inherits"]["on"] = {"value": True, "source": "platform default"}, \
            "platform default"
        out["inherited"]["on"] = True
    return out


def resolve(db: Session, rule_id: str, project_id: str | None) -> dict:
    """The effective state and params of one rule for one project, each with its source."""
    if rule_id.startswith("custom."):  # GRPH-1774: a project's own rule, layer `custom`
        from app.services import custom_rules
        return custom_rules.resolve(db, rule_id, project_id)
    rule = _rule(rule_id)
    org_id = _org_of(db, project_id)
    prow = _row(db, rule_id, project_id=project_id)
    out = _resolve(rule, _mode_layer(db, rule, prow, project_id),
                   _row(db, rule_id, org_id=org_id), org_id)
    return _annotate(db, out, prow, project_id)


def _annotate(db: Session, out: dict, prow: RuleToggle | None, project_id: str | None) -> dict:
    """GRPH-1777: a library rule's `state` (`observing` | `active`), and while it observes, what
    it has recorded and whether a decision is due. A lock fixes the value, so it takes the
    project's observing with the rest of the project layer. Read on every check: adopt, promote
    and lock re-evaluate nothing in bulk."""
    since = prow.observing_since if (
        prow is not None and not out["locked"] and out["on"]["value"]) else None
    out["state"] = "observing" if since is not None else "active"
    if since is not None:
        from app.services import rule_observations
        out["observation"] = rule_observations.summary(db, project_id, out["rule_id"], since)
    return out


def observing_since(db: Session, rule_id: str, project_id: str | None):
    """When the project's rule began observing, or None when it is not observing (off, locked
    by the org, not a library rule, or active)."""
    if rule_id not in LIBRARY or not project_id:
        return None
    return resolve(db, rule_id, project_id).get("observation", {}).get("since")


def refuse_if_locked(db: Session, rule_id: str, project_id: str) -> dict | None:
    """Refuse a project-level change to a rule its org has locked, naming `LOCK_RULE`. Returns
    the resolved state, or None when the loaded library does not carry the rule."""
    if rule_id not in LIBRARY:
        return None
    state = resolve(db, rule_id, project_id)
    if state["locked"]:
        raise Refused(409, f"{rule_id} is locked by the org; a project cannot override it",
                      rule_id=LOCK_RULE, meta={"locked_rule": rule_id, "org_id": state["locked_by"]},
                      hint="ask an org admin to change the org's value or unlock the rule")
    return state


def memory_write_mode(db: Session, project_id: str | None) -> str:
    """The write mode the memory gate applies (GRPH-1603): the rule's resolved `mode` — the
    project's column, or the org's value while it is locked. A box whose pack does not carry
    the rule reads the column, today's behaviour. Unknown values read `review`."""
    from app.services import memory
    if project_id is None:
        return MEMORY_WRITE_MODE_DEFAULT
    if MEMORY_WRITE_MODE_RULE in LIBRARY:
        mode = (resolve(db, MEMORY_WRITE_MODE_RULE, project_id)["params"]["value"] or {}).get("mode")
    else:
        p = db.get(Project, project_id)
        mode = p.memory_write_mode if p is not None else None
    return mode if mode in memory.WRITE_MODES else MEMORY_WRITE_MODE_DEFAULT


def test_scope_mode(db: Session, project_id: str | None) -> str:
    """The project's test-scope mode. A project that never set it — or a box whose pack does
    not carry the rule — reads `agent_and_pr`, today's behaviour."""
    if TEST_SCOPE_RULE not in LIBRARY:
        return TEST_SCOPE_DEFAULT
    mode = resolve(db, TEST_SCOPE_RULE, project_id)["params"]["value"].get("mode")
    return mode if mode in TEST_SCOPE_MODES else TEST_SCOPE_DEFAULT


def test_scope_engines(db: Session, project_id: str | None) -> list[str]:
    """The engines `agent_full` needs full passing local runs on (GRPH-1429). Unset, or a value
    that is not a non-empty list of strings, reads the default: postgres and sqlite."""
    if TEST_SCOPE_RULE not in LIBRARY:
        return list(TEST_SCOPE_ENGINES_DEFAULT)
    value = resolve(db, TEST_SCOPE_RULE, project_id)["params"]["value"].get("engines")
    if (isinstance(value, list) and value
            and all(isinstance(e, str) and e.strip() for e in value)):
        return [e.strip().lower() for e in value]
    return list(TEST_SCOPE_ENGINES_DEFAULT)


def found_bug_mode(db: Session, project_id: str | None) -> str:
    """`fix_in_build` or `file_ticket` (GRPH-1682). Never set, a pack without the template, the
    toggle off, or an empty/unknown stored mode all read `fix_in_build`."""
    if FOUND_BUG_RULE not in LIBRARY:
        return FOUND_BUG_DEFAULT
    state = resolve(db, FOUND_BUG_RULE, project_id)
    if not state["on"]["value"]:
        return FOUND_BUG_DEFAULT
    mode = (state["params"]["value"] or {}).get("mode")
    return mode if mode in FOUND_BUG_MODES else FOUND_BUG_DEFAULT


def undeclared_files_mode(db: Session, project_id: str | None) -> str:
    """`hold` (today's behaviour) or `warn`. A project that never set it, or a box whose pack
    does not carry the rule, reads `hold`."""
    if UNDECLARED_FILES_RULE not in LIBRARY:
        return UNDECLARED_FILES_DEFAULT
    mode = resolve(db, UNDECLARED_FILES_RULE, project_id)["params"]["value"].get("mode")
    return mode if mode in UNDECLARED_FILES_MODES else UNDECLARED_FILES_DEFAULT


def exclusive_paths(db: Session, project_id: str | None) -> tuple[str, ...]:
    """The project's exclusive file areas. A project that never set the rule — or a box whose
    pack does not carry it — reads the default, today's behaviour."""
    if EXCLUSIVE_AREAS_RULE not in LIBRARY:
        return EXCLUSIVE_AREAS_DEFAULT
    paths = resolve(db, EXCLUSIVE_AREAS_RULE, project_id)["params"]["value"].get("paths")
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return EXCLUSIVE_AREAS_DEFAULT
    return tuple(paths)


def generated_files(db: Session, project_id: str | None) -> list[str]:
    """The project's generated-file paths: what the project (or its org) set, else none."""
    if GENERATED_FILES_RULE not in LIBRARY:
        return list(GENERATED_FILES_DEFAULT)
    paths = resolve(db, GENERATED_FILES_RULE, project_id)["params"]["value"].get("paths")
    return list(paths) if isinstance(paths, list) else list(GENERATED_FILES_DEFAULT)


def shared_file_patterns(db: Session, project_id: str | None) -> tuple[str, ...]:
    """Paths that never put two items in one cluster (GRPH-2610).

    The project's `plan.shared_files` list when that rule is on, else the defaults. A box
    whose pack does not carry the rule reads the defaults. While the rule is observing or
    switched off, the list is empty — those files still chain, which is the behaviour the
    rule replaces — and `build.generated_files` is still unioned in, because those paths
    come from their own rule.
    """
    if SHARED_FILES_RULE not in LIBRARY:
        base = list(SHARED_FILES_DEFAULT)
    elif observing_since(db, SHARED_FILES_RULE, project_id):
        base = []
    else:
        state = resolve(db, SHARED_FILES_RULE, project_id)
        if not state["on"]["value"]:
            base = []
        else:
            paths = (state["params"]["value"] or {}).get("paths")
            base = (list(paths) if isinstance(paths, list)
                    and all(isinstance(p, str) for p in paths)
                    else list(SHARED_FILES_DEFAULT))
    for path in generated_files(db, project_id):
        if path not in base:
            base.append(path)
    return tuple(base)


def review_hold_patterns(db: Session, project_id: str | None) -> tuple[str, ...]:
    """Paths an item in review keeps from its siblings until it leaves review (GRPH-2841).

    Every other file is a soft overlap: the sibling is built and rebased. A project (or org)
    that set `plan.review_holds` gets exactly its list. One that has not — or a box whose pack
    does not carry the rule — gets the default migrations plus its `build.generated_files`.
    Switched off or observing, the rule holds nothing; `plan.exclusive_areas` still does.
    """
    default = REVIEW_HOLDS_DEFAULT
    if REVIEW_HOLDS_RULE in LIBRARY:
        if observing_since(db, REVIEW_HOLDS_RULE, project_id):
            return ()
        state = resolve(db, REVIEW_HOLDS_RULE, project_id)
        if not state["on"]["value"]:
            return ()
        paths = (state["params"]["value"] or {}).get("paths")
        if isinstance(paths, list) and all(isinstance(p, str) for p in paths):
            if state["params"]["source"] != "platform default":
                return tuple(paths)
            default = tuple(paths)
    return tuple(dict.fromkeys((*default, *generated_files(db, project_id))))


def shared_file_generator(db: Session, project_id: str | None) -> str:
    """The command that rewrites generated files on merge or rebase, or "" when unset.

    Empty is not a generator: the supervisor leaves a conflict for the child, as before.
    """
    if SHARED_FILES_RULE not in LIBRARY or observing_since(db, SHARED_FILES_RULE, project_id):
        return ""
    state = resolve(db, SHARED_FILES_RULE, project_id)
    if not state["on"]["value"]:
        return ""
    gen = (state["params"]["value"] or {}).get("generator")
    return gen.strip() if isinstance(gen, str) else ""


def path_classes(db: Session | None, project_id: str | None) -> dict[str, list[str]]:
    """The project's glob list per path class. A class never set — or a box whose pack does not
    carry the rule — reads today's globs; an empty list means that class never matches."""
    out = {k: list(v) for k, v in PATH_CLASSES_DEFAULT.items()}
    if PATH_CLASSES_RULE not in LIBRARY or db is None:
        return out
    value = resolve(db, PATH_CLASSES_RULE, project_id)["params"]["value"] or {}
    for k in out:
        v = value.get(k)
        if isinstance(v, list) and all(isinstance(g, str) for g in v):
            out[k] = list(v)
    return out


def done_predicate_list(db: Session, project_id: str | None, *,
                        enforced: bool = False) -> list[dict]:
    """Each predicate `done` needs for a project with where it came from: `deployment` (the
    environment setting, read live, and `suite_green` for an item with code: a branch or commit
    needs a linked PR, and the PR needs CI (GRPH-1633)) or
    `project` (added through `merge.done_predicates`). Unset follows the deployment."""
    out = [{"name": n, "source": "deployment"} for n in deployment_predicates()]
    out.append({"name": CI_FLOOR_PREDICATE, "source": "deployment", "when": "item has code (a branch or commit), which also needs a linked PR"}
               if CI_FLOOR_PREDICATE not in deployment_predicates() else None)
    out = [o for o in out if o]
    if DONE_PREDICATES_RULE in LIBRARY:
        state = resolve(db, DONE_PREDICATES_RULE, project_id)
        if state["on"]["value"]:
            have = {o["name"] for o in out}
            observing = state.get("state") == "observing"  # GRPH-1777: measured, not enforced
            for n in (state["params"]["value"] or {}).get("predicates") or []:
                if n not in have:
                    if observing and enforced:
                        continue
                    out.append({"name": n, "source": "project",
                                **({"observing": True} if observing else {})})
                    have.add(n)
    return out


def observed_done_predicates(db: Session, project_id: str | None) -> list[str]:
    """The predicates an observing `merge.done_predicates` would add to the done gate."""
    return [p["name"] for p in done_predicate_list(db, project_id)
            if p.get("observing") and "when" not in p]


def done_predicate_names(db: Session, project_id: str | None) -> list[str]:
    """What the done gate requires of every item: the deployment's list plus the project's
    additions. `suite_green` for a linked PR is the cooldown's own gate, not repeated here."""
    return [p["name"] for p in done_predicate_list(db, project_id, enforced=True)
            if "when" not in p]


def sign_off_before_done(db: Session, project_id: str | None) -> bool:
    """Does `done` need an independent sign-off in this project (GRPH-1940)? Read like the
    other `review.*` rules: the layered `resolve`, project -> org -> platform default. Absent
    from the loaded pack, or no project to read it for, reads True — refuse is the default."""
    if SIGN_OFF_BEFORE_DONE_RULE not in LIBRARY or not project_id:
        return True
    return bool(resolve(db, SIGN_OFF_BEFORE_DONE_RULE, project_id)["on"]["value"])


#: GRPH-3052: a repository with no CI. Not a pack template: the setting names a COMMAND that
#: runs on the reviewer's machine, so it lives on the project (`Project.no_ci`) and is written
#: by `set_no_ci` alone — a signed-in project admin, never an API key, never an agent.
NO_CI_RULE = "review.no_ci_run_recorded"
#: GRPH-3052: a point a reviewer marked not checked holds the sign-off until a person settles it.
NOT_CHECKED_RULE = "review.not_checked_settled"
NO_CI_MAX_COMMAND = 500


def no_ci(db: Session, project_id: str | None) -> dict | None:
    """The project's no-CI setting `{test_command, set_by, set_at, reason}`, or None when the
    repository has CI (the default: `suite_green` is required as it always was)."""
    p = db.get(Project, project_id) if project_id else None
    raw = getattr(p, "no_ci", None) if p is not None else None
    if not isinstance(raw, dict) or not str(raw.get("test_command") or "").strip():
        return None
    return dict(raw)


def no_ci_command(db: Session, project_id: str | None) -> str | None:
    """The test command a reviewer runs in place of CI, or None when the repository has CI."""
    s = no_ci(db, project_id)
    return str(s["test_command"]).strip() if s else None


def set_no_ci(db: Session, project_id: str, *, actor: object, test_command: str | None,
              reason: str | None) -> dict | None:
    """Mark the project's repository as having no CI and name its test command, or clear it
    (`test_command=None`). Only a signed-in project owner or admin (`_check_project_writer`):
    an API key — an agent's credential, an MCP sign-in included — is refused naming
    `PERSON_RULE`. Owner decision 2026-12-25: the command runs in the reviewer's container, so
    nobody but a person who administers the project may choose it."""
    user = _check_project_writer(db, actor, project_id)
    why = _reason(reason)
    p = db.get(Project, project_id)
    if p is None:
        raise NotFound(f"project {project_id!r} not found")
    old = no_ci(db, project_id)
    if test_command is None:
        p.no_ci = None
    else:
        if not isinstance(test_command, str) or not test_command.strip():
            raise Validation("`test_command` must be the command a reviewer runs, or null to "
                             "say the repository has CI",
                             hint='e.g. {"test_command": "make test", "reason": "..."}')
        cmd = test_command.strip()
        if len(cmd) > NO_CI_MAX_COMMAND or "\n" in cmd or "\r" in cmd:
            raise Validation(f"`test_command` is one line of at most {NO_CI_MAX_COMMAND} "
                             "characters")
        if "`" in cmd:
            # The verdict quotes the command between backticks; one inside would end the
            # quote early and the pull request would name a different command.
            raise Validation("`test_command` may not contain a backtick",
                             hint="use $(...) for command substitution")
        p.no_ci = {"test_command": cmd, "set_by": user.id, "set_at": int(time.time()),
                   "reason": why}
    events_svc.record_user(
        db, user, action="set_no_ci", target_type="project", target_id=project_id,
        project_id=project_id, meta={"reason": why, "old": old, "new": p.no_ci})
    db.commit()
    return no_ci(db, project_id)


def outside_review_on(db: Session, project_id: str | None) -> bool:
    """Is outside review turned on for this project (GRPH-3053)? Absent from the loaded pack,
    or no project to read it for, reads False — nobody has turned it on."""
    if OUTSIDE_REVIEW_RULE not in LIBRARY or not project_id:
        return False
    return bool(resolve(db, OUTSIDE_REVIEW_RULE, project_id)["on"]["value"])


def outside_review_package_sites(db: Session, project_id: str | None) -> list[str]:
    """The `host[:port]` package sites a signed-in admin listed for outside review; [] while
    the rule is off or lists none."""
    if not outside_review_on(db, project_id):
        return []
    sites = resolve(db, OUTSIDE_REVIEW_RULE, project_id)["params"]["value"].get("package_sites")
    if not isinstance(sites, list):
        return []
    return [str(s).strip() for s in sites if isinstance(s, str) and s.strip()]


def effective(db: Session, project_id: str | None) -> list[dict]:
    """Every library rule's effective toggle for a project, in library order."""
    org_id = _org_of(db, project_id)
    rows = {(r.rule_id, "org" if r.org_id else "project"): r for r in db.scalars(
        select(RuleToggle).where(
            (RuleToggle.project_id == project_id) if not org_id else
            ((RuleToggle.project_id == project_id) | (RuleToggle.org_id == org_id))))
    } if project_id else {}
    out = [dict(_annotate(db, _resolve(r, _mode_layer(db, r, rows.get((r.id, "project")),
                                                      project_id),
                                       rows.get((r.id, "org")), org_id),
                          rows.get((r.id, "project")), project_id),
                stage=r.stage, title=r.title)
           for r in LIBRARY.values()]
    for t in out:
        if t["rule_id"] == DONE_PREDICATES_RULE:  # GRPH-1426: the read names each source
            t["effective_predicates"] = done_predicate_list(db, project_id)
    from app.services import custom_rules
    return out + custom_rules.effective(db, project_id)


# ---- writes -------------------------------------------------------------------------------

def _require_person(db: Session, actor: object) -> User:
    """D10: only a person's request sets a toggle. An API key is an agent's credential, and the
    recommendation engine has no user at all — both are refused, never quietly attributed."""
    if isinstance(actor, User) and db.get(User, actor.id) is not None:
        return actor
    who = ("an API key" if isinstance(actor, ApiKey)
           else f"{actor[1]!r}" if isinstance(actor, tuple) and len(actor) > 1
           else type(actor).__name__)
    raise Refused(403, f"only a person sets a rule toggle; this request came from {who}",
                  rule_id=PERSON_RULE,
                  hint="an agent recommends it with `propose_rule` (kind `change`); a person adopts it "
                  "from the Rules page")


def _reason(reason: str | None) -> str:
    text = (reason or "").strip()
    if not text:
        raise Validation("a toggle change needs a `reason`",
                         hint="say why, in a sentence; it is the audit record")
    return text


def deployment_predicates() -> list[str]:
    from app.config import settings
    return list(settings.required_predicate_list)


def _check_done_predicates(value: object) -> list[str]:
    if not all(isinstance(p, str) and p.strip() for p in value):
        raise Validation(f"{DONE_PREDICATES_RULE} param 'predicates' must be a list of names")
    names = list(dict.fromkeys(p.strip() for p in value))
    if names:  # an empty list is "unset": the project follows the deployment
        for name, source in [(n, "deployment `required_predicates`") for n in
                             deployment_predicates()] + [
                (CI_FLOOR_PREDICATE, "the CI floor for items with code")]:
            if name not in names:
                raise Validation(
                    f"{DONE_PREDICATES_RULE} cannot drop {name!r}: it is required by {source}",
                    hint="a project may only add predicates to the floor")
    return names


def _check_params(rule: LibraryRule, params: dict, base: dict | None = None) -> dict:
    """Params are the template's own keys, each the type of its default. An unknown key is
    refused rather than stored, where it would read as a setting the primitive honours."""
    if not isinstance(params, dict):
        raise Validation("`params` must be an object")
    defaults = _default_params(rule)
    unknown = sorted(set(params) - set(defaults))
    if unknown:
        raise Validation(f"{rule.id} has no param(s) {', '.join(unknown)}",
                         hint=f"known: {', '.join(sorted(defaults)) or 'none'}")
    for k, v in params.items():
        if rule.id == TEST_SCOPE_RULE and k == "engines":
            if (not isinstance(v, list) or not v
                    or not all(isinstance(e, str) and e.strip() for e in v)):
                raise Validation(f"{rule.id} param 'engines' must be a non-empty list of "
                                 "engine names")
            params = {**params, k: list(dict.fromkeys(e.strip().lower() for e in v))}
            continue
        want = type(defaults[k])
        if not isinstance(v, want) or (want is int and isinstance(v, bool)):
            raise Validation(f"{rule.id} param {k!r} must be {want.__name__}")
        if want is list and not all(isinstance(x, str) for x in v):
            raise Validation(f"{rule.id} param {k!r} must be a list of strings")
        if rule.id == DONE_PREDICATES_RULE and k == "predicates":
            params = {**params, k: _check_done_predicates(v)}
        choices = _choices(rule.id, k)
        if choices is not None and v not in choices:
            raise Validation(f"{rule.id} param {k!r} must be one of {', '.join(choices)}",
                             hint=f"got {v!r}")
    return {**(defaults if base is None else base), **params}


def _apply(row: RuleToggle, rule: LibraryRule, changes: dict, base: dict | None = None) -> None:
    if "on" in changes:
        if changes["on"] is not None and not isinstance(changes["on"], bool):
            raise Validation("`on` must be true, false or null (inherit)")
        row.on = changes["on"]
    if "params" in changes:
        row.params = None if changes["params"] is None else _check_params(rule, changes["params"], base)


def _snapshot(row: RuleToggle | None) -> dict:
    if row is None:
        return {"on": None, "params": None, "locked": False}
    return {"on": row.on, "params": copy.deepcopy(row.params), "locked": bool(row.locked)}


def _value(r: dict) -> dict:
    return {"on": r["on"]["value"], "params": r["params"]["value"]}


def _check_project_writer(db: Session, actor: object, project_id: str) -> User:
    user = _require_person(db, actor)
    authz.require_writable(db, user.id, project_id)
    if authz.project_role(db, user.id, project_id) not in PROJECT_ADMIN_ROLES:
        raise Refused(403, "setting a rule toggle needs the project's owner or an admin",
                      rule_id=ADMIN_RULE)
    return user


def _stage_project_toggle(db: Session, project_id: str, rule_id: str, changes: dict,
                          user: User) -> tuple[RuleToggle, dict, dict]:
    """Check and apply one project write to the session, uncommitted. Returns the row, the
    effective state before, and the row's own values before."""
    rule = _rule(rule_id)
    unknown = sorted(set(changes) - {"on", "params"})
    if unknown or not changes:
        raise Validation(f"a project toggle sets `on` and/or `params`"
                         + (f"; not {', '.join(unknown)}" if unknown else ""))
    before = refuse_if_locked(db, rule_id, project_id)
    if rule_id == MEMORY_WRITE_MODE_RULE:
        return _stage_write_mode(db, project_id, rule, changes, before, user)
    row = _row(db, rule_id, project_id=project_id)
    old = _snapshot(row)
    if row is None:
        row = RuleToggle(rule_id=rule_id, project_id=project_id)
        db.add(row)
    # A write keeps the params it does not name: they merge onto what holds for the project now.
    _apply(row, rule, changes, copy.deepcopy(before["params"]["value"]))
    row.observing_since = None  # GRPH-1777: a direct write is immediate; adoption re-arms it
    row.updated_by = user.id
    return row, before, old


def _refuse_mode_off(rule: LibraryRule, changes: dict) -> None:
    if rule.id == MEMORY_WRITE_MODE_RULE and changes.get("on") is False:
        raise Validation(f"{rule.id} is always in force; it cannot be turned off",
                         hint="set its `mode` param: " + ", ".join(_choices(rule.id, "mode")))


def _stage_write_mode(db: Session, project_id: str, rule: LibraryRule, changes: dict,
                      before: dict, user: User) -> tuple[_ModeColumn, dict, dict]:
    """A project write to `memory.write_mode` (GRPH-1603): the mode goes to
    `Project.memory_write_mode` through `memory.set_write_mode`, uncommitted, and no toggle row
    is written. `params: null` resets the column to what the project would inherit."""
    from app.services import memory
    _refuse_mode_off(rule, changes)
    if changes.get("on") is not None and not isinstance(changes["on"], bool):
        raise Validation("`on` must be true, false or null (inherit)")
    project = db.get(Project, project_id)
    if project is None:
        raise NotFound(f"project {project_id!r} not found")
    row = _ModeColumn(project)
    old = _snapshot(row)
    if "params" in changes:
        if changes["params"] is None:
            org = _row(db, rule.id, org_id=_org_of(db, project_id))
            base = org.params if org is not None and org.params is not None else _default_params(rule)
            mode = base.get("mode", MEMORY_WRITE_MODE_DEFAULT)
        else:
            mode = _check_params(rule, changes["params"], {"mode": project.memory_write_mode})["mode"]
        memory.set_write_mode(db, project, mode, actor=user, reason=None, require_reason=False,
                              commit=False)
    return row, before, old


def _record_project_toggle(db: Session, project_id: str, rule_id: str, row: RuleToggle,
                           before: dict, old: dict, user: User, why: str) -> dict:
    after = resolve(db, rule_id, project_id)
    events_svc.record_user(
        db, user, action="set_rule_toggle", target_type="rule", target_id=rule_id,
        project_id=project_id,
        meta={"scope": "project", "reason": why, "old": old, "new": _snapshot(row),
              "effective_before": _value(before), "effective_after": _value(after)})
    if before["on"]["value"] and not after["on"]["value"]:
        _switched_off(db, rule_id, [project_id], user)
    return after


def set_project_toggle(db: Session, project_id: str, rule_id: str, changes: dict, *,
                       actor: object, reason: str | None) -> dict:
    """A project's own value for a rule. `changes` holds `on` and/or `params`; `None` for
    either clears the project's value so it inherits. Every plan (D11)."""
    user = _require_person(db, actor)
    _rule(rule_id)
    why = _reason(reason)
    user = _check_project_writer(db, user, project_id)
    row, before, old = _stage_project_toggle(db, project_id, rule_id, changes, user)
    db.commit()
    return _record_project_toggle(db, project_id, rule_id, row, before, old, user, why)


class BatchRefused(Exception):
    """One write in a batch was refused; nothing in the batch was applied. `rule_id` is the
    library rule it refused, `error` the server's own refusal for that rule."""

    def __init__(self, rule_id: str, error: Exception):
        super().__init__(f"{rule_id}: {error}")
        self.rule_id = rule_id
        self.error = error


def set_project_toggles(db: Session, project_id: str, writes: list[dict], *,
                        actor: object, reason: str | None) -> list[dict]:
    """Several project writes under one reason, all-or-nothing (GRPH-1594). Each entry is
    `{rule_id, on?, params?}`. One refusal rolls the whole batch back and raises
    `BatchRefused` naming that rule; otherwise every rule gets its own `set_rule_toggle`
    event carrying the shared reason. Returns each rule's effective state, in order."""
    user = _require_person(db, actor)
    why = _reason(reason)
    if not writes:
        raise Validation("a batch toggle write names at least one rule")
    ids = [w.get("rule_id") for w in writes]
    dupes = sorted({i for i in ids if ids.count(i) > 1 and isinstance(i, str)})
    if dupes:
        raise Validation(f"a batch names each rule once; repeated: {', '.join(dupes)}",
                         hint="merge the changes for a rule into one entry")
    user = _check_project_writer(db, user, project_id)
    staged = []
    for w in writes:
        changes = dict(w)
        rule_id = changes.pop("rule_id", None)
        try:
            if not isinstance(rule_id, str) or not rule_id:
                raise Validation("every batch entry names a `rule_id`")
            staged.append((rule_id, *_stage_project_toggle(db, project_id, rule_id, changes,
                                                           user)))
            db.flush()  # the next entry's resolve() sees this one; the rollback takes it back
        except (NotFound, Validation, Refused) as e:
            db.rollback()
            raise BatchRefused(rule_id or "?", e) from e
        except Exception:
            db.rollback()
            raise
    db.commit()
    return [_record_project_toggle(db, project_id, rule_id, row, before, old, user, why)
            for rule_id, row, before, old in staged]


def set_org_toggle(db: Session, org_id: str, rule_id: str, changes: dict, *, actor: object,
                   reason: str | None, dry_run: bool = False,
                   stage: list | None = None) -> dict:
    """The org's value for a rule, and its lock. Applies to every project that inherits it —
    every project at all, when locked — recorded as ONE event naming the projects it changed.

    `dry_run` runs the same checks and the same resolution, then rolls the change back before
    anything is committed: no RuleToggle row, no event, no published-version stamp. The reply
    is what the write would return, so a preview and the write cannot disagree."""
    user = _require_person(db, actor)
    if rule_id.startswith("custom."):  # GRPH-1779: the org's own custom rule — lock only
        from app.services import custom_rules
        authz.require_org_admin(db, user.id, org_id)
        quotas.require_org_rules(db, org_id)
        return custom_rules.set_org_toggle(db, user, org_id, rule_id, changes, reason=reason,
                                           dry_run=dry_run)
    rule = _rule(rule_id)
    why = _reason(reason)
    authz.require_org_admin(db, user.id, org_id)
    quotas.require_org_rules(db, org_id)
    unknown = sorted(set(changes) - {"on", "params", "locked"})
    if unknown or not changes:
        raise Validation(f"an org toggle sets `on`, `params` and/or `locked`"
                         + (f"; not {', '.join(unknown)}" if unknown else ""))
    if "locked" in changes and not isinstance(changes["locked"], bool):
        raise Validation("`locked` must be true or false")
    _refuse_mode_off(rule, changes)
    project_ids = list(db.scalars(select(Project.id).where(Project.org_id == org_id)
                                  .order_by(Project.id)))
    before = {pid: _value(resolve(db, rule_id, pid)) for pid in project_ids}
    row = _row(db, rule_id, org_id=org_id)
    old = _snapshot(row)
    if row is None:
        row = RuleToggle(rule_id=rule_id, org_id=org_id)
        db.add(row)
    _apply(row, rule, changes)
    if "locked" in changes:
        row.locked = changes["locked"]
    if row.locked:
        # A lock fixes a value. Locking with nothing set would leave projects "locked" to the
        # platform default with the org shown as nobody — so the default is written down.
        if row.on is None:
            row.on = rule.default_on or rule.id == MEMORY_WRITE_MODE_RULE
        if row.params is None:
            row.params = dict(_default_params(rule))
    row.updated_by = user.id
    if dry_run:
        try:
            db.flush()  # resolve() below must see the change; the rollback takes it back
            changed = [pid for pid in project_ids
                       if _value(resolve(db, rule_id, pid)) != before[pid]]
            return {"rule_id": rule_id, "org_id": org_id, **_snapshot(row),
                    "projects_changed": changed}
        finally:
            db.rollback()
    if stage is None:
        db.commit()
    else:  # GRPH-1808: a batch commits once; `stage` collects what runs after that commit
        db.flush()
    changed = [pid for pid in project_ids if _value(resolve(db, rule_id, pid)) != before[pid]]
    out = {"rule_id": rule_id, "org_id": org_id, **_snapshot(row), "projects_changed": changed}

    def _after() -> None:
        events_svc.record_user(
            db, user, action="set_rule_toggle", target_type="rule", target_id=rule_id,
            meta={"scope": "org", "org_id": org_id, "reason": why, "old": old,
                  "new": _snapshot(row), "projects_changed": changed})
        _switched_off(db, rule_id, [pid for pid in changed if before[pid]["on"]
                                    and not resolve(db, rule_id, pid)["on"]["value"]], user)
        from app.services import rules_org  # rules_org imports this module → keep lazy
        rules_org.note_published(db, org_id)  # GRPH-1297: linked boxes measure "overdue" from here
    if stage is not None:
        stage.append(_after)
        return out
    _after()
    return {"rule_id": rule_id, "org_id": org_id, **_snapshot(row), "projects_changed": changed}


def org_view(db: Session, org_id: str) -> dict:
    """The org's own state per library rule, and each of its projects' effective value with
    its source — one read, instead of one `effective` call per project. The org's `on` /
    `params` are its own row's, or the platform default when it holds none."""
    project_ids = list(db.scalars(select(Project.id).where(Project.org_id == org_id)
                                  .order_by(Project.id)))
    rows = {r.rule_id: r for r in db.scalars(select(RuleToggle).where(RuleToggle.org_id == org_id))}
    per_project = {pid: {t["rule_id"]: t for t in effective(db, pid)} for pid in project_ids}
    out = []
    for rule in LIBRARY.values():
        row = rows.get(rule.id)
        own_on = row is not None and row.on is not None
        own_params = row is not None and row.params is not None
        out.append({
            "rule_id": rule.id, "stage": rule.stage, "title": rule.title,
            "on": {"value": row.on if own_on else rule.default_on,
                   "source": "org" if own_on else "platform default"},
            "params": {"value": copy.deepcopy(row.params) if own_params
                       else copy.deepcopy(_default_params(rule)),
                       "source": "org" if own_params else "platform default"},
            "locked": bool(row is not None and row.locked),
            "projects": [{"project_id": pid, "on": per_project[pid][rule.id]["on"],
                          "params": per_project[pid][rule.id]["params"]}
                         for pid in project_ids]})
    return {"org_id": org_id, "library_loaded": library_loaded(), "rules": out}


def _switched_off(db: Session, rule_id: str, project_ids: list[str], user: User) -> None:
    """A person switching a rule off is the override of every refusal it is still holding in
    those projects (GRPH-1283 / D9 cost); recorded, never raised into the write."""
    if project_ids:
        from app.services import observations as observations_svc
        observations_svc.on_rule_switched_off(db, rule_id, project_ids, user.id)
