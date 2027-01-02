"""PRD-38 PR 2 — rollups and the Harness page's read (criteria 5, 6, 7).

Rows are built through the same path PR 1 pins — a delegation, a declared child, an outcome —
so what is rolled up is what the server really derives, not a fixture's idea of it.
"""
from __future__ import annotations

import inspect
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.db import SessionLocal, engine
from app.models import AttemptTelemetry, HarnessRollup, Item
from app.services import harness as hsvc
from app.services import items as items_svc

postgres_only = pytest.mark.skipif(
    not engine.url.drivername.startswith("postgresql"),
    reason=(
        "ROLL LOCK UNVERIFIED ON THIS ENGINE. SQLite has no advisory lock, so a second "
        "reader cannot be shown to wait here. Run against Postgres "
        "(DATABASE_URL=postgresql+psycopg://…) — CI does."
    ),
)


def _mcp(client, key, name, args=None):
    r = client.post("/api/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": args or {}}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Harness"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "shared", "project_id": proj,
                                              "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _agent(client, key, label, **kw) -> str:
    return _ok(_mcp(client, key, "register_agent", {"branch": "gb/test", "label": label, **kw}))["agent_id"]


def _attempt(client, key, db, planner, label, *, outcome="signed_off", vendor="gbagent",
             model="qwen3.6", lane="backend", tier="cheap", touchpoints=None,
             version=None, tokens=None, sampled=None, when=None) -> AttemptTelemetry:
    """One finished delegation, then whatever the test needs stamped onto its row.

    The stamping is deliberate and narrow: `derived_at` and `binary_version` are the two facts
    a test cannot produce by living through a week or installing another binary.
    """
    item = _ok(_mcp(client, key, "create_item", {
        "title": label, "status": "next", "touchpoints": touchpoints or ["backend/app/x.py"]}))["id"]
    d = _ok(_mcp(client, key, "delegate", {"id": item, "lane": lane, "tier": tier,
                                           "agent_id": planner}))
    child = _agent(client, key, f"child-{label}", parent_agent_id=planner,
                   capabilities={"instance": label, "vendor": vendor, "model": model})
    assert items_svc.claim_item(db, item, child) is not None
    _ok(_mcp(client, key, "update_item", {"id": item, "status": "review", "agent_id": child}))
    reviewer = _agent(client, key, f"rev-{label}", capabilities={"instance": f"rev-{label}"})
    if outcome == "signed_off":
        _ok(_mcp(client, key, "sign_off", {"id": item, "agent_id": reviewer,
                                           "evidence": [{"kind": "note", "detail": "read"}]}))
    else:
        _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": reviewer,
                                         "reason": "did not run the tests"}))
        stored = db.get(Item, item)
        stored.bounce_pinned_to = None
        stored.bounce_pinned_until = None
        db.commit()
    db.expire_all()
    row = db.scalar(select(AttemptTelemetry).where(AttemptTelemetry.item_id == item))
    assert row is not None, label
    if version is not None:
        row.binary_version = version
    if tokens is not None:
        row.tokens_in, row.tokens_out = tokens
    if sampled is not None:
        row.sampled = sampled
    if when is not None:
        row.derived_at = when
    db.commit()
    return row


