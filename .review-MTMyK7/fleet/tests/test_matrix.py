"""PRD-37 PR 1 — the preference matrix and the resolver (criteria 1, 2, 5, 7, 8, 9, 10, 12, 13, 15).

Profile and policy come from the server in PR 2; here they are built directly, because the
resolver's contract is the same whoever hands them in."""
from __future__ import annotations

import io
from pathlib import Path

import pytest

from gbfleet import matrix as m
from gbfleet.adapters import ADAPTERS
from gbfleet.mcp import Fleet, TierMap, handle
from gbfleet.tiers import TierTable
from gbfleet import doctor
from tests.test_supervisor import _factory, _server


def _row(harness="h", model="m", *, vendor="v", lane="any", tier="cheap",
         status="unverified", order=1, cost_class="cheap", local=False, evidence=()) -> m.Row:
    return m.Row(harness=harness, model=model, vendor=vendor, lane=lane, tier=tier,
                 status=status, order=order, cost_class=cost_class, local=local,
                 evidence=tuple(evidence))


def _matrix(*rows: m.Row) -> m.Matrix:
    return m.Matrix(rows=tuple(rows), path=Path("<test>"))


ALL_INSTALLED = lambda r: (True, "")  # noqa: E731
EV = m.Evidence(item="GRPH-1", date="2026-09-01", outcome="signed_off")


# ---- the committed matrix (criteria 1, 2) ------------------------------------------------------

def test_the_shipped_agy_rows_name_the_hydrogen_models_agy_still_lists():
    """GRPH-2295. agy 1.5.25 lists only gemini-4-hydrogen-{low,medium,high,xhigh}; the retired
    `gemini-3.8-flash-high` and `claude-opus-4-6-thinking` held the cheap and frontier rows.
    Both rows move onto hydrogen on the same tier and stay unverified.

    Sabotage: put either retired name back in matrix.toml and this fails.
    """
    mat = m.load()
    agy = {(r.tier, r.model): r for r in mat.rows if r.harness == "agy"}
    assert set(agy) == {("cheap", "gemini-4-hydrogen-high"), ("frontier", "gemini-4-hydrogen-xhigh")}
    for row in agy.values():
        assert row.vendor == "google" and row.status == "unverified"
    assert agy[("cheap", "gemini-4-hydrogen-high")].cost_class == "cheap"
    assert agy[("frontier", "gemini-4-hydrogen-xhigh")].cost_class == "frontier"
    retired = {"gemini-3.8-flash-high", "claude-opus-4-6-thinking"}
    assert not retired & {r.model for r in mat.rows}
    assert not any(name in mat.path.read_text() for name in retired)



def test_the_shipped_matrix_carries_unverified_s_rows_and_grok_47_on_frontier():
    """GRPH-2340. Tier `s` has packaged rows for claude:fable@high and grok:grok-4.7@high, both
    unverified, and the frontier grok row names grok-4.7, not the retired grok-4.5. The bench
    plans every one of them as a pair, as it plans cheap and frontier cells.

    Sabotage: drop either S row, or put grok-4.5 back on the frontier row, and this fails.
    """
    from gbfleet.bench.request import pairs_of

    mat = m.load()
    s = {(r.harness, r.model): r for r in mat.rows if r.tier == "s"}
    # GRPH-2341 added codex:gpt-6.2-sol@high (Sol) beside them.
    assert set(s) == {("claude", "fable"), ("grok", "grok-4.7"), ("codex", "gpt-6.2-sol")}
    for row in s.values():
        assert row.effort == "high" and row.status == "unverified"
    assert s[("claude", "fable")].vendor == "anthropic" and s[("grok", "grok-4.7")].vendor == "xai"
    frontier_grok = {r.model for r in mat.rows if r.harness == "grok" and r.tier == "frontier"}
    assert frontier_grok == {"grok-4.7"}
    assert "grok-4.5" not in {r.model for r in mat.rows}
    # The S cells resolve, and carry their effort to the winner.
    res = mat.resolve(tier="s", lane="any", installed=ALL_INSTALLED)
    assert res.winner is not None and res.winner.tier == "s" and res.winner.effort == "high"
    # The bench benches them like any other pair.
    pairs = pairs_of(mat)
    assert ("claude", "fable") in pairs and ("grok", "grok-4.7") in pairs
    assert ("codex", "gpt-6.2-sol") in pairs


def test_the_shipped_matrix_loads_and_every_verified_row_names_its_evidence():
    mat = m.load()
    assert mat.path.name == "matrix.toml"
    verified = [r for r in mat.rows if r.status == "verified"]
    assert verified, "the shipped matrix has nothing verified — PRD-24's walk is evidence"
    for r in verified:
        assert r.evidence and r.latest.item.startswith("GRPH-")


def test_every_adapter_file_without_a_registration_has_a_row_saying_so():
    """Criterion 2: an adapter file that is not in ADAPTERS must have a matrix row saying so
    rather than let the absence read as 'no such harness'. codex was that file until
    GRPH-2324 registered it, so today there is none, and the row has to say so too."""
    mat = m.load()
    orphans = m.unregistered_adapter_files()
    assert "codex" not in orphans and "codex" in ADAPTERS
    assert not [r for r in mat.rows if r.harness == "codex" and r.status == "unregistered"]
    for name in orphans:
        assert name not in ADAPTERS
        assert any(r.harness == name and r.status == "unregistered" for r in mat.rows), name
    for r in mat.rows:
        if r.status == "unregistered":
            assert r.harness not in ADAPTERS, f"{r.harness} is registered; the row is stale"


def test_a_verified_row_without_evidence_is_refused_at_load(tmp_path: Path):
    p = tmp_path / "m.toml"
    p.write_text('[[rows]]\nharness="gbagent"\nmodel="x"\nvendor="g"\nlane="any"\n'
                 'tier="cheap"\nstatus="verified"\norder=1\ncost_class="local"\nlocal=true\nevidence=[]\n')
    with pytest.raises(m.MatrixError, match="evidence"):
        m.load(p)


def test_an_unregistered_row_for_a_registered_harness_is_refused_at_load(tmp_path: Path):
    p = tmp_path / "m.toml"
    p.write_text('[[rows]]\nharness="gbagent"\nmodel=""\nvendor="g"\nlane="any"\n'
                 'tier="cheap"\nstatus="unregistered"\norder=1\ncost_class="local"\nlocal=true\nevidence=[]\n')
    with pytest.raises(m.MatrixError):
        m.load(p)


# ---- effort on a tier cell (GRPH-2338) ---------------------------------------------------------

def test_a_tier_cell_parses_its_effort_and_an_unsupported_one_refuses_naming_the_cell():
    """`--tier s=claude:fable@high` carries `high` to the lane; a model with colons keeps
    them; `@bogus` and an effort on an adapter with none both refuse at parse — startup —
    naming the cell, the adapter and (where it has them) its valid levels."""
    tiers = TierTable.parse(["s=claude:fable@high", "frontier=claude:opus"])
    assert tiers.lanes["s"].adapter == "claude" and tiers.lanes["s"].model == "fable"
    assert tiers.lanes["s"].effort == "high"
    assert tiers.lanes["frontier"].effort == ""
    assert tiers.describe()["s"] == {"adapter": "claude", "model": "fable", "effort": "high"}
    assert m.parse_cell("gbagent:qwen3.6:35b-a3b@low") == m.Cell("gbagent", "qwen3.6:35b-a3b", "low")
    assert tiers.lanes["s"].launch_kwargs()["tuning"].effort == "high"
    assert tiers.lanes["frontier"].launch_kwargs() == {}

    with pytest.raises(ValueError, match=r"--tier s=claude:fable@bogus.*'claude'.*low, medium, high"):
        TierTable.parse(["s=claude:fable@bogus"])
    with pytest.raises(ValueError, match=r"--tier cheap=cursor-agent:x@high.*no effort setting"):
        TierTable.parse(["cheap=cursor-agent:x@high"])
    with pytest.raises(ValueError, match="adapter"):
        TierTable.parse(["s=claude:fable@"])


def _effort_row(tmp_path: Path, effort: str) -> Path:
    p = tmp_path / "m.toml"
    p.write_text('[[rows]]\nharness="claude"\nmodel="fable"\nvendor="anthropic"\nlane="any"\n'
                 f'tier="s"\nstatus="unverified"\norder=1\ncost_class="frontier"\neffort="{effort}"\n')
    return p


