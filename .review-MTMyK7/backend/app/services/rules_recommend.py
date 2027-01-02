"""Recommended rules (GRPH-1160 / PRD-P61 §5): rules a project's own evidence implies.

A suggestion is never a rule. Nothing here writes a rule or changes enforcement, and no copy
claims the server will hold a suggested rule: a value suggestion for a gitops field is
ADVISORY when saved. Computed when the panel opens, cached briefly per project; dismissals
live in the database and outlive the cache. A source that could not be read is reported in
`sources` — an empty list must never read as "nothing to suggest".
"""
# area: rules
from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import time
from collections import Counter
from datetime import datetime, timezone

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    CodeNode, ImportFinding, ImportRun, Item, Observation, RuleProposal, RuleSuggestionDismissal,
)
from app.services import observations as observations_svc
from app.services import projects as projects_svc
from app.services import rule_pack
from app.services import rule_toggles
from app.services import rules as rules_svc
from app.services import stack as stack_svc

logger = logging.getLogger("graphban.rules_recommend")

CACHE_TTL_SECONDS = 60.0
SOURCES = ("stack", "code_graph", "github", "fleet")
KINDS = ("value", "code", "rule", "proposal")
_PR_FETCH_TIMEOUT = 3.0
_MIN_PRS = 3
_TICKET_RE = re.compile(r"^[A-Z][A-Z0-9]*-\d+[:\s]")
#: Fewer matching observations than this is an anecdote, not a pattern (PRD-P63 D5).
_MIN_OBSERVATIONS = 2
#: An unmatched kind needs a few more before it is worth a proposal to the library (D7).
_MIN_PROPOSAL = 3
_EVIDENCE_LINKS = 5
#: A matching observation's weight halves every this many days.
_HALF_LIFE_DAYS = 30.0
_RELEASE_DOC_RE = re.compile(r"(^|/)(release|releasing|release-process|release_process)[^/]*\.md$", re.I)

#: Who the engine is, in the `(actor_type, id, label)` shape a refusal is attributed with. It
#: has no user, so `rule_toggles` refuses it as a writer (PRD-P63 D10): it suggests, a person
#: adopts. `tests/test_rule_toggles.py` hands this identity to every toggle write.
ENGINE_IDENTITY = ("system", "rules_recommend", "Recommended rules")

# project_id -> (computed_at, suggestions, sources). Dismissals and current rule values are
# applied AFTER the cache, so a dismissal or a saved value takes effect immediately.
_cache: dict[str, tuple[float, list[dict], list[dict]]] = {}


def clear_cache(project_id: str | None = None) -> None:
    if project_id is None:
        _cache.clear()
    else:
        _cache.pop(project_id, None)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def fingerprint(evidence: list[dict]) -> str:
    raw = "\n".join(sorted(f"{e['text']}|{e['source']}|{e.get('link', '')}" for e in evidence))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _suggestion(id_: str, stage: str, level: str, title: str, why: str, kind: str,
                evidence: list[dict], value: str | None = None, rule_id: str | None = None,
                **extra) -> dict:
    return {
        "id": id_, "stage": stage, "level": level, "title": title, "why": why, "kind": kind,
        "rule_id": rule_id, "value": value, "evidence": evidence,
        "fingerprint": fingerprint(evidence),
        "score": None, "replay": None, "effect": None, "report": None, **extra,
    }


def _source(name: str, state: str, reason: str = "") -> dict:
    return {"source": name, "state": state, "read_at": _now_iso() if state == "read" else None,
            "reason": reason or None}


def _holder_token(db: Session, project_id: str, repo: str) -> tuple[str, str]:
    """`(token, "")` from whoever holds the GitHub key for `repo` — the same holder `ci_pull`
    asks — or `("", reason)` naming why there is none (GRPH-2877). There is no unauthenticated
    fallback: that budget is shared, and on a private repo it reads as "no pull requests"."""
    from app.services import ci_pull

    owner, _, name = repo.partition("/")
    if not owner or not name:
        return "", f"{repo!r} is not an owner/repo slug"
    holder = ci_pull._github_token(db, project_id, owner, name)
    if holder.problem or not holder.token:
        return "", holder.problem or ci_pull.NO_TOKEN
    return holder.token, ""


