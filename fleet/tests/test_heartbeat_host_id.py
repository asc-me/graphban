"""The host id (GRPH-2596): saved once, read back on restart, replaced once when refused.

The server half is `backend/tests/test_drain_leases.py`. This is the machine half: the file
in the gbfleet state directory, and `DrainLeases.keep` treating only `accepted: false` as
a collision. A reply with no `accepted` is a server from before this field, and it lands.
"""
from __future__ import annotations

import os
import re
import secrets
import socket

from gbfleet import heartbeat, host_id, service

from tests.test_until_drain_record import P1, Board, Ledger, _go, _scope

_ID = re.compile(r"^[0-9a-f]{16,}$")


def test_a_restart_reads_the_same_id_and_a_wipe_draws_a_new_one(tmp_path):
    first = host_id.load_or_create(tmp_path)
    assert host_id.load_or_create(tmp_path) == first
    assert _ID.fullmatch(first)
    assert (tmp_path / "host-id").read_text(encoding="utf-8").strip() == first
    (tmp_path / "host-id").unlink()
    second = host_id.load_or_create(tmp_path)
    assert second != first and _ID.fullmatch(second)


def test_two_state_dirs_with_one_hostname_get_different_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "same-box")
    a = host_id.load_or_create(tmp_path / "a")
    b = host_id.load_or_create(tmp_path / "b")
    assert a != b
    assert "same-box" not in a and "same-box" not in b


def test_a_new_id_is_drawn_as_eight_bytes_and_a_corrupt_file_is_replaced(tmp_path, monkeypatch):
    seen: list[int] = []
    real = secrets.token_hex

    def wrapped(nbytes: int) -> str:
        seen.append(nbytes)
        return real(nbytes)

    monkeypatch.setattr(host_id.secrets, "token_hex", wrapped)
    (tmp_path / "host-id").write_text("not-an-id\n", encoding="utf-8")
    got = host_id.load_or_create(tmp_path)
    assert seen == [host_id.ID_BYTES]
    assert got != "not-an-id" and _ID.fullmatch(got)
    # Windows reports the file as 0o666 (CI: st_mode & 0o777 == 438). The owner-only
    # bit is what POSIX keeps; that platform has no such mode to assert.
    if os.name != "nt":
        mode = (tmp_path / "host-id").stat().st_mode & 0o777
        assert mode == 0o600


class _Posts:
    def __init__(self, replies):
        self.replies = list(replies)
        self.declared: list[dict] = []

    def post_drain_host(self, **kw):
        self.declared.append(dict(kw))
        if not self.replies:
            raise RuntimeError("no reply")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def post_cluster_lease(self, **kw):
        raise AssertionError(f"acquire asked the server: {kw}")


def _leases(server, tmp_path, *, clock=lambda: 0.0):
    return heartbeat.DrainLeases(server, drain="main", agent_id="GRPH-A1", host="box-a",
                                 tip=lambda branch: (True, None), clock=clock,
                                 state_dir=tmp_path)


def _refused(seconds=150):
    return {"accepted": False, "lease_seconds": seconds, "lost": [], "renewed": [],
            "released": [], "reason": "host id xx is already declared by a live host"}


def test_a_refused_id_is_replaced_once_and_the_new_one_is_declared(tmp_path):
    """Sabotage: skip the `accepted is False` branch in `keep` and this posts once, leaving
    the saved id in place — `len(declared) == 2` fails."""
    saved = "ab" * 8
    (tmp_path / "host-id").write_text(saved + "\n", encoding="utf-8")
    server = _Posts([_refused(90), {"accepted": True, "lease_seconds": 90, "lost": []}])
    leases = _leases(server, tmp_path)
    got = leases.keep([], {}, capacity=1, adapters=())
    assert got["accepted"] is True
    assert len(server.declared) == 2
    assert server.declared[0]["host_id"] == saved
    fresh = server.declared[1]["host_id"]
    assert fresh != saved and _ID.fullmatch(fresh)
    assert (tmp_path / "host-id").read_text(encoding="utf-8").strip() == fresh
    assert leases.id_blocked is False
    assert leases.lease_seconds == 90


def test_two_refusals_seat_nothing_until_the_next_declaration(tmp_path):
    server = _Posts([_refused(), _refused(), {"accepted": True, "lease_seconds": 150, "lost": []}])
    leases = _leases(server, tmp_path)
    got = leases.keep([], {}, capacity=1, adapters=())
    assert got["accepted"] is False and leases.id_blocked is True
    assert len(server.declared) == 2
    assert leases.acquire("GRPH-1", ["GRPH-1"]) is False
    # The clock has not moved and the interval is 50s: a poll does not declare a third time.
    assert leases.keep([], {}, capacity=1, adapters=()) is None
    assert len(server.declared) == 2
    leases.clock = lambda: 50.0
    again = leases.keep([], {}, capacity=1, adapters=())
    assert again["accepted"] is True and leases.id_blocked is False
    assert len(server.declared) == 3


