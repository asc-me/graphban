"""GRPH-2430. A refused delegation is re-read every pass, not judged on the cached item.

Seen on drain `GBC-L1`: the planner edited a bounced item's first line so it no longer
tripped the reach check, and the drain kept logging `bound_seat_refused` quoting the old
line while `get_item_details` already showed the new text and no reach signals. The item
had been marked delegated on the first refusal and was never offered again in that run.

Sabotage: in `_delegate_next`, skip every `delegated` item without re-reading it (drop the
`recheck` branch). `test_an_item_whose_text_drops_the_reach_signal_is_delegated_next_pass`
fails: the second pass delegates nothing.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet.until import _delegate_next

OLD = "Rotate the production credential on the hosted platform."
NEW = "Re-read the item before each delegation attempt."


def _reach_refusal(item: str, line: str) -> str:
    return (f"{item} is declared `reach=repo`, and reads like work on a deployed system:\n"
            f"  · {line}   [platform-command]\n"
            "If this work really is confined to the worktree, pass `acknowledge_reach=true`")



class _Planner:
    """Refuses any delegation whose CURRENT description still carries the old line."""

    def __init__(self, details: dict[str, dict]):
        self.details = details
        self.delegate_calls: list[str] = []
        self.reads: list[str] = []
        self.notes: list[tuple[str, str]] = []

    def call(self, tool, **kw):
        from gbfleet.client import ToolFailed

        if tool == "collision_clusters":
            return {"clusters": [{"items": [i]} for i in self.details]}
        if tool == "get_item_details":
            self.reads.append(kw["id"])
            return dict(self.details[kw["id"]])
        if tool == "related_work":
            return {"results": []}
        if tool == "delegate":
            item = kw["id"]
            self.delegate_calls.append(item)
            desc = str(self.details[item].get("description") or "")
            if OLD in desc and not self.details[item].get("reach_ack"):
                raise ToolFailed("delegate", "refused", _reach_refusal(item, desc.splitlines()[0]))
            return {"enrolment_code": f"WORKER-{item}", "bound_only": True}
        if tool == "update_item":
            for row in kw.get("evidence") or []:
                self.notes.append((kw["id"], row["detail"]))
                self.details[kw["id"]].setdefault("evidence", []).append(dict(row))
            return {"id": kw["id"]}
        raise AssertionError(tool)


def _item(item_id: str, description: str, signals: list[str]) -> dict:
    return {
        "id": item_id, "status": "next", "blocker": "", "title": f"{item_id} title",
        "description": description,
        "brief": {"lane": {"value": "backend"}, "tier": {"value": "cheap"}, "blocked_by": [],
                  "reach": {"value": "repo", "signals": signals}},
    }


def _pass(planner, delegated, refused_text, tmp_path: Path):
    flags: dict = {}
    seed, code, _want = _delegate_next(
        planner, "GRPH-A1", "w", delegated, None, repo=tmp_path, base="",
        bound_out=flags, refused_text=refused_text,
    )
    return seed, code, flags


def test_an_item_whose_text_drops_the_reach_signal_is_delegated_next_pass(tmp_path: Path):
    """Refused on the old text; the planner edits it; the next pass delegates it.

    Sabotage: reuse the cached item (skip a delegated item without re-reading it). The
    second pass returns no seed and makes no second delegate call.
    """
    planner = _Planner({"GBC-398": _item("GBC-398", OLD, ["platform-command"])})
    delegated: set[str] = set()
    refused_text: dict[str, str] = {}

    seed, _code, flags = _pass(planner, delegated, refused_text, tmp_path)
    assert seed is None
    assert [i for i, _ in flags["refused"]] == ["GBC-398"]
    assert OLD in flags["refused"][0][1]
    assert "GBC-398" in delegated, "a refused item is not offered again on unchanged text"

    planner.details["GBC-398"] = _item("GBC-398", NEW, [])
    seed, code, flags = _pass(planner, delegated, refused_text, tmp_path)
    assert seed == "GBC-398" and code == "WORKER-GBC-398"
    assert planner.delegate_calls == ["GBC-398", "GBC-398"]
    assert "refused" not in flags
    assert "GBC-398" not in refused_text


def test_unchanged_text_is_not_sent_to_the_server_again(tmp_path: Path):
    """No edit, no second delegate call: re-reading does not turn into spinning."""
    planner = _Planner({"GBC-398": _item("GBC-398", OLD, ["platform-command"])})
    delegated: set[str] = set()
    refused_text: dict[str, str] = {}
    for _ in range(3):
        seed, _code, _flags = _pass(planner, delegated, refused_text, tmp_path)
        assert seed is None
    assert planner.delegate_calls == ["GBC-398"]
    assert planner.reads.count("GBC-398") == 3, "re-read every pass"


def test_a_refusal_on_still_tripping_text_quotes_the_current_text(tmp_path: Path):
    """Edited, but the new first line still trips the check: the refusal handed back
    quotes the new line, not the one that was cached."""
    planner = _Planner({"GBC-398": _item("GBC-398", OLD, ["platform-command"])})
    delegated: set[str] = set()
    refused_text: dict[str, str] = {}
    _pass(planner, delegated, refused_text, tmp_path)

    edited = f"{OLD} (now in staging)"
    planner.details["GBC-398"] = _item("GBC-398", edited, ["platform-command"])
    seed, _code, flags = _pass(planner, delegated, refused_text, tmp_path)
    assert seed is None
    assert edited in flags["refused"][0][1]


def test_a_refusal_does_not_stall_the_line_and_is_recorded_on_the_item(tmp_path: Path):
    """The refused item's cluster is passed over and the next cluster is delegated in the
    same pass; the refusal is written on the item once, not every pass."""
    planner = _Planner({
        "GBC-398": _item("GBC-398", OLD, ["platform-command"]),
        "GBC-399": _item("GBC-399", NEW, []),
    })
    delegated: set[str] = set()
    refused_text: dict[str, str] = {}
    seed, _code, flags = _pass(planner, delegated, refused_text, tmp_path)
    assert seed == "GBC-399"
    assert [i for i, _ in flags["refused"]] == ["GBC-398"]
    assert [i for i, _ in planner.notes] == ["GBC-398"]
    assert "acknowledge-reach" in planner.notes[0][1]

    # Unchanged text on later passes: no second note. A fresh process (empty
    # `refused_text`) that is refused the same way finds the note and does not repeat it.
    _pass(planner, delegated, refused_text, tmp_path)
    _pass(planner, {"GBC-399"}, {}, tmp_path)
    assert len(planner.notes) == 1, planner.notes


def test_the_drains_own_note_is_not_read_as_an_edit(tmp_path: Path):
    """The note the drain writes changes the item's evidence. That is not the edit that
    clears a refusal, so the item is not offered again because of it."""
    planner = _Planner({"GBC-398": _item("GBC-398", OLD, ["platform-command"])})
    delegated: set[str] = set()
    refused_text: dict[str, str] = {}
    _pass(planner, delegated, refused_text, tmp_path)
    assert planner.details["GBC-398"].get("evidence"), "note written"
    _pass(planner, delegated, refused_text, tmp_path)
    assert planner.delegate_calls == ["GBC-398"]


def test_an_acknowledged_item_is_delegated_next_pass_without_a_text_edit(tmp_path: Path):
    """GRPH-3484. `ack_reach` recorded after a refusal is seen by the same run.

    Sabotage: drop `reach_ack` from `_refusal_print`; the second pass delegates nothing.
    """
    planner = _Planner({"GBC-398": _item("GBC-398", OLD, ["platform-command"])})
    delegated: set[str] = set()
    refused_text: dict[str, str] = {}
    seed, _c, _f = _pass(planner, delegated, refused_text, tmp_path)
    assert seed is None
    planner.details["GBC-398"]["reach_ack"] = {"by": "GRPH-P1", "reason": "repo work"}
    seed, code, _f = _pass(planner, delegated, refused_text, tmp_path)
    assert seed == "GBC-398" and code == "WORKER-GBC-398"