def _fetch_pr_titles(repo: str, token: str) -> list[str]:
    """Titles of the repo's recent pull requests. Raises on any failure; the caller reports it."""
    r = httpx.get(f"https://api.github.com/repos/{repo}/pulls",
                  params={"state": "all", "per_page": 50}, timeout=_PR_FETCH_TIMEOUT,
                  headers={"Accept": "application/vnd.github+json",
                           "Authorization": f"Bearer {token}"})
    r.raise_for_status()
    return [str(p.get("title", "")) for p in r.json()]


def _from_stack(db: Session, project_id: str, paths: list[str]) -> tuple[list[dict], dict]:
    try:
        deployables = stack_svc.own_deployables(db, project_id)
    except Exception:  # noqa: BLE001 — a failed read is reported, not swallowed into "none"
        logger.debug("stack unreadable", exc_info=True)
        return [], _source("stack", "not_available", "read_failed")
    if not paths:
        return [], _source("stack", "not_available", "no_code_map")
    out = []
    has_ci = any(p.startswith(".github/workflows/") for p in paths)
    if deployables and not has_ci:
        d = deployables[0]
        out.append(_suggestion(
            "suggest.ci_runs_tests", "merge", "checked", "Run the build in CI",
            "The project ships a deployable but its code map shows no CI workflow.", "code",
            [{"text": f"Deployable in {d['dir'] or '.'}", "source": "stack",
              "link": d["files"][0][0] if d["files"] else ""}]))
    return out, _source("stack", "read")


def _from_code_graph(paths: list[str]) -> tuple[list[dict], dict]:
    if not paths:
        return [], _source("code_graph", "not_available", "no_code_map")
    out = []
    doc = next((p for p in sorted(paths) if "::" not in p and _RELEASE_DOC_RE.search(p)), None)
    if doc:
        out.append(_suggestion(
            "suggest.release_defined_in", "release", "advisory", "Name where releases are defined",
            "The code graph holds a release document. Saved, it is advisory context for agents.",
            "value", [{"text": f"{doc} is in the code graph", "source": "code_graph", "link": doc}],
            value=doc, rule_id="release.release_defined_in"))
    return out, _source("code_graph", "read")


def _from_github(db: Session, project_id: str) -> tuple[list[dict], dict]:
    # An installation granted onto the project, not the old account string (GRPH-P136).
    repo = projects_svc.project_repo_slug(db, project_id, "github")
    if not repo:
        return [], _source("github", "not_available", "not_connected")
    try:
        token, problem = _holder_token(db, project_id, repo)
    except Exception:  # noqa: BLE001 — an unreachable holder is a reason, not "no pattern"
        logger.debug("github holder unreadable", exc_info=True)
        return [], _source("github", "not_available", "holder_failed")
    if problem:
        # No token, no call: an empty title list would read as "no pattern" (GRPH-2877).
        return [], _source("github", "not_available", problem)
    try:
        titles = _fetch_pr_titles(repo, token)
    except Exception:  # noqa: BLE001
        logger.debug("github PR titles unreadable", exc_info=True)
        return [], _source("github", "not_available", "fetch_failed")
    out = []
    ticketed = [t for t in titles if _TICKET_RE.match(t)]
    if len(titles) >= _MIN_PRS and len(ticketed) * 2 > len(titles):
        prefix = Counter(t.split("-")[0] for t in ticketed).most_common(1)[0][0]
        out.append(_suggestion(
            "suggest.pr_title_pattern", "merge", "advisory", "Put the item id in PR titles",
            f"{len(ticketed)} of {len(titles)} recent PR titles start with an item id. "
            "Saved, it is advisory context for agents.", "value",
            [{"text": f"{len(ticketed)} of {len(titles)} recent PRs start with `{prefix}-…`",
              "source": "github", "link": f"https://github.com/{repo}/pulls"}],
            value="{item_id}: {slug}", rule_id="gitops.pr_title_pattern"))
    return out, _source("github", "read")


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _matches(o: Observation, m: dict) -> bool:
    """A mapping row names an observation kind and, optionally, `where`: ref keys that must
    equal. Only structured fields are compared; nothing is read from prose (D2)."""
    if o.kind != m.get("observation"):
        return False
    where = m.get("where")
    return not isinstance(where, dict) or all((o.ref or {}).get(k) == v for k, v in where.items())


