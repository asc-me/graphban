"""GRPH-2843 — re-review of the hunks a conflicted rebase changed (P143).

**Accept:** after a conflicted rebase of a signed-off item, the item returns to review with
only the changed hunks marked for recheck.

The drain computes the hunks (fleet/tests/test_recheck_hunks.py) and writes them as a
`recheck` evidence entry: the new head commit and a list of `{path, start_line, end_line}`.
This file is the server's half of that contract:

* the entry is stored with its structure, and a malformed one is a note, not a recheck;
* the reviewer's brief (`claim_review` and `get_item_details`) carries the same list, and
  says "recheck only" ONLY when a sign-off on this item attests the pre-rebase head;
* a sign-off on the rebased head says what it covered — the hunks it named, or the whole
  head when it did not name them — and is never refused for the list.

Nothing here changes what `sign_off` requires.

Sabotage: make `recheck_brief` trust the entry and drop `_signed_off_at` -> the
never-signed test fails; drop the predicate append in `sign_off` -> both sign-off tests
fail; make `open_recheck` ignore a later sign-off -> the answered test fails; let
`_normalize_hunks` accept a hunk with no line numbers -> the malformed test fails; return
`recheck: None` from `tool_claim_review`, or pass `recheck=None` to the brief's text ->
the returns-to-review test fails; drop the `status != "review"` check from `recheck_brief`
-> the builder's-brief test fails.
"""
import pytest

from app.services import fleet as fleet_svc
from app.services import items as items_svc


def _rpc(client, key, tool, args=None):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args or {}}},
        headers={"X-API-Key": key},
    ).json()["result"]


def _ok(client, key, tool, args=None):
    res = _rpc(client, key, tool, args)
    assert not res.get("isError"), res
    return res["structuredContent"]


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Recheck"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "recheck", "project_id": proj},
                       headers=auth).json()["plaintext"]


BASE = "7ea90ebebe2b88d263dcae8ca77f84b69cb00300"
SIGNED = "aaf6132e1d4c77b2c9a1e5f0b3d8a7c6e5f4d3c2"     # the head a reviewer signed off
RESOLVED = "c0ffee32e1d4c77b2c9a1e5f0b3d8a7c6e5f4d3c"   # the head after the conflict was resolved
BRANCH = "gb/p143-2"
PR = "https://github.com/o/r/pull/41"
HUNKS = [{"path": "fleet/src/gbfleet/until_review.py", "start_line": 40, "end_line": 52},
         {"path": "backend/app/services/fleet.py", "start_line": 7, "end_line": 7}]
LABELS = ["fleet/src/gbfleet/until_review.py:40-52", "backend/app/services/fleet.py:7-7"]


def _recheck(commit=RESOLVED, was=SIGNED, hunks=None) -> dict:
    """What `gbfleet` writes once the child's resolution is in review."""
    return {"kind": "recheck", "commit": commit, "from_commit": was,
            "hunks": HUNKS if hunks is None else hunks,
            "detail": f"gbfleet: recheck after a conflicted rebase: went from {was[:12]} to "
                      f"{commit}.\n\nResolution diff, limited to those hunks:\n"
                      "--- a/x\n+++ b/x\n@@ -40 +40 @@\n-old\n+new"}


def _agents(client, key):
    worker = _ok(client, key, "register_agent",
                 {"branch": BRANCH, "label": "w", "capabilities": {"instance": "w"}})
    reviewer = _ok(client, key, "register_agent",
                   {"branch": BRANCH, "label": "r", "role_hint": "reviewer",
                    "capabilities": {"instance": "r"}})
    return worker["agent_id"], reviewer["agent_id"]


def _in_review(client, key, worker):
    """One item its builder moved to review, with its base and its PR on the record."""
    _ok(client, key, "create_item", {"title": "a slice", "status": "next", "effort": 1})
    item = _ok(client, key, "claim_next", {"agent_id": worker})["item"]["id"]
    _ok(client, key, "update_item", {
        "id": item, "agent_id": worker,
        "evidence": [{"kind": "note", "detail": f"gbfleet: branch cut from {BASE} (`{BRANCH}`)"},
                     {"kind": "url", "detail": f"draft PR opened by gbfleet for {BRANCH}",
                      "url": PR}]})
    _ok(client, key, "update_item", {"id": item, "status": "review", "agent_id": worker})
    return item


