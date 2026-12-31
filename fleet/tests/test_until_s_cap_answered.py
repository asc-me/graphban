"""GRPH-3549: a running drain offers an item again once its S attempt cap wait is answered."""

from __future__ import annotations

from pathlib import Path

from gbfleet.client import ToolFailed
from gbfleet.until_delegate import _delegate_next
from tests.test_until import _clients


def test_an_answered_s_cap_wait_brings_the_item_back(tmp_path: Path):
    """Sabotage: drop the `refused_text[candidate] = ...` write in the `s_attempt_cap=`
    branch of `_delegate_next`. The last pass seeds nothing and this fails.
    """
    details = {"GRPH-7": {"status": "next"}, "GRPH-99": {"status": "blocked"}}
    planner, _ = _clients(tmp_path / "ws", clusters=1, cluster_items=[["GRPH-7"]],
                          item_details=details)
    real, asked = planner.call, []

    def call(tool, **args):
        if tool == "delegate":
            asked.append(args["id"])
            if details["GRPH-99"]["status"] != "done":
                raise ToolFailed("delegate", "conflict", "GRPH-7 has reached the S attempt cap of 2 "
                                 "(s_attempt_cap=2; wait=GRPH-99)")
        return real(tool, **args)

    planner.call = call
    delegated: set[str] = set()
    refused_text: dict[str, str] = {}

    def one_pass() -> tuple[str | None, dict]:
        flags: dict = {}
        seed, _code, _want = _delegate_next(planner, "A-1", "w", delegated, None,
                                            refused_text=refused_text, bound_out=flags)
        return seed, flags

    seed, flags = one_pass()
    assert seed is None and asked == ["GRPH-7"]
    assert flags["pin_waits"] == ["GRPH-7: S attempt cap"]
    assert not flags.get("refused")

    # The wait is open: not asked again, whether the server holds the item `blocked`, it was
    # moved back to `next` by hand, or its text was edited.
    for status, text in (("blocked", ""), ("next", ""), ("next", "edited")):
        details["GRPH-7"] = {"status": status, "description": text}
        seed, flags = one_pass()
        assert seed is None and asked == ["GRPH-7"]
        assert not flags.get("refused")

    details["GRPH-99"] = {"status": "done"}
    details["GRPH-7"] = {"status": "next"}
    seed, _flags = one_pass()
    assert seed == "GRPH-7" and asked == ["GRPH-7", "GRPH-7"]
    assert "GRPH-7" not in refused_text