def _score(rows: list[Observation], weight: float, now: datetime) -> float:
    """Weight times recency-decayed count (D5)."""
    return round(sum(weight * 0.5 ** (max(0.0, (now - _aware(o.occurred_at)).total_seconds())
                                      / 86400 / _HALF_LIFE_DAYS) for o in rows), 2)


def _replay(db: Session, project_id: str, rows: list[Observation]) -> dict | None:
    """How many of the project's signed-off items carry a matching observation. Shaped like
    `harness_rules.replay`: it reports what differs, and does NOT claim the outcome would have
    been better. None when no item has been signed off (nothing to replay against)."""
    signed = db.scalar(select(func.count(Item.id)).where(
        Item.project_id == project_id, Item.reviewed_by.is_not(None))) or 0
    if signed == 0:
        return None
    hit = len({o.item_id for o in rows if o.item_id})
    return {"signed_off": signed, "would_differ": min(hit, signed),
            "text": f"{min(hit, signed)} of the last {signed} signed-off items carry this observation"}


def _evidence(rows: list[Observation]) -> list[dict]:
    """A count line (so one more observation always changes the fingerprint and re-opens a
    dismissal) and the newest few as links. Kind, item id and commit only — never copied text."""
    newest = sorted(rows, key=lambda o: (_aware(o.occurred_at), o.id), reverse=True)
    out = [{"text": f"{len(rows)} observation(s) of {', '.join(sorted({o.kind for o in rows}))}",
            "source": "fleet", "link": ""}]
    for o in newest[:_EVIDENCE_LINKS]:
        sha = f" @ {o.commit[:8]}" if o.commit else ""
        out.append({"text": f"{o.kind} on {o.item_id or 'a project record'}{sha}",
                    "source": "fleet", "link": o.item_id or ""})
    return out


