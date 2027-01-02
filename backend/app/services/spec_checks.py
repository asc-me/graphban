"""Which changes are checked against a reviewed spec (GRPH-3473, P165).

A change is checked when it touches code a reviewed, live spec cites, or when its PRD
changes that spec. A change touching no cited code, with no such PRD, gets no check.
The final check (GRPH-3475) compares every rule of the approved version with the default
branch, stores the result, and close reads that store."""
# area: core
import hashlib
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.models import CodeNode, Document, SpecChangeVerdict, SpecFinalCheck, SpecReview, utcnow
from app.services import documents as docs
from app.services import spec_evidence as evidence
from app.services import spec_reviews as reviews


def _live_row(db: Session, project_id: str, slug: str) -> Document | None:
    rows = [r for r in docs._spec_rows(db, project_id, slug) if docs._state_of(r) == "live"]
    return rows[-1] if rows else None


def _reviewed(db: Session, project_id: str, slug: str) -> bool:
    return db.scalars(select(SpecReview.id).where(
        SpecReview.project_id == project_id, SpecReview.slug == slug)).first() is not None


def _cites(cited: str, path: str) -> bool:
    cited = cited.strip().rstrip("/")
    return bool(cited) and (path == cited or path.startswith(cited + "/"))


def checks_for_change(db: Session, *, project_id: str, paths: list[str],
                      prd_id: str | None = None) -> dict:
    """`{checks: [{slug, spec_version, reasons, paths}]}`: the reviewed live specs this
    change must be checked against. `reasons` is `cites code` and/or `prd changes spec`."""
    paths = [p.strip().lstrip("./") if p.startswith("./") else p.strip()
             for p in paths if p and p.strip()]
    changed: set[str] = set()
    if prd_id:
        changed = {s["slug"] for s in docs.specs_for_prd(db, prd_id, project_id)
                   if s.get("relation") == "changes"}
    slugs = set(db.scalars(select(Document.slug).where(
        Document.project_id == project_id, Document.kind == docs.SYSTEM_SPEC,
        Document.slug.is_not(None))))
    out: list[dict] = []
    for slug in sorted(slugs):
        live = _live_row(db, project_id, slug)
        if live is None or not _reviewed(db, project_id, slug):
            continue
        cited = reviews._cited_paths(docs.body_text(live) or "")
        hit = sorted({p for p in paths for c in cited if _cites(c, p)})
        reasons = (["cites code"] if hit else []) + (
            ["prd changes spec"] if slug in changed else [])
        if reasons:
            out.append({"slug": slug, "spec_version": docs.spec_label(live),
                        "reasons": reasons, "paths": hit})
    return {"checks": out}


VERDICTS = ("matches", "differs", "not verified")
_WRONG = ("code", "spec")


def _s(v: dict, key: str) -> str:
    return str(v.get(key) or "").strip()


def judge_verdicts(verdicts: list[dict]) -> dict:
    """Validate and label the verdicts on the rules a change affects (GRPH-3474, P165).

    `matches` needs a `code_location`; with a `test` it is `matches`, without one it is
    shown as `matches by reading`. `not verified` needs a `reason` and is never counted
    as matching. `differs` names the rule, the code location and which one (`code` or
    `spec`) the reviewer thinks is wrong; a person decides any change to an approved spec."""
    shown: list[dict] = []
    for i, v in enumerate(verdicts):
        rule, kind = _s(v, "rule"), _s(v, "verdict")
        where = f"verdict {i + 1}"
        if not rule:
            raise errors.Validation(f"{where}: name the rule")
        if kind not in VERDICTS:
            raise errors.Validation(f"{where}: verdict must be one of {', '.join(VERDICTS)}")
        loc, test = _s(v, "code_location"), _s(v, "test")
        row = {"rule": rule, "verdict": kind, "code_location": loc or None,
               "test": test or None, "label": kind}
        if kind == "matches":
            if not loc:
                raise errors.Validation(f"{where}: matches needs the code location")
            if not test:
                row["label"] = "matches by reading"
        elif kind == "not verified":
            reason = _s(v, "reason")
            if not reason:
                raise errors.Validation(f"{where}: not verified needs a reason")
            row["reason"] = reason
        else:
            wrong = _s(v, "wrong")
            if not loc:
                raise errors.Validation(f"{where}: differs needs the code location")
            if wrong not in _WRONG:
                raise errors.Validation(f"{where}: differs says which is wrong: code or spec")
            row["wrong"] = wrong
            row["decided_by"] = "a person decides any change to an approved spec"
        shown.append(row)
    # `matching` counts only matches; not verified is reported apart and never added to it.
    return {"verdicts": shown,
            "counts": {"matches": sum(r["verdict"] == "matches" for r in shown),
                       "matches_by_reading": sum(r["label"] == "matches by reading" for r in shown),
                       "differs": sum(r["verdict"] == "differs" for r in shown),
                       "not_verified": sum(r["verdict"] == "not verified" for r in shown)}}