def test_a_matrix_rows_effort_loads_rides_the_resolution_and_the_attempt_record(tmp_path: Path):
    """A row's `effort` is checked as a `--tier` cell is, and the declaration the child
    registers with — its attempt record — carries the effort that ran."""
    mat = m.load(_effort_row(tmp_path, "max"))
    assert mat.rows[0].effort == "max"
    res = mat.resolve(tier="s", lane="any", installed=ALL_INSTALLED)
    assert res.winner is mat.rows[0]
    assert res.explain()["winner"]["effort"] == "max"
    assert m.declaration("claude", "fable", "s", mat, effort=res.winner.effort) == {
        "vendor": "anthropic", "model": "fable", "tier": "s", "effort": "max"}
    assert "effort" not in m.declaration("claude", "fable", "s", mat)
    assert m.explicit_resolution("claude", "fable", matrix=mat)["winner"]["effort"] == "max"

    with pytest.raises(m.MatrixError, match=r"row 1: .*'claude'.*'bogus'"):
        m.load(_effort_row(tmp_path, "bogus"))


# ---- resolution order (criteria 5, 7, 8) ---------------------------------------------------------

def test_policy_filters_before_profile_and_the_explanation_shows_the_score_it_lost_with():
    """D15: a project's local_only removes the frontier row the user weighted for quality —
    the dropped line carries the score it would have had, so taste visibly loses to a rule."""
    local = _row("gbagent", "q", vendor="gbagent", cost_class="local", local=True, status="verified", evidence=[EV])
    cloud = _row("claude", "opus", vendor="anthropic", cost_class="frontier")
    prof = m.Profile(user="alex", defaults=("claude", "gbagent"), weights={"quality": 1.0, "cost": 0.0})
    res = _matrix(local, cloud).resolve(tier="cheap", profile=prof, policy=m.Policy(local_only=True), installed=ALL_INSTALLED)
    assert res.winner is local
    out = res.explain()
    assert out["source"] == "matrix"
    assert out["dropped"]["policy"] == ["claude:opus (local_only; would have scored 0.00)"]
    assert out["eligible"] == {"matrix": 2, "after_policy": 1, "after_profile": 1, "after_failed": 1, "after_installed": 1}


def test_the_profile_defaults_are_an_allowlist_and_a_zero_weight_is_not_an_exclusion():
    a = _row("claude", "sonnet", cost_class="cheap")
    b = _row("cursor-agent", "composer", cost_class="cheap", order=2)
    prof = m.Profile(user="u", defaults=("cursor-agent",), weights={"cost": 0.0, "quality": 0.0})
    res = _matrix(a, b).resolve(tier="cheap", profile=prof, installed=ALL_INSTALLED)
    assert res.winner is b
    assert res.explain()["dropped"]["profile"] == ["claude:sonnet (not in your defaults)"]
    assert res.explain()["profile"]["weights"] == {}, "all-zero weights mean indifferent, not empty"


def test_a_failed_row_never_spawns_even_when_it_is_the_only_one_and_the_refusal_names_the_step():
    bad = _row("gbagent", "qwen3-coder:30b", status="failed", cost_class="local", local=True,
               evidence=[m.Evidence("GRPH-497", "2026-08-25", "failed")])
    res = _matrix(bad).resolve(tier="cheap", installed=ALL_INSTALLED)
    assert res.winner is None
    assert res.refused == "every remaining row is marked failed"
    assert res.explain()["winner"] is None and res.explain()["refused"] == res.refused


def test_installed_is_checked_last_so_the_winner_on_score_is_named_when_it_is_missing_here():
    best = _row("gbagent", "q", cost_class="local", local=True, status="verified", evidence=[EV])
    other = _row("claude", "sonnet", cost_class="cheap", order=2)
    res = _matrix(best, other).resolve(tier="cheap", installed=lambda r: (r.harness != "gbagent", "gbagent is not on PATH"))
    assert res.winner is other
    assert res.explain()["dropped"]["installed"] == ["gbagent:q (gbagent is not on PATH)"]


def test_an_empty_resolution_is_a_refusal_with_the_emptying_step_never_a_silent_default():
    res = _matrix(_row("claude", "opus", tier="frontier")).resolve(tier="cheap", installed=ALL_INSTALLED)
    assert res.winner is None and "no row for tier 'cheap'" in res.refused
    res = _matrix(_row("claude", "opus")).resolve(tier="cheap", policy=m.Policy(allowed_harnesses=("gbagent",)), installed=ALL_INSTALLED)
    assert res.refused == "project policy removed every row"
    res = _matrix(_row("claude", "opus")).resolve(tier="cheap", profile=m.Profile(user="u", excludes=("claude",)), installed=ALL_INSTALLED)
    assert res.refused == "your profile's defaults or excludes removed every row"
    res = _matrix(_row("claude", "opus")).resolve(tier="cheap", installed=lambda r: (False, "no claude binary"))
    assert res.refused == "no eligible row is installed on this machine"


# ---- scoring, samples and ties (criteria 9, 10, 12) ----------------------------------------------

def test_measured_axes_below_min_sample_contribute_nothing_and_say_so():
    row = _row("claude", "sonnet", vendor="anthropic", cost_class="cheap")
    key = ("anthropic", "sonnet", "any", "cheap")  # measured cells are keyed by VENDOR (D7)
    prof = m.Profile(user="u", weights={"quality": 1.0})
    thin = {key: {"quality": m.Sample(value=1.0, n=m.MIN_SAMPLE - 1)}}
    fat = {key: {"quality": m.Sample(value=1.0, n=m.MIN_SAMPLE)}}
    res_thin = _matrix(row).resolve(tier="cheap", profile=prof, measured=thin, installed=ALL_INSTALLED)
    res_fat = _matrix(row).resolve(tier="cheap", profile=prof, measured=fat, installed=ALL_INSTALLED)
    assert res_thin.explain()["winner"]["score"] == 0.0
    assert res_thin.explain()["winner"]["axes"]["quality"] == {"value": None, "n": 4, "used": False, "note": "unmeasured"}
    assert res_fat.explain()["winner"]["score"] == 1.0
    assert res_fat.explain()["winner"]["axes"]["quality"]["used"] is True


def test_weights_are_normalised_and_cost_favours_local_over_cheap_over_frontier():
    local = _row("gbagent", "q", cost_class="local", local=True)
    cheap = _row("claude", "sonnet", cost_class="cheap", order=2)
    frontier = _row("claude", "opus", cost_class="frontier", order=3)
    prof = m.Profile(user="u", weights={"cost": 3.0, "locality": 1.0})
    res = _matrix(frontier, cheap, local).resolve(tier="cheap", profile=prof, installed=ALL_INSTALLED)
    out = res.explain()
    assert out["profile"]["weights"] == {"cost": 0.75, "locality": 0.25}
    assert [s[0].key for s in res.scored] == ["gbagent:q", "claude:sonnet", "claude:opus"]
    assert out["winner"]["score"] == 1.0 and out["runner_up"]["harness"] == "claude"


def test_ties_break_verified_then_the_users_defaults_order_then_matrix_order():
    a = _row("claude", "sonnet", cost_class="cheap", order=1)
    b = _row("cursor-agent", "composer", cost_class="cheap", order=2)
    c = _row("grok", "fast", cost_class="cheap", order=3, status="verified", evidence=[EV])
    mat = _matrix(a, b, c)
    assert mat.resolve(tier="cheap", installed=ALL_INSTALLED).winner is c, "verified wins a tie"
    prof = m.Profile(user="u", defaults=("cursor-agent", "claude"))
    assert mat.resolve(tier="cheap", profile=prof, installed=ALL_INSTALLED).winner is b, "then the user's own order"
    assert mat.resolve(tier="cheap", profile=m.Profile(user="u", defaults=("claude", "cursor-agent")), installed=ALL_INSTALLED).winner is a
    assert _matrix(b, a).resolve(tier="cheap", installed=ALL_INSTALLED).winner is a, "then the matrix's order field"