def _fleet_suggestions(db: Session, project_id: str, rows: list[Observation]) -> list[dict]:
    pack = rule_pack.CURRENT
    mappings = pack.mappings if pack else []
    now = datetime.now(timezone.utc)
    out: list[dict] = []
    mapped_ids: set[int] = set()
    by_rule: dict[str, list[dict]] = {}
    for m in mappings:
        if isinstance(m, dict) and isinstance(m.get("rule"), str) and m.get("observation"):
            by_rule.setdefault(m["rule"], []).append(m)
    for rule_id, maps in sorted(by_rule.items()):
        lib = rule_toggles.LIBRARY.get(rule_id)
        hit = {o.id: (o, m) for m in maps for o in rows if _matches(o, m)}
        if lib is None or lib.unmeasured_reason:
            continue  # no library rule that loads whole: handled as unmatched below
        mapped_ids |= set(hit)
        matched = [o for o, _ in hit.values()]
        if len(matched) < _MIN_OBSERVATIONS:
            continue
        weight = max(float(m.get("weight", 1)) for _, m in hit.values())
        replay = _replay(db, project_id, matched) if any(m.get("replay") for _, m in hit.values()) \
            else None
        out.append(_suggestion(
            f"suggest.rule.{rule_id}", lib.stage, lib.enforcement, f"Turn on {lib.title}",
            f"{len(matched)} fleet observation(s) imply this rule. Nothing turns it on but a "
            "person: the toggle is yours.", "rule", _evidence(matched), rule_id=rule_id,
            score=_score(matched, weight, now), replay=replay,
            effect=f"{lib.summary} Turning it on changes what the server "
                   f"{'refuses' if lib.enforcement == 'enforced' else 'reports'} from now on; "
                   "past work is not re-judged."))
    # D7: observations no loadable library rule maps. A proposal, never a rule; the engine files
    # nothing (this box has no route to Graphban's backlogs), so it is an exportable report.
    leftover: dict[str, list[Observation]] = {}
    for o in rows:
        if o.id not in mapped_ids and o.kind != "refusal":
            leftover.setdefault(o.kind, []).append(o)
    for kind, group in sorted(leftover.items()):
        if len(group) < _MIN_PROPOSAL:
            continue
        stage = observations_svc.KINDS.get(kind, "unknown")
        out.append(_suggestion(
            f"propose.{kind}", stage, "advisory", f"Propose a library rule for {kind}",
            f"{len(group)} observation(s) of {kind} match no library rule. This is a proposal "
            "to the library, not a rule: it is exported for Graphban's backlogs, not filed.",
            "proposal", _evidence(group),
            report={"kind": kind, "stage": stage, "count": len(group),
                    "items": len({o.item_id for o in group if o.item_id}),
                    "tag": "rule-library"}))
    return out


def _from_fleet(db: Session, project_id: str) -> tuple[list[dict], dict]:
    """The observations ledger (PRD-63 S1) mapped to library rules by the pack (S3 / D5). An
    empty ledger is `not_available`, not a clean `read` — nothing recorded is not nothing
    happened."""
    try:
        n = observations_svc.count_for_project(db, project_id)
        if n == 0:
            return [], _source("fleet", "not_available", "no_observations")
        rows = list(db.scalars(select(Observation).where(Observation.project_id == project_id)))
        return _fleet_suggestions(db, project_id, rows), _source("fleet", "read", f"{n} observation(s)")
    except Exception:  # noqa: BLE001
        logger.debug("observations unreadable", exc_info=True)
        return [], _source("fleet", "not_available", "read_failed")


def _compute(db: Session, project_id: str) -> tuple[list[dict], list[dict]]:
    paths = list(db.scalars(select(CodeNode.path).where(CodeNode.project_id == project_id)))
    suggestions: list[dict] = []
    sources: list[dict] = []
    for found, src in (_from_stack(db, project_id, paths), _from_code_graph(paths),
                       _from_github(db, project_id), _from_fleet(db, project_id)):
        suggestions += found
        sources.append(src)
    return suggestions, sources


def _held(db: Session, project_id: str) -> set[str]:
    """Rule ids that already have a value — a value suggestion for one is not returned."""
    return {r["id"] for r in rules_svc.registry(db, project_id)
            if r["truth"] == "db" and r["source"] not in (None, "unmeasured")}


def _cached(db: Session, project_id: str) -> tuple[list[dict], list[dict]]:
    hit = _cache.get(project_id)
    if hit and time.monotonic() - hit[0] < CACHE_TTL_SECONDS:
        return hit[1], hit[2]
    suggestions, sources = _compute(db, project_id)
    _cache[project_id] = (time.monotonic(), suggestions, sources)
    return suggestions, sources


def recommended(db: Session, project_id: str) -> dict:
    suggestions, sources = _cached(db, project_id)
    held = _held(db, project_id)
    dismissed = {d.suggestion_id: d.fingerprint for d in db.scalars(
        select(RuleSuggestionDismissal).where(RuleSuggestionDismissal.project_id == project_id))}
    on = {t["rule_id"] for t in rule_toggles.effective(db, project_id) if t["on"]["value"]}
    shown = [s for s in suggestions
             if not (s["kind"] == "value" and s["rule_id"] in held)
             and not (s["kind"] == "rule" and s["rule_id"] in on)
             and dismissed.get(s["id"]) != s["fingerprint"]]
    shown.sort(key=lambda s: -(s["score"] or 0))
    return {"suggestions": shown, "sources": sources}


