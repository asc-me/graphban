"""GRPH-3574 — `claim_review` reads only the authors of its candidates, not every agent.

The server held 165,542 agents and the unfiltered read cost about 9 seconds per claim.
"""
import itertools

import pytest
from sqlalchemy import event

from app.models import Agent, Item, Project
from app.services import fleet as fleet_svc

PROJECT = "agent-read"
_seq = itertools.count(1)


def _agent(db, agent_id, vendor=None):
    caps = {"instance": agent_id}
    if vendor is not None:
        caps["vendor"] = vendor
    db.add(Agent(id=agent_id, number=next(_seq), project_id=PROJECT, capabilities=caps))


def _item(db, n, built_by):
    db.add(Item(id=f"AR-{n}", number=n, sort_order=n, project_id=PROJECT,
                title=f"item {n}", status="review", built_by=built_by, branch=f"gb/ar-{n}",
                evidence=[{"kind": "url",
                           "url": f"https://github.com/o/r/pull/{n}"}]))


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    s.add(Project(id=PROJECT, name="Agent read", tag="AR"))
    s.flush()
    try:
        yield s
    finally:
        s.close()


def _claim(db, agent_id="reviewer"):
    db.commit()
    db.expunge_all()
    return fleet_svc.claim_review(db, agent_id=agent_id, project_id=PROJECT)


def test_agent_rows_loaded_do_not_depend_on_unrelated_agents(db):
    _agent(db, "reviewer", "anthropic")
    _agent(db, "author-a", "anthropic")
    _agent(db, "author-b", "openai")
    _item(db, 1, "author-a")
    _item(db, 2, "author-b")
    for i in range(500):
        _agent(db, f"unrelated-{i}", "openai")

    loaded = set()

    def _on_load(target, _context):
        loaded.add(target.id)

    event.listen(Agent, "load", _on_load)
    try:
        got = _claim(db)
    finally:
        event.remove(Agent, "load", _on_load)

    assert got.id == "AR-2"
    assert loaded == {"reviewer", "author-a", "author-b"}


@pytest.mark.parametrize("mine, authors, expected", [
    # a different-vendor author is preferred over an earlier same-vendor one
    ("anthropic", ["anthropic", "openai"], "AR-2"),
    # only same-vendor authors: the head of the queue
    ("anthropic", ["anthropic", "anthropic"], "AR-1"),
    # an author with no declared vendor counts as different
    ("anthropic", ["anthropic", None], "AR-2"),
    # `grok` and `xai` are one vendor
    ("xai", ["grok", "openai"], "AR-2"),
    ("grok", ["xai", "openai"], "AR-2"),
    # a single candidate is taken whatever its vendor
    ("anthropic", ["anthropic"], "AR-1"),
    ("anthropic", ["openai"], "AR-1"),
])
def test_the_cross_vendor_choice_is_unchanged(db, mine, authors, expected):
    _agent(db, "reviewer", mine)
    for n, vendor in enumerate(authors, start=1):
        _agent(db, f"author-{n}", vendor)
        _item(db, n, f"author-{n}")

    assert _claim(db).id == expected


def test_a_candidate_with_no_author_counts_as_different(db):
    _agent(db, "reviewer", "anthropic")
    _agent(db, "author-1", "anthropic")
    _item(db, 1, "author-1")
    _item(db, 2, None)

    assert _claim(db).id == "AR-2"


def test_no_candidate_claims_nothing(db):
    _agent(db, "reviewer", "anthropic")

    assert _claim(db) is None