def test_a_harness_model_default_admits_that_model_only_and_is_not_an_entry_naming_nothing():
    """GRPH-977: `excludes` matched `harness:model` and `defaults` did not, so `claude:opus`
    saved cleanly and dropped every claude row as 'not in your defaults'."""
    opus = _row("claude", "opus", cost_class="cheap", order=1)
    sonnet = _row("claude", "sonnet", cost_class="cheap", order=2)
    q = _row("gbagent", "qwen3.6:35b", cost_class="cheap", order=3)
    mat = _matrix(opus, sonnet, q)
    res = mat.resolve(tier="cheap", profile=m.Profile(user="u", defaults=("claude:opus",)), installed=ALL_INSTALLED)
    assert res.winner is opus and not res.refused
    assert res.explain()["dropped"]["profile"] == ["claude:sonnet (not in your defaults)",
                                                   "gbagent:qwen3.6:35b (not in your defaults)"]
    # a model name that itself contains a colon is still one key
    res = mat.resolve(tier="cheap", profile=m.Profile(user="u", defaults=("gbagent:qwen3.6:35b",)), installed=ALL_INSTALLED)
    assert res.winner is q


def test_defaults_order_ranks_a_model_entry_ahead_of_its_own_harness():
    """`claude:sonnet, gbagent, claude` means sonnet first, then gbagent, then any other claude
    model: a row takes the index of the FIRST entry that names it."""
    opus = _row("claude", "opus", cost_class="cheap", order=1)
    sonnet = _row("claude", "sonnet", cost_class="cheap", order=2)
    q = _row("gbagent", "q", cost_class="cheap", order=3)
    mat = _matrix(opus, sonnet, q)
    prof = m.Profile(user="u", defaults=("claude:sonnet", "gbagent", "claude"))
    res = mat.resolve(tier="cheap", profile=prof, installed=ALL_INSTALLED)
    assert [s[0].key for s in res.scored] == ["claude:sonnet", "gbagent:q", "claude:opus"]
    assert res.dropped["profile"] == [], "claude:sonnet, gbagent, claude admits every row"


# ---- spawn goes through the matrix when the tier has no flag (criteria 13, 15) -------------------

@pytest.fixture
def fleet(git_repo: Path, tmp_path: Path, scripts, state: Path) -> Fleet:
    workspace = tmp_path / "ws"
    seen: list[tuple[str, str]] = []

    def launch_for(name, model="", tuning=None):
        seen.append((name, model))
        return _factory(scripts, "works_then_waits", adapter=name)

    rows = (_row("fake", "qwen-local", cost_class="local", local=True, status="verified", evidence=[EV]),
            _row("fake", "opus", tier="frontier", cost_class="frontier"),
            _row("ghost", "x", cost_class="cheap", order=2))
    f = Fleet(repo=git_repo, workspace=workspace, client=_server(workspace), launch_for=launch_for,
              tiers=TierTable.parse(["frontier=fake:flagged"]), matrix=_matrix(*rows))
    f.seen = seen  # type: ignore[attr-defined]
    return f


def _call(fleet: Fleet, tool: str, **args) -> dict:
    reply = handle(fleet, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": tool, "arguments": args}})
    return reply["result"]


def test_spawn_resolves_an_unflagged_tier_through_the_matrix_and_the_reply_explains(fleet: Fleet, monkeypatch):
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (r.harness == "fake", "ghost is not installed")))
    out = _call(fleet, "spawn", tier="cheap", enrolment_code="WORKER-1")
    got = out["structuredContent"]
    assert fleet.seen == [("fake", "qwen-local")]  # type: ignore[attr-defined]
    assert got["tier"] == "cheap" and got["adapter"] == "fake" and got["model"] == "qwen-local"
    res = got["resolution"]
    assert res["source"] == "matrix"
    assert res["winner"]["harness"] == "fake" and res["winner"]["status"] == "verified"
    assert res["dropped"]["installed"] == ["ghost:x (ghost is not installed)"]
    assert res["profile"] == "none", "PR 1 carries no profile; the reply says so rather than inventing one"
    stages = [s["stage"] for s in res["stages"]]
    assert stages[0] == "rows" and stages[-1] == "score"


def test_a_tier_flag_beats_the_matrix_and_the_reply_says_the_source_was_the_flag(fleet: Fleet):
    out = _call(fleet, "spawn", tier="frontier", enrolment_code="WORKER-1")
    got = out["structuredContent"]
    assert fleet.seen == [("fake", "flagged")]  # type: ignore[attr-defined]
    assert got["resolution"] == {"source": "flag", "tier": "frontier", "adapter": "fake", "model": "flagged"}


def test_a_refused_resolution_is_a_tool_error_naming_the_step_and_spawns_nothing(fleet: Fleet, monkeypatch):
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (False, "nothing here")))
    out = _call(fleet, "spawn", tier="cheap", enrolment_code="WORKER-1")
    assert out.get("isError")
    text = out["content"][0]["text"]
    assert "no eligible row is installed on this machine" in text and "nothing here" in text
    assert fleet.children == [] and fleet.seen == []  # type: ignore[attr-defined]


# ---- doctor (criterion 1's operator view) ------------------------------------------------------

def test_doctor_lists_every_row_and_what_each_tier_resolves_to(git_repo: Path):
    report = doctor.run(repo=git_repo, out=io.StringIO())
    names = {f.name for f in report.findings}
    assert "matrix" in names
    assert "matrix codex:gpt-6.2-sol" in names and "matrix gbagent:qwen3.6:35b-a3b-coding-mtp-det" in names
    for tier in m.TIERS:
        assert f"resolve {tier}" in names
    by = {f.name: f for f in report.findings}
    # Registered since GRPH-2324: whether it PASSes depends on the binary being installed here,
    # but it is never reported as having no adapter.
    assert "unregistered" not in by["matrix codex:gpt-6.2-sol"].detail
    assert "no adapter registered" not in by["matrix codex:gpt-6.2-sol"].detail


def test_doctor_names_the_row_that_breaks_a_custom_matrix(git_repo: Path, tmp_path: Path):
    p = tmp_path / "m.toml"
    p.write_text('[[rows]]\nharness="gbagent"\nmodel="x"\nvendor="g"\nlane="any"\n'
                 'tier="cheap"\nstatus="verified"\norder=1\ncost_class="local"\nlocal=true\nevidence=[]\n')
    report = doctor.run(repo=git_repo, out=io.StringIO(), matrix_path=str(p))
    by = {f.name: f for f in report.findings}
    assert by["matrix"].status == "FAIL" and by["matrix"].remedy
    assert "evidence" in by["matrix"].detail


# ---- until resolves through the matrix when its --request tier has no flag -------------------

def test_until_resolves_an_unflagged_request_through_the_matrix_and_the_log_says_how(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    from gbfleet.until import run
    from tests.test_until import _clients, KEY

    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (r.harness == "fake", "not here")))
    workspace = tmp_path / "ws"
    delegations: list = []
    launched: list[tuple[str, str]] = []

    def launch_for(name, model=""):
        launched.append((name, model))
        return _factory(scripts, "works_then_exits", adapter=name)

    planner, supervisor = _clients(workspace, clusters=1, cluster_items=[["GRPH-7"]], delegations=delegations)
    mat = _matrix(_row("ghost", "x", cost_class="cheap"),
                  _row("fake", "qwen-local", cost_class="local", local=True, order=2))
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        request="cheap", tiers=TierTable(), launch_for=launch_for, matrix=mat,
    )
    assert result.spawned == 1, result.detail
    assert launched == [("fake", "qwen-local")], "the matrix, not the default factory, chose the launch"
    assert [d["tier"] for d in delegations] == ["cheap"]
    payload = result.as_json()
    assert "resolutions" in payload
    assert payload["resolutions"]
    assert payload["resolutions"][0]["winner"]["harness"] == "fake"
    assert [s["stage"] for s in payload["resolutions"][0]["stages"]][0] == "rows"