def _report(client, auth, proj, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    r = client.get(f"/api/harness?project_id={proj}" + (f"&{q}" if q else ""), headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _cell(report, **match):
    hits = [c for c in report["cells"]
            if all(c["key"][k] == v for k, v in match.items())]
    assert len(hits) == 1, (match, [c["key"] for c in report["cells"]])
    return hits[0]


# ---- 5: rollups ------------------------------------------------------------------------------

def test_a_week_of_attempts_rolls_to_one_row_per_cell_and_rerolling_is_idempotent(
        client, key, db, proj):
    """5. Sabotage: fold into the existing row instead of recomputing, and the second roll
    doubles every count."""
    planner = _agent(client, key, "planner")
    for i in range(3):
        _attempt(client, key, db, planner, f"a{i}", outcome="signed_off" if i < 2 else "bounced")

    assert hsvc.roll(db, proj) == 2
    db.commit()
    rows = {r.capability: r for r in db.scalars(select(HarnessRollup)).all()}
    assert set(rows) == {"other", "E1"}
    assert (rows["other"].finished, rows["other"].signed_off, rows["other"].bounced) == (3, 2, 1)
    # E1 scores protocol, not the ticket: the bounce still reached a verdict.
    assert (rows["E1"].finished, rows["E1"].signed_off, rows["E1"].bounced) == (3, 2, 1)
    assert rows["E1"].protocol_passed == 3
    assert rows["other"].median_seconds is not None

    assert hsvc.roll(db, proj) == 2
    db.commit()
    db.expire_all()
    again = {r.capability: r for r in db.scalars(select(HarnessRollup)).all()}
    assert set(again) == {"other", "E1"}
    assert (again["other"].finished, again["other"].signed_off, again["other"].bounced) == (3, 2, 1)
    assert (again["E1"].finished, again["E1"].signed_off, again["E1"].bounced) == (3, 2, 1)
    assert again["E1"].protocol_passed == 3


def test_two_cells_in_one_week_roll_to_two_rows(client, key, db, proj):
    """5."""
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "backend-one")
    _attempt(client, key, db, planner, "frontend-one", lane="frontend",
             touchpoints=["web/src/features/a.tsx"])
    hsvc.roll(db, proj)
    db.commit()
    caps = sorted(r.capability for r in db.scalars(select(HarnessRollup)).all())
    assert caps == ["B5", "E1", "other"]


def test_a_thin_week_is_written_and_an_empty_week_is_absent(client, key, db, proj):
    """5. A rollup is a fact about a week; the floor is a rule about reading a number.
    Sabotage: skip weeks under the floor when rolling, and the thin week vanishes from the
    history that later lets the cell cross."""
    planner = _agent(client, key, "planner")
    old = datetime.now(timezone.utc) - timedelta(days=21)
    _attempt(client, key, db, planner, "lonely", when=old)
    for i in range(2):
        _attempt(client, key, db, planner, f"now{i}")
    hsvc.roll(db, proj)
    db.commit()

    weeks = sorted({r.week for r in db.scalars(select(HarnessRollup)).all()})
    assert len(weeks) == 2, weeks
    assert hsvc.week_of(old) in weeks
    # The week between them had no attempts and is simply not there — the chart draws that
    # as a gap, because no attempts and a zero rate are different claims.
    between = hsvc.week_of(datetime.now(timezone.utc) - timedelta(days=10))
    assert between not in weeks


def test_tokens_are_summed_with_the_count_that_reported_them(client, key, db, proj):
    """5 / D11. Sabotage: store an average and the "not reported is not zero" case fails."""
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "reported", tokens=(1000, 100))
    _attempt(client, key, db, planner, "silent")
    hsvc.roll(db, proj)
    db.commit()
    rows = db.scalars(select(HarnessRollup)).all()
    assert {r.capability for r in rows} == {"other", "E1"}
    for row in rows:
        assert (row.tokens_in, row.tokens_out) == (1000, 100)
        assert row.tokens_reported == 1 and row.finished == 2
        assert row.signed_off_reported == 1


def test_a_read_rolls_the_weeks_whose_rows_have_moved(client, key, db, proj, auth):
    """5 / D11. The nightly job is the ordinary path; a page between runs must not be stale."""
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "first")
    assert _report(client, auth, proj)["cells"][0]["finished"] == 1
    _attempt(client, key, db, planner, "second")
    assert _report(client, auth, proj)["cells"][0]["finished"] == 2


