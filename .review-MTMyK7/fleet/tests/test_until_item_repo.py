"""A drain asks the divvy for its own repository's items only (GRPH-2690, P127).

A project with several repositories runs one drain per repository. The drain record is
pinned to one (`drains[].repo`); `until` sends that repository with every
`collision_clusters` call so the server hands it only items that build there. No pinned
repository, or a record it cannot read, sends no filter: the run divvies as before.
"""
from __future__ import annotations

import pytest

from gbfleet import until
from gbfleet import until_delegate
from gbfleet.client import ServerUnreachable

API = "github.com/acme/api"


class Ledger:
    """`fleet_status` with drain records, and a `collision_clusters` that records its args."""

    def __init__(self, drains):
        self.drains = drains
        self.cluster_calls: list[dict] = []

    def call(self, tool, /, **kw):
        if tool == "fleet_status":
            return {"drains": self.drains}
        if tool == "collision_clusters":
            self.cluster_calls.append(kw)
            return {"clusters": [], "total": 0}
        raise AssertionError(f"unexpected tool {tool}")


def _record(name, scope, repo):
    return {"id": f"d-{name}", "name": name, "repo": repo,
            "scopes": [{"scope": scope, "kind": "prd"}], "spend": {}}


def test_record_repo_is_the_pinned_repository_of_the_record_holding_the_scope():
    """Sabotage: return the first record's repo regardless of scope and the second
    assertion (a scope in the unpinned record) reads API."""
    led = Ledger([_record("api", "GRPH-P1", API), _record("main", "GRPH-P2", None)])
    assert until.record_repo(led, scope="GRPH-P1") == API
    assert until.record_repo(led, scope="GRPH-P2") == ""
    assert until.record_repo(led, scope="GRPH-P9") == ""

    class Broken:
        def call(self, tool, /, **kw):
            raise ServerUnreachable("down")

    assert until.record_repo(Broken(), scope="GRPH-P1") == ""


def test_the_drain_view_keeps_the_records_repository():
    view = until.DrainView(ref="api")
    view.refresh(Ledger([_record("api", "GRPH-P1", API)]))
    assert view.repo == API


def test_clusters_sends_the_wave_repository_and_nothing_when_unset():
    """Sabotage: drop the `repo` line from `_clusters` and the first call carries no filter,
    so a drain of repository B would be handed repository A's items."""
    led = Ledger([])
    until_delegate.set_wave_repo(API)
    until_delegate._clusters(led, "GRPH-P1")
    until_delegate._clusters(led, None, scopes=[], ours=set())
    assert [c.get("repo") for c in led.cluster_calls] == [API, API]

    led.cluster_calls.clear()
    until_delegate.set_wave_repo("")
    until_delegate._clusters(led, "GRPH-P1")
    assert "repo" not in led.cluster_calls[0]


# The wave repository is reset by `no_wave_repo_from_an_earlier_test` in conftest.py, not by
# a fixture of this module: a test in any file that sets it must not leak it into the next
# test on the same worker (GRPH-3217). Each of the pair below starts by asserting nothing is
# set and ends by setting it without clearing, so whichever runs second on a worker fails
# if the conftest fixture is removed. Sabotage: delete that fixture and run this module —
# the second of the pair fails with the first one's repository.

def test_a_repository_set_by_one_test_is_not_seen_by_the_next():
    led = Ledger([])
    until_delegate._clusters(led, "GRPH-P1")
    assert "repo" not in led.cluster_calls[0]
    until_delegate.set_wave_repo(API)


def test_a_repository_set_by_the_previous_test_is_gone():
    led = Ledger([])
    until_delegate._clusters(led, "GRPH-P1")
    assert "repo" not in led.cluster_calls[0]
    until_delegate.set_wave_repo(API)