def test_until_posts_the_stage_record_on_the_launch_post(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Criterion 24: until's matrix resolve posts the D21 stage object on the launch
    post (PRD-38 D3), the same call spawn already makes. Sabotage: drop planner.post_attempt
    and this is the only test that fails — the wave report still carries resolutions."""
    from gbfleet.until import run
    from tests.test_until import _clients, KEY

    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (r.harness == "fake", "not here")))
    workspace = tmp_path / "ws"
    posts: list[dict] = []

    def launch_for(name, model=""):
        return _factory(scripts, "works_then_exits", adapter=name)

    planner, supervisor = _clients(workspace, clusters=1, cluster_items=[["GRPH-7"]], delegations=[])
    orig = planner.post_attempt

    def capture(**payload):
        posts.append(payload)
        return orig(**payload)

    planner.post_attempt = capture  # type: ignore[method-assign]
    mat = _matrix(_row("ghost", "x", cost_class="cheap"),
                  _row("fake", "qwen-local", cost_class="local", local=True, order=2))
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        request="cheap", tiers=TierTable(), launch_for=launch_for, matrix=mat,
    )
    assert result.spawned == 1, result.detail
    launched = [p for p in posts if isinstance(p.get("resolution"), dict)]
    assert launched, f"until resolve never called post_attempt with a resolution; posts={posts}"
    resolution = launched[0]["resolution"]
    assert "stages" in resolution and resolution["stages"], resolution
    assert resolution["stages"][0]["stage"] == "rows"
    assert launched[0].get("enrolment_code") or launched[0].get("enrolment_id")
    assert launched[0]["source"] == "matrix"


# ---- PR 2: profile and policy arrive on fleet_status, read once at launch (D9, D10, D14) -----

class _Server:
    def __init__(self, status=None, fail=False):
        self.status, self.fail, self.calls = status, fail, 0

    def fleet_status(self, **kw):
        self.calls += 1
        if self.fail:
            raise RuntimeError("connection refused")
        return self.status


def test_read_preferences_takes_the_profile_and_policy_off_fleet_status():
    from gbfleet.mcp import read_preferences

    profile, policy, note, measured, cap, _tiers = read_preferences(_Server({
        "agents": [],
        "profile": {"user": "u1", "defaults": ["gbagent", "claude"], "weights": {"cost": 1.0}, "excludes": ["grok"]},
        "policy": {"local_only": True, "allowed_harnesses": []},
        "measured": [{"vendor": "gbagent", "model": "q", "lane": "backend", "tier": "cheap",
                      "quality": {"value": 0.8, "n": 5}, "latency": None}],
    }))
    assert measured == {("gbagent", "q", "backend", "cheap"): {"quality": m.Sample(0.8, 5)}}
    assert cap == {}
    assert "measured cells: 1" in note
    assert profile is not None and profile.user == "u1" and profile.defaults == ("gbagent", "claude")
    assert profile.excludes == ("grok",) and profile.normalised() == {"cost": 1.0}
    assert policy.local_only is True and policy.allowed_harnesses == ()
    assert "u1" in note and "policy on" in note


def test_read_preferences_parses_capability_cells_as_cap_measured():
    from gbfleet.mcp import read_preferences

    profile, policy, note, measured, cap, _tiers = read_preferences(_Server({
        "agents": [],
        "measured": [
            {"vendor": "gbagent", "model": "q", "capability": "A4", "layer": "project",
             "quality": {"value": 0.4, "n": 7},
             "cost": {"comparable": True, "reported": 7, "finished": 7,
                      "tokens_to_signoff": 31000}},
        ],
    }))
    assert measured == {}
    cell = cap[("gbagent", "q", "A4", "project")]
    assert cell["quality"].value == 0.4 and cell["quality"].n == 7
    assert cell["cost"].tokens_to_signoff == 31000
    assert "measured cells: 1" in note


def test_read_preferences_spells_absence_and_unreachability_rather_than_inventing_a_default():
    from gbfleet.mcp import read_preferences

    profile, policy, note, measured, cap, _tiers = read_preferences(_Server({"agents": [], "profile": None, "policy": None}))
    assert profile is None and policy == m.Policy() and "profile: none" in note and "policy: none" in note
    assert measured == {} and cap == {}
    profile, policy, note, measured, cap, _tiers = read_preferences(_Server(fail=True))
    assert profile is None and policy == m.Policy() and measured == {} and cap == {}
    assert "unreachable" in note and "connection refused" in note


# ---- GRPH-1003: the tier map — a deployment's override, read at wave start -------------------
#
# The packaged matrix.toml is wheel data, so before this a deployment retuned its fleet by
# hand-editing a file inside an installed package. The override lives on the SERVER and is read
# once per wave start, which is what makes the three properties below worth testing separately:
# it outlives the process that saved it, clearing it lands on the packaged matrix rather than on
# nothing, and an unreadable server is a third answer rather than a quiet "no override".


class _TierServer:
    """A server whose tier map lives in a list — standing in for the DB, not for this process.

    Deliberately not a fixture holding parsed state: the point of the restart test is that a
    NEW supervisor reads the map again, so the map has to live somewhere the supervisor does
    not own. `calls` is what makes "it never asked" visible.
    """

    def __init__(self, overrides=None, fail=False):
        self.overrides = list(overrides or [])
        self.fail, self.calls = fail, 0

    def fleet_status(self, **kw):
        self.calls += 1
        if self.fail:
            raise RuntimeError("connection refused")
        return {"agents": [],
                "tier_map": {"overrides": self.overrides, "overridden": bool(self.overrides)}}


def _tiered_matrix() -> m.Matrix:
    """Two committed rows for one cell, so a pin is observable as a change of winner."""
    return _matrix(
        _row("gbagent", "qwen3.6:35b-a3b-coding-mtp-det", vendor="gbagent", order=1),
        _row("gbagent", "qwen3-coder:30b", vendor="gbagent", order=9),
        _row("claude", "opus", vendor="anthropic", tier="frontier", order=1),
    )


def _wave_start(server, mat):
    """What a supervisor does at wave start: read the server once, layer the map."""
    from gbfleet.mcp import read_preferences
    _profile, _policy, note, _measured, _cap, tier_map = read_preferences(server)
    layered, notes = tier_map.apply(mat)
    return tier_map, layered, notes, note


def test_a_tier_override_survives_a_fleet_restart():
    """Criterion: an override survives a fleet restart.

    Two wave starts against one server, the second a fresh read with nothing carried over —
    which is what a restart is, since the map is in the deployment's DB and not in the wheel
    or in the process that saved it. `server.calls == 2` is the half that matters: a supervisor
    that cached the first read would still route correctly here and would stop honouring a
    retune, and that is the failure this pins down.
    """
    from gbfleet.mcp import read_preferences

    mat = _tiered_matrix()
    assert mat.resolve(tier="cheap").winner.model == "qwen3.6:35b-a3b-coding-mtp-det", (
        "control: the packaged matrix resolves the cell by order, so the pin has something to change")

    server = _TierServer([{"harness": "gbagent", "tier": "cheap", "model": "qwen3-coder:30b"}])

    first, layered, notes, note = _wave_start(server, mat)
    assert notes == [] and first.reachable is True
    assert first.overrides == {("gbagent", "cheap"): "qwen3-coder:30b"}
    assert "tier map: 1 override(s)" in note
    assert layered.resolve(tier="cheap").winner.model == "qwen3-coder:30b"

    # THE RESTART. A new supervisor process: fresh read_preferences, fresh Fleet, no state.
    second, relayered, _notes, _note = _wave_start(server, mat)
    assert second is not first
    assert second.overrides == first.overrides
    assert relayered.resolve(tier="cheap").winner.model == "qwen3-coder:30b"
    assert server.calls == 2, "the restarted wave did not read the tier map — it would have " \
                              "routed on a copy of the one the last process happened to see"

    # And the operator retuned it between the two waves, which is the reason to re-read.
    server.overrides = [{"harness": "gbagent", "tier": "cheap", "model": "qwen3.6:35b-a3b-coding-mtp-det"}]
    _profile, _policy, _n, _meas, _cap, third = read_preferences(server)
    again, _notes = third.apply(mat)
    assert again.resolve(tier="cheap").winner.model == "qwen3.6:35b-a3b-coding-mtp-det"
    assert server.calls == 3


def test_clearing_a_tier_override_falls_back_to_the_packaged_matrix_and_not_to_empty():
    """Criterion: clearing falls back to the packaged matrix, never to empty.

    An empty tier map routes nothing, and "you cleared it, so now you have no fleet" is the
    reassuring-looking reading of a cleanup button. Both halves of the clear are asserted —
    no overrides at all, and one cell of a two-cell map cleared — because emptying a single
    cell while leaving the rest is the quieter version of the same defect.
    """
    mat = _tiered_matrix()
    pinned, _notes = m.apply_tier_overrides(
        mat, {("gbagent", "cheap"): "qwen3-coder:30b", ("claude", "frontier"): "opus"})
    assert len(pinned.rows) == 2 and pinned.resolve(tier="cheap").winner.model == "qwen3-coder:30b"

    # Cleared entirely: the whole committed matrix stands, rows and resolution.
    cleared, notes = m.apply_tier_overrides(mat, {})
    assert notes == []
    assert len(cleared.rows) == len(mat.rows) == 3, "clearing emptied the map"
    assert {r.model for r in cleared.rows} == {r.model for r in mat.rows}
    assert cleared.resolve(tier="cheap").winner.model == "qwen3.6:35b-a3b-coding-mtp-det"
    assert cleared.resolve(tier="frontier").winner.model == "opus"

    # One cell cleared: the other cell's pin survives, and the cleared one is packaged again.
    partial, _notes = m.apply_tier_overrides(mat, {("claude", "frontier"): "opus"})
    assert len(partial.rows) == 3
    assert partial.resolve(tier="cheap").winner.model == "qwen3.6:35b-a3b-coding-mtp-det"

    # Through a server reporting the map cleared — reachable, and saying "packaged".
    tier_map, layered, notes, note = _wave_start(_TierServer([]), mat)
    assert tier_map.reachable is True and tier_map.overrides == {} and notes == []
    assert len(layered.rows) == 3 and "tier map: packaged" in note


def test_an_unreachable_server_is_reported_and_is_not_read_as_no_override():
    """Criterion: an unreachable server is reported, not treated as "no override".

    The two states route identically — both end up on the packaged matrix — so routing cannot
    tell them apart and the report has to. A deployment that saved a tier map and then lost
    its server must be told its map was NOT READ, because the alternative reads as "your
    override was dropped" and sends somebody to re-save a map that is still there.
    """
    mat = _tiered_matrix()

    tier_map, layered, notes, note = _wave_start(_TierServer(fail=True), mat)
    assert tier_map.reachable is False, "unreachability was flattened into an empty map"
    assert tier_map.overrides == {}
    assert layered is mat and notes == []
    assert "unreachable" in note and "connection refused" in note
    assert "packaged matrix" in note, "the note does not say what the wave routes on"
    assert "not read" in note, "the note does not distinguish unread from empty"

    # THE CONTROL. A reachable server with genuinely no override: same routing, same empty
    # dict — and it must not be the same ANSWER, or the distinction above is decoration.
    ok_map, _layered, _notes, ok_note = _wave_start(_TierServer([]), mat)
    assert ok_map.reachable is True and ok_map.overrides == {}
    assert "unreachable" not in ok_note and "not read" not in ok_note
    assert (ok_map.reachable, ok_note) != (tier_map.reachable, note)


def test_an_override_naming_a_model_the_matrix_lacks_keeps_the_cell_packaged():
    """The server refuses such a map at write time; this is the belt behind it.

    Dropping the cell's rows would empty the cell, and an empty cell reads as an applied
    override while routing nothing — the same defect one level down, in the layer whose whole
    job is to not do that.
    """
    mat = _tiered_matrix()
    out, notes = m.apply_tier_overrides(mat, {("gbagent", "cheap"): "gpt-9-nobody-committed"})
    assert len(out.rows) == len(mat.rows), "the cell was emptied instead of left packaged"
    assert out.resolve(tier="cheap").winner.model == "qwen3.6:35b-a3b-coding-mtp-det"
    assert len(notes) == 1 and "carries no row for" in notes[0]
    assert "packaged rows for that cell stand" in notes[0]


def test_an_override_pins_one_cell_and_leaves_the_others_alone():
    """Layering, not replacing: a map that retuned cheap must not touch frontier."""
    mat = _tiered_matrix()
    out, notes = m.apply_tier_overrides(mat, {("gbagent", "cheap"): "qwen3-coder:30b"})
    assert notes == []
    assert [(r.harness, r.tier, r.model) for r in out.rows] == [
        ("gbagent", "cheap", "qwen3-coder:30b"), ("claude", "frontier", "opus")]
    assert out.resolve(tier="frontier").winner.model == "opus"
    assert out.path == mat.path


def test_tier_map_of_skips_a_cell_it_cannot_pin():
    """A payload is not a promise: a half-formed entry is dropped, not guessed at."""
    assert m.tier_map_of(None) == {}
    assert m.tier_map_of({}) == {}
    assert m.tier_map_of({"overrides": []}) == {}
    assert m.tier_map_of({"overrides": [
        {"harness": "gbagent", "tier": "cheap", "model": "qwen3-coder:30b"},
        {"harness": "", "tier": "cheap", "model": "x"},
        {"harness": "claude", "tier": "frontier", "model": ""},
        {"tier": "cheap", "model": "y"},
        "not a cell",
        None,
    ]}) == {("gbagent", "cheap"): "qwen3-coder:30b"}


def _two_model_matrix_file(tmp_path: Path) -> Path:
    """A committed matrix with one cell and two candidate models, so a pin is observable in
    the doctor's own resolution line. The packaged matrix cannot serve here: its only
    two-model cell pairs a verified row with a FAILED one, and the resolver drops failed rows,
    so a pin would read as a refusal rather than as a change of winner."""
    path = tmp_path / "matrix.toml"
    path.write_text("""
[[rows]]
harness = "gbagent"
model = "model-a"
vendor = "gbagent"
lane = "any"
tier = "cheap"
status = "unverified"
order = 1
cost_class = "local"
local = true

[[rows]]
harness = "gbagent"
model = "model-b"
vendor = "gbagent"
lane = "any"
tier = "cheap"
status = "unverified"
order = 9
cost_class = "local"
local = true
""", encoding="utf-8")
    return path


def test_doctor_says_which_tier_map_it_resolved_under(git_repo: Path, tmp_path: Path, monkeypatch):
    """The doctor promises its resolutions are what a spawn would give, so it must resolve
    UNDER the saved map and name it — a packaged answer printed beside a deployment that
    pinned something else is the doctor contradicting itself.

    Asserted on the RESOLUTION, not only on the `tier map` finding: the finding is built from
    the overrides it read, so it survives a doctor that reads the map and then resolves
    without it. Sabotage proved that — dropping `mat, _ = tier_map.apply(mat)` left the
    finding green and the answer wrong.
    """
    from gbfleet import doctor as doctor_mod

    def fake_read(client):
        return (None, m.Policy(), "profile: none; policy: none; measured cells: 0; "
                "tier map: 1 override(s)", {}, {}, {}, [],
                TierMap(overrides={("gbagent", "cheap"): "model-b"}))

    import gbfleet.mcp as mcp_mod
    monkeypatch.setattr(mcp_mod, "read_status", fake_read)
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (True, "")))
    matrix_path = str(_two_model_matrix_file(tmp_path))

    report = doctor_mod.run(repo=git_repo, out=io.StringIO(), server="http://gb.invalid",
                            api_key="k", project="p", matrix_path=matrix_path)
    by = {f.name: f for f in report.findings}
    assert "tier map" in by, "the doctor drew resolutions without saying what routed them"
    assert by["tier map"].status == "PASS"
    assert "gbagent/cheap = model-b" in by["tier map"].detail
    # THE POINT: the resolution beside it was drawn under the override.
    assert by["resolve cheap"].detail.startswith("gbagent:model-b"), (
        f"the doctor resolved on the packaged matrix while reporting an override: "
        f"{by['resolve cheap'].detail}")

    # Control: the same matrix with no override resolves to the packaged winner, so the
    # assertion above is about the pin and not about which row sorts first.
    monkeypatch.setattr(mcp_mod, "read_status", lambda client: (
        None, m.Policy(), "profile: none; policy: none; measured cells: 0; tier map: packaged",
        {}, {}, {}, [], TierMap()))
    plain = doctor_mod.run(repo=git_repo, out=io.StringIO(), server="http://gb.invalid",
                           api_key="k", project="p", matrix_path=matrix_path)
    plain_by = {f.name: f for f in plain.findings}
    assert plain_by["resolve cheap"].detail.startswith("gbagent:model-a")
    assert "no override" in plain_by["tier map"].detail


def test_doctor_without_a_server_does_not_present_the_packaged_matrix_as_the_tier_map(git_repo: Path):
    from gbfleet import doctor as doctor_mod
    report = doctor_mod.run(repo=git_repo, out=io.StringIO())
    by = {f.name: f for f in report.findings}
    assert by["tier map"].status == "UNKNOWN"
    assert "no server or key" in by["tier map"].detail


def test_doctor_separates_an_unread_tier_map_from_an_empty_one(git_repo: Path, monkeypatch):
    """The doctor's own copy of the absence rule: `no override` and `not read` are different
    findings, and the second must not be printed in the first's reassuring words."""
    from gbfleet import doctor as doctor_mod

    def fake_read(client):
        return (None, m.Policy(), "fleet_status unreachable (connection refused); resolving "
                "with no profile or policy and the packaged matrix — the tier map was not "
                "read, not empty", {}, {}, {}, [], TierMap(reachable=False))

    import gbfleet.mcp as mcp_mod
    monkeypatch.setattr(mcp_mod, "read_status", fake_read)
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (True, "")))
    report = doctor_mod.run(repo=git_repo, out=io.StringIO(), server="http://gb.invalid",
                            api_key="k", project="p")
    by = {f.name: f for f in report.findings}
    assert by["tier map"].status == "UNKNOWN"
    assert "unreachable" in by["tier map"].detail
    assert "never asked" in by["tier map"].remedy