_FRESH = ("cited_code_hash", "test_hash", "deps_hash")


def plan_final_check(rules: list[str], prior: dict[str, dict], current: dict[str, dict],
                     run_test) -> dict:
    """Decide, per rule of the approved spec, whether the final check reuses an earlier
    verdict or checks the rule again (GRPH-3475, P165).

    An earlier verdict is reused only when it was `matches` with a test, the hash of the code
    it cites, of its test and of the project's locked dependencies are all unchanged, and
    `run_test(test)` passes again at this commit. A verdict by reading has no test and is
    always checked again. Every rule gets an entry: none is skipped."""
    plan: list[dict] = []
    for rule in rules:
        old, now = prior.get(rule), current.get(rule) or {}
        why = None
        if old is None:
            why = "no earlier verdict"
        elif old.get("verdict") != "matches":
            why = f"earlier verdict was {old.get('verdict')}"
        elif not str(old.get("test") or "").strip():
            why = "earlier verdict was by reading; it has no test"
        else:
            for key in _FRESH:
                if not old.get(key) or old.get(key) != now.get(key):
                    why = f"{key.replace('_hash', '').replace('_', ' ')} changed"
                    break
            else:
                if not run_test(old["test"]):
                    why = "its test does not pass at this commit"
        plan.append({"rule": rule, "action": "check again" if why else "reuse",
                     "reason": why or "code, test and dependencies unchanged; test passes"})
    return {"plan": plan, "reused": sum(p["action"] == "reuse" for p in plan),
            "checked_again": sum(p["action"] == "check again" for p in plan)}


def unresolved_rules(verdicts: list[dict]) -> list[dict]:
    """The rules a closing person must see: those that differ or were not verified."""
    return [{"rule": v["rule"], "verdict": v["verdict"]}
            for v in judge_verdicts(verdicts)["verdicts"]
            if v["verdict"] in ("differs", "not verified")]


def is_person(who: str) -> bool:
    """Whether a `closed_by` / `recorded_by` names a person. Every door writes `user:<id>`
    for a person's session and `agent:<name>` for a key, so anything else is not a person."""
    return (who or "").strip().startswith("user:")


def rule_decisions_for_close(verdicts: list[dict], decisions: list[dict],
                            closed_by: str) -> list[dict]:
    """Every differing or unverified rule needs a person's decision before a PRD closes.
    `decided_by` is the authenticated closer, never a name the request body sent. A closer
    that is not a person is refused while such a rule exists, and may send no decision at
    all: an agent never accepts a risk (P165). Returns the decisions to record; raises
    `errors.Validation` naming every rule left out."""
    by_rule = {_s(d, "rule"): d for d in decisions}
    out: list[dict] = []
    missing: list[str] = []
    who = (closed_by or "").strip()
    open_rules = unresolved_rules(verdicts)
    if not is_person(who) and (open_rules or decisions):
        named = "; ".join(f"{u['rule']} ({u['verdict']})" for u in open_rules)
        raise errors.Validation(
            "only a person decides a rule that differs or was not verified"
            + (f": {named}" if named else "")
            + ". A person closes this PRD in the web app")
    for u in open_rules:
        d = by_rule.get(u["rule"])
        if d is None or not _s(d, "decision"):
            missing.append(f"{u['rule']} ({u['verdict']})")
            continue
        out.append({"rule": u["rule"], "verdict": u["verdict"],
                    "decision": _s(d, "decision"), "decided_by": who})
    if missing:
        raise errors.Validation(
            "decide these rules before closing: " + "; ".join(missing))
    return out