def test_the_page_answers_when_the_roll_loses_the_insert(
        client, key, db, proj, auth, monkeypatch):
    """The grid and guidance both re-roll the same weeks. The loser used to 500, and the
    page reads that as the catalog never having been served.

    Sabotage: let the exception out of `roll_if_stale`, and this request is a 500.
    """
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "raced")
    calls = {"n": 0}

    def lose(*_args, **_kwargs):
        calls["n"] += 1
        raise IntegrityError(
            "INSERT INTO harness_rollups", {}, Exception("duplicate key"))

    monkeypatch.setattr(hsvc, "roll", lose)
    body = _report(client, auth, proj)
    assert calls["n"] >= 1
    assert body["project_id"] == proj
    assert "cells" in body
    # The attempts are still there. An empty grid is the lost roll, not a project with
    # nothing to count — coverage is what says which of those this response is.
    assert body["coverage"]["attempts"] >= 1


def test_the_re_roll_still_takes_the_lock():
    """Runs on both engines. Deleting the call leaves the postgres race green on a machine
    that only runs SQLite, which is where this suite usually runs."""
    assert "_lock_project_roll" in inspect.getsource(hsvc._roll_if_stale_on)
    assert "pg_advisory_xact_lock" in inspect.getsource(hsvc._lock_project_roll)
    if not engine.url.drivername.startswith("postgresql"):
        print(
            "\n  ROLL LOCK NOT EXERCISED on this engine — SQLite cannot take "
            "pg_advisory_xact_lock. The wait is test_a_second_reader_waits_for_the_roll; "
            "CI runs it on Postgres."
        )


@postgres_only
def test_a_second_reader_waits_for_the_roll_already_in_progress(client, key, db, proj):
    """A cell with no row yet is how the duplicate key happens. The second reader has to
    be waiting on the first, not inserting beside it. Sabotage: drop the advisory lock
    and this thread finishes inside the join instead of still sitting on it."""
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "held")
    holder = SessionLocal()
    done: dict = {}

    def run():
        own = SessionLocal()
        try:
            done["n"] = hsvc.roll_if_stale(own, proj)
        except Exception as exc:  # pragma: no cover - the assertion below reports it
            done["err"] = exc
        finally:
            own.close()

    thread = threading.Thread(target=run)
    try:
        holder.execute(
            text("SELECT pg_advisory_xact_lock(:ns, hashtext(:project_id))"),
            {"ns": hsvc._ROLL_LOCK_NS, "project_id": proj})
        thread.start()
        thread.join(1.0)
        assert thread.is_alive() and "n" not in done and "err" not in done, (
            "roll_if_stale did not wait — the lock is absent, or it failed before taking it: "
            f"{done!r}"
        )
    finally:
        holder.rollback()
        holder.close()
    thread.join(10)
    assert not thread.is_alive()
    assert "err" not in done, done.get("err")
    assert done["n"] >= 1
    follow = SessionLocal()
    try:
        # The first reader committed. Nothing has moved, so a page opened now does no insert.
        assert hsvc.roll_if_stale(follow, proj) == 0
    finally:
        follow.close()


# ---- 6: the floor and the skew ----------------------------------------------------------------

def test_a_rate_below_the_floor_is_served_as_below_floor(client, key, db, proj, auth):
    """6. Sabotage: pool two cells to cross the floor and the per-cell count is wrong."""
    planner = _agent(client, key, "planner")
    for i in range(4):
        _attempt(client, key, db, planner, f"thin{i}")
    report = _report(client, auth, proj)
    cell = _cell(report, vendor="gbagent", capability="other")
    assert cell["finished"] == 4 and cell["below_floor"] is True
    # `other` and family E (E1 on every finished attempt) are both thin.
    assert report["below_floor_count"] == 2
    assert report["floor"] == hsvc.FLOOR

    _attempt(client, key, db, planner, "fifth")
    after = _report(client, auth, proj)
    assert _cell(after, vendor="gbagent", capability="other")["below_floor"] is False
    assert after["below_floor_count"] == 0