# ---- THE CALLS: a correct layer nobody invokes is the defect this repo keeps shipping ---------


def test_cli_layers_the_map_onto_the_fleet_matrix_and_records_what_it_read(tmp_path: Path):
    """What `_apply_tier_map` does, driven rather than read: the Fleet's matrix is pinned and
    the map it was pinned by is kept, so a wave's routing can be explained afterwards.

    `matrix=None` means "--tier flags only, no resolver" and must stay None — loading one
    here would hand the run a resolver its caller deliberately did not ask for.
    """
    from gbfleet import cli as cli_mod

    tm = TierMap(overrides={("gbagent", "cheap"): "qwen3-coder:30b"})
    fleet = Fleet(repo=tmp_path, workspace=tmp_path, client=None,
                  launch_for=lambda *a, **k: None, matrix=_tiered_matrix())
    cli_mod._apply_tier_map(fleet, tm)
    assert fleet.tier_map is tm
    assert fleet.matrix is not None
    assert fleet.matrix.resolve(tier="cheap").winner.model == "qwen3-coder:30b"
    assert fleet.matrix.resolve(tier="frontier").winner.model == "opus"

    bare = Fleet(repo=tmp_path, workspace=tmp_path, client=None,
                 launch_for=lambda *a, **k: None, matrix=None)
    cli_mod._apply_tier_map(bare, tm)
    assert bare.matrix is None, "a run with no resolver was given one"
    assert bare.tier_map is tm


