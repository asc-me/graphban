"""GRPH-2367 / GRPH-P121 "Risk mark on rules" — Library mark.

Every library rule carries a risk mark, `high` or `standard`: the static rules of
`rules.RULES` on the `Rule` dataclass, and the signed pack's rules (`rule_toggles.LIBRARY`) in
`rules.LIBRARY_RISK`. A rule with no mark fails here.
"""
from __future__ import annotations

import ast
import dataclasses
import re
import tomllib
from pathlib import Path

import pytest

from app.services import rule_toggles as T
from app.services import rules as R

APP = Path(R.__file__).resolve().parents[1]
PACK_FIXTURES = Path(__file__).parent / "fixtures" / "rule_pack"
RULE_ID = re.compile(r"[a-z_]+\.[a-z_]+")


def _pack_template_ids() -> set[str]:
    return {tomllib.loads(p.read_text())["id"]
            for p in PACK_FIXTURES.glob("*/templates/*.toml")}


def _rule_id_constants() -> set[str]:
    """Every `X_RULE = "stage.name"` constant in app/ — the ids code gates on. One the static
    registry does not declare is a pack rule's id."""
    ids = set()
    for path in APP.rglob("*.py"):
        for node in ast.parse(path.read_text()).body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id.endswith("_RULE")
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                    and RULE_ID.fullmatch(node.value.value)):
                ids.add(node.value.value)
    return ids


def test_every_static_rule_has_a_risk_mark():
    for r in R.RULES:
        assert r.risk in R.RISKS, f"{r.id} has risk {r.risk!r}"


def test_every_pack_rule_known_to_code_has_a_risk_mark():
    pack_ids = ((_pack_template_ids() | _rule_id_constants() | R.LIBRARY_BOUND_RULE_IDS)
                - set(R.RULES_BY_ID))
    assert pack_ids, "found no pack rule ids — the scan is broken, not the marks"
    unmarked = sorted(i for i in pack_ids if R.risk_of(i) not in R.RISKS)
    assert not unmarked, f"library rules with no risk mark: {unmarked}"


def test_library_risk_table_holds_only_valid_marks_and_no_static_ids():
    assert set(R.LIBRARY_RISK.values()) <= set(R.RISKS)
    # One source of truth per rule: a static rule's mark lives on its `Rule`, not twice.
    assert not set(R.LIBRARY_RISK) & set(R.RULES_BY_ID)


def test_a_rule_without_a_mark_does_not_construct():
    r = R.RULES[0]
    fields = {f.name: getattr(r, f.name) for f in dataclasses.fields(r) if f.name != "risk"}
    with pytest.raises(TypeError):
        R.Rule(**fields)
    with pytest.raises(ValueError):
        R.Rule(**fields, risk="")
    with pytest.raises(ValueError):
        R.Rule(**fields, risk="medium")
    with pytest.raises(ValueError):
        dataclasses.replace(r, risk=None)


def test_risk_of_reads_static_then_pack_and_never_guesses():
    assert R.risk_of("merge.ci_green") == "high"
    assert R.risk_of("gitops.branch_name_pattern") == "standard"
    assert R.risk_of("review.sabotage_required") == "high"
    assert R.risk_of("review.evidence_attached") == "standard"
    # An id the library does not mark (an org's own rule) is unmarked, never `standard`.
    assert R.risk_of("org.acme.custom") is None


def test_owner_definition_examples_are_high():
    """The owner's list (GRPH-P121): red suite, unmet acceptance, a test that cannot fail,
    change outside declared files — each rule that gates one is high."""
    for rid in ("merge.ci_green", "merge.reopen_on_red", "review.acceptance_covered",
                "review.gap_blocks_sign_off", "review.sabotage_required",
                "review.adversarial_evidence", "build.undeclared_files"):
        assert R.risk_of(rid) == "high", rid
    # Record gaps are standard.
    for rid in ("review.evidence_attached", "gitops.checklist_needs_evidence",
                "gitops.pr_title_pattern", "gitops.branch_name_pattern"):
        assert R.risk_of(rid) == "standard", rid


def test_library_rule_reads_its_mark_from_the_library():
    lib = T.LibraryRule("review.sabotage_required", "review", "t", "s", "enforced",
                        R.Enforcer("doc", "x"))
    assert lib.risk == "high"
    assert T.LibraryRule("org.acme.custom", "review", "t", "s", "enforced",
                         R.Enforcer("doc", "x")).risk is None