def test_pooling_two_cells_would_cross_the_floor_and_neither_cell_does(
        client, key, db, proj, auth):
    """6, the sabotage stated as its own test: four backend and four frontend attempts are
    eight, and eight is over the floor. Both cells must still read below it."""
    planner = _agent(client, key, "planner")
    for i in range(4):
        _attempt(client, key, db, planner, f"be{i}")
        _attempt(client, key, db, planner, f"fe{i}", lane="frontend",
                 touchpoints=["web/src/features/a.tsx"])
    report = _report(client, auth, proj)
    assert _cell(report, capability="other")["below_floor"] is True
    assert _cell(report, capability="B")["below_floor"] is True
    # E1 rides on every finished attempt, so family E has all eight and is over the floor.
    assert _cell(report, capability="E")["below_floor"] is False
    assert report["below_floor_count"] == 2


def test_a_lopsided_cell_carries_the_skew_badge_and_keeps_its_denominator(
        client, key, db, proj, auth):
    """6. The badge is visual: it never removes a sample from the rate."""
    planner = _agent(client, key, "planner")
    for i in range(9):
        _attempt(client, key, db, planner, f"pref{i}", sampled="first_choice")
    _attempt(client, key, db, planner, "odd", sampled="explicit", outcome="bounced")

    cell = _cell(_report(client, auth, proj), vendor="gbagent", capability="other")
    assert cell["sampling"] == {"first_choice": 9, "fallback": 0, "explicit": 1,
                                "unknown": 0, "probe": 0}
    assert cell["skew"] == {"reason": "first_choice", "share": 0.9}
    # Ten attempts, nine signed off. The one explicit sample is still in the denominator.
    assert cell["finished"] == 10 and cell["rate"] == 0.9


def test_an_evenly_sampled_cell_carries_no_badge(client, key, db, proj, auth):
    """6. Sabotage: badge every cell and this fails."""
    planner = _agent(client, key, "planner")
    for i in range(3):
        _attempt(client, key, db, planner, f"fc{i}", sampled="first_choice")
        _attempt(client, key, db, planner, f"fb{i}", sampled="fallback")
    assert _cell(_report(client, auth, proj), vendor="gbagent", capability="other")["skew"] is None


def test_the_cost_proxy_is_suppressed_when_most_attempts_reported_nothing(
        client, key, db, proj, auth):
    """6 / D11. A partial numerator over a full denominator makes a silent vendor look cheap."""
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "loud", tokens=(1000, 100))
    for i in range(3):
        _attempt(client, key, db, planner, f"quiet{i}")
    cost = _cell(_report(client, auth, proj), vendor="gbagent", capability="other")["cost"]
    assert cost["comparable"] is False
    assert "1 of 4 attempts reported tokens" in cost["reason"]

    # With coverage, it compares — and divides by the signed-off attempts THAT REPORTED.
    planner2 = _agent(client, key, "planner2")
    for i in range(4):
        _attempt(client, key, db, planner2, f"full{i}", vendor="anthropic", model="sonnet",
                 tokens=(1000, 0))
    cost2 = _cell(_report(client, auth, proj), vendor="anthropic", capability="other")["cost"]
    assert cost2["comparable"] is True and cost2["tokens_per_signed_off"] == 1000.0


def test_the_cost_proxy_divides_by_the_signed_off_attempts_that_reported(
        client, key, db, proj, auth):
    """6 / D11. Sabotage: divide by `signed_off` and this fails — the number would credit a
    silent attempt's success to the tokens the loud ones spent."""
    planner = _agent(client, key, "planner")
    # Four attempts report 1000 tokens each; three of those signed off. A fifth signed off
    # and reported nothing, so coverage is 4/5 and the denominators differ: 3, not 4.
    for i in range(3):
        _attempt(client, key, db, planner, f"paid{i}", vendor="cursor", model="composer",
                 tokens=(1000, 0))
    _attempt(client, key, db, planner, "paid-bounce", vendor="cursor", model="composer",
             tokens=(1000, 0), outcome="bounced")
    _attempt(client, key, db, planner, "free-win", vendor="cursor", model="composer")

    cost = _cell(_report(client, auth, proj), vendor="cursor", capability="other")["cost"]
    assert cost["comparable"] is True
    assert cost["reported"] == 4 and cost["finished"] == 5
    assert cost["tokens_per_signed_off"] == round(4000 / 3, 1)