def test_both_mcp_entry_points_hand_the_tier_map_to_the_fleet():
    """THE CALL. `_apply_tier_map` is correct and driven above; this pins that the two
    processes that build a Fleet actually call it. Deleting either call leaves every other
    test in this file green and ships a supervisor that reads the tier map, prints it in the
    launch note, and then resolves without it — a correct function nobody calls, which in this
    repo means a wave that routes on the wheel while the operator believes they retuned it.
    """
    import inspect
    from gbfleet import cli as cli_mod

    for fn in (cli_mod._serve_stdio, cli_mod._serve_attached):
        src = inspect.getsource(fn)
        assert "_apply_tier_map(fleet, tier_map)" in src, (
            f"{fn.__name__} reads the tier map off read_preferences and never applies it")
        assert "cap_measured, tier_map = read_preferences(client)" in src, (
            f"{fn.__name__} no longer takes the tier map off the launch read")
    assert "tier_map.apply(fleet.matrix)" in inspect.getsource(cli_mod._apply_tier_map), (
        "_apply_tier_map records the map without layering it onto the matrix")


def test_the_until_loop_layers_the_tier_map_at_wave_start():
    """THE CALL, in the other wave-start path. `_loop` is where `gbfleet until` resolves a
    tier. Adding the map to its `read_preferences` unpack without layering it would leave
    `until` routing on the packaged matrix while `mcp` honoured the override — two supervisors
    on one release giving two answers, which is the cost the item's decision accepts only when
    the override is actually read.
    """
    import inspect
    from gbfleet.until import _loop

    src = inspect.getsource(_loop)
    assert "cap_measured, tier_map = read_preferences(supervisor)" in src, (
        "_loop no longer takes the tier map off the launch read")
    assert "tier_map.apply(matrix)" in src, "_loop reads the tier map and never applies it"
    assert "if matrix is not None:" in src, (
        "_loop must not load a matrix its caller deliberately left None")


def test_spawn_under_the_launch_profile_and_policy_explains_who_and_what_decided(fleet: Fleet, monkeypatch):
    """Criterion 6 through spawn: the profile's allowlist names no harness the matrix has, so
    even though `fake` is installed nothing spawns, and the refusal names the profile."""
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (r.harness == "fake", "not here")))
    fleet.profile = m.Profile(user="alex", defaults=("nobody",))
    out = _call(fleet, "spawn", tier="cheap", enrolment_code="WORKER-1")
    assert out.get("isError") and "your profile's defaults or excludes removed every row" in out["content"][0]["text"]
    assert fleet.children == []

    fleet.profile = m.Profile(user="alex", defaults=("fake", "ghost"), weights={"cost": 1.0})
    fleet.policy = m.Policy(local_only=True)
    out = _call(fleet, "spawn", tier="cheap", enrolment_code="WORKER-1")
    res = out["structuredContent"]["resolution"]
    assert res["profile"] == {"user": "alex", "defaults": ["fake", "ghost"], "weights": {"cost": 1.0}}
    assert res["dropped"]["policy"] == ["ghost:x (local_only; would have scored 0.60)"]
    assert res["winner"]["harness"] == "fake"


# ---- PR 3: measured cells are per lane and per tier, joined on the vendor (D7, criterion 11) --

def test_a_row_for_any_lane_reads_the_cell_of_the_lane_being_resolved_never_a_pooled_one():
    row = _row("gbagent", "q", vendor="gbagent", cost_class="local", local=True)
    prof = m.Profile(user="u", weights={"quality": 1.0})
    measured = {
        ("gbagent", "q", "backend", "cheap"): {"quality": m.Sample(1.0, 5)},
        ("gbagent", "q", "frontend", "cheap"): {"quality": m.Sample(0.0, 5)},
    }
    back = _matrix(row).resolve(tier="cheap", lane="backend", profile=prof, measured=measured, installed=ALL_INSTALLED)
    front = _matrix(row).resolve(tier="cheap", lane="frontend", profile=prof, measured=measured, installed=ALL_INSTALLED)
    none = _matrix(row).resolve(tier="cheap", profile=prof, measured=measured, installed=ALL_INSTALLED)
    assert back.explain()["winner"]["score"] == 1.0
    assert front.explain()["winner"]["score"] == 0.0
    assert none.explain()["winner"]["axes"]["quality"]["used"] is False, "no lane named: nothing pooled, unmeasured"


def test_measured_of_reads_the_servers_list_and_skips_axes_it_did_not_measure():
    got = m.measured_of([
        {"vendor": "gbagent", "model": "q", "lane": "backend", "tier": "cheap",
         "quality": {"value": 0.75, "n": 4}, "latency": {"value": 0.5, "n": 3, "median_seconds": 1800.0}},
        {"vendor": "undeclared", "model": "undeclared", "lane": "backend", "tier": "cheap",
         "quality": {"value": 1.0, "n": 1}, "latency": None},
        {"broken": True},
    ])
    assert got[("gbagent", "q", "backend", "cheap")] == {"quality": m.Sample(0.75, 4), "latency": m.Sample(0.5, 3)}
    assert got[("undeclared", "undeclared", "backend", "cheap")] == {"quality": m.Sample(1.0, 1)}
    assert len(got) == 2
    assert m.measured_of(None) == {}


def test_doctor_shows_measured_cells_per_lane_for_a_row_that_spans_lanes():
    row = _row("gbagent", "q", vendor="gbagent", cost_class="local", local=True)
    measured = {("gbagent", "q", "backend", "cheap"): {"quality": m.Sample(0.8, 5)},
                ("gbagent", "q", "frontend", "cheap"): {"quality": m.Sample(0.2, 2)}}
    lines = m.doctor_lines(_matrix(row), ALL_INSTALLED, None, None, measured)
    detail = next(d for n, _, d in lines if n == "matrix gbagent:q")
    assert "quality/backend 0.80 (n=5)" in detail and "quality/frontend 0.20 (n=2, unmeasured)" in detail


# ---- PR 3: the Qwen Code adapter (D13, criterion 16) -----------------------------------------

def test_qwen_code_is_registered_and_its_matrix_row_is_verified_by_a_named_walk_with_no_model():
    from gbfleet.adapters import ADAPTERS
    assert "qwen-code" in ADAPTERS and ADAPTERS["qwen-code"].binary == "qwen"
    rows = [r for r in m.load().rows if r.harness == "qwen-code"]
    assert rows and rows[0].status == "verified" and rows[0].latest.item == "GRPH-731"
    assert rows[0].model == "", (
        "qwen 0.23.0 silently replaces an unknown -m with its default; a named model here would be unenforced")
    assert "qwen-code" not in m.unregistered_adapter_files()


