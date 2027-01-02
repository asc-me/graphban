"""GRPH-3741: a PR link the server refuses is named, and a long wait is said once.

Sabotage: make `_record_pr` swallow the error again (drop the `_LINK_REFUSED` write) and
the log test fails; drop the `_LINK_NOTICED` guard and the once-only test fails.
"""
from pathlib import Path

from gbfleet import observe, propose as propose_mod, until_merge as um

URL = "https://github.com/o/r/pull/9"


class _Refusing:
    def post_observation(self, **payload):
        raise RuntimeError("404: no such item")


def _setup(monkeypatch):
    um._LINK_REFUSED.clear()
    um._LINK_WAIT_CYCLES.clear()
    um._LINK_NOTICED.clear()
    events = []
    monkeypatch.setattr(observe, "emit", lambda kind, **f: events.append((kind, f)))
    monkeypatch.setattr(propose_mod, "title_subject", lambda *_a: "subject")
    monkeypatch.setattr(propose_mod, "propose",
                        lambda *a, **k: propose_mod.Proposed(branch="gb/x", url=URL))
    monkeypatch.setattr(um, "_branch_head", lambda *_a, **_k: "abc", raising=False)
    return events


def _cycle(logged):
    rows = [{"id": "GRPH-9", "branch": "gb/x"}]
    return um._pr_opened(rows, Path("/tmp/none"), "origin/main", logged,
                         planner=_Refusing())


def test_the_log_names_the_ticket_the_pr_and_the_servers_reason(monkeypatch):
    events = _setup(monkeypatch)
    ready, waiting = _cycle(set())
    assert not ready and len(waiting) == 1
    details = " ".join(f.get("detail", "") for _k, f in events)
    assert "GRPH-9" in details and URL in details and "404: no such item" in details
    assert any(k == "review_waits_on_pr" and "no such item" in f["detail"] for k, f in events)


def test_a_wait_of_more_than_three_cycles_raises_one_notice(monkeypatch):
    events = _setup(monkeypatch)
    logged = set()
    for _ in range(7):
        _cycle(logged)
    notices = [f for k, f in events if k == "drain_notice"]
    assert len(notices) == 1
    assert "GRPH-9" in notices[0]["detail"] and URL in notices[0]["detail"]
