"""GRPH-1247 (Capacity S1): a vendor limit marks the adapter exhausted and the wave goes on,
or ends `capacity` — never `cap`, never the old `vendor_limit`."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import entitlements as ent
from gbfleet import observe
from gbfleet.matrix import Policy
from gbfleet.spawn import VendorLimit
from gbfleet.supervisor import Limits, Wave
from gbfleet.tiers import TierTable
from gbfleet.until import Report, _next_record, _skip_exhausted, run
from gbfleet.until_delegate import _live_lane

from tests.test_capacity_ledger import _tap
from tests.test_matrix import _matrix, _row
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

SAID = "You've hit your limit · resets 12:20pm (America/New_York)"


def _limited(seat, tree, instruction_file, debug_file=None):
    raise VendorLimit("out of quota", adapter="fake", said=SAID)


def test_no_candidate_left_ends_the_wave_capacity_and_quotes_the_reset(
    git_repo: Path, tmp_path: Path, state: Path,
):
    """Sabotage: delete the `CapError("capacity")` raise in `failover` and this comes back
    `vendor_limit`."""
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, cluster_items=[["GRPH-7"]])
    result = run(
        git_repo, _limited, planner, supervisor, api_key=KEY, server="http://gb.invalid",
        adapter="fake", state=state, workspace=workspace, poll=0, sleep=lambda _: None,
        empty_ticks=1, limits=Limits(max_workers=1),
    )
    assert result.reason == "capacity"
    assert result.reason != "cap"
    assert result.exit == 1
    payload = result.as_json()
    assert [e["adapter"] for e in payload["exhausted"]] == ["fake"]
    assert payload["exhausted"][0]["said"] == SAID
    assert payload["exhausted"][0]["seen_at"] > 0


def test_exhausted_is_always_in_the_terminal_json():
    assert Report(ok=True, reason="idle", exit=0).as_json()["exhausted"] == []


def _sub(name, vendor="claude", handle=None):
    return ent.Entitlement(name, vendor, "subscription", handle or f"/cfg/{name}")


def _ent(name, kind, vendor="claude", handle=None):
    if kind == "subscription":
        return ent.Entitlement(name, vendor, kind, handle or f"/cfg/{name}")
    if kind == "api_key":
        return ent.Entitlement(name, vendor, kind, handle or f"KEY_{name}")
    return ent.Entitlement(name, vendor, kind, handle or "")


def _registry(*rows):
    return {r["id"]: r for r in rows}


def test_the_later_record_in_file_is_chosen_when_its_reset_is_sooner():
    """Sabotage: iterate file order in `_next_record` and the sooner-reset record is never first."""
    wave = Wave()
    wave.records = [_sub("first"), _sub("second")]
    wave.entitlements = {"claude": ["first", "second"]}
    wave.entitlement_registry = _registry(
        {"id": "first", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "available"},
         "next_reset_at": "2026-06-02T12:00:00+00:00"},
        {"id": "second", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "available"},
         "next_reset_at": "2026-06-01T12:00:00+00:00"},
    )
    record, registered = _next_record(wave, "claude", None)
    assert registered and record.name == "second"


def test_available_is_chosen_before_unknown_even_when_unknown_resets_sooner():
    """Sabotage: sort on reset before headroom state and an unknown with a sooner reset wins."""
    wave = Wave()
    wave.records = [_sub("unk"), _sub("avail")]
    wave.entitlements = {"claude": ["unk", "avail"]}
    wave.entitlement_registry = _registry(
        {"id": "avail", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "available"},
         "next_reset_at": "2026-06-02T12:00:00+00:00"},
        {"id": "unk", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "unknown"},
         "next_reset_at": "2026-06-01T12:00:00+00:00"},
    )
    record, registered = _next_record(wave, "claude", None)
    assert registered and record.name == "avail"


def test_subscription_is_chosen_before_api_key_and_local_at_same_headroom():
    """Sabotage: use file order only and the last-listed local record is never first."""
    wave = Wave()
    wave.records = [
        _ent("local", "local"),
        _ent("key", "api_key"),
        _ent("sub", "subscription"),
    ]
    wave.entitlements = {"claude": ["local", "key", "sub"]}
    reset = "2026-06-01T12:00:00+00:00"
    wave.entitlement_registry = _registry(
        {"id": "local", "vendor": "claude", "kind": "local",
         "headroom": {"state": "available"}, "next_reset_at": reset},
        {"id": "key", "vendor": "claude", "kind": "api_key",
         "headroom": {"state": "available"}, "next_reset_at": reset},
        {"id": "sub", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "available"}, "next_reset_at": reset},
    )
    record, registered = _next_record(wave, "claude", None)
    assert registered and record.name == "sub"


def test_next_record_sorts_available_then_rung_then_reset_then_file():
    """One pin on the full `_record_sort_key` ordering among four non-exhausted records."""
    wave = Wave()
    wave.records = [
        _ent("later_sub", "subscription"),
        _ent("key", "api_key"),
        _ent("unk", "subscription"),
        _ent("sooner_sub", "subscription"),
    ]
    wave.entitlements = {"claude": [r.name for r in wave.records]}
    wave.entitlement_registry = _registry(
        {"id": "later_sub", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "available"},
         "next_reset_at": "2026-06-03T12:00:00+00:00"},
        {"id": "key", "vendor": "claude", "kind": "api_key",
         "headroom": {"state": "available"},
         "next_reset_at": "2026-06-01T12:00:00+00:00"},
        {"id": "unk", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "unknown"},
         "next_reset_at": "2026-06-01T12:00:00+00:00"},
        {"id": "sooner_sub", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "available"},
         "next_reset_at": "2026-06-02T12:00:00+00:00"},
    )
    record, registered = _next_record(wave, "claude", None)
    assert registered and record.name == "sooner_sub"


def test_exhausted_records_stay_skipped_with_a_registry():
    wave = Wave()
    wave.records = [_sub("a"), _sub("b")]
    wave.exhausted["a"] = {"entitlement": "a", "adapter": "claude", "vendor": "claude",
                             "said": "limit", "seen_at": 0}
    wave.entitlements = {"claude": ["a", "b"]}
    wave.entitlement_registry = _registry(
        {"id": "a", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "available"}, "next_reset_at": None},
        {"id": "b", "vendor": "claude", "kind": "subscription",
         "headroom": {"state": "available"}, "next_reset_at": None},
    )
    record, _ = _next_record(wave, "claude", None)
    assert record.name == "b"


def test_without_a_registry_file_order_is_unchanged():
    wave = Wave()
    wave.records = [_sub("a"), _sub("b")]
    record, _ = _next_record(wave, "claude", None)
    assert record.name == "a"


def test_an_exhausted_adapter_is_dropped_from_resolution():
    wave = Wave()
    wave.vendor_out["claude"] = SAID
    check = _skip_exhausted(wave, lambda row: (True, ""))
    ok, why = check(SimpleNamespace(harness="claude"))
    assert not ok and "12:20pm" in why
    assert check(SimpleNamespace(harness="codex")) == (True, "")


def test_a_limit_continues_on_the_next_candidate_and_never_returns_to_the_exhausted_one(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Sabotage: drop `_skip_exhausted` from `next_candidate` and the matrix hands the same
    winner back, so `asked` repeats the first harness and the wave ends `capacity`."""
    from gbfleet import matrix as matrix_mod
    from tests.test_supervisor import _factory

    monkeypatch.setattr(matrix_mod, "installed_checker", lambda *a, **k: (lambda row: (True, "")))
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7"]], workers=0,
    )
    asked: list[str] = []
    good = _factory(scripts, "works_then_exits")

    def launch_for(adapter: str, model: str):
        asked.append(adapter)
        return _limited if len(asked) == 1 else good

    result = run(
        git_repo, good, planner, supervisor, api_key=KEY, server="http://gb.invalid",
        adapter="fake", state=state, workspace=workspace, poll=0, sleep=lambda _: None,
        empty_ticks=1, request="cheap", limits=Limits(max_workers=1),
        launch_for=launch_for, matrix=matrix_mod.load(),
    )
    assert result.reason != "capacity", result.detail
    assert result.spawned == 1
    assert len(asked) == 2 and asked[0] != asked[1]
    assert not result.wave.failures
    assert [e["adapter"] for e in result.as_json()["exhausted"]] == [asked[0]]