_LOCKFILES = ("uv.lock", "pnpm-lock.yaml", "package-lock.json", "poetry.lock",
              "Cargo.lock", "go.sum", "backend/uv.lock", "web/pnpm-lock.yaml",
              "fleet/uv.lock")


def _rev_matches(node_rev: str, commit: str) -> bool:
    a, b = (node_rev or "").strip(), (commit or "").strip()
    return bool(a) and bool(b) and (a == b or a.startswith(b) or b.startswith(a))


def _node_hash(db: Session, project_id: str, path: str, commit: str) -> str | None:
    """The code graph's hash of `path` at `commit`. None when the graph has no node, no
    hash, or a different revision — unknown is not unchanged."""
    path = (path or "").strip().split(":")[0]
    if not path:
        return None
    node = db.scalars(select(CodeNode).where(
        CodeNode.project_id == project_id, CodeNode.path == path)).first()
    if node is None or not (node.content_hash or "").strip():
        return None
    if not _rev_matches(node.revision, commit):
        return None
    return node.content_hash


def hashes_at_commit(db: Session, *, project_id: str, commit: str, rule: str,
                     test: str | None) -> dict:
    """Hashes of the code a rule cites, its test, and the locked dependencies, read from
    the code graph at `commit`. A missing hash stays empty so reuse cannot treat it as
    unchanged."""
    cited = reviews._cited_paths(rule)
    parts = []
    for p in cited:
        h = _node_hash(db, project_id, p, commit)
        if h is None:
            parts = []
            break
        parts.append(f"{p}:{h}")
    cited_hash = hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16] if parts else ""
    test_path = (test or "").strip()
    test_hash = _node_hash(db, project_id, test_path, commit) or "" if test_path else ""
    dep_parts = []
    for lock in _LOCKFILES:
        h = _node_hash(db, project_id, lock, commit)
        if h:
            dep_parts.append(f"{lock}:{h}")
    deps_hash = hashlib.sha256("\n".join(dep_parts).encode()).hexdigest()[:16] if dep_parts else ""
    return {"cited_code_hash": cited_hash, "test_hash": test_hash, "deps_hash": deps_hash}


def rules_of_approved_spec(db: Session, *, project_id: str, slug: str,
                           spec_version: str | None = None) -> list[str]:
    """Every rule of the approved (locked) spec version. Bullets of `## Rules` when the
    section has them; otherwise each non-empty line of that section."""
    slug = docs._spec_slug(slug)
    rows = docs._spec_rows(db, project_id, slug)
    row = None
    if spec_version:
        row = next((r for r in rows if r.status == docs.LOCKED
                    and docs.spec_label(r) == spec_version), None)
    if row is None:
        row = docs._newest_lock(rows)
    if row is None:
        raise errors.NotFound(f"no approved version of spec {slug}")
    body = docs.body_text(row) or ""
    bullets = [t for t, _ in evidence._rule_bullets(body)]
    if bullets:
        return bullets
    out: list[str] = []
    for heading, text in docs.extract_exact(body):
        if heading.strip().casefold() != "rules":
            continue
        for line in text.splitlines():
            s = line.strip()
            if s:
                out.append(s)
    return out


def store_change_verdicts(db: Session, *, project_id: str, slug: str, commit: str,
                          verdicts: list[dict], spec_version: str = "",
                          recorded_by: str = "") -> dict:
    """Validate, hash at `commit`, and store the verdicts on the rules a change affects."""
    judged = judge_verdicts(verdicts)
    slug = docs._spec_slug(slug)
    if not (commit or "").strip():
        raise errors.Validation("change verdicts name the commit they were checked at")
    stored = []
    for v in judged["verdicts"]:
        hashes = hashes_at_commit(db, project_id=project_id, commit=commit.strip(),
                                  rule=v["rule"], test=v.get("test"))
        stored.append({**v, **hashes, "commit": commit.strip()})
    row = SpecChangeVerdict(
        id=f"SCV-{uuid.uuid4().hex[:12]}", project_id=project_id, slug=slug,
        spec_version=(spec_version or "").strip(), commit=commit.strip(),
        verdicts=stored, recorded_by=(recorded_by or "").strip(), created_at=utcnow())
    db.add(row)
    db.commit()
    db.refresh(row)
    return {**judged, "id": row.id, "slug": slug, "commit": row.commit,
            "spec_version": row.spec_version}


