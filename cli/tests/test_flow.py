"""GRPH-2986: `gban flow` prints the Flow page's own read (`GET /api/flow`), computing nothing,
and `--json` prints the payload the MCP tool `get_flow` returns."""
from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from gban import cli as cli_mod, config, flow as flow_mod
from gban.cli import main
from gban.client import EXIT_REFUSED, Refused

PAGE = {
    "project_id": "core",
    "filters": {"prd": None, "line": None, "kind": None},
    "start": "2026-11-10T00:00:00+00:00", "end": "2026-11-17T00:00:00+00:00",
    "coverage": {"measured": True, "measured_from": "2026-11-10T00:00:00+00:00", "reason": None},
    "headline": {"items_merged": 3, "median_hours": 6.0, "p90_hours": 11.0,
                 "no_bounce_share": 0.667},
    "item_count": 3, "total": {"hours": 18.0},
    "stage_bar": {"total_hours": 18.0, "stages": [
        {"stage": "building", "hours": 7.0, "share": 0.389},
        {"stage": "waiting_for_rework", "hours": 6.0, "share": 0.333},
        {"stage": "blocked", "hours": 0.0, "share": 0.0}]},
    "ci": {"measured": False, "reason": "no forge connected", "runs": None},
    "findings": [{"rule": "rework", "stage": "waiting_for_rework",
                  "title": "Rework after a bounce is the largest loss", "hours": 6.0,
                  "share": 0.333, "items": ["CP-25"], "try": "Read the bounce reasons.",
                  "skill": "graphban-slowdowns"}],
    "findings_held": None,
    "slowest": [{"item": "CP-25", "hours": 10.0, "stages": {"building": 2.0}}],
    "merged": [{"item": "CP-23"}, {"item": "CP-24"}, {"item": "CP-25"}],
    "available_filters": {"prds": [], "lines": [], "kinds": ["feature", "fix", "chore"]},
    "comparison": {"mode": "previous", "label": None, "at": None,
                   "baseline": {"start": "2026-11-03T00:00:00+00:00",
                                "end": "2026-11-10T00:00:00+00:00"},
                   "values": {"median_hours": {"current": 6.0, "baseline": None,
                                               "difference": None},
                              "items_merged": {"current": 3, "baseline": 1, "difference": 2}}},
}


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV, "GBFLEET_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    config.save_settings(url="http://gb.invalid", project="core")
    config.save_session("refresh-token", user="alex@example.com")
    return tmp_path


class Recorder:
    def __init__(self, reply=None, error=None):
        self.calls, self.reply, self.error = [], reply, error

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.error is not None:
            raise self.error
        return self.reply


def _run(monkeypatch, argv, *, reply=PAGE, error=None):
    rec = Recorder(reply, error)
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": rec)
    return main(argv), rec


def test_the_kind_filter_takes_performance_and_refuses_an_unknown_type(home, monkeypatch, capsys):
    """GRPH-3485: `performance` is the fourth type; the parser still refuses a typo."""
    code, rec = _run(monkeypatch, ["flow", "--kind", "performance"])
    assert code == 0
    (_, path, _), = rec.calls
    assert parse_qs(urlsplit(path).query)["kind"] == ["performance"]
    with pytest.raises(SystemExit):
        _run(monkeypatch, ["flow", "--kind", "speed"])
    assert "performance" in capsys.readouterr().err


def test_it_reads_the_pages_endpoint_once_with_the_period_and_filters(home, monkeypatch):
    code, rec = _run(monkeypatch, ["flow", "--start", "2026-11-10", "--end", "2026-11-17",
                                   "--compare", "release", "--at", "2026-11-12",
                                   "--label", "v2", "--kind", "fix"])
    assert code == 0
    (method, path, body), = rec.calls
    assert method == "GET" and body is None
    url = urlsplit(path)
    assert url.path == "/api/flow"
    assert parse_qs(url.query) == {
        "project_id": ["core"], "start": ["2026-11-10"], "end": ["2026-11-17"],
        "compare": ["release"], "at": ["2026-11-12"], "label": ["v2"], "kind": ["fix"]}


def test_a_parameter_not_given_is_not_sent(home, monkeypatch):
    _, rec = _run(monkeypatch, ["flow"])
    assert rec.calls[0][1] == "/api/flow?project_id=core"


def test_json_is_the_servers_payload_without_the_merged_table(home, monkeypatch, capsys):
    """The same keys the MCP tool returns: nothing recomputed, only `merged` left out.
    Sabotage: recompute the median here and this fails."""
    code, _ = _run(monkeypatch, ["--json", "flow"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {k: v for k, v in PAGE.items() if k != "merged"}
    assert flow_mod.OMITTED == ("merged",)


def test_the_human_form_prints_the_servers_numbers(home, monkeypatch, capsys):
    _run(monkeypatch, ["flow"])
    out = capsys.readouterr().out
    assert "items merged 3" in out and "median 6 h" in out and "p90 11 h" in out
    assert "never bounced 67%" in out
    assert "building" in out and "7 h" in out
    assert "Rework after a bounce is the largest loss" in out
    assert "items: CP-25" in out and "try: Read the bounce reasons." in out
    assert "skill: graphban-slowdowns" in out
    assert "CP-25" in out.split("slowest:")[1]
    assert "compared with previous" in out


def test_what_was_not_measured_says_so_and_is_never_zero(home, monkeypatch, capsys):
    _run(monkeypatch, ["flow"])
    out = capsys.readouterr().out
    assert "CI: not measured (no forge connected)" in out
    # The baseline median was null: printed as not measured, never as 0.
    median_row = next(line for line in out.splitlines() if "median hours" in line)
    assert "not measured" in median_row and " 0 " not in median_row


def test_held_findings_print_the_servers_reason(home, monkeypatch, capsys):
    held = {**PAGE, "findings": None,
            "findings_held": {"reason": "Findings are held back: only 3 items were measured.",
                              "min_items": 10, "item_count": 3}}
    _run(monkeypatch, ["flow"], reply=held)
    assert "findings: Findings are held back" in capsys.readouterr().out


def test_a_refusal_is_the_servers_words_and_a_refused_exit(home, monkeypatch, capsys):
    code, _ = _run(monkeypatch, ["flow", "--start", "nope"],
                   error=Refused(422, "start is not a date or time: 'nope'"))
    assert code == EXIT_REFUSED
    assert "start is not a date or time" in capsys.readouterr().err