def _back_in_review_after_a_conflict(client, key, *, signed=True):
    """The walk: signed off at SIGNED, its PR conflicts, the Merger bounces it, the builder
    resolves, and it is in review again with the drain's `recheck` entry for RESOLVED."""
    worker, reviewer = _agents(client, key)
    item = _in_review(client, key, worker)
    if signed:
        _ok(client, key, "sign_off", {"id": item, "agent_id": reviewer, "commit": SIGNED})
        assert _ok(client, key, "get_item_details", {"id": item})["status"] == "done"
        # The sign-off no longer attests the new head: the Merger sends it back.
        _ok(client, key, "bounce", {"id": item, "agent_id": reviewer,
                                    "reason": "conflicts with the base in shared.py",
                                    "failure_class": "delivery"})
        again = _ok(client, key, "claim_next", {"agent_id": worker})
        assert again["claimed"] and again["item"]["id"] == item
        _ok(client, key, "update_item", {"id": item, "status": "review", "agent_id": worker})
    _ok(client, key, "update_item", {"id": item, "evidence": [_recheck()]})
    return item, reviewer


def _attestation(details: dict, commit: str) -> dict:
    return next(e for e in reversed(details["evidence"])
                if e.get("kind") == "attestation" and e.get("adapter") == "fleet.sign_off"
                and e.get("commit") == commit)


def _scope(details: dict, commit: str) -> str:
    return next(q["detail"] for q in _attestation(details, commit)["predicates"]
                if q["name"] == fleet_svc.RECHECK_PREDICATE)


# ---- the entry --------------------------------------------------------------------------------

def test_a_recheck_entry_keeps_the_head_and_the_hunk_list():
    (row,) = items_svc.normalize_evidence([_recheck()])

    assert row["kind"] == "recheck"
    assert row["commit"] == RESOLVED and row["from_commit"] == SIGNED
    assert row["hunks"] == HUNKS
    assert "Resolution diff" in row["detail"]


def test_an_empty_hunk_list_is_an_answer_and_a_missing_one_is_not():
    """`[]` says the head is exactly what git replays. No list at all says nothing."""
    (empty,) = items_svc.normalize_evidence([_recheck(hunks=[])])
    assert empty["kind"] == "recheck" and empty["hunks"] == []

    (missing,) = items_svc.normalize_evidence(
        [{"kind": "recheck", "commit": RESOLVED, "detail": "trust me"}])
    assert missing["kind"] == "note" and "hunks" not in missing


@pytest.mark.parametrize("bad", [
    [{"path": "a.py"}],                                        # no line numbers
    [{"path": "a.py", "start_line": 9, "end_line": 3}],        # backwards
    [{"path": "", "start_line": 1, "end_line": 2}],            # no file
    [{"path": "a.py", "start_line": "1", "end_line": "2"}],    # not numbers
    ["a.py:1-2"],                                              # prose
])
def test_a_malformed_recheck_is_a_note_and_never_a_recheck(bad):
    (row,) = items_svc.normalize_evidence(
        [{"kind": "recheck", "commit": RESOLVED, "hunks": bad}])

    assert row["kind"] == "note"
    assert row["detail"].startswith("incomplete recheck receipt")
    assert items_svc.open_recheck([row]) is None


def test_a_recheck_with_no_commit_is_a_note():
    (row,) = items_svc.normalize_evidence([{"kind": "recheck", "hunks": HUNKS}])

    assert row["kind"] == "note"


# ---- the reviewer's brief ---------------------------------------------------------------------