def _prior_for_rule(db: Session, project_id: str, slug: str) -> dict[str, dict]:
    """The newest stored verdict per rule: a later change check, else an earlier final check."""
    prior: dict[str, dict] = {}
    changes = db.scalars(select(SpecChangeVerdict).where(
        SpecChangeVerdict.project_id == project_id, SpecChangeVerdict.slug == slug
    ).order_by(SpecChangeVerdict.created_at)).all()
    for row in changes:
        for v in row.verdicts or []:
            if v.get("rule"):
                prior[v["rule"]] = v
    finals = db.scalars(select(SpecFinalCheck).where(
        SpecFinalCheck.project_id == project_id, SpecFinalCheck.slug == slug
    ).order_by(SpecFinalCheck.created_at)).all()
    for row in finals:
        for v in row.verdicts or []:
            if v.get("rule"):
                prior[v["rule"]] = v
    return prior


def _view_check(row: SpecFinalCheck) -> dict:
    judged = judge_verdicts(row.verdicts or [])
    named = {"matches": [], "differs": [], "not_verified": []}
    for v in judged["verdicts"]:
        key = "not_verified" if v["verdict"] == "not verified" else v["verdict"]
        named[key].append(v["rule"])
    return {"id": row.id, "prd_id": row.prd_id, "slug": row.slug,
            "spec_version": row.spec_version, "commit": row.commit,
            "counts": judged["counts"], "named": named, "verdicts": judged["verdicts"],
            "plan": row.plan or [], "recorded_by": row.recorded_by,
            "recorded_at": row.created_at.isoformat() if row.created_at else None}


def final_checks_for_prd(db: Session, *, prd_id: str, project_id: str) -> list[dict]:
    rows = db.scalars(select(SpecFinalCheck).where(
        SpecFinalCheck.prd_id == prd_id, SpecFinalCheck.project_id == project_id
    ).order_by(SpecFinalCheck.created_at)).all()
    return [_view_check(r) for r in rows]


def final_check_for_spec(db: Session, *, project_id: str, slug: str) -> dict | None:
    row = db.scalars(select(SpecFinalCheck).where(
        SpecFinalCheck.project_id == project_id, SpecFinalCheck.slug == slug
    ).order_by(SpecFinalCheck.created_at.desc())).first()
    return _view_check(row) if row is not None else None


def reviewed_specs_changed_by(db: Session, prd) -> list[dict]:
    """The reviewed specs this PRD's approval recorded as changed."""
    out = []
    for s in docs.specs_for_prd(db, prd.id, prd.project_id):
        if s.get("relation") != "changes":
            continue
        if _reviewed(db, prd.project_id, s["slug"]):
            out.append(s)
    return out


def final_check_state(db: Session, prd) -> dict:
    """What the PRD page, close readiness and close all read: every stored check of this
    PRD, and for each reviewed spec it changes whether the check read the version the PRD
    approved. `missing` names a spec with no check of that version; `stale` names the ones
    whose only check read another version, so an older check never stands in for this one.
    `unresolved_rules` come from the current checks only."""
    checks = final_checks_for_prd(db, prd_id=prd.id, project_id=prd.project_id)
    by_version = {(c["slug"], c["spec_version"]): c for c in checks}
    current: list[dict] = []
    missing: list[str] = []
    stale: list[dict] = []
    for s in reviewed_specs_changed_by(db, prd):
        version = s.get("version") or ""
        check = by_version.get((s["slug"], version))
        if check is not None:
            current.append(check)
            continue
        missing.append(s["slug"])
        others = [c for c in checks if c["slug"] == s["slug"]]
        if others:
            stale.append({"slug": s["slug"], "version": version,
                          "checked_version": others[-1]["spec_version"]})
    unresolved = [{**u, "slug": c["slug"]} for c in current
                  for u in unresolved_rules(c["verdicts"])]
    return {"checks": checks, "current": current, "missing": missing, "stale": stale,
            "unresolved_rules": unresolved}