# ---- 7: versions ------------------------------------------------------------------------------

def test_two_binary_versions_are_two_cells_and_current_wins_by_default(
        client, key, db, proj, auth):
    """7 / PRD-41 D13. Two versions sit side by side; they are not one trend.

    Sabotage: sort versions as strings and 0.100.0 loses to 0.23.0.
    """
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "old", version="0.23.0")
    _attempt(client, key, db, planner, "new", version="0.100.0")

    default = _report(client, auth, proj)
    versions = sorted({c["key"]["binary_version"] for c in default["cells"]})
    assert versions == ["0.100.0", "0.23.0"]
    current = _cell(default, binary_version="0.100.0", capability="other")
    previous = _cell(default, binary_version="0.23.0", capability="other")
    assert current["is_current_version"] is True
    assert previous["is_current_version"] is False
    assert current["versions_seen"] == ["0.23.0", "0.100.0"]

    every = _report(client, auth, proj, versions="all")
    assert sorted({c["key"]["binary_version"] for c in every["cells"]}) == ["0.100.0", "0.23.0"]
    assert _cell(every, binary_version="0.23.0", capability="other")["is_current_version"] is False


def test_the_series_carries_a_floor_verdict_per_week(client, key, db, proj, auth):
    """6 / 7. A thin week is drawn grey rather than joined to a solid one."""
    planner = _agent(client, key, "planner")
    old = datetime.now(timezone.utc) - timedelta(days=14)
    _attempt(client, key, db, planner, "back-then", when=old)
    for i in range(5):
        _attempt(client, key, db, planner, f"lately{i}")
    series = _cell(_report(client, auth, proj), vendor="gbagent", capability="other")["series"]
    assert len(series) == 2
    assert series[0]["below_floor"] is True and series[0]["finished"] == 1
    assert series[-1]["below_floor"] is False and series[-1]["finished"] == 5


def test_the_window_cuts_the_series_and_the_totals(client, key, db, proj, auth):
    """13 extended to the page: a week outside the window is not in `n`."""
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "ancient",
             when=datetime.now(timezone.utc) - timedelta(days=200))
    _attempt(client, key, db, planner, "recent")
    assert _cell(_report(client, auth, proj), vendor="gbagent", capability="other")["finished"] == 1
    assert _cell(_report(client, auth, proj, window_days=365), vendor="gbagent",
                 capability="other")["finished"] == 2


def test_the_read_is_project_scoped_and_refuses_a_stranger(client, auth, key, db, proj):
    """The gate: a project you cannot read is 404, not an empty report."""
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "mine")
    kate = client.post("/api/auth/login", json={"email": "kate@ascme-labs.com",
                                               "password": "graphban"}).json()["access_token"]
    r = client.get(f"/api/harness?project_id={proj}",
                   headers={"Authorization": f"Bearer {kate}"})
    assert r.status_code == 404, r.text


def test_the_enum_and_coverage_are_on_the_payload(client, key, db, proj, auth):
    """2. Coverage is a number; an empty list of leaves would read as 100% of nothing."""
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "plain")
    report = _report(client, auth, proj)
    assert report["capability_set"]["leaves"] == list(hsvc.CAPABILITY_LEAVES)
    assert "other" in report["capability_set"]["families"]
    assert report["coverage"]["attempts"] == 1
    assert report["coverage"]["with_leaf"] == 0
    assert report["coverage"]["rate"] == 0.0
    other = _cell(report, capability="other")
    assert other["kind"] == "other" and other["label"] == "other"
    assert other["finished"] == 1