def test_a_signed_off_item_returns_to_review_with_only_the_changed_hunks_marked(client, key):
    """After a conflicted rebase of a signed-off item, the item returns to review with only
    the changed hunks marked for recheck."""
    item, reviewer = _back_in_review_after_a_conflict(client, key)

    got = _ok(client, key, "claim_review", {"agent_id": reviewer})

    assert got["claimed"] and got["item"]["id"] == item
    assert got["item"]["status"] == "review"
    recheck = got["recheck"]
    assert recheck["recheck_only"] is True
    assert recheck["commit"] == RESOLVED and recheck["from_commit"] == SIGNED
    # The same list the entry carries, and nothing else.
    assert recheck["hunks"] == HUNKS
    for label in LABELS:
        assert label in recheck["text"]
    assert f"read against {RESOLVED[:12]}" in recheck["text"]
    assert "Resolution diff" in recheck["detail"]

    # `get_item_details` gives the same brief, in its fields and in its text.
    brief = _ok(client, key, "get_item_details", {"id": item})["brief"]
    assert brief["recheck"]["hunks"] == HUNKS
    assert "Recheck, not a full review" in brief["text"] and LABELS[0] in brief["text"]
    assert "Resolution diff" in brief["text"]


def test_an_item_that_was_never_signed_off_is_a_full_review(client, key):
    """The entry cannot grant a narrow review. With no sign-off on the pre-rebase head the
    hunks are where to look first, and the brief says the whole head is unreviewed."""
    item, reviewer = _back_in_review_after_a_conflict(client, key, signed=False)

    recheck = _ok(client, key, "claim_review", {"agent_id": reviewer})["recheck"]

    assert recheck["recheck_only"] is False
    assert recheck["hunks"] == HUNKS
    assert recheck["text"].startswith("Full review")
    assert "Recheck, not a full review" not in recheck["text"]


def test_an_item_with_no_recheck_entry_has_no_recheck_in_its_brief(client, key):
    worker, reviewer = _agents(client, key)
    item = _in_review(client, key, worker)

    got = _ok(client, key, "claim_review", {"agent_id": reviewer})

    assert got["claimed"] and got["recheck"] is None
    assert _ok(client, key, "get_item_details", {"id": item})["brief"]["recheck"] is None


def test_the_recheck_is_a_reviewers_brief_and_not_a_builders(client, key):
    """A reviewer bounces the resolution. The builder who takes it next reads a brief with
    no "recheck only these hunks" in it: that sentence is for a review."""
    item, reviewer = _back_in_review_after_a_conflict(client, key)
    _ok(client, key, "bounce", {"id": item, "agent_id": reviewer,
                                "reason": "the resolution dropped the merged side"})

    details = _ok(client, key, "get_item_details", {"id": item})

    assert details["status"] == "next"
    assert details["brief"]["recheck"] is None
    assert "Recheck, not a full review" not in details["brief"]["text"]


def test_the_newest_entry_is_the_one_the_brief_carries(client, key):
    """The branch moved again before review: the next rebase wrote an entry for its own head."""
    item, reviewer = _back_in_review_after_a_conflict(client, key)
    later = "d00d" + RESOLVED[4:]
    moved = [{"path": "backend/app/services/fleet.py", "start_line": 11, "end_line": 11}]
    _ok(client, key, "update_item", {"id": item, "evidence": [_recheck(later, hunks=moved)]})

    recheck = _ok(client, key, "claim_review", {"agent_id": reviewer})["recheck"]

    assert recheck["commit"] == later and recheck["hunks"] == moved


# ---- the sign-off on the rebased head ---------------------------------------------------------

def test_a_sign_off_that_names_the_hunks_is_recorded_as_a_recheck_of_them(client, key):
    item, reviewer = _back_in_review_after_a_conflict(client, key)

    done = _ok(client, key, "sign_off", {
        "id": item, "agent_id": reviewer, "commit": RESOLVED,
        "evidence": [{"kind": "note",
                      "detail": "rechecked " + " and ".join(LABELS) + ": both sides kept"}]})

    assert done["status"] == "done"
    scope = _scope(_ok(client, key, "get_item_details", {"id": item}), RESOLVED)
    assert scope.startswith("recheck of 2 hunk(s)")
    for label in LABELS:
        assert label in scope
    assert SIGNED[:12] in scope


