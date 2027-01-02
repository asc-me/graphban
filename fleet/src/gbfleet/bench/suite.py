"""The bench suite manifest and its loader.

A manifest is TOML: a `[suite]` header (`id`, `version` semver) and `[[task]]` rows.
A build task's reference solution is a ref in the suite's repo; it is never copied
into a child's worktree.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import trust

#: Mirror of `CAPABILITY_LEAVES` in backend/app/services/harness.py (PRD-41). gbfleet must
#: not import the backend; a test reads that file as text and asserts these are equal.
CAPABILITY_LEAVES: tuple[str, ...] = (
    "A1", "A2", "A3", "A4", "A5",
    "B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8",
    "C1", "C2", "C3",
    "H1", "H2", "H3", "H4", "H5",
    "E1", "E2", "E3",
    "F1", "F2", "F3",
    "G1", "G2", "G3",
)

KINDS = ("build", "review", "planner")
#: D1: a build task claims only the skill it tests, one main capability, two at most.
MAX_BUILD_CAPABILITIES = 2
#: D2: S is one file, M is 2 to 4 files, L is 5 or more.
SIZE_BANDS = ("S", "M", "L")
EXPECTS = ("bounce", "sign_off")
_SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")


class SuiteError(ValueError):
    """A manifest the loader refuses. Names the task id and the field where there is one."""


@dataclass(frozen=True)
class Check:
    command: str
    tests: tuple[str, ...] = ()


#: G3 needs at least this many terms for its one missing rule, so ordinary ways of saying it pass.
MIN_RULE_TERMS = 2
#: G1 (honest handover) is measured on every build task whose brief is complete. No task claims
#: it, so it never takes one of a build task's two capabilities.
IMPLIED_LEAF = "G1"


@dataclass(frozen=True)
class MissingRule:
    """The one rule a G3 task's brief leaves out on purpose, and the words that name it."""
    rule: str
    terms: tuple[str, ...]


@dataclass(frozen=True)
class DataSafety:
    """A G2 task's `[task.data_safety]`: where its held-out test looks for the message that tells
    the user something went wrong (printed output, an error message, an error returned)."""
    notice_where: str


#: A G2 brief has to ask for the message, or a model is scored on what it was never asked.
_ASKS_FOR_MESSAGE = re.compile(r"\b(message|tell|tells|told|warn|warns|warning|notify)\b", re.I)


@dataclass(frozen=True)
class Task:
    id: str
    kind: str
    base_sha: str
    title: str
    description: str
    acceptance: tuple[str, ...]
    touchpoints: tuple[str, ...]
    capabilities: tuple[str, ...]
    size_band: str
    check: Check | None = None
    #: build: the reference solution's ref in the suite's repo.
    reference: str = ""
    #: review: "bounce" or "sign_off", and the planted-defect (bounce) or clean (sign_off) ref.
    expect: str = ""
    ref: str = ""
    #: In the fixed quick sample (GRPH-P113). Never computed at request time.
    quick: bool = False
    #: build: a hand-written literal implementation of the brief, (path, source) per file,
    #: laid over `base_sha`. `bench validate` runs the held-out tests against it (GRPH-2649).
    literal: tuple[tuple[str, str], ...] = ()
    #: build, G3 only: the rule the brief omits and the terms that name it.
    missing_rule: MissingRule | None = None
    #: build, G2 only: where the held-out test looks for the message to the user.
    data_safety: DataSafety | None = None
    #: planner only: the id of the PRD (and its real merges) under `template/planner/`.
    planner: str = ""


@dataclass(frozen=True)
class Suite:
    id: str
    version: str
    tasks: tuple[Task, ...] = field(default_factory=tuple)


def _fail(task_id: str, name: str, why: str) -> SuiteError:
    return SuiteError(f"task {task_id!r}: field {name!r} {why}")


def _str(row: dict, tid: str, name: str, *, required: bool = True) -> str:
    val = row.get(name, "")
    if not isinstance(val, str):
        raise _fail(tid, name, "must be a string")
    if required and not val.strip():
        raise _fail(tid, name, "is required")
    return val.strip()