def test_a_family_rollup_is_labelled_and_a_thin_leaf_is_grey_beside_it(
        client, key, db, proj, auth):
    """3. Sabotage: serve the rollup as the leaf and this fails on the label."""
    planner = _agent(client, key, "planner")
    for i in range(4):
        _attempt(client, key, db, planner, f"fe{i}", lane="frontend",
                 touchpoints=["web/src/features/x.tsx"])
    report = _report(client, auth, proj)
    family = _cell(report, capability="B")
    assert family["kind"] == "family" and family["label"] == "family rollup"
    assert family["below_floor"] is True
    assert len(family["leaves"]) == 1
    leaf = family["leaves"][0]
    assert leaf["kind"] == "leaf" and leaf["key"]["capability"] == "B5"
    assert leaf["label"] != "family rollup"
    assert leaf["below_floor"] is True and leaf["finished"] == 4


# ---- GRPH-2088: one vendor is one group on the grid -----------------------------------------

def _group(report, vendor):
    hits = [g for g in report["vendor_groups"] if g["vendor"] == vendor]
    assert len(hits) == 1, (vendor, [g["vendor"] for g in report["vendor_groups"]])
    return hits[0]


def test_grok_and_xai_spellings_render_as_one_xai_group_with_one_model_row(
        client, key, db, proj, auth):
    """Sabotage: drop the `canonical_vendor` fold in `display_vendor` and `grok` is its own
    group beside `xai`. The stored rollup keeps both raw spellings."""
    planner = _agent(client, key, "planner")
    grok = _attempt(client, key, db, planner, "g1", vendor="xai", model="grok-4.7")
    grok.vendor = "grok"
    db.commit()
    _attempt(client, key, db, planner, "x1", vendor="xai", model="grok-4.7")
    qwen = _attempt(client, key, db, planner, "q1", vendor="alibaba", model="qwen-code")
    qwen.vendor = "qwen"
    db.commit()
    _attempt(client, key, db, planner, "a1", vendor="alibaba", model="qwen-code")

    report = _report(client, auth, proj)
    vendors = [g["vendor"] for g in report["vendor_groups"]]
    assert "grok" not in vendors and "qwen" not in vendors
    xai = _group(report, "xai")
    assert [r["model"] for r in xai["rows"]] == ["grok-4.7"]
    assert xai["rows"][0]["runs"] == 2
    assert xai["rows"][0]["members"] == [{"vendor": "grok", "model": "grok-4.7"},
                                         {"vendor": "xai", "model": "grok-4.7"}]
    alibaba = _group(report, "alibaba")
    assert [r["model"] for r in alibaba["rows"]] == ["qwen-code"]
    assert alibaba["rows"][0]["runs"] == 2
    # Every cell carries the group it is shown under; its stored key is the raw spelling.
    grok_cells = [c for c in report["cells"] if c["key"]["vendor"] == "grok"]
    assert grok_cells and all(c["group"] == {"vendor": "xai", "model": "grok-4.7"}
                              for c in grok_cells)
    assert sorted({r.vendor for r in db.scalars(select(HarnessRollup)).all()}) == [
        "alibaba", "grok", "qwen", "xai"]


def test_a_vendor_without_a_model_is_a_row_inside_that_vendor_group(
        client, key, db, proj, auth):
    """A model-less attempt is `model not reported` under its vendor, never a peer vendor row.
    An empty vendor stays apart from every company."""
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "m1", vendor="xai", model="grok-4.7")
    bare = _attempt(client, key, db, planner, "m2", vendor="xai", model="grok-4.7")
    bare.model = ""
    db.commit()
    nothing = _attempt(client, key, db, planner, "m3", vendor="xai", model="grok-4.7")
    nothing.vendor, nothing.model = "", ""
    db.commit()

    report = _report(client, auth, proj)
    xai = _group(report, "xai")
    assert [(r["model"], r["label"], r["model_reported"]) for r in xai["rows"]] == [
        ("grok-4.7", "grok-4.7", True), ("", "model not reported", False)]
    assert xai["runs"] == 2
    assert [g["vendor"] for g in report["vendor_groups"]] == ["xai", ""]