def test_a_sign_off_that_ignores_the_list_is_a_full_review_and_is_not_refused(client, key):
    """The review never stalls: the gate is the same, and the receipt says what was covered."""
    item, reviewer = _back_in_review_after_a_conflict(client, key)

    done = _ok(client, key, "sign_off", {
        "id": item, "agent_id": reviewer, "commit": RESOLVED,
        "evidence": [{"kind": "note", "detail": f"read {LABELS[0]} and the rest of the diff"}]})

    assert done["status"] == "done"
    scope = _scope(_ok(client, key, "get_item_details", {"id": item}), RESOLVED)
    assert scope.startswith(f"full review of {RESOLVED[:12]}")
    assert "1 of 2" in scope and LABELS[1] in scope and LABELS[0] not in scope


def test_naming_a_longer_range_is_not_naming_the_hunk(client, key):
    """`fleet.py:7-70` is not `fleet.py:7-7`: the name is matched whole."""
    item, reviewer = _back_in_review_after_a_conflict(client, key)

    _ok(client, key, "sign_off", {
        "id": item, "agent_id": reviewer, "commit": RESOLVED,
        "evidence": [{"kind": "note", "detail": f"rechecked {LABELS[0]} and {LABELS[1]}0"}]})

    scope = _scope(_ok(client, key, "get_item_details", {"id": item}), RESOLVED)
    assert scope.startswith("full review") and "1 of 2" in scope


def test_a_sign_off_at_another_head_is_a_full_review_of_that_head(client, key):
    """The ranges are read against the entry's commit. A different head has no list yet."""
    item, reviewer = _back_in_review_after_a_conflict(client, key)
    other = "beef" + RESOLVED[4:]

    _ok(client, key, "sign_off", {
        "id": item, "agent_id": reviewer, "commit": other,
        "evidence": [{"kind": "note", "detail": "rechecked " + " ".join(LABELS)}]})

    scope = _scope(_ok(client, key, "get_item_details", {"id": item}), other)
    assert scope.startswith(f"full review of {other[:12]}") and RESOLVED[:12] in scope


def test_naming_the_hunks_of_a_head_nobody_signed_off_is_still_a_full_review(client, key):
    """A builder can write a `recheck` entry. It cannot make the rest of the item reviewed:
    with no sign-off on the pre-rebase head, naming every hunk is not a recheck."""
    item, reviewer = _back_in_review_after_a_conflict(client, key, signed=False)

    _ok(client, key, "sign_off", {
        "id": item, "agent_id": reviewer, "commit": RESOLVED,
        "evidence": [{"kind": "note", "detail": "rechecked " + " and ".join(LABELS)}]})

    scope = _scope(_ok(client, key, "get_item_details", {"id": item}), RESOLVED)
    assert scope.startswith(f"full review of {RESOLVED[:12]}")
    assert "no sign-off attests" in scope


def test_a_sign_off_answers_the_recheck(client, key):
    """Once a verdict is stored after the entry, the entry is spent: a later return to
    review is not narrowed by a list that was written for an earlier head."""
    item, reviewer = _back_in_review_after_a_conflict(client, key)
    _ok(client, key, "sign_off", {"id": item, "agent_id": reviewer, "commit": RESOLVED})

    details = _ok(client, key, "get_item_details", {"id": item})

    assert items_svc.open_recheck(details["evidence"]) is None
    assert details["brief"]["recheck"] is None


def test_an_item_with_no_recheck_signs_off_with_no_recheck_predicate(client, key):
    worker, reviewer = _agents(client, key)
    item = _in_review(client, key, worker)

    _ok(client, key, "sign_off", {"id": item, "agent_id": reviewer, "commit": SIGNED})

    names = [q["name"] for q in _attestation(
        _ok(client, key, "get_item_details", {"id": item}), SIGNED)["predicates"]]
    assert fleet_svc.RECHECK_PREDICATE not in names