def dismiss(db: Session, project_id: str, suggestion_id: str) -> bool:
    """Dismiss against the evidence as it stands now. False when no such suggestion exists."""
    current = next((s for s in _cached(db, project_id)[0] if s["id"] == suggestion_id), None)
    if current is None:
        return False
    row = db.get(RuleSuggestionDismissal, (project_id, suggestion_id))
    if row is None:
        db.add(RuleSuggestionDismissal(project_id=project_id, suggestion_id=suggestion_id,
                                       fingerprint=current["fingerprint"]))
    else:
        row.fingerprint = current["fingerprint"]
        row.dismissed_at = datetime.now(timezone.utc)
    db.commit()
    return True


def dismissed(db: Session, project_id: str) -> list[dict]:
    """Suggestions dismissed against their CURRENT evidence — the ones Restore can bring back.
    A dismissal whose evidence has since changed is already showing in the main list."""
    marks = {d.suggestion_id: d.fingerprint for d in db.scalars(
        select(RuleSuggestionDismissal).where(RuleSuggestionDismissal.project_id == project_id))}
    return [s for s in _cached(db, project_id)[0] if marks.get(s["id"]) == s["fingerprint"]]


def restore(db: Session, project_id: str, suggestion_id: str) -> bool:
    """Undo a dismissal. False when that suggestion was not dismissed."""
    row = db.get(RuleSuggestionDismissal, (project_id, suggestion_id))
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


# ---- a level from the repo's own config (GRPH-2415 / PRD-P123) --------------------------------
# An import run's findings say what the repo already holds: each filed proposal (from the
# server's parsers or the prose skill attached to the run) is a value on one rule. From those the
# engine names the pack profile the repo is closest to, what it holds on top of that level, and
# what stays outside Graphban. It reads only: nothing is applied, and a trial's rules observe.

#: A run's buckets as the recommendation names them (`gap` is guidance: no primitive holds it).
_OUTSIDE = {"external": "external", "gap": "guidance"}
_STRICTER = "tighten"


def _cite_of(f: ImportFinding) -> dict:
    src = f.source or {}
    return {"finding_id": f.id, "path": src.get("path"), "lines": src.get("lines") or None,
            "url": src.get("url")}


def _primitive(p: RuleProposal) -> str | None:
    from app.services import rules_import
    return p.primitive or (rules_import._library_primitive(p.rule_id) if p.rule_id else None)


def _value_holds(primitive: str | None, have: dict | None, want: dict | None) -> bool:
    """True when `have` (None = off) is at least as strict as `want` on every param `want`
    names. Equal counts; a param with no comparator must match exactly."""
    if want is None:
        return True
    if have is None:
        return False
    for k, v in want.items():
        if have.get(k) == v:
            continue
        if primitive is None or rule_pack.direction(primitive, {k: v}, {k: have.get(k)}) != _STRICTER:
            return False
    return True