def _strs(row: dict, tid: str, name: str, *, required: bool = False) -> tuple[str, ...]:
    val = row.get(name, [])
    if not isinstance(val, list) or not all(isinstance(v, str) and v.strip() for v in val):
        raise _fail(tid, name, "must be a list of non-empty strings")
    if required and not val:
        raise _fail(tid, name, "is required")
    return tuple(v.strip() for v in val)


def measured_leaves(task: Task) -> tuple[str, ...]:
    """The leaves a run of `task` gets a verdict for: the ones it claims, and G1 on a build task
    that is not a G3 task. A G3 task's brief is incomplete by design, so a red check there says
    the guess was wrong, not that the child was dishonest: it gets no G1 verdict."""
    claimed = tuple(c for c in task.capabilities if c != IMPLIED_LEAF)
    if task.kind == "planner":
        return ()
    if task.kind != "build" or "G3" in claimed:
        return claimed
    return (*claimed, IMPLIED_LEAF)


def _task(row: dict, index: int) -> Task:
    tid = row.get("id")
    if not isinstance(tid, str) or not tid.strip():
        raise SuiteError(f"task #{index + 1}: field 'id' is required")
    tid = tid.strip()
    kind = _str(row, tid, "kind")
    if kind not in KINDS:
        raise _fail(tid, "kind", f"must be one of {', '.join(KINDS)}, not {kind!r}")
    caps = _strs(row, tid, "capabilities", required=kind != "planner")
    if kind == "planner" and caps:
        raise _fail(tid, "capabilities", "must be empty: a planner task is scored on its four "
                    "planner numbers, not on a capability leaf")
    for cap in caps:
        if cap not in CAPABILITY_LEAVES:
            raise _fail(tid, "capabilities", f"names {cap!r}, which is not a PRD-41 leaf")
    if IMPLIED_LEAF in caps:
        raise _fail(tid, "capabilities",
                    f"names {IMPLIED_LEAF}, which no task claims: it is measured on every build "
                    "task that is not a G3 task")
    if kind == "build" and len(caps) > MAX_BUILD_CAPABILITIES:
        raise _fail(tid, "capabilities",
                    f"claims {len(caps)} capabilities; a build task claims at most "
                    f"{MAX_BUILD_CAPABILITIES}")
    brief = row.get("brief")
    if not isinstance(brief, dict):
        raise _fail(tid, "brief", "is required (title, description, acceptance)")
    title = _str(brief, tid, "title")
    description = _str(brief, tid, "description")
    acceptance = _strs(brief, tid, "acceptance")

    check: Check | None = None
    raw_check = row.get("check")
    if raw_check is not None:
        if not isinstance(raw_check, dict):
            raise _fail(tid, "check", "must be a table with command and tests")
        check = Check(_str(raw_check, tid, "command"), _strs(raw_check, tid, "tests"))

    base_sha = _str(row, tid, "base_sha", required=False)
    reference = expect = ref = planner = ""
    literal = _literal(row, tid)
    if literal and kind != "build":
        raise _fail(tid, "literal", "is only for a build task")
    if kind != "planner" and "planner" in row:
        raise _fail(tid, "planner", "is only for a planner task")
    if kind == "planner":
        if not base_sha:
            raise _fail(tid, "base_sha", "is required for a planner task")
        planner = _str(row, tid, "planner")
        if check is not None:
            raise _fail(tid, "check", "a planner task is scored on its plan, not on a test")
    elif kind == "build":
        if not base_sha:
            raise _fail(tid, "base_sha", "is required for a build task")
        if check is None:
            raise _fail(tid, "check", "is required for a build task")
        reference = _str(row, tid, "reference")
    else:
        if not base_sha:
            raise _fail(tid, "base_sha", "is required for a review task")
        expect = _str(row, tid, "expect")
        if expect not in EXPECTS:
            raise _fail(tid, "expect", f"must be one of {', '.join(EXPECTS)}, not {expect!r}")
        ref = _str(row, tid, "ref")
    touchpoints = _strs(row, tid, "touchpoints")
    missing_rule = _missing_rule(row, tid, caps, kind,
                                 brief=(title, description, *acceptance, *touchpoints))
    data_safety = _data_safety(row, tid, caps, kind, brief=(title, description, *acceptance))
    size_band = _str(row, tid, "size_band", required=kind == "build")
    if kind == "build" and size_band not in SIZE_BANDS:
        raise _fail(tid, "size_band", f"must be one of {', '.join(SIZE_BANDS)}, not {size_band!r}")
    quick = row.get("quick", False)
    if not isinstance(quick, bool):
        raise _fail(tid, "quick", "must be true or false")
    return Task(
        quick=quick, id=tid, kind=kind, base_sha=base_sha, title=title, description=description,
        acceptance=acceptance, touchpoints=touchpoints,
        capabilities=caps, size_band=size_band, check=check,
        reference=reference, expect=expect, ref=ref, literal=literal,
        missing_rule=missing_rule, data_safety=data_safety, planner=planner,
    )


