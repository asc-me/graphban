"""PRD-151 Output layout, part 3 (GRPH-3092): a long list of live entries.

`gban seats`, `gban agents` and `gban keys` list the 20 most recently active live entries by
default and state how many are hidden and how to show them.
"""
from __future__ import annotations

import json
import shlex

import pytest

from gban import cli as cli_mod, config, output
from gban.cli import _parser, main


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV, "GBFLEET_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    config.save_settings(url="http://gb.invalid", project="core")
    config.save_session("refresh-token", user="alex@example.com")
    return tmp_path


def _stamp(i: int) -> str:
    return f"2026-12-{1 + i // 24:02d}T{i % 24:02d}:00:00+00:00"


def _agents(live: int, offline: int) -> list[dict]:
    rows = [{"id": f"a{i}", "key": f"LIVE-{i}", "active_role": "worker", "state": "idle",
             "last_seen_at": _stamp(i)} for i in range(live)]
    rows += [{"id": f"o{i}", "key": f"OFF-{i}", "active_role": "worker", "state": "offline",
              "last_seen_at": _stamp(500 + i)} for i in range(offline)]
    return rows


class Server:
    def __init__(self, fleet, collapsed=()):
        self.fleet, self.collapsed, self.calls = fleet, list(collapsed), []

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        if path.startswith("/api/fleet/agents/collapsed"):
            q = dict(p.split("=") for p in path.split("?")[1].split("&"))
            off, lim = int(q["offset"]), int(q["limit"])
            return {"total": len(self.collapsed), "agents": self.collapsed[off:off + lim]}
        return self.fleet


def _run(monkeypatch, capsys, argv, fleet, collapsed=()):
    server = Server(fleet, collapsed)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": server)
    code = main(argv)
    return code, capsys.readouterr().out, server


def _next_commands(out: str) -> list[str]:
    lines = out.split("\nNext:\n", 1)[1].splitlines() if "\nNext:\n" in out else []
    return [l.split("  #", 1)[0].strip() for l in lines if l.strip()]


def test_agents_lists_the_20_most_recently_seen_live_ones(home, monkeypatch, capsys):
    """Sabotage: drop the limit, or sort oldest first, and this fails."""
    fleet = {"agents": _agents(30, 5), "collapsed": {"count": 100}}
    code, out, server = _run(monkeypatch, capsys, ["agents"], fleet)
    assert code == 0
    listed = [i for i in range(30) if f"LIVE-{i} " in out]
    assert listed == list(range(10, 30)), "the 20 most recently seen"
    assert "OFF-" not in out, "offline agents are not live"
    assert len(server.calls) == 1, "the default is still one read"
    first = out.splitlines()[0]
    assert first.startswith("core: 30 live agents, 20 shown")
    # 10 older live + 5 offline in the payload + 100 the server folded away.
    assert "list the 115 hidden" in out
    assert _next_commands(out) == ["gban agents --all"]


def test_the_refusal_stays_on_the_agents_row(home, monkeypatch, capsys):
    fleet = {"agents": [{"id": "a1", "key": "SA-A4", "active_role": "worker", "state": "idle",
                         "last_refusal": {"tool": "mint_enrolment", "count": 3,
                                          "reason": "needs planner"}}]}
    _, out, _ = _run(monkeypatch, capsys, ["agents"], fleet)
    assert "last refused mint_enrolment x3: needs planner" in out
    assert "Next:" not in out, "nothing hidden, so no flag to offer"


def test_agents_all_reads_back_what_the_server_folded(home, monkeypatch, capsys):
    folded = [{"id": f"f{i}", "key": f"GONE-{i}", "state": "offline"} for i in range(650)]
    fleet = {"agents": _agents(30, 5), "collapsed": {"count": 650}}
    _, out, server = _run(monkeypatch, capsys, ["agents", "--all"], fleet, folded)
    assert "LIVE-0 " in out and "OFF-4 " in out and "GONE-649 " in out
    assert "Next:" not in out
    assert sum(1 for _, p in server.calls if "collapsed" in p) == 2, "500 a page"
    assert out.index("LIVE-0 ") < out.index("OFF-0 "), "live first"


def test_seats_lists_unused_ones_and_counts_the_rest(home, monkeypatch, capsys):
    seats = [{"id": f"s{i}", "role": "worker", "wave": f"w{i}", "state": "unused",
              "expires_at": _stamp(i)} for i in range(25)]
    seats += [{"id": f"x{i}", "role": "worker", "wave": f"old{i}", "state": "expired",
               "expires_at": _stamp(i)} for i in range(2000)]
    fleet = {"seats": seats, "seats_collapsed": {"count": 373}}
    _, out, _ = _run(monkeypatch, capsys, ["seats"], fleet)
    assert len(out.splitlines()) < 35, "2,000 expired seats do not reach the terminal"
    assert "old0 " not in out
    assert sum(1 for l in out.splitlines() if l.strip().startswith("w")) == 20
    assert "w24 " in out and "w4 " not in out
    assert out.splitlines()[0] == "core: 25 unused seats, 20 shown."
    assert "list the 2005 hidden" in out
    assert "consumed or revoked, kept as records: 373" in out
    assert _next_commands(out) == ["gban seats --all"]


def _keys(n: int) -> list[dict]:
    """`n` live keys as the server lists them: newest made first, none used yet."""
    return [{"id": f"k{i}", "name": f"key-{i}", "prefix": f"gb_sk_{i:04d}", "revoked": False,
             "expires_at": None, "created_at": _stamp(n - i), "last_used": None}
            for i in range(n)]