def _held_values(db: Session, findings: list[ImportFinding]) -> tuple[dict, list[dict], list[dict]]:
    """`(held, conflicts, new_rules)`. `held` maps a library rule to the value the repo holds
    (`{"params", "primitive", "findings"}`); when sources disagree it keeps the stricter value
    and the conflict lists every finding with its file."""
    pids = [f.proposal_id for f in findings if f.proposal_id]
    props = {p.id: p for p in db.scalars(select(RuleProposal).where(RuleProposal.id.in_(pids)))} \
        if pids else {}
    by_rule: dict[str, list[tuple[ImportFinding, RuleProposal]]] = {}
    new_rules: list[dict] = []
    for f in findings:
        p = props.get(f.proposal_id) if f.proposal_id else None
        if p is None:
            continue
        if p.kind == "new_rule":
            new_rules.append({"rule_id": p.rule_id, "kind": "new_rule", "primitive": p.primitive,
                              "title": (p.draft or {}).get("title") or p.rule_id,
                              "params": p.params or {}, "level_value": None,
                              "citations": [_cite_of(f)]})
        elif p.rule_id and p.kind in ("turn_on", "tighten", "change"):
            by_rule.setdefault(p.rule_id, []).append((f, p))
    held: dict[str, dict] = {}
    conflicts: list[dict] = []
    for rid, rows in sorted(by_rule.items()):
        prim = _primitive(rows[0][1])
        best = rows[0][1].params or {}
        for _, p in rows[1:]:
            cand = p.params or {}
            if cand != best and prim and rule_pack.direction(prim, best, cand) == _STRICTER:
                best = cand
        held[rid] = {"params": best, "primitive": prim, "findings": [f.id for f, _ in rows]}
        if len({repr(sorted((p.params or {}).items())) for _, p in rows}) > 1:
            conflicts.append({
                "rule_id": rid, "chosen": best,
                "note": "the repo's sources disagree; the stricter value is recommended",
                "findings": [{**_cite_of(f), "params": p.params or {}} for f, p in rows]})
    return held, conflicts, new_rules


def _score_profiles(held: dict[str, dict]) -> list[dict]:
    """Each usable profile, loosest first, with the pins the repo holds and the ones it does
    not. Only `on` pins are counted: an `off` pin is not something a repo can show it holds."""
    from app.services import rules_org
    out = []
    for pid in rules_org.profile_order():
        if not rules_org.profile_usable(pid):
            continue
        prof = rule_pack.CURRENT.profiles[pid]
        has, lacks = [], []
        for rid, pin in sorted(rules_org.profile_pins(pid).items()):
            if pin.get("state", "on") != "on":
                continue
            want = pin.get("params") or {}
            h = held.get(rid)
            prim = (h or {}).get("primitive") or _library_primitive_of(rid)
            row = {"rule_id": rid, "pin": want}
            if h is not None and _value_holds(prim, h["params"], want):
                has.append({**row, "value": h["params"], "finding_ids": h["findings"]})
            else:
                lacks.append({**row, "value": h["params"] if h else None})
        out.append({"profile": pid, "title": prof.get("title", pid), "held": has,
                    "missing": lacks, "score": len(has)})
    return out


def _library_primitive_of(rule_id: str) -> str | None:
    from app.services import rules_import
    return rules_import._library_primitive(rule_id)


def _current(db: Session, project_id: str, rule_id: str) -> dict | None:
    """The rule's current params when it is on, else None (off, or not a library rule)."""
    try:
        cur = rule_toggles.resolve(db, rule_id, project_id)
    except Exception:  # noqa: BLE001 — a rule the library does not carry has no current value
        return None
    return dict(cur["params"]["value"] or {}) if cur["on"]["value"] else None


def _after_level(db: Session, project_id: str, rule_id: str, pin: dict | None,
                 primitive: str | None) -> tuple[dict | None, bool]:
    """`(value, kept)`: the rule's value once the level is recommended. The pin over the
    current params, unless the project already holds something stricter: a recommendation
    never loosens, so then the current value stays and `kept` is True. None is off."""
    cur = _current(db, project_id, rule_id)
    if pin is None or pin.get("state", "on") != "on":
        return cur, False
    pinned = {**(cur or {}), **(pin.get("params") or {})}
    if cur is not None and cur != pinned and primitive \
            and rule_pack.direction(primitive, pinned, cur) == _STRICTER:
        return cur, True
    return pinned, False


def _latest_run(db: Session, project_id: str) -> ImportRun | None:
    return db.scalars(select(ImportRun).where(ImportRun.project_id == project_id)
                      .order_by(ImportRun.id.desc()).limit(1)).first()


