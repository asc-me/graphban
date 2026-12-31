"""GRPH-3530 — the drain names a framing-ready ticket once, for a planner."""
from gbfleet import observe, until_delegate


def test_named_once():
    until_delegate._FRAMING_LOGGED.clear()
    heard = []
    with observe.listening(lambda ev, f: heard.append((ev, f))):
        for _ in range(3):
            until_delegate._name_framing_ready({"framing_ready": ["GRPH-9"]})
    got = [f for ev, f in heard if ev == "framing_ready_for_planner"]
    assert len(got) == 1 and "GRPH-9" in got[0]["detail"]
