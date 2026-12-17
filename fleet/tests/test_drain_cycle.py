"""The host records the cycle it just finished (GRPH-2627).

`note_finished_cycle` is what `until._count` calls. A non-bool stall is not posted:
that would be a clean cycle nobody observed. A post that does not land returns None
and does not kill the drain.
"""
from __future__ import annotations

from gbfleet.drain_cycle import note_finished_cycle


class _Client:
    def __init__(self, *, info=None, fail=False):
        self.info = {"version": "2026.12.49"} if info is None else info
        self.fail = fail
        self.posts: list[dict] = []

    def server_info(self):
        if not isinstance(self.info, dict) and self.info == "boom":
            raise RuntimeError("initialize failed")
        return self.info

    def post_drain_cycle(self, **kwargs):
        if self.fail:
            raise RuntimeError("drain-cycle down")
        self.posts.append(kwargs)
        return {"id": "cyc_1", **kwargs}


def test_a_clean_cycle_posts_stalled_false_and_the_channel(monkeypatch):
    monkeypatch.setenv("GRAPHBAN_RELEASE_CHANNEL", "Beta")
    client = _Client()
    got = note_finished_cycle(client, drain="main", stalled=False, agent_id="GRPH-A1")
    assert got is not None and got["stalled"] is False
    [post] = client.posts
    assert post["stalled"] is False
    assert post["channel"] == "beta"
    assert post["drain"] == "main"
    assert post["box_version"] == "2026.12.49"
    assert post["agent_id"] == "GRPH-A1"
    assert "fleet_version" in post


def test_an_unset_or_unknown_channel_is_stored_empty_which_is_not_beta(monkeypatch):
    monkeypatch.delenv("GRAPHBAN_RELEASE_CHANNEL", raising=False)
    client = _Client()
    note_finished_cycle(client, drain="main", stalled=True, agent_id="GRPH-A1")
    assert client.posts[0]["channel"] == ""
    assert client.posts[0]["stalled"] is True
    monkeypatch.setenv("GRAPHBAN_RELEASE_CHANNEL", "canary")
    note_finished_cycle(client, drain="main", stalled=False, agent_id="GRPH-A1")
    assert client.posts[1]["channel"] == ""
    monkeypatch.setenv("GRAPHBAN_RELEASE_CHANNEL", "stable")
    note_finished_cycle(client, drain="main", stalled=False, agent_id="GRPH-A1")
    assert client.posts[2]["channel"] == "stable"


def test_a_stall_that_is_not_a_bool_is_not_recorded():
    client = _Client()
    assert note_finished_cycle(client, drain="main", stalled=None, agent_id="GRPH-A1") is None
    assert note_finished_cycle(client, drain="  ", stalled=False, agent_id="GRPH-A1") is None
    assert client.posts == []


def test_a_post_that_does_not_land_returns_none(monkeypatch):
    monkeypatch.setenv("GRAPHBAN_RELEASE_CHANNEL", "beta")
    assert note_finished_cycle(_Client(fail=True), drain="main", stalled=False,
                               agent_id="GRPH-A1") is None


def test_an_unread_box_version_is_empty_and_the_cycle_still_lands(monkeypatch):
    monkeypatch.setenv("GRAPHBAN_RELEASE_CHANNEL", "beta")
    client = _Client(info="boom")
    got = note_finished_cycle(client, drain="main", stalled=False, agent_id="GRPH-A1")
    assert got is not None
    assert client.posts[0]["box_version"] == ""
    assert client.posts[0]["stalled"] is False