def recommend_level(db: Session, project_id: str, run_id: int | None = None) -> dict:
    """The level, tightenings and kept-outside findings an import run implies.

    - **level**: the usable pack profile whose `on` pins the repo already holds the most of; a
      tie goes to the looser (`rules_org.profile_order`). None, with `reason`, when no pack is
      loaded or the project has no run — never a level the pack does not ship.
    - **tightenings**: a held value stricter than what the rule would be once the level is
      applied, and each custom rule a finding drafts. Never a loosening.
    - **kept_outside**: `external` findings (enforced outside Graphban) and `guidance` ones (no
      primitive can express them), named as such.
    - **conflicts**: a rule two sources set differently; the stricter value is kept.
    - **detected**: every finding with its file citation, for the setup wizard.
    """
    from app.services import rules_org
    run = db.get(ImportRun, run_id) if run_id is not None else _latest_run(db, project_id)
    if run is not None and run.project_id != project_id:
        run = None
    if run_id is not None and run is None:
        from app.errors import NotFound
        raise NotFound(f"import run {run_id!r} not found in this project")
    pack = rule_pack.CURRENT
    base = {"project_id": project_id, "run_id": run.id if run else None,
            "commit": run.commit_sha if run else None, "pack_loaded": pack is not None,
            "pack_version": pack.version if pack else None,
            "trial": "adopted rules start observing: a trial records, it never blocks"}
    if run is None:
        return {**base, "level": None, "reason": "no import run: run `gban rules import`",
                "scores": [], "tightenings": [], "kept_outside": [], "conflicts": [],
                "detected": []}
    findings = [f for f in db.scalars(select(ImportFinding).where(
        ImportFinding.run_id == run.id).order_by(ImportFinding.id)) if f.bucket != "notice"]
    props = {p.id: p for p in db.scalars(select(RuleProposal).where(RuleProposal.id.in_(
        [f.proposal_id for f in findings if f.proposal_id])))} if findings else {}
    detected = [{**_cite_of(f), "bucket": _OUTSIDE.get(f.bucket, f.bucket), "stage": f.stage,
                 "rule_id": props[f.proposal_id].rule_id if f.proposal_id in props else None,
                 "quote": f.quote, "label": f.label, "refused": f.refused} for f in findings]
    kept = [{**_cite_of(f), "bucket": _OUTSIDE[f.bucket], "stage": f.stage,
             "label": f.label, "text": f.text or f.quote}
            for f in findings if f.bucket in _OUTSIDE]
    held, conflicts, new_rules = _held_values(db, findings)
    scores = _score_profiles(held) if pack is not None else []
    level, reason = None, None
    if pack is None:
        reason = "no rule pack is loaded, so there is no level to name"
    elif not scores:
        reason = "the loaded pack ships no usable profile"
    else:
        top = max(s["score"] for s in scores)
        level = next(s for s in scores if s["score"] == top)  # loosest first: a tie goes looser
    pins = rules_org.profile_pins(level["profile"]) if level else {}
    if level is not None:
        # Pins the project already beats: applying the level would loosen them, so they are
        # named to leave out (`except`), never recommended down.
        level = {**level, "keep_current": [
            {"rule_id": rid, "pin": pin.get("params") or {}, "current": after}
            for rid, pin in sorted(pins.items())
            for after, kept in [_after_level(db, project_id, rid, pin, _library_primitive_of(rid))]
            if kept]}
    tightenings = []
    for rid, h in sorted(held.items()):
        if rid not in rule_toggles.LIBRARY:
            continue
        after, _kept = _after_level(db, project_id, rid, pins.get(rid), h["primitive"])
        if h["params"] == after or not h["primitive"]:
            continue
        if rule_pack.direction(h["primitive"], after, h["params"]) != _STRICTER:
            continue  # never loosen, and a change with no direction is a person's call
        tightenings.append({"rule_id": rid, "kind": "library", "primitive": h["primitive"],
                            "title": rule_toggles.LIBRARY[rid].title, "params": h["params"],
                            "level_value": after,
                            "citations": [_cite_of(f) for f in findings if f.id in h["findings"]]})
    tightenings += new_rules
    return {**base, "level": level, "reason": reason, "scores": scores,
            "tightenings": tightenings, "kept_outside": kept, "conflicts": conflicts,
            "detected": detected}