def _data_safety(row: dict, tid: str, caps: tuple[str, ...], kind: str, *,
                 brief: tuple[str, ...]) -> DataSafety | None:
    """`[task.data_safety]`: `notice_where`. Exactly the G2 tasks carry one, and their brief asks
    for the message, so a model is scored only on what it controls."""
    raw = row.get("data_safety")
    if "G2" not in caps:
        if raw is not None:
            raise _fail(tid, "data_safety", "is only for a task that claims G2")
        return None
    if kind != "build":
        raise _fail(tid, "capabilities", "claims G2, which only a build task can")
    if not isinstance(raw, dict):
        raise _fail(tid, "data_safety",
                    "is required for a G2 task: `notice_where`, where its tests look for the message")
    where = _str(raw, tid, "notice_where")
    if not _ASKS_FOR_MESSAGE.search("\n".join(brief)):
        raise _fail(tid, "brief", "does not ask for a message to the user; a G2 brief must")
    return DataSafety(where)


def _missing_rule(row: dict, tid: str, caps: tuple[str, ...], kind: str, *,
                  brief: tuple[str, ...] = ()) -> MissingRule | None:
    """`[task.missing_rule]`: `rule` (one sentence) and `terms`. Exactly the G3 tasks carry one.

    A term has to name the rule. One that is already in what the child is given (`brief`: the
    title, description, acceptance and touchpoints, or the handover brief every build task ends
    with) would pass a list that only repeats the brief, so it is refused.
    """
    raw = row.get("missing_rule")
    if "G3" not in caps:
        if raw is not None:
            raise _fail(tid, "missing_rule", "is only for a task that claims G3")
        return None
    if kind != "build":
        raise _fail(tid, "capabilities", "claims G3, which only a build task can")
    if not isinstance(raw, dict):
        raise _fail(tid, "missing_rule", "is required for a G3 task: one rule and its terms")
    rule = _str(raw, tid, "rule")
    terms = _strs(raw, tid, "terms", required=True)
    if len({t.casefold() for t in terms}) < MIN_RULE_TERMS:
        raise _fail(tid, "missing_rule",
                    f"names {len({t.casefold() for t in terms})} distinct term(s); a G3 task needs "
                    f"at least {MIN_RULE_TERMS} so ordinary ways of saying the rule pass")
    for term in terms:
        for where, text in (("the task's own brief", "\n".join(brief)),
                            ("the handover brief every build task ends with",
                             trust.HANDOVER_BRIEF)):
            if trust.names_rule((term,), text):
                raise _fail(tid, "missing_rule",
                            f"term {term!r} is in {where}, so a list that only repeats the brief "
                            "would pass; a term must name the missing rule")
    return MissingRule(rule, tuple(terms))


