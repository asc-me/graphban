"""GRPH-2717 — completeness must not count a closed-and-delivered-nothing item as planned.

A superseded/duplicate/moved item is `done` on the board but built nothing; the work its
`resolution` points at carries the delivery. Counting it in a section's `planned` held a fully
delivered section at `partial` forever — GRPH-P127 read partial in every section after its last
item merged, while the same report's `undelivered`/`absent` rollups were empty. These pin:

- such closures are out of BOTH `planned` and `delivered`, so a section whose standing items are
  all delivered reads `delivered`;
- the closure stays listed in the section's items, marked with its resolution kind (history kept);
- a section whose only item was closed without building anything still reads `undelivered`, never
  `delivered` (GRPH-1671 preserved);
- a `framing` close IS delivery — its dependencies built the section (GRPH-2433) — so it keeps
  counting. That is the settled framing behaviour the existing completeness/close_prd tests pin.
"""
from __future__ import annotations

import pytest

from app.services import items as items_svc
from app.services import links as links_svc
from app.services import prds as prd_svc
from tests import attest
from tests.test_completeness import BODY, _approve


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def prd(db):
    return _approve(db, prd_svc.create_prd(db, title="Spec", project_id="core", body=BODY))


def _item(db, prd, title, section="Judging"):
    return items_svc.create_item(db, title=title, project_id="core",
                                 prd_id=prd.id, prd_section=section)


def _done(db, prd, title="the replacement", section="Judging"):
    it = _item(db, prd, title, section)
    attest.complete(db, it.id)
    return it


def _section(out, title):
    return next(s for s in out["sections"] if s["section"] == title)


def _resolve(db, item, kind, target):
    if kind == "moved":
        return items_svc.resolve_item(db, item.id, kind="moved", actor="owner",
                                      to={"box_label": "other-box", "item_id": "GRPH-9"})
    if kind == "superseded":
        return items_svc.resolve_item(db, item.id, kind="superseded", of=target.key,
                                      reason="replaced by the narrower item", actor="owner")
    return items_svc.resolve_item(db, item.id, kind="duplicate", of=target.key, actor="owner")


# ── a closure that built nothing is not planned work left to do ─────────────────────────

@pytest.mark.parametrize("kind", ["superseded", "duplicate", "moved"])
def test_a_closure_does_not_hold_a_delivered_section_partial(db, prd, kind):
    """The P127 shape: one superseded/duplicate/moved item beside one delivered item.

    Sabotage: count resolved items in `planned`/`delivered` again and this fails — the section
    reads partial (planned 2 / delivered 1) though its only standing item shipped.
    """
    replacement = _done(db, prd)
    old = _item(db, prd, "the old approach")
    _resolve(db, old, kind, replacement)

    out = prd_svc.completeness(db, prd)
    sec = _section(out, "Judging")
    assert sec["state"] == "delivered"
    assert (sec["planned"], sec["delivered"]) == (1, 1)
    assert "Judging" not in out["undelivered"] and "Judging" not in out["absent"]


@pytest.mark.parametrize("kind", ["superseded", "duplicate", "moved"])
def test_the_resolved_item_stays_listed_with_its_resolution_kind(db, prd, kind):
    """History stays visible: the closure is still in the item list, marked with its kind,
    even though it no longer counts toward the section's delivery."""
    replacement = _done(db, prd)
    old = _item(db, prd, "the old approach")
    _resolve(db, old, kind, replacement)

    sec = _section(prd_svc.completeness(db, prd), "Judging")
    by_id = {i["id"]: i for i in sec["items"]}
    assert len(sec["items"]) == 2  # both kept; only the counts dropped the closure
    assert by_id[old.key]["resolution"] == kind
    assert by_id[replacement.key]["resolution"] is None


def test_a_section_whose_only_item_is_superseded_reads_undelivered_not_delivered(db, prd):
    """GRPH-1671 preserved: work WAS planned here, nothing was built against it, so the
    section is non-delivery — not absence, and never delivered. The replacement lives in
    another section, so nothing standing remains in this one."""
    replacement = _done(db, prd, section="Baseline")
    old = _item(db, prd, "the old approach")
    items_svc.resolve_item(db, old.id, kind="superseded", of=replacement.key,
                           reason="the work moved to Baseline", actor="owner")

    out = prd_svc.completeness(db, prd)
    sec = _section(out, "Judging")
    assert (sec["planned"], sec["delivered"]) == (0, 0)
    assert sec["state"] == "undelivered"
    assert "Judging" in out["undelivered"] and "Judging" not in out["absent"]


# ── a framing close IS delivery and keeps counting (GRPH-2433) ──────────────────────────

FRAMING_BODY = (
    "# Spec\n\n"
    "## Problem\n\nNothing checks delivery.\n\n"
    "## Decisions\n\n- A design choice the other sections build.\n\n"
    "## Apply\n\nApply does the thing.\n\n"
    "## Acceptance\n\n- Apply: built as the section says.\n"
)


def test_a_framing_close_still_counts_as_delivered(db):
    """A framing close is not a closure that built nothing: its dependencies built the
    section, so it stays in `planned`/`delivered` and the section reads delivered. Excluding
    it would regress GRPH-2433 (Decisions read undelivered and decompose re-offered it)."""
    prd = _approve(db, prd_svc.create_prd(db, title="Spec", project_id="core",
                                          body=FRAMING_BODY))
    apply_ = _done(db, prd, title="Implement: Apply", section="Apply")
    dec = _item(db, prd, "Implement: Decisions", section="Decisions")
    links_svc.create_link(db, a=dec.id, b=apply_.id, type_="dependency",
                          reason="builds it", project_id="core")
    items_svc.resolve_item(db, dec.id, kind="framing", actor="owner")

    out = prd_svc.completeness(db, prd)
    sec = _section(out, "Decisions")
    assert sec["state"] == "delivered"
    assert (sec["planned"], sec["delivered"]) == (1, 1)
    assert "Decisions" not in out["undelivered"]
    by_id = {i["id"]: i for i in sec["items"]}
    assert by_id[dec.key]["resolution"] == "framing"