def test_a_child_with_a_spend_record_reports_spend_to_the_headroom_ledger(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """GRPH-1477. Sabotage: drop `_report_child_spend` in `_report_exits` and `spend` is missing."""
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, cluster_items=[["GRPH-7"]], workers=0)
    events, _ = _tap(planner)
    run(
        git_repo, _factory(scripts, "reports_its_tokens", adapter="gbagent"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="gbagent",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1), entitlements={"gbagent": ["ent-1"]},
    )
    spend = [e for e in events if e["event"] == "spend"]
    assert spend and spend[0]["id"] == "ent-1" and spend[0]["tokens"] == 1100
    assert [e["event"] for e in events if e["event"] != "spend"][:2] == ["spawn_start", "registered"]


def test_a_child_without_a_spend_record_sends_no_spend_event(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, clusters=1, cluster_items=[["GRPH-7"]], workers=0)
    events, _ = _tap(planner)
    run(
        git_repo, _factory(scripts, "works_then_exits", adapter="gbagent"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="gbagent",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1), entitlements={"gbagent": ["ent-1"]},
    )
    assert "spend" not in [e["event"] for e in events]


def _limited_as(name):
    def factory(seat, tree, instruction_file, debug_file=None):
        raise VendorLimit("out of quota", adapter=name, said=f"{name}: {SAID}")
    return factory