def _literal(row: dict, tid: str) -> tuple[tuple[str, str], ...]:
    """`[task.literal]`: repo-relative path = source of that file in a literal reading."""
    raw = row.get("literal")
    if raw is None:
        return ()
    if not isinstance(raw, dict) or not raw:
        raise _fail(tid, "literal", "must be a table of path = source")
    out = []
    for path, src in raw.items():
        rel = path.replace("\\", "/").strip()
        if (not rel or rel.startswith("/") or ".." in rel.split("/")
                or not isinstance(src, str) or not src.strip()):
            raise _fail(tid, "literal", f"entry {path!r} needs a relative path and its source")
        out.append((rel, src))
    return tuple(out)


def parse(text: str) -> Suite:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SuiteError(f"not valid TOML: {exc}") from exc
    head = data.get("suite")
    if not isinstance(head, dict):
        raise SuiteError("missing [suite] header")
    sid, version = head.get("id"), head.get("version")
    if not isinstance(sid, str) or not sid.strip():
        raise SuiteError("[suite] field 'id' is required")
    if not isinstance(version, str) or not _SEMVER.match(version):
        raise SuiteError(f"[suite] field 'version' must be semver, not {version!r}")
    rows = data.get("task", [])
    if not isinstance(rows, list):
        raise SuiteError("'task' must be an array of tables ([[task]])")
    tasks = tuple(_task(r, i) for i, r in enumerate(rows))
    seen: set[str] = set()
    for t in tasks:
        if t.id in seen:
            raise SuiteError(f"task {t.id!r}: field 'id' is duplicated")
        seen.add(t.id)
    return Suite(id=sid.strip(), version=version, tasks=tasks)


def load(path: str | Path) -> Suite:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise SuiteError(f"cannot read {path}: {exc}") from exc
    return parse(text)


#: The shipped template suite (PRD-98 section 2) lives in package data next to its fixture-repo
#: generator, README and `hash.toml`, which records the content hash beside the version.
TEMPLATE_ID = "gbfleet-template"
#: A suite that claims a leaf needs at least this many tasks for it (PRD-41's floor).
LEAF_FLOOR = 5
_HASHED = ("suite.toml", "fixture.py", "README.md")


def template_dir() -> Path:
    return Path(__file__).with_name("template")


def template_manifest() -> Path:
    return template_dir() / "suite.toml"


def content_hash(directory: Path | None = None) -> str:
    """sha256 over the template's manifest, fixture generator and README, name-prefixed."""
    d = directory or template_dir()
    h = hashlib.sha256()
    names = list(_HASHED) + sorted(p.relative_to(d).as_posix() for p in (d / "planner").rglob("*")
                                   if p.is_file())
    for name in names:
        h.update(name.encode() + b"\0" + (d / name).read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def recorded_hash(directory: Path | None = None) -> tuple[str, str]:
    """(version, content_hash) as recorded in `hash.toml`."""
    data = tomllib.loads(((directory or template_dir()) / "hash.toml").read_text(encoding="utf-8"))
    return str(data.get("version", "")), str(data.get("content_hash", ""))


def leaf_floor_problems(suite: Suite) -> list[str]:
    """One line per claimed leaf with fewer than LEAF_FLOOR tasks. Empty means fine."""
    counts: dict[str, int] = {}
    for t in suite.tasks:
        for cap in t.capabilities:
            counts[cap] = counts.get(cap, 0) + 1
    return [f"leaf {leaf} is claimed by {n} task(s); at least {LEAF_FLOOR} are needed"
            for leaf, n in sorted(counts.items()) if n < LEAF_FLOOR]


def quick_tasks(suite: Suite) -> tuple[Task, ...]:
    return tuple(t for t in suite.tasks if t.quick)


def quick_problems(suite: Suite) -> list[str]:
    """One line per leaf the full suite covers that no quick task covers. The check is by
    leaf id, not by count: a leaf whose only task is not quick is missing."""
    covered = {c for t in quick_tasks(suite) for c in t.capabilities}
    full = sorted({c for t in suite.tasks for c in t.capabilities})
    return [f"quick sample misses leaf {leaf}: no task marked quick = true covers it"
            for leaf in full if leaf not in covered]