def _key_rows(out: str) -> list[str]:
    return [l.split()[1] for l in out.splitlines() if l.strip().startswith("gb_sk_")]


def test_keys_lists_live_credentials_and_counts_revoked_and_expired(home, monkeypatch, capsys):
    creds = _keys(22)
    creds += [{"id": "r", "name": "gone", "prefix": "gb_sk_rev", "revoked": True,
               "last_used": _stamp(900)},
              {"id": "e", "name": "old", "prefix": "gb_sk_exp", "revoked": False,
               "expires_at": "2020-01-01T00:00:00+00:00", "last_used": _stamp(901)}]
    _, out, _ = _run(monkeypatch, capsys, ["keys"], {"credentials": creds})
    assert _key_rows(out) == [f"key-{i}" for i in range(20)], "none used: newest made first"
    assert "gb_sk_rev" not in out and "gb_sk_exp" not in out, "used recently, but not live"
    assert out.splitlines()[0] == "core: 22 live credentials, 20 shown."
    assert "list the 4 hidden" in out
    assert _next_commands(out) == ["gban keys --all"]
    _, out, _ = _run(monkeypatch, capsys, ["keys", "--all"], {"credentials": creds})
    assert "REVOKED" in out and "EXPIRED" in out and "key-21 " in out


def test_an_old_key_in_use_is_listed_before_newer_ones_nothing_has_used(home, monkeypatch,
                                                                        capsys):
    """The bounce on GRPH-3092: 25 live keys, only the oldest ever used. Ranked by when each
    was made, the one key that is active was the one hidden.

    Sabotage: rank `cmd_keys` by `created_at` alone, or by nothing, and this fails.
    """
    creds = _keys(25)
    creds[-1]["last_used"] = _stamp(700)
    _, out, _ = _run(monkeypatch, capsys, ["keys"], {"credentials": creds})
    assert _key_rows(out) == ["key-24"] + [f"key-{i}" for i in range(19)]
    assert "list the 5 hidden" in out


def test_keys_rank_by_last_use_and_an_unused_key_by_when_it_was_made(home, monkeypatch, capsys):
    """A key minted a minute ago is listed; the one used longest ago makes room for it."""
    creds = _keys(22)
    for i, c in enumerate(creds[1:], start=1):
        # Made at stamp 22-i; used later, the OLDEST key most recently.
        c["last_used"] = _stamp(100 + i)
    creds[0]["created_at"] = _stamp(800)  # never used, made after every last use
    _, out, _ = _run(monkeypatch, capsys, ["keys"], {"credentials": creds})
    assert _key_rows(out) == ["key-0"] + [f"key-{i}" for i in range(21, 2, -1)]
    assert "key-1 " not in out and "key-2 " not in out, "the two used longest ago"


def test_keys_from_a_server_that_sends_no_stamps_keep_its_order(home, monkeypatch, capsys):
    """A server older than GRPH-3092 lists newest made first and says nothing about use."""
    creds = [{k: v for k, v in c.items() if k not in ("created_at", "last_used")}
             for c in _keys(22)]
    _, out, _ = _run(monkeypatch, capsys, ["keys"], {"credentials": creds})
    assert _key_rows(out) == [f"key-{i}" for i in range(20)]


def test_keys_json_keeps_the_fields_it_had(home, monkeypatch, capsys):
    """Non-goal: the content of existing --json output. The stamps rank the list; they are
    not added to the payload, and every key is still in it."""
    creds = _keys(30)
    creds[-1]["last_used"] = _stamp(700)
    _, out, _ = _run(monkeypatch, capsys, ["--json", "keys"], {"credentials": creds})
    had = [{k: v for k, v in c.items() if k not in ("created_at", "last_used")}
           for c in creds]
    assert json.loads(out) == {"credentials": had}


def test_an_explicit_project_rides_on_the_printed_command(home, monkeypatch, capsys):
    """The printed command runs as printed, and through gban's own parser."""
    fleet = {"agents": _agents(21, 0)}
    _, out, _ = _run(monkeypatch, capsys, ["--project", "acme", "agents"], fleet)
    (cmd,) = _next_commands(out)
    assert cmd == "gban agents --all --project acme"
    args = _parser().parse_args(shlex.split(cmd)[1:])
    assert args.command == "agents" and args.show_all and args.project == "acme"


@pytest.mark.parametrize("verb,field", [("agents", "agents"), ("seats", "seats"),
                                        ("keys", "credentials")])
def test_json_is_unchanged(home, monkeypatch, capsys, verb, field):
    """Non-goal: the --json payload is what the server returned, unlimited."""
    rows = {"agents": _agents(30, 5),
            "seats": [{"id": f"s{i}", "state": "unused"} for i in range(30)],
            "credentials": [{"id": f"k{i}", "revoked": False} for i in range(30)]}[field]
    _, out, _ = _run(monkeypatch, capsys, ["--json", verb], {field: rows})
    assert json.loads(out) == {field: rows}


def test_live_first_counts_everything_it_leaves_out():
    entries = [{"n": i, "live": i % 2 == 0} for i in range(50)]
    shown, hidden = output.live_first(entries, live=lambda e: e["live"],
                                      recency=lambda e: f"{e['n']:03d}")
    assert [e["n"] for e in shown] == list(range(48, 8, -2))
    assert hidden == 30
    everything, none = output.live_first(entries, live=lambda e: e["live"],
                                         recency=lambda e: f"{e['n']:03d}", show_all=True)
    assert len(everything) == 50 and none == 0
    assert all(e["live"] for e in everything[:25])