def test_qwen_code_launch_keeps_the_seat_out_of_argv_and_the_worktree_and_rewrites_it_to_httpurl(git_repo: Path, tmp_path: Path):
    from gbfleet.adapters import ADAPTERS, Tuning
    from gbfleet.seat import Seat
    from gbfleet.worktree import create

    seat = Seat(code="WORKER-7F3K", server_url="https://gb.invalid", api_key="gbk_secret")
    tree = create(git_repo, tmp_path / "w-qwen", "wave", "1")
    instruction = tmp_path / "instruction.txt"
    instruction.write_text("register with WORKER-7F3K")
    launch = ADAPTERS["qwen-code"].launch(seat, tree, instruction, Path("/usr/bin/true"), model="qwen3.7-plus",
                                          tuning=Tuning(turns="40"))
    joined = " ".join(launch.argv)
    assert "WORKER-7F3K" not in joined and "gbk_secret" not in joined
    assert launch.stdin_file == instruction, "the instruction, and so the code, arrives on stdin"
    assert "--mcp-config" in launch.argv and "--allowed-mcp-server-names" in launch.argv and "graphban" in launch.argv
    assert launch.argv[launch.argv.index("-m") + 1] == "qwen3.7-plus"
    assert launch.argv[launch.argv.index("--max-session-turns") + 1] == "40"
    assert "--bare" not in launch.argv, "--bare drops the model-provider config and the child dies at once"
    assert not str(launch.seat_path).startswith(str(tree.path)), "the seat file lives outside the worktree"
    server = launch.config["mcpServers"]["graphban"]
    assert server == {"httpUrl": "https://gb.invalid/api/mcp", "headers": {"X-API-Key": "gbk_secret"}}
    assert "url" not in server and "type" not in server, "the generic shape is accepted and never connects (measured)"


def test_qwen_code_names_its_exit_codes_and_refuses_an_unsupported_knob():
    from gbfleet.adapters import ADAPTERS, Support, parse_version
    a = ADAPTERS["qwen-code"]
    assert "budget" in a.exit_meaning(55) and "max-wall-time" in a.exit_meaning(55)
    assert a.exit_meaning(0) == "finished"
    assert a.support.permits(parse_version("0.23.0")) and not a.support.permits(parse_version("0.22.9"))
    assert not a.support.permits(parse_version("1.0.0"))
    assert a.tuning == frozenset({"turns"}), "only the turn budget; effort/fallback/window are other vendors' knobs"
    assert a.known_models(Path("/usr/bin/true")) is None, "cannot be asked, and a wrong -m is not refused by the binary either"
    assert a.debug_argv(Path("/tmp/x")) == [], "-d writes to stderr; a path cannot be honoured, so say cannot"


# ---- fix: the doctor resolves under the profile the server serves, as a spawn would ----------

def test_doctor_resolves_under_the_servers_profile_policy_and_measured_cells(git_repo: Path, monkeypatch):
    from gbfleet import doctor as doctor_mod

    def fake_read(client):
        return (m.Profile(user="alex", defaults=("gbagent", "claude"), weights={"cost": 1.0}),
                m.Policy(local_only=True), "profile alex (2 default(s)); policy on; measured cells: 1",
                {("gbagent", "qwen3.6:35b-a3b-coding-mtp-det", "backend", "cheap"): {"quality": m.Sample(0.8, 5)}},
                # PRD-38 D9: the same cell split by difficulty band, printed beside the pooled
                # rate. Shown to a person; never read by the resolver.
                {("gbagent", "qwen3.6:35b-a3b-coding-mtp-det", "backend", "cheap"):
                    {"S": m.Sample(1.0, 2), "L": m.Sample(0.67, 3)}},
                {},
                [],
                TierMap())
    import gbfleet.mcp as mcp_mod
    monkeypatch.setattr(mcp_mod, "read_status", fake_read)
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (True, "")))
    report = doctor_mod.run(repo=git_repo, out=io.StringIO(), server="http://gb.invalid", api_key="k", project="p")
    by = {f.name: f for f in report.findings}
    assert by["matrix preferences"].status == "PASS" and "profile alex" in by["matrix preferences"].detail
    assert "profile alex" in by["resolve cheap"].detail, "the resolution line names whose profile decided"
    row_line = by["matrix gbagent:qwen3.6:35b-a3b-coding-mtp-det"].detail
    assert "quality/backend 0.80 (n=5)" in row_line
    # The pooled 0.80 could be five doc fixes. The bands are what say it was not.
    assert "bands L 0.67 (n=3), S 1.00 (n=2)" in row_line
    assert "local_only" in by["resolve frontier"].detail or by["resolve frontier"].status == "UNKNOWN", (
        "a local_only policy must show on the frontier resolution: every frontier row is cloud")


def test_doctor_without_a_server_says_the_resolutions_assume_nothing(git_repo: Path):
    from gbfleet import doctor as doctor_mod
    report = doctor_mod.run(repo=git_repo, out=io.StringIO())
    by = {f.name: f for f in report.findings}
    assert by["matrix preferences"].status == "UNKNOWN" and "no profile" in by["matrix preferences"].detail
    assert by["baseline suggestions"].status == "UNKNOWN"
    assert "not looked up" in by["baseline suggestions"].detail


def test_doctor_prints_probe_suggestions_from_fleet_status(git_repo: Path, monkeypatch):
    """9. A suggestion on the page must also appear in doctor. Sabotage: skip
    `_probe_suggestion_lines` and this finding is missing."""
    from gbfleet import doctor as doctor_mod

    def fake_read(client):
        return (None, m.Policy(), "profile: none; policy: none; measured cells: 0",
                {}, {}, {},
                [{"vendor": "acme", "model": "nova", "binary_version": "1.0.0",
                  "trigger": "new_row", "n": 1}],
                TierMap())
    import gbfleet.mcp as mcp_mod
    monkeypatch.setattr(mcp_mod, "read_status", fake_read)
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (True, "")))
    report = doctor_mod.run(repo=git_repo, out=io.StringIO(), server="http://gb.invalid",
                            api_key="k", project="p")
    hit = next(f for f in report.findings if f.name == "baseline acme:nova")
    assert hit.status == "PASS"
    assert "new_row" in hit.detail
    assert "person starting it" in hit.detail
    assert "gbfleet bench run --suite template --adapter acme:nova" in hit.detail


def test_doctor_empty_probe_suggestions_are_none_only_after_a_lookup(
        git_repo: Path, monkeypatch):
    from gbfleet import doctor as doctor_mod

    def fake_read(client):
        return (None, m.Policy(), "profile: none; policy: none; measured cells: 0",
                {}, {}, {}, [], TierMap())
    import gbfleet.mcp as mcp_mod
    monkeypatch.setattr(mcp_mod, "read_status", fake_read)
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (True, "")))
    report = doctor_mod.run(repo=git_repo, out=io.StringIO(), server="http://gb.invalid",
                            api_key="k")
    by = {f.name: f for f in report.findings}
    assert by["baseline suggestions"].status == "PASS"
    assert by["baseline suggestions"].detail == "none"


# ---- GRPH-732: the child is told what to declare, because only the supervisor knows ------------

def test_a_grok_declaration_carries_one_vendor_spelling():
    """GRPH-1120. The shipped rows already say xai. A row, or the harness-name
    fallback, that still says `grok` must not be what a new capability row records.
    Removing the fold leaves `vendor: grok` here and the same-vendor gate green."""
    from gbfleet.adapters import canonical_vendor
    from gbfleet.adapters.grok import Grok

    assert Grok.vendor == "xai"
    assert canonical_vendor("grok") == "xai"
    assert canonical_vendor("xai") == "xai"
    assert canonical_vendor("grok-4.7") == "xai"
    assert canonical_vendor("anthropic") == "anthropic"
    # GRPH-1090: every adapter name folds onto the company its matrix row records.
    # An unknown string, and a model id that only starts with another vendor's
    # name, are returned as given.
    assert canonical_vendor("claude") == "anthropic"
    assert canonical_vendor("agy") == "google"
    assert canonical_vendor("qwen-code") == "alibaba"
    assert canonical_vendor("dsh") == "deepseek"
    assert canonical_vendor("cursor-agent") == "cursor"
    assert canonical_vendor("codex") == "openai"
    assert canonical_vendor("gbagent") == "gbagent"
    assert canonical_vendor("acme-labs") == "acme-labs"
    assert canonical_vendor("claude-opus-4-6-thinking") == "claude-opus-4-6-thinking"
    # GRPH-2295: agy's packaged hydrogen model ids are Google, as the backend folds them.
    # Sabotage: drop the `gemini-4-hydrogen-` fold and these stay themselves.
    assert canonical_vendor("gemini-4-hydrogen-high") == "google"
    assert canonical_vendor("gemini-4-hydrogen-xhigh") == "google"
    assert m.vendor_of("claude", _matrix()) == "anthropic", \
        "no row: the harness name is still Anthropic"
    assert m.declaration("grok", "grok-4.7", "frontier")["vendor"] == "xai"
    stale = _matrix(_row("grok", "grok-4.7", vendor="grok", tier="frontier",
                         cost_class="frontier"))
    assert m.declaration("grok", "grok-4.7", "frontier", stale)["vendor"] == "xai"
    assert m.vendor_of("grok", _matrix()) == "xai", "no row: the harness name is still xAI"