def stored_checks_for_close(db: Session, prd) -> list[dict]:
    """The stored final check of each reviewed spec this PRD changes, at the version the
    PRD approved. Raises `errors.Validation` when one is missing or read another version."""
    state = final_check_state(db, prd)
    old = {s["slug"]: s for s in state["stale"]}
    problems = [
        (f"the final check of {slug} read version {old[slug]['checked_version'] or 'unknown'}"
         f" and this PRD approved {old[slug]['version'] or 'unknown'}; run it again")
        if slug in old else f"no final check for reviewed spec: {slug}"
        for slug in state["missing"]]
    if problems:
        raise errors.Validation("; ".join(problems))
    return state["current"]


def run_final_check(db: Session, *, prd, commit: str, verdicts: list[dict] | None = None,
                    tests_passed: dict | None = None, recorded_by: str = "",
                    slug: str | None = None) -> dict:
    """Run the final check for each reviewed spec the PRD changes (or one `slug`).

    Rules come from the approved spec version. Prior verdicts come from the store.
    Hashes come from the code graph at `commit`. A rule is reused only when
    `plan_final_check` says so, including that its test passed again (`tests_passed`).
    Every rule ends with a verdict, which is stored."""
    commit = (commit or "").strip()
    if not commit:
        raise errors.Validation("the final check names the commit it compared")
    needed = reviewed_specs_changed_by(db, prd)
    if slug:
        slug = docs._spec_slug(slug)
        needed = [s for s in needed if s["slug"] == slug]
        if not needed:
            raise errors.Validation(f"{slug} is not a reviewed spec this PRD changes")
    if not needed:
        raise errors.Validation("this PRD changes no reviewed spec")
    submitted = {_s(v, "rule"): v for v in (verdicts or [])}
    passed = {str(k): bool(v) for k, v in (tests_passed or {}).items()}
    results = []
    for s in needed:
        version = s.get("version") or ""
        rules = rules_of_approved_spec(db, project_id=prd.project_id, slug=s["slug"],
                                       spec_version=version or None)
        if not rules:
            raise errors.Validation(f"{s['slug']} {version}: the approved version has no rules")
        prior = _prior_for_rule(db, prd.project_id, s["slug"])
        current = {}
        for rule in rules:
            old = prior.get(rule) or {}
            current[rule] = hashes_at_commit(
                db, project_id=prd.project_id, commit=commit, rule=rule,
                test=old.get("test"))
        plan = plan_final_check(rules, prior, current, lambda t: passed.get(t) is True)
        built: list[dict] = []
        missing: list[str] = []
        by_plan = {p["rule"]: p for p in plan["plan"]}
        for rule in rules:
            step = by_plan[rule]
            if step["action"] == "reuse":
                old = prior[rule]
                built.append({k: old.get(k) for k in (
                    "rule", "verdict", "code_location", "test", "reason", "wrong", "label")
                    if old.get(k) is not None or k in ("rule", "verdict")})
                built[-1]["rule"] = rule
                built[-1]["verdict"] = old.get("verdict") or "matches"
                continue
            got = submitted.get(rule)
            if got is None:
                missing.append(rule)
                continue
            built.append(got)
        if missing:
            raise errors.Validation(
                f"{s['slug']}: every rule needs a verdict; missing: " + "; ".join(missing))
        judged = judge_verdicts(built)
        stored_verdicts = []
        for v in judged["verdicts"]:
            hashes = hashes_at_commit(db, project_id=prd.project_id, commit=commit,
                                      rule=v["rule"], test=v.get("test"))
            stored_verdicts.append({**v, **hashes, "commit": commit})
        existing = db.scalars(select(SpecFinalCheck).where(
            SpecFinalCheck.prd_id == prd.id, SpecFinalCheck.slug == s["slug"],
            SpecFinalCheck.spec_version == version)).first()
        if existing is None:
            existing = SpecFinalCheck(
                id=f"SFC-{uuid.uuid4().hex[:12]}", project_id=prd.project_id,
                prd_id=prd.id, slug=s["slug"], spec_version=version, commit=commit,
                verdicts=stored_verdicts, plan=plan["plan"], counts=judged["counts"],
                recorded_by=(recorded_by or "").strip(), created_at=utcnow())
            db.add(existing)
        else:
            existing.commit = commit
            existing.verdicts = stored_verdicts
            existing.plan = plan["plan"]
            existing.counts = judged["counts"]
            existing.recorded_by = (recorded_by or "").strip()
            existing.created_at = utcnow()
        db.commit()
        db.refresh(existing)
        results.append(_view_check(existing))
    return {"checks": results}