def _pinned(git_repo, tmp_path, state, factories, asked, **kw):
    """A run with `cheap` and `frontier` pinned, asking for cheap."""
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7"]], workers=0, **kw)

    def launch_for(adapter: str, model: str, **_):
        asked.append(adapter)
        return factories[adapter]

    return planner, lambda **more: run(
        git_repo, factories["fake"], planner, supervisor, api_key=KEY,
        server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
        poll=0, sleep=lambda _: None, empty_ticks=1, request="cheap",
        limits=Limits(max_workers=1), launch_for=launch_for,
        tiers=TierTable.parse(["cheap=qwen-code:q1", "frontier=grok:g1"]), **more)


def test_a_pinned_tier_moves_to_another_lane_when_its_account_is_spent(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Sabotage: return early from `failover` when `want in tiers.lanes` (no `next_lane`) and
    this ends `capacity`."""
    moved: list[dict] = []
    good = _factory(scripts, "works_then_exits")
    asked: list[str] = []
    _, go = _pinned(git_repo, tmp_path, state,
                    {"qwen-code": _limited_as("qwen-code"), "grok": good, "fake": good}, asked)
    with observe.listening(lambda e, f: e == "failover" and moved.append(f)):
        result = go()
    assert result.reason != "capacity", result.detail
    assert result.spawned == 1
    assert asked.count("qwen-code") == 1 and "grok" in asked
    assert [(m["left"], m["taken"]) for m in moved] == [("qwen-code:q1", "grok:g1")]


def test_every_lane_spent_ends_capacity_naming_each_and_notifies_once(
    git_repo: Path, tmp_path: Path, state: Path,
):
    """Sabotage: drop the `_say_spent` call and `notices` is empty."""
    factories = {n: _limited_as(n) for n in ("qwen-code", "grok", "fake")}
    notices: list[dict] = []
    _, go = _pinned(git_repo, tmp_path, state, factories, [])
    result = go(on_notice=notices.append)
    assert result.reason == "capacity"
    for name in factories:
        assert f"{name}: {name}: {SAID}" in result.detail
    assert len(notices) == 1
    assert "GRPH-7" in [o["item"] for o in notices[0]["open"]]
    assert "qwen-code is out of quota" in notices[0]["reason"] and SAID in notices[0]["reason"]


def test_a_spent_lane_is_not_picked_for_a_later_spawn_or_review():
    """Sabotage: test only `is_dead` in `_live_lane` and the spent lane comes back."""
    wave = Wave()
    wave.vendor_out["fake"] = SAID
    tiers = TierTable.parse(["cheap=qwen-code:q1", "frontier=grok:g1"])
    got = _live_lane(wave, ("fake", ""), "own", adapter="fake", tiers=tiers,
                     launch_for=lambda a, m, **_: a, launch_factory="own")
    assert got[0] == "qwen-code"
    wave.vendor_out.update({"qwen-code": SAID, "grok": SAID})
    got = _live_lane(wave, ("fake", ""), "own", adapter="fake", tiers=tiers,
                     launch_for=lambda a, m, **_: a, launch_factory="own")
    assert got[1][0] == "fake"  # nothing usable: the spawn then ends `capacity`


def test_a_line_drain_sends_the_spent_notice_once_across_restarts(monkeypatch):
    """Sabotage: drop the `last_notice` comparison and the second cycle sends again."""
    from gbfleet import service as service_mod
    from gbfleet import until_notices

    kept: dict = {}
    monkeypatch.setattr(until_notices, "service_drain", lambda prd: {"service": "s"})
    monkeypatch.setattr(service_mod, "last_notice", lambda n: kept.get(n))
    monkeypatch.setattr(service_mod, "record_notice", kept.__setitem__)
    wave = Wave()
    wave.vendor_out["qwen-code"] = SAID
    send = lambda: until_notices.notify_spent_account(None, wave, None, ["GRPH-7"])
    assert send() is not None
    assert send() is None


def _set_policy(monkeypatch, policy):
    from gbfleet import mcp

    real = mcp.read_preferences

    def patched(client):
        got = real(client)
        return (got[0], policy, *got[2:])

    monkeypatch.setattr(mcp, "read_preferences", patched)


@pytest.mark.parametrize("matrix", [
    pytest.param(None, id="no-matrix"),
    pytest.param(_matrix(_row("qwen-code", "q1", local=True),
                         _row("grok", "grok-4.7"), _row("fake", "f")), id="unmatched-pin"),
    pytest.param(_matrix(_row("qwen-code", "q1", local=True),
                         _row("grok", "", local=True), _row("fake", "f")), id="default-only"),
])
def test_local_only_requires_a_known_local_fallback(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch, matrix,
):
    """Sabotage: allow unknown locality and the spent pin launches grok:g1."""
    _set_policy(monkeypatch, Policy(local_only=True))
    good = _factory(scripts, "works_then_exits")
    asked: list[str] = []
    _, go = _pinned(git_repo, tmp_path, state,
                    {"qwen-code": _limited_as("qwen-code"), "grok": good, "fake": good}, asked)
    result = go(model="f", matrix=matrix)
    assert asked == ["qwen-code"]
    assert result.reason == "capacity"
    assert result.spawned == 0


def test_local_only_skips_cloud_and_uses_a_known_local_adapter(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    _set_policy(monkeypatch, Policy(local_only=True))
    good = _factory(scripts, "works_then_exits")
    asked: list[str] = []
    _, go = _pinned(git_repo, tmp_path, state,
                    {"qwen-code": _limited_as("qwen-code"), "grok": good, "fake": good}, asked)
    matrix = _matrix(_row("qwen-code", "q1", local=True),
                     _row("grok", "g1"), _row("fake", "f", local=True))
    moved: list[dict] = []
    with observe.listening(lambda e, f: e == "failover" and moved.append(f)):
        result = go(model="f", matrix=matrix)
    assert asked == ["qwen-code"]
    assert [event["taken"] for event in moved] == ["fake:f"]
    assert result.spawned == 1
    assert result.reason != "capacity"


def test_pinned_failover_does_not_take_a_harness_policy_forbids(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Sabotage: drop the policy check in `_live_lane` and grok is launched.

    The bounce at 68a30c60: `allowed_harnesses=("qwen-code",)` still failed over to grok.
    """
    _set_policy(monkeypatch, Policy(allowed_harnesses=("qwen-code",)))
    good = _factory(scripts, "works_then_exits")
    asked: list[str] = []
    _, go = _pinned(git_repo, tmp_path, state,
                    {"qwen-code": _limited_as("qwen-code"), "grok": good, "fake": good}, asked)
    result = go()
    assert "grok" not in asked and "fake" not in asked, asked
    assert result.reason == "capacity", result.detail
    assert result.spawned == 0


def test_pinned_failover_still_takes_an_allowed_alternate(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Policy that still allows grok must not block the unrestricted failover."""
    _set_policy(monkeypatch, Policy(allowed_harnesses=("qwen-code", "grok")))
    good = _factory(scripts, "works_then_exits")
    asked: list[str] = []
    _, go = _pinned(git_repo, tmp_path, state,
                    {"qwen-code": _limited_as("qwen-code"), "grok": good, "fake": good}, asked)
    result = go()
    assert result.reason != "capacity", result.detail
    assert "grok" in asked and "fake" not in asked, asked
    assert result.spawned == 1


def test_policy_filters_later_selection_and_every_forbidden_alternate():
    """Sabotage: skip policy in `_live_lane` and a spent fake lane comes back as grok."""
    wave = Wave()
    wave.vendor_out["fake"] = SAID
    tiers = TierTable.parse(["cheap=qwen-code:q1", "frontier=grok:g1"])
    launch = lambda a, m, **_: a  # noqa: E731
    allowed = Policy(allowed_harnesses=("qwen-code",))
    got = _live_lane(wave, ("fake", ""), "own", adapter="fake", tiers=tiers,
                     launch_for=launch, launch_factory="own", policy=allowed)
    assert got[0] == "qwen-code"
    none_left = Policy(allowed_harnesses=("fake",))
    got = _live_lane(wave, ("fake", ""), "own", adapter="fake", tiers=tiers,
                     launch_for=launch, launch_factory="own", policy=none_left)
    assert got[1][0] == "fake"


def test_a_review_does_not_fall_back_onto_a_forbidden_harness(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Sabotage: drop policy from review failover `next_lane` and qwen-code reviews GRPH-9."""
    _set_policy(monkeypatch, Policy(allowed_harnesses=("fake",)))
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, clusters=0, cluster_items=[],
        review=[{"id": "GRPH-9", "status": "review", "claimed_by": "GRPH-A1",
                 "review_claimed_by": "",
                 "evidence": [{"kind": "test", "engine": "suite_green"}]}],
        workers=0,
    )
    asked: list[str] = []
    good = _factory(scripts, "works_then_exits")

    def launch_for(adapter: str, model: str, **_):
        asked.append(adapter)
        return good

    result = run(
        git_repo, _limited_as("fake"), planner, supervisor, api_key=KEY,
        server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
        poll=0, sleep=lambda _: None, empty_ticks=1, limits=Limits(max_workers=1),
        launch_for=launch_for,
        tiers=TierTable.parse(["cheap=qwen-code:q1", "frontier=grok:g1"]),
    )
    assert "grok" not in asked and "qwen-code" not in asked, asked
    assert result.spawned == 0
    assert result.reason == "capacity", result.detail


def test_a_later_review_skips_a_forbidden_lane_after_the_adapter_is_spent(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Sabotage: drop policy from the review `_live_lane` call and grok is asked.

    cheap is not pinned, so the build starts on `--adapter fake`. After that account is
    spent, the review lane is chosen by `_live_lane` before launch: name order would take
    grok unless policy removes it.
    """
    _set_policy(monkeypatch, Policy(allowed_harnesses=("fake", "qwen-code")))
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7"]],
        review=[{"id": "GRPH-9", "status": "review", "claimed_by": "GRPH-A1",
                 "review_claimed_by": "",
                 "evidence": [{"kind": "test", "engine": "suite_green"}]}],
        workers=0,
    )
    asked: list[str] = []
    good = _factory(scripts, "works_then_exits")

    def launch_for(adapter: str, model: str, **_):
        asked.append(adapter)
        return _limited_as("fake") if adapter == "fake" else good

    result = run(
        git_repo, _limited_as("fake"), planner, supervisor, api_key=KEY,
        server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
        poll=0, sleep=lambda _: None, empty_ticks=1, limits=Limits(max_workers=1),
        launch_for=launch_for,
        tiers=TierTable.parse(["frontier=grok:g1", "s=qwen-code:q1"]),
    )
    assert "grok" not in asked, asked
    assert "qwen-code" in asked, asked
    assert result.reason != "capacity", result.detail