def test_declaration_names_the_vendor_from_the_matrix_and_only_a_named_model():
    assert m.declaration("claude", "opus", "frontier") == {"vendor": "anthropic", "model": "opus", "tier": "frontier"}
    assert m.declaration("qwen-code") == {"vendor": "alibaba", "tier": "cheap"}, "no model: a vendor default is unknowable here"
    assert m.declaration("gbagent", "qwen3.6:35b-a3b-coding-mtp-det") == {"vendor": "gbagent", "model": "qwen3.6:35b-a3b-coding-mtp-det", "tier": "cheap"}
    assert m.declaration("claude", "opus") == {"vendor": "anthropic", "model": "opus", "tier": "frontier"}, "two rows, one tier"
    assert m.declaration("claude") == {"vendor": "anthropic"}, "opus is frontier and sonnet cheap: no single tier, so none declared"
    assert m.declaration("nobody", "x") == {"vendor": "nobody", "model": "x"}, "an unknown harness declares itself"


def test_the_instruction_carries_the_declaration_beside_the_code_and_the_code_still_parses():
    from gbagent import cli as gbagent_cli
    from gbfleet.seat import Seat, instruction_for
    seat = Seat(code="WORKER-7F3K", server_url="https://gb.invalid", api_key="k", item="GRPH-1",
                declare={"vendor": "alibaba", "tier": "cheap"})
    text = instruction_for(seat, Path("/w"), "gb/x-1")
    assert 'capabilities={"tier": "cheap", "vendor": "alibaba"}' in text
    assert "enrolment_code='WORKER-7F3K'" in text and "branch='gb/x-1'" in text
    assert gbagent_cli.enrolment_code(text) == "WORKER-7F3K", "gbagent reads the code out of this text; the clause must not disturb it"
    bare = instruction_for(Seat(code="WORKER-7F3K", server_url="https://gb.invalid", api_key="k"), Path("/w"), "gb/x-1")
    assert "capabilities" not in bare, "no declaration, no clause — the old text byte for byte"


def test_spawn_hands_the_child_a_seat_that_declares_what_was_launched(git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch):
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (True, "")))
    seen_seats = []

    def launch_for(name, model="", tuning=None):
        inner = _factory(scripts, "works_then_waits", adapter="fake")

        def factory(seat, tree, instruction_file, debug_file=None):
            seen_seats.append(seat)
            return inner(seat, tree, instruction_file, debug_file)
        return factory

    rows = (_row("fake", "qwen-local", vendor="fakeco", cost_class="local", local=True, status="verified", evidence=[EV]),)
    f = Fleet(repo=git_repo, workspace=tmp_path / "ws", client=_server(tmp_path / "ws"), launch_for=launch_for,
              matrix=_matrix(*rows))
    _call(f, "spawn", tier="cheap", enrolment_code="WORKER-1")
    assert seen_seats and seen_seats[0].declare == {"vendor": "fakeco", "model": "qwen-local", "tier": "cheap"}
    _call(f, "spawn", adapter="fake", enrolment_code="WORKER-2")
    assert seen_seats[1].declare == {"vendor": "fakeco", "tier": "cheap"}, "explicit adapter, no model named: vendor and the row's one tier"


def test_until_hands_its_bound_worker_a_seat_that_declares_the_resolved_harness(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    from gbfleet.until import run
    from tests.test_until import _clients, KEY

    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (r.harness == "fake", "not here")))
    workspace = tmp_path / "ws"
    seats: list = []

    def launch_for(name, model=""):
        inner = _factory(scripts, "works_then_exits", adapter=name)

        def factory(seat, tree, instruction_file, debug_file=None):
            seats.append((seat.declare, Path(instruction_file).read_text(encoding="utf-8")))
            return inner(seat, tree, instruction_file, debug_file)
        return factory

    planner, supervisor = _clients(workspace, clusters=1, cluster_items=[["GRPH-7"]], delegations=[])
    mat = _matrix(_row("fake", "qwen-local", vendor="fakeco", cost_class="local", local=True))
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        request="cheap", tiers=TierTable(), launch_for=launch_for, matrix=mat,
    )
    assert result.spawned == 1, result.detail
    declare, text = seats[0]
    assert declare == {"vendor": "fakeco", "model": "qwen-local", "tier": "cheap"}
    assert 'capabilities={"model": "qwen-local", "tier": "cheap", "vendor": "fakeco"}' in text


# ---- S5: the matrix loses `role` (GRPH-758) --------------------------------------------------

def test_a_matrix_toml_row_carrying_role_loads_and_the_deprecation_note_is_returned(tmp_path: Path):
    """S5 sabotage 1: a TOML row with `role` still loads, but the load carries a deprecation note."""
    p = tmp_path / "m.toml"
    p.write_text('[[rows]]\nharness="gbagent"\nmodel="x"\nvendor="g"\nlane="any"\nrole="worker"\n'
                 'tier="cheap"\nstatus="unverified"\norder=1\ncost_class="cheap"\nlocal=false\nevidence=[]\n')
    mat, notes = m.load_with_notes(p)
    assert len(mat.rows) == 1
    assert any("role" in n.lower() and "deprecat" in n.lower() for n in notes), f"expected deprecation note, got {notes}"


def test_spawn_with_role_parameter_spawns_and_the_reply_carries_the_deprecation_note(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """S5 sabotage 2: spawn(role="reviewer") spawns, the reply carries the note, and the chosen
    row is the one `tier` picks (not the one `role` would have picked, since role is gone)."""
    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (True, "")))
    seen: list[tuple[str, str]] = []

    def launch_for(name, model="", tuning=None):
        seen.append((name, model))
        return _factory(scripts, "works_then_waits", adapter="fake")

    # Two rows, same tier: one would have been "worker", one "reviewer" under the old schema.
    # After S5, both are just tier=frontier, and the resolver picks by score/order, not role.
    rows = (_row("fake", "anth", vendor="anthropic", tier="frontier", cost_class="frontier"),
            _row("fake", "xai", vendor="xai", tier="frontier", cost_class="frontier", order=2))
    f = Fleet(repo=git_repo, workspace=tmp_path / "ws", client=_server(tmp_path / "ws"), launch_for=launch_for,
              matrix=_matrix(*rows))
    out = _call(f, "spawn", tier="frontier", role="reviewer", enrolment_code="WORKER-1")
    got = out["structuredContent"]
    # The spawn succeeded
    assert seen == [("fake", "anth")], f"expected the first row by order, got {seen}"
    # The reply carries a deprecation note
    assert got.get("role_deprecated"), "spawn with role= must say role is deprecated"


def test_doctor_output_contains_no_reviewer_and_no_cross_vendor(git_repo: Path, monkeypatch):
    """S5 sabotage 3: doctor output contains no `reviewer` and no `cross_vendor`."""
    import io
    from gbfleet import doctor as doctor_mod

    monkeypatch.setattr(m, "installed_checker", lambda *a, **k: (lambda r: (True, "")))
    report = doctor_mod.run(repo=git_repo, out=io.StringIO())
    output = io.StringIO()
    report.render(output)
    text = output.getvalue()
    # No "reviewer" as a role label (the word may appear in "reviewer_cross_vendor" policy name, so check both)
    assert "reviewer/" not in text, "doctor must not print role=reviewer resolutions"
    assert "cross_vendor" not in text, "doctor must not print reviewer_cross_vendor policy"