# ---- GRPH-2368 / GRPH-P121 "Risk mark on rules" — Custom rule mark -------------------------
# An org's own rule (`CustomRule`) is standard unless the org marks it high.

from tests.test_custom_rules_org import BODY as _ORG_BODY  # noqa: E402
from tests.test_custom_rules_org import _db, _user, org  # noqa: E402,F401
from tests.test_rule_proposals import env  # noqa: E402,F401


def test_unmarked_org_rule_reports_standard_and_marked_high_reports_high(client, org):  # noqa: F811
    from app.services import custom_rules as C
    db = _db()
    try:
        user = _user(db, org["uid"])
        plain = C.create_org(db, user, org["org"], **_ORG_BODY)
        high = C.create_org(db, user, org["org"], **{**_ORG_BODY, "slug": "hot", "risk": "high"})
        assert plain.risk == "standard" and C.risk_of(plain) == "standard"
        assert high.risk == "high" and C.risk_of(high) == "high"
        # The library never marks an org's own rule; its mark lives on the row alone.
        assert R.risk_of(plain.rule_id) is None
    finally:
        db.close()
    # The org's list and each project's list report the mark.
    h = org["h"]
    rows = {r["rule_id"]: r["risk"] for r in client.get(
        f"/api/orgs/{org['org']}/rules/custom", headers=h).json()}
    assert rows == {"custom.areas": "standard", "custom.hot": "high"}
    rows = {r["rule_id"]: r["risk"] for r in client.get(
        f"/api/projects/{org['pid']}/rules/custom", headers=h).json()}
    assert rows == {"custom.areas": "standard", "custom.hot": "high"}


def test_org_rule_mark_is_set_over_http_and_an_unknown_mark_is_refused(client, org):  # noqa: F811
    h = org["h"]
    r = client.post(f"/api/orgs/{org['org']}/rules/custom",
                    json={**_ORG_BODY, "risk": "high"}, headers=h)
    assert r.status_code == 201 and r.json()["risk"] == "high"
    r = client.post(f"/api/orgs/{org['org']}/rules/custom",
                    json={**_ORG_BODY, "slug": "plain"}, headers=h)
    assert r.status_code == 201 and r.json()["risk"] == "standard"
    for bad in ("medium", "", "HIGH"):
        r = client.post(f"/api/orgs/{org['org']}/rules/custom",
                        json={**_ORG_BODY, "slug": "bad", "risk": bad}, headers=h)
        assert r.status_code == 422, (bad, r.text)
    # A project's own rule follows the same mark.
    r = client.post(f"/api/projects/{org['pid']}/rules/custom",
                    json={**_ORG_BODY, "slug": "own", "risk": "high"}, headers=h)
    assert r.status_code == 201 and r.json()["risk"] == "high"


def test_project_override_of_an_org_rule_marked_high_keeps_the_mark(client, org):  # noqa: F811
    """A project that adopts a tighten of an org rule gets its own row (GRPH-1779). That row
    carries the org's mark: an override must not turn a high rule standard."""
    from app.models import CustomRule
    from app.services import custom_rules as C
    from app.services import rule_proposals as RP
    db = _db()
    try:
        user = _user(db, org["uid"])
        C.create_org(db, user, org["org"], **{**_ORG_BODY, "risk": "high"})
        p, _ = RP.propose(db, project_id=org["pid"], proposer_kind="agent", proposer="GRPH-A1",
                          kind="tighten", rule_id="custom.areas", citations=org["cites"],
                          params={"paths": ["db/migrations", "db/seeds"]})
        RP.adopt(db, user, org["pid"], [p.id], "stricter here")
        own = db.query(CustomRule).filter(CustomRule.rule_id == "custom.areas",
                                          CustomRule.project_id == org["pid"]).one()
        assert own.org_id is None and own.risk == "high"
    finally:
        db.close()
    # The overriding project reads its own row, the other project the org's: both high.
    for pid, override in ((org["pid"], True), (org["b"], False)):
        rows = client.get(f"/api/projects/{pid}/rules/custom", headers=org["h"]).json()
        assert [(r["rule_id"], r["override"], r["risk"]) for r in rows] == [
            ("custom.areas", override, "high")], pid