# ---- a level previewed, nothing written (GRPH-2438 / PRD-P124) ----------------------------------
# `gban adopt`'s plan shows the level `--apply` would apply. The preview runs the SAME scan the
# apply runs (`import_rescan.scan`: parsers, comparison, proposals filed, folded or refused) and
# the same `recommend_level` over it, inside one outer transaction that is rolled back: what the
# scan commits only releases a savepoint. Running the real pipeline, not a re-implementation of
# it, is what makes "preview equals apply" hold when the repo has not changed.

@contextlib.contextmanager
def _scratch():
    """A session whose every commit is undone when the block ends."""
    from sqlalchemy.orm import Session as _Session

    from app.db import engine
    conn = engine.connect()
    outer = conn.begin()
    if conn.dialect.name == "sqlite":
        # pysqlite opens no transaction on `begin()`, and a RELEASE of the outermost
        # savepoint would then commit: an explicit BEGIN makes the rollback below real.
        conn.exec_driver_sql("BEGIN")
    s = _Session(bind=conn, join_transaction_mode="create_savepoint", autoflush=False)
    try:
        yield s
    finally:
        s.close()
        outer.rollback()
        conn.close()


def _scrub(obj):
    """Drop row ids a rolled-back run handed out: they name nothing once the preview ends."""
    if isinstance(obj, dict):
        return {k: (None if k in ("finding_id", "proposal_id", "guidance_id", "run_id")
                    else [] if k == "finding_ids" else _scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def expect_of(rec: dict) -> dict:
    """What a person is shown and an apply must match: the profile, and each tightening's rule
    id and params, in a stable order."""
    level = rec.get("level") or None
    return {"profile": level["profile"] if isinstance(level, dict) else level,
            "tightenings": sorted(({"rule_id": t.get("rule_id"), "params": t.get("params") or {}}
                                   for t in rec.get("tightenings") or []),
                                  key=lambda t: (str(t["rule_id"]), repr(t["params"])))}


def same_expect(a: dict | None, b: dict | None) -> bool:
    """`a` and `b` (each `expect_of`-shaped) name the same level and tightenings."""
    def norm(e):
        e = e if isinstance(e, dict) else {}
        return expect_of({"level": {"profile": e["profile"]} if e.get("profile") else None,
                          "tightenings": e.get("tightenings") or []})
    return norm(a) == norm(b)


def preview(db: Session, user, project_id: str, **body) -> dict:
    """`POST .../rules/import-runs/preview`: the scan and the level it implies, persisting
    nothing — no run, no finding, no proposal. Same body, same authz and the same refusals as
    `.../import-runs/scan`: the scan itself runs, so a caller it refuses is refused alike."""
    from app.models import User
    from app.services import import_rescan, import_runs
    with _scratch() as s:
        who = s.get(User, user.id) or user
        run_id = import_rescan.scan(s, who, project_id, **body)
        rec = recommend_level(s, project_id, run_id)
        rep = import_runs.report(s, project_id, run_id)
    findings = [{k: f[k] for k in ("bucket", "stage", "quote", "source", "label", "text",
                                   "refused")}
                | {"proposal": {k: (f["proposal"] or {}).get(k) for k in
                                ("kind", "rule_id", "primitive", "params", "loosens")}
                   if f.get("proposal") else None}
                for f in rep["findings"]]
    return {**_scrub(rec), "previewed": True, "commit": rep["commit"],
            "clean": rep["clean"], "sources_read": rep["sources_read"],
            "sources_unread": rep["sources_unread"], "findings": findings,
            "expect": expect_of(rec)}
