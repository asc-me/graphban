"""GRPH-3657: `_lift` sends a task with no type to backlog, as `_clear_blocker` does."""
from gbfleet import deps
from gbfleet.client import ToolFailed
from gbfleet.supervisor import NEEDS_A_TYPE
from gbfleet.until_delegate import _hold, _lift


class _Server:
    def __init__(self, kind, refuse=None):
        self.item = {"id": "X-1", "status": "next", "blocker": "", "kind": kind}
        self.refuse = refuse
        self.calls = []

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "get_item_details":
            return dict(self.item)
        if self.refuse:
            raise ToolFailed("update_item", "refused", self.refuse)
        if kw.get("status") == "next" and not self.item["kind"]:
            raise ToolFailed("update_item", "invalid", f"item {NEEDS_A_TYPE}")
        if "blocker" in kw:
            self.item["blocker"] = kw["blocker"]
            self.item["status"] = kw.get("status") or (
                "blocked" if kw["blocker"] else self.item["status"])
        return {}


def _held(server):
    assert _hold(server, "X-1", dict(server.item), [{"id": "X-0"}], "main")
    server.item["status"] = "blocked"
    assert deps.is_hold(server.item["blocker"])


def test_task_with_no_type_is_lifted_to_backlog():
    s = _Server("")
    _held(s)
    assert _lift(s, "X-1") is True
    assert (s.item["status"], s.item["blocker"]) == ("backlog", "")


def test_task_with_a_type_is_lifted_to_next():
    s = _Server("fix")
    _held(s)
    assert _lift(s, "X-1") is True
    assert (s.item["status"], s.item["blocker"]) == ("next", "")


def test_other_refusal_leaves_the_hold_for_the_next_pass():
    s = _Server("fix")
    _held(s)
    s.refuse = "something else refused"
    assert _lift(s, "X-1") is False
    assert s.item["status"] == "blocked" and deps.is_hold(s.item["blocker"])