def test_display_vendor_keeps_unknowns_apart():
    assert hsvc.display_vendor("grok") == "xai"
    assert hsvc.display_vendor("qwen-code") == "alibaba"
    assert hsvc.display_vendor("qwen") == "alibaba"
    assert hsvc.display_vendor("claude") == "anthropic"
    assert hsvc.display_vendor("undeclared") == "undeclared"
    assert hsvc.display_vendor("") == ""


# ---- GRPH-2095: Verdict quality folds the vendor spellings the grid folds ---------------------

def test_review_cells_fold_the_vendor_spellings_and_name_a_model_less_reviewer(
        client, auth, proj, db):
    """Sabotage: bucket `review_cells` on the raw `reviewer_vendor` and `grok` and `xai`
    come back as two rows for one reviewer, and this fails."""
    from app.models import HarnessReviewCheck

    reviewers = [("grok", "grok-4.7"), ("xai", "grok-4.7"), ("xai", ""), ("xai", None),
                 ("undeclared", "grok-4.7"), ("", "grok-4.7"), (None, "")]
    for i, (vendor, model) in enumerate(reviewers):
        db.add(HarnessReviewCheck(
            id=f"hrc_fold_{i}", project_id=proj, delegation_id=f"d_fold_{i}",
            reviewer_agent_id="r", reviewer_vendor=vendor, reviewer_model=model,
            verdict="signed_off", kind="confirmed", capabilities=["A1"], size_band="S"))
    db.commit()

    rows = {(c["group"]["vendor"], c["group"]["model"]): c
            for c in _report(client, auth, proj)["review_cells"]}
    assert sorted(rows) == [("", ""), ("", "grok-4.7"), ("undeclared", "grok-4.7"),
                            ("xai", ""), ("xai", "grok-4.7")]

    pair = rows[("xai", "grok-4.7")]
    assert pair["checked"] == 2
    assert pair["key"]["vendor"] == "xai"
    assert pair["members"] == [{"vendor": "grok", "model": "grok-4.7"},
                               {"vendor": "xai", "model": "grok-4.7"}]
    assert pair["model_reported"] is True

    bare = rows[("xai", "")]
    assert bare["checked"] == 2 and bare["model_reported"] is False
    # `undeclared` and an empty vendor stay apart from every vendor.
    assert rows[("undeclared", "grok-4.7")]["checked"] == 1
    assert rows[("", "grok-4.7")]["checked"] == 1
    assert not any(c["key"]["vendor"] == "grok"
                   for c in _report(client, auth, proj)["review_cells"])


def test_the_report_names_a_google_row_removed_by_the_agy_listing(client, key, db, proj, auth):
    """GRPH-2282. Through `harness.report`: a child declared `google` ran a model that the
    newest `agy` listing no longer offers, so the page's read names it removed; an unknown
    listing for another harness hides nothing.
    """
    planner = _agent(client, key, "planner")
    _attempt(client, key, db, planner, "agy-old", vendor="google", model="gemini-3.8-flash-high")
    _attempt(client, key, db, planner, "cl", vendor="anthropic", model="opus")
    r = client.post("/api/fleet/model-inventory", headers={"X-API-Key": key}, json={
        "project_id": proj, "machine": "m1", "harness": "agy", "binary_version": "1.0",
        "asked_at": "2026-12-07T10:00:00Z", "models": ["gemini-4-hydrogen-high"]})
    assert r.status_code == 200, r.text
    r = client.post("/api/fleet/model-inventory", headers={"X-API-Key": key}, json={
        "project_id": proj, "machine": "m1", "harness": "claude", "binary_version": "1.0",
        "asked_at": "2026-12-07T10:00:00Z"})
    assert r.status_code == 200, r.text
    removed = _report(client, auth, proj)["removed_models"]
    assert [(m["vendor"], m["model"]) for m in removed] == [("google", "gemini-3.8-flash-high")]
    assert removed[0]["listed_at"].startswith("2026-12-07T10:00:00")