def test_an_unread_declaration_is_not_a_collision(tmp_path):
    saved = "cd" * 8
    (tmp_path / "host-id").write_text(saved + "\n", encoding="utf-8")
    server = _Posts([RuntimeError("down")])
    leases = _leases(server, tmp_path)
    assert leases.keep([], {}, capacity=1, adapters=()) is None
    assert len(server.declared) == 1
    assert (tmp_path / "host-id").read_text(encoding="utf-8").strip() == saved
    assert leases.id_blocked is False


def test_a_reply_without_accepted_is_a_landed_declaration(tmp_path):
    saved = "ef" * 8
    (tmp_path / "host-id").write_text(saved + "\n", encoding="utf-8")
    server = _Posts([{"lease_seconds": 150, "lost": []}])
    leases = _leases(server, tmp_path)
    got = leases.keep([], {}, capacity=1, adapters=())
    assert got is not None and len(server.declared) == 1
    assert server.declared[0]["host_id"] == saved
    assert leases.id_blocked is False


def test_a_disk_error_saving_the_new_id_blocks_without_a_second_post(tmp_path, monkeypatch):
    saved = "12" * 8
    (tmp_path / "host-id").write_text(saved + "\n", encoding="utf-8")

    def boom(directory, host_id):
        raise OSError("disk full")

    monkeypatch.setattr(host_id, "save", boom)
    server = _Posts([_refused(), _refused()])
    leases = _leases(server, tmp_path)
    got = leases.keep([], {}, capacity=1, adapters=())
    assert got["accepted"] is False and leases.id_blocked is True
    assert len(server.declared) == 1
    assert (tmp_path / "host-id").read_text(encoding="utf-8").strip() == saved


def test_a_restart_sends_the_saved_proof_and_does_not_replace_the_id(tmp_path):
    """The new process has a new agent id. It posts the secret saved beside the id, the
    server accepts, and the id file is the one this machine already had.

    Sabotage: stop passing `host_proof` into `post_drain_host` and `declared[0]` has no
    proof — the server would refuse the id and this host would draw a new one."""
    saved = "ab" * 8
    proof = "cd" * 16
    fresh = "ef" * 16
    (tmp_path / "host-id").write_text(saved + "\n", encoding="utf-8")
    (tmp_path / "host-proof").write_text(proof + "\n", encoding="utf-8")
    server = _Posts([{"accepted": True, "lease_seconds": 90, "lost": [], "host_proof": fresh}])
    leases = _leases(server, tmp_path)
    got = leases.keep([], {}, capacity=1, adapters=())
    assert got["accepted"] is True
    assert len(server.declared) == 1
    assert server.declared[0]["host_id"] == saved
    assert server.declared[0]["host_proof"] == proof
    assert (tmp_path / "host-id").read_text(encoding="utf-8").strip() == saved
    assert (tmp_path / "host-proof").read_text(encoding="utf-8").strip() == fresh
    assert leases.id_blocked is False


def test_a_refused_id_does_not_send_its_proof_with_the_replacement(tmp_path):
    saved = "ab" * 8
    proof = "cd" * 16
    (tmp_path / "host-id").write_text(saved + "\n", encoding="utf-8")
    (tmp_path / "host-proof").write_text(proof + "\n", encoding="utf-8")
    server = _Posts([_refused(90), {"accepted": True, "lease_seconds": 90, "lost": [],
                                    "host_proof": "12" * 16}])
    leases = _leases(server, tmp_path)
    got = leases.keep([], {}, capacity=1, adapters=())
    assert got["accepted"] is True
    assert server.declared[0]["host_proof"] == proof
    assert not server.declared[1].get("host_proof")
    assert server.declared[1]["host_id"] != saved
    assert (tmp_path / "host-proof").read_text(encoding="utf-8").strip() == "12" * 16


def test_until_declares_the_id_saved_in_the_state_directory(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """Caller sabotage: build `DrainLeases` without `state_dir` and the posted id is a new
    one, not the id written here — `host_id == known` fails."""
    state_dir = tmp_path / "gbfleet-state"
    state_dir.mkdir()
    known = "99" * 8
    (state_dir / "host-id").write_text(known + "\n", encoding="utf-8")
    monkeypatch.setattr(service, "CONFIG_DIR", state_dir)
    board = Board(Ledger([_scope(P1)]), {"GRPH-1": {"prd_id": P1}})
    _go(git_repo, tmp_path, scripts, state, board)
    assert board.host_posts, "the host never declared itself"
    assert board.host_posts[0]["host_id"] == known
