"""Every `FOR UPDATE` in this codebase, raced for real (GRPH-432).

`with_for_update()` is a **no-op on SQLite**, and SQLite is what the default suite runs on.
So before this file, every lock in the tree could be deleted with the whole suite still
green — including ones whose own docstrings said the lock was the entire point. Measured
during the review that filed this: removing the floor-invariant lock left 16/16 passing,
and removing the recompute lock left 13/13.

A two-session test written the obvious way would not have helped either: SQLite serializes
writers globally, so the invariant holds there with or without the lock. **Pinning these
needs Postgres, two real connections, and a deliberate interleaving.**

Which creates the trap this file has to avoid: a suite that skips on the default engine
reads as green when it ran nothing. `test_every_lock_has_a_race` therefore runs on BOTH
engines and fails if a `with_for_update` exists that nothing here claims — so a new lock
cannot be added silently, even by someone who only ever runs SQLite.
"""
import re
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from app.db import SessionLocal, engine
from app.models import Membership, OrgMembership, Organization, Project, User

APP = Path(__file__).resolve().parents[1] / "app"

#: Each `with_for_update` site, and the test below that races it. A lock with no entry
#: fails `test_every_lock_has_a_race` — on either engine.
RACED = {
    "db.py": "test_string_id_get_locks_the_row_it_resolves",
    "services/orgs.py": "test_the_floor_check_locks_the_seats_it_counts",
    "services/teams.py": "test_recompute_locks_the_project_it_materialises_into",
    "services/keys.py": "test_minting_a_key_locks_the_project_it_numbers",
    "services/headroom.py": "test_admission_locks_the_entitlement_it_counts",
    "services/waits.py": "test_hand_to_person_locks_the_wait_it_hands_off",
    "services/bench.py": "test_a_task_outcome_locks_the_request_it_settles",
    "services/items.py": "test_sign_off_and_receipt_delivery_lock_the_same_review",
    "services/rulings.py": "test_recording_an_arbiter_try_locks_the_wait_it_writes",
    "services/registration.py": "test_two_first_registration_ids_agree_on_the_locked_row",
    "services/project_links.py": "test_an_answer_locks_the_link_it_decides",
    "services/negotiations.py": "test_a_turn_locks_the_negotiation_it_passes",
    "services/contract_signing.py": "test_a_signature_locks_the_negotiation_it_signs",
    "services/contributions.py": "test_an_update_report_locks_the_repository_setting",
    "services/rules_org.py": "test_two_rule_pulls_that_add_the_same_rule_queue_on_the_pull_row",
}

postgres_only = pytest.mark.skipif(
    not engine.url.drivername.startswith("postgresql"),
    reason=(
        "LOCKS UNVERIFIED ON THIS ENGINE. `with_for_update` is a no-op on SQLite, so these "
        "races prove nothing here — they pass with the lock removed. Run against Postgres "
        "(DATABASE_URL=postgresql+psycopg://…) to exercise them; CI does."
    ),
)


def _blocks_while_row_is_locked(lock_sql: str, call, timeout_ms: int = 400) -> bool:
    """Does `call` try to take a row lock that somebody else already holds?

    **Racing two threads and hoping they interleave does not work here**, and the first
    version of this file proved it: with a barrier at thread start, all three races passed
    with their locks REMOVED. The window between a read and its write is microseconds, so
    the interleaving essentially never happens and the test vouches for nothing — the exact
    shape GRPH-432 was filed about.

    So the contention is made certain rather than hoped for. One session holds a row lock;
    the other runs the real code path under a short `lock_timeout`. If that path locks the
    same row it waits and times out; if the lock was removed it sails through. The timeout
    IS the assertion.

    **Choosing WHICH lock to hold is the whole difficulty**, and the second version of this
    file got it wrong too. Holding `FOR UPDATE` on a project row blocks anything that merely
    INSERTS a row referencing it, because the foreign key takes `FOR KEY SHARE` and the two
    conflict — so every one of these passed with its lock removed, measuring "does this
    write a child row" instead of "does this take the lock".

    Two discriminators, one per shape:

    - `FOR NO KEY UPDATE` on the parent. It is compatible with the `FOR KEY SHARE` an FK
      insert takes, and conflicts with the explicit `FOR UPDATE` the code takes. So only
      the real lock contends.
    - For the seat count, hold a row the function does not otherwise touch — lock the
      OTHER administrator's seat and demote this one. Only the counting query reads it.
    """
    holder = SessionLocal()
    victim = SessionLocal()
    try:
        holder.execute(text(lock_sql))          # held until rollback below
        victim.execute(text(f"SET lock_timeout = '{timeout_ms}ms'"))
        try:
            call(victim)
            victim.commit()
            return False                        # never contended — no lock in the path
        except OperationalError:
            return True                         # blocked on the held row
        finally:
            victim.rollback()
    finally:
        holder.rollback()
        holder.close()
        victim.close()


def test_every_lock_has_a_race():
    """Runs on BOTH engines. The point of the file: a lock nothing races is a comment.

    This is what stops the Postgres-only tests below from being invisible. If they skip and
    nothing else runs, a new `with_for_update` still fails here — on SQLite, in the default
    suite, where somebody will actually see it.
    """
    sites = sorted(
        str(p.relative_to(APP))
        for p in APP.rglob("*.py")
        if re.search(r"with_for_update", p.read_text())
    )
    # Reported when it skips, because a Postgres-only suite that silently skips reads as
    # green when it ran nothing — the same absence-reads-as-clean shape it exists to fix.
    if not engine.url.drivername.startswith("postgresql"):
        print(
            "\n  LOCKS NOT EXERCISED on this engine — `with_for_update` is a no-op on "
            f"SQLite. Unverified here: {sorted(RACED)}. CI runs them on Postgres."
        )

    unraced = [s for s in sites if s not in RACED]
    assert not unraced, (
        f"these hold FOR UPDATE and nothing in this file races them: {unraced}. "
        "Add a race, or delete the lock — an untested lock is a comment that costs a "
        "round trip."
    )
    # And the reverse, so RACED cannot rot into claims about code that is gone.
    stale = [s for s in RACED if s not in sites]
    assert not stale, f"RACED names sites with no lock any more: {stale}"


@pytest.fixture()
def org(_clean_database):
    """An org with TWO administrators and one project — the smallest world these races need."""
    s = SessionLocal()
    try:
        for uid, email in (("lk_a", "a@lock.example.com"), ("lk_b", "b@lock.example.com")):
            s.add(User(id=uid, name=uid, handle=uid, email=email, password_hash="x"))
        s.add(Organization(id="lk_org", name="Locks", plan="free"))
        s.flush()
        s.add(Project(id="lk_prj", name="Locked", tag="LK", org_id="lk_org"))
        for uid in ("lk_a", "lk_b"):
            s.add(OrgMembership(org_id="lk_org", user_id=uid, role="admin"))
        s.commit()
    finally:
        s.close()
    return {"org": "lk_org", "project": "lk_prj", "a": "lk_a", "b": "lk_b"}


@postgres_only
def test_the_floor_check_locks_the_seats_it_counts(org):
    """`_refuse_if_last_administrator` counts administrators and then lets a demotion
    proceed. Its docstring says the FOR UPDATE is "the whole difference between this check
    and a comment" — this is what makes that checkable.

    Sequentially the floor is unreachable: `you cannot change your own role` means A demotes
    B but never A, so somebody always remains. The only route to zero is two demotions
    overlapping, and the lock is what stops them.
    """
    from app.services import orgs as orgs_svc

    def demote_b(s):
        orgs_svc.set_member_role(s, org["org"], org["b"], "member",
                                 actor=s.get(User, org["a"]))

    # A's seat, while demoting B: the demotion itself never writes A's row, so the only
    # thing that can contend is `_administrators(lock=True)` counting the seats.
    assert _blocks_while_row_is_locked(
        "SELECT id FROM org_memberships WHERE org_id = 'lk_org' AND user_id = 'lk_a' FOR UPDATE",
        demote_b,
    ), "the demotion path never contended for the seats it counts — the lock is absent"


@postgres_only
def test_recompute_locks_the_project_it_materialises_into(org):
    """A (user, project) pair with no row yet offers nothing to lock, so `recompute` locks
    the project — the row that always exists. Two grant changes touching one project queue
    there instead of both reading `None` and both inserting."""
    from app.models import Team, TeamGrant, TeamMember
    from app.services import teams as teams_svc

    s = SessionLocal()
    try:
        s.add(Team(id="lk_team", org_id=org["org"], name="T"))
        s.flush()
        s.add(TeamMember(team_id="lk_team", user_id=org["a"]))
        s.add(TeamGrant(team_id="lk_team", project_id=org["project"], access="write"))
        s.commit()
    finally:
        s.close()

    assert _blocks_while_row_is_locked(
        # NO KEY UPDATE: an FK insert takes KEY SHARE and would not conflict, so a pass
        # here means the explicit lock ran rather than a membership row being written.
        "SELECT id FROM projects WHERE id = 'lk_prj' FOR NO KEY UPDATE",
        lambda v: teams_svc.recompute(v, org["a"], org["project"]),
    ), "recompute never contended for the project row — the lock is absent"


@postgres_only
def test_minting_a_key_locks_the_project_it_numbers(org):
    """`keys._lock_project` serializes numbering per project, so two creates cannot take the
    same number. Keys are what a human cites, so a collision is two items answering to one
    name."""
    from app.services import items as items_svc

    assert _blocks_while_row_is_locked(
        "SELECT id FROM projects WHERE id = 'lk_prj' FOR NO KEY UPDATE",
        lambda v: items_svc.create_item(v, title="raced", project_id=org["project"]),
    ), "the mint path never contended for the project row — the lock is absent"


@postgres_only
def test_string_id_get_locks_the_row_it_resolves(org):
    """`LedgerSession.get` resolves a stored PRD id that is unique on the box, and forwards
    `with_for_update` to that lookup (GRPH-2537). Without the forwarding the get is a plain
    read: a caller asking for the lock silently never takes it, and two rewriters of one id
    queue on nothing.

    `FOR NO KEY UPDATE` is the discriminator: the get only reads, so nothing else in the
    path can contend — a pass here means the explicit lock ran.
    """
    from app.models import Prd
    from app.services import prds as prd_svc

    s = SessionLocal()
    try:
        prd = prd_svc.create_prd(s, title="Locked", project_id=org["project"])
        prd_id = prd.id
    finally:
        s.close()

    def locked_get(v):
        row = v.get(Prd, prd_id, with_for_update=True)
        assert row is not None and row.id == prd_id

    assert _blocks_while_row_is_locked(
        f"SELECT id FROM prds WHERE id = '{prd_id}' FOR NO KEY UPDATE",
        locked_get,
    ), "the string-id get never contended for the row — with_for_update is not forwarded"


@postgres_only
def test_sign_off_and_receipt_delivery_lock_the_same_review(org):
    """The sign-off reads a held row before deciding. CI appends to that very same row.

    KEY SHARE permits an ordinary non-key UPDATE. Only taking the explicit lock before
    reading the persisted review can block either caller here.
    """
    from app.services import fleet, items

    with SessionLocal() as db:
        row = items.create_item(db, project_id=org["project"], title="review in flight")
        row.status = "review"
        row.built_by = "builder"
        db.commit()
        item_id = row.id
    sql = f"SELECT id FROM items WHERE id = '{item_id}' FOR KEY SHARE"

    def self_review(db):
        # Exercise a read-only refusal, distinguishing the read lock from any final UPDATE.
        with pytest.raises(fleet.SelfReview):
            fleet.sign_off(db, item_id=item_id, agent_id="builder")

    assert _blocks_while_row_is_locked(sql, self_review)
    assert _blocks_while_row_is_locked(
        sql, lambda db: items.update_item(db, item_id, evidence=[{"kind": "note", "detail": "CI"}]))


@postgres_only
def test_admission_locks_the_entitlement_it_counts(org, monkeypatch):
    """`headroom.report` reads the in-flight count and then records a `spawn_start`. Without
    the lock, two starts on an `unknown` entitlement both read in_flight=0 and both are
    admitted — the burst PRD-62 S3 forbids (GRPH-1249)."""
    from app.config import settings
    from app.models import Agent, Entitlement
    from app.services import headroom

    # The capacity gate reads `org.plan` only on hosted; self-host needs a signed plan grant
    # (GRPH-1343). This test is about the row lock, so it runs hosted.
    monkeypatch.setattr(settings, "hosted_mode", True)

    s = SessionLocal()
    try:
        s.get(Organization, org["org"]).plan = "team"
        s.add(Entitlement(id="lk_ent", org_id=org["org"], vendor="anthropic",
                          kind="subscription"))
        s.flush()
        s.add(Agent(id="LK-A1", project_id=org["project"], number=1,
                    entitlement_ids=["lk_ent"]))
        s.commit()
    finally:
        s.close()

    assert _blocks_while_row_is_locked(
        # NO KEY UPDATE: the event insert's FK takes KEY SHARE and would not conflict, so a
        # pass here means the explicit lock ran rather than an event row being written.
        "SELECT id FROM entitlements WHERE id = 'lk_ent' FOR NO KEY UPDATE",
        lambda v: headroom.report(v, org["org"], "lk_ent", "spawn_start", agent_id="LK-A1"),
    ), "admission never contended for the entitlement row — the lock is absent"


@postgres_only
def test_hand_to_person_locks_the_wait_it_hands_off(org):
    """`waits.hand_to_person` re-reads the wait FOR UPDATE before it writes alerts, so an
    answer committing first makes the hand-off a no-op rather than alerting a person about a
    question already answered (GRPH-1527, P75 D4).

    `FOR KEY SHARE` is the discriminator: it conflicts with the explicit `FOR UPDATE`, but not
    with the plain non-key UPDATE of `decision` the hand-off would do without the lock.
    """
    from app.models import Item
    from app.services import items as items_svc
    from app.services import waits

    s = SessionLocal()
    try:
        wait = items_svc.create_item(s, project_id=org["project"], title="which?",
                                     status="blocked", question="Which?", options=["a"])
        wait_id = wait.id
    finally:
        s.close()

    assert _blocks_while_row_is_locked(
        f"SELECT id FROM items WHERE id = '{wait_id}' FOR KEY SHARE",
        lambda v: waits.hand_to_person(v, v.get(Item, wait_id)),
    ), "the hand-off never contended for the wait row — the lock is absent"


@postgres_only
def test_recording_an_arbiter_try_locks_the_wait_it_writes(org):
    """`rulings.record_try` re-reads the wait FOR UPDATE and writes `decision` from that row,
    so an answer committing meanwhile is kept rather than overwritten by the try (GRPH-3110).

    `FOR KEY SHARE` is the discriminator: it conflicts with the explicit `FOR UPDATE`, but not
    with the plain non-key UPDATE of `decision` the try would do without the lock.
    """
    from app.services import items as items_svc
    from app.services import rulings

    s = SessionLocal()
    try:
        wait = items_svc.create_item(s, project_id=org["project"], title="which?",
                                     status="blocked", question="Which?", options=["a"])
        wait_id, wait_key = wait.id, wait.key
    finally:
        s.close()

    assert _blocks_while_row_is_locked(
        f"SELECT id FROM items WHERE id = '{wait_id}' FOR KEY SHARE",
        lambda v: rulings.record_try(v, org["project"], wait_key, model="opus",
                                     ended="timed_out"),
    ), "recording a try never contended for the wait row — the lock is absent"


@postgres_only
def test_a_task_outcome_locks_the_request_it_settles(org):
    """`bench._open_for_tasks` re-reads the request FOR UPDATE, so a task claim and a late
    outcome post serialise: a task never has two outcomes (GRPH-2248).

    `FOR KEY SHARE` is the discriminator: it conflicts with the explicit `FOR UPDATE`, but not
    with the plain non-key UPDATE of `pairs` the post would do without the lock.
    """
    from datetime import datetime, timedelta, timezone

    from app.models import BenchRequest
    from app.services import bench

    exp = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    task = {"task_id": "t1", "state": "running", "outcome": "", "detail": "",
            "claimed_by": "LK-D1", "lease_expires_at": exp, "last_holder": None,
            "drain": None, "binary_version": ""}
    s = SessionLocal()
    try:
        s.add(BenchRequest(id="lk_bench", project_id=org["project"], requested_by=org["a"],
                           status="running", claimed_by="LK-D1",
                           lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                           pairs=[{"vendor": "anthropic", "model": "opus", "state": "running",
                                   "baseline_id": None, "failure": "", "skip_reason": "",
                                   "tasks": [task]}]))
        s.commit()
    finally:
        s.close()

    assert _blocks_while_row_is_locked(
        "SELECT id FROM bench_requests WHERE id = 'lk_bench' FOR KEY SHARE",
        lambda v: bench.post_task_outcome(
            v, project_id=org["project"], request_id="lk_bench",
            body={"agent_id": "LK-D1", "vendor": "anthropic", "model": "opus",
                  "task_id": "t1", "outcome": "check_red"}),
    ), "the outcome post never contended for the request row — the lock is absent"


def _bench_world(org, tasks):
    """Two line-drain seats on the org's project and one running request whose only pair has
    `tasks`, committed. Returns the request id."""
    from datetime import datetime, timedelta, timezone

    from app.models import Agent, BenchRequest, Enrolment

    now = datetime.now(timezone.utc)
    s = SessionLocal()
    try:
        for n, name in enumerate(("LK-D1", "LK-D2"), start=1):
            s.add(Enrolment(id=f"e-{name}", project_id=org["project"], code_hash=name,
                            role="worker", expires_at=now + timedelta(hours=1), line_id="line-1"))
            s.flush()
            s.add(Agent(id=name, project_id=org["project"], number=n, enrolment_id=f"e-{name}"))
        s.add(BenchRequest(id="lk_bench2", project_id=org["project"], requested_by=org["a"],
                           status="running", claimed_by=None, lease_expires_at=None,
                           pairs=[{"vendor": "anthropic", "model": "opus", "state": "pending",
                                   "baseline_id": None, "failure": "", "skip_reason": "",
                                   "tasks": tasks}]))
        s.commit()
    finally:
        s.close()
    return "lk_bench2"


def _task(tid, state="pending", holder=None):
    from datetime import datetime, timedelta, timezone

    exp = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat() if holder else None
    return {"task_id": tid, "state": state, "outcome": "", "detail": "", "claimed_by": holder,
            "lease_expires_at": exp, "last_holder": None, "drain": None, "binary_version": ""}


def test_two_claims_with_a_stale_load_never_get_the_same_task(org):
    """Drain B loaded the request before drain A's claim committed. B's claim must re-read the
    row under its lock, not trust the copy in its identity map, or it hands B the task A holds
    and overwrites A's claim (GRPH-2248 bounce). Runs on both engines: the stale read is the
    ORM's, not the database's."""
    from app.models import BenchRequest
    from app.services import bench

    rid = _bench_world(org, [_task("t1"), _task("t2")])
    a, b = SessionLocal(), SessionLocal()
    try:
        # B's stale copy: t1 and t2 pending. Held, or the weak identity map drops it.
        stale = b.get(BenchRequest, rid)
        assert stale is not None
        got_a = bench.claim_task(a, project_id=org["project"], body={"agent_id": "LK-D1"})
        a.commit()
        got_b = bench.claim_task(b, project_id=org["project"], body={"agent_id": "LK-D2"})
        b.commit()
        assert got_a["task"]["task_id"] == "t1"
        assert got_b["claimed"] and got_b["task"]["task_id"] == "t2", got_b
    finally:
        a.close()
        b.close()
    with SessionLocal() as s:
        tasks = s.get(BenchRequest, rid).pairs[0]["tasks"]
    assert [(t["task_id"], t["claimed_by"]) for t in tasks] == [("t1", "LK-D1"), ("t2", "LK-D2")]


def test_a_skip_with_a_stale_load_keeps_a_concurrent_outcome(org):
    """A skip rewrites `pairs`. Written over a copy loaded before another drain's outcome
    committed, it would wipe that outcome; under the lock it keeps it (GRPH-2248 bounce)."""
    from app.models import BenchRequest
    from app.services import bench

    rid = _bench_world(org, [_task("t1", "running", "LK-D1"), _task("t2")])
    a, b = SessionLocal(), SessionLocal()
    try:
        stale = b.get(BenchRequest, rid)                   # B's stale copy: t1 running, held
        assert stale is not None
        bench.post_task_outcome(a, project_id=org["project"], request_id=rid,
                                body={"agent_id": "LK-D1", "vendor": "anthropic",
                                      "model": "opus", "task_id": "t1",
                                      "outcome": "check_red"})
        a.commit()
        bench.record_progress(b, project_id=org["project"], request_id=rid,
                              body={"agent_id": "LK-D2", "pairs": [
                                  {"vendor": "anthropic", "model": "opus", "state": "skipped",
                                   "skip_reason": "not signed in"}]})
        b.commit()
    finally:
        a.close()
        b.close()
    with SessionLocal() as s:
        tasks = s.get(BenchRequest, rid).pairs[0]["tasks"]
    assert [(t["task_id"], t["state"], t["outcome"]) for t in tasks] == [
        ("t1", "done", "check_red"), ("t2", "skipped", "")]


@postgres_only
def test_two_first_registration_ids_agree_on_the_locked_row(org):
    """GRPH-3233: a link row with no id yet, and two sessions that each want to mint one.

    Blocking alone proves nothing here: without the lock the second session still waits, on its
    own UPDATE, and then answers an id that overwrote the first. So the claim is the ANSWER. The
    first session mints and holds its transaction open; the second has to wait and then return
    that same id.
    """
    import threading
    import time

    from app.models import SyncLink
    from app.services import registration

    with SessionLocal() as s:
        s.add(SyncLink(id="instance", org="acme"))
        s.commit()

    out: list = []
    pid: list = []

    def second():
        try:
            with SessionLocal() as s:
                pid.append(s.scalar(text("SELECT pg_backend_pid()")))
                out.append(registration.deployment_id(s))
                s.commit()
        except Exception as e:  # noqa: BLE001 — the failure is what the test reports
            out.append(e)

    first = SessionLocal()
    thread = threading.Thread(target=second)
    try:
        minted = registration.deployment_id(first)  # flushed, not committed
        thread.start()
        waiting = False
        deadline = time.monotonic() + 15
        while not waiting and not out and time.monotonic() < deadline:
            if pid:
                with SessionLocal() as s:
                    waiting = s.scalar(text(
                        "SELECT cardinality(pg_blocking_pids(:p)) > 0"), {"p": pid[0]})
            time.sleep(0.02)
        assert waiting, f"the second session never waited for the first: {out}"
        first.commit()
        thread.join(15)
    finally:
        first.rollback()
        first.close()
        if thread.ident:
            thread.join(15)
    assert out == [minted]
    with SessionLocal() as s:
        assert s.get(SyncLink, "instance").instance_id == minted


@postgres_only
def test_two_rule_pulls_that_add_the_same_rule_queue_on_the_pull_row(_clean_database, monkeypatch):
    """GRPH-3235: the org and the pull row exist, and the new version adds a rule.

    Without the lock both pulls find the rule missing and both add it, and a rule has one row
    per org, so the second fails on its insert. With it the second waits before it reads the
    toggles, then updates the row the first wrote. Each pull stops just before its commit until
    the other is there too or is waiting on a lock, so the order is forced either way.
    """
    import threading
    import time

    from app.models import RuleToggle
    from app.services import rules_org

    record = {"org_id": "lk_rules", "org_name": "Rules", "version": "v1",
              "toggles": [{"rule_id": "lk-rule", "on": True, "locked": True}]}
    with SessionLocal() as s:
        rules_org.apply_decisions(s, record)
    record = {**record, "version": "v2",
              "toggles": record["toggles"] + [{"rule_id": "lk-rule-added", "on": True}]}
    pids: dict = {}
    at_the_write: list = []
    started = threading.Barrier(2)
    real = rules_org.utcnow

    def meet():
        me = threading.get_ident()
        at_the_write.append(me)
        other = next(p for t, p in pids.items() if t != me)
        deadline = time.monotonic() + 15
        while len(at_the_write) < 2 and time.monotonic() < deadline:
            with SessionLocal() as s:
                if s.scalar(text("SELECT cardinality(pg_blocking_pids(:p)) > 0"), {"p": other}):
                    break
            time.sleep(0.02)
        return real()

    monkeypatch.setattr(rules_org, "utcnow", meet)   # called once, after the toggles are added
    out: list = []

    def pull():
        try:
            with SessionLocal() as s:
                pids[threading.get_ident()] = s.scalar(text("SELECT pg_backend_pid()"))
                started.wait(timeout=20)
                out.append(rules_org.apply_decisions(s, record).applied_version)
        except Exception as e:  # noqa: BLE001 — the failure is what the test reports
            out.append(e)

    threads = [threading.Thread(target=pull) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(40)
    assert out == ["v2", "v2"]
    with SessionLocal() as s:
        assert sorted(s.scalars(select(RuleToggle.rule_id).where(
            RuleToggle.org_id == "lk_rules"))) == ["lk-rule", "lk-rule-added"]


@postgres_only
def test_an_update_report_locks_the_repository_setting(org):
    """Two first reports must queue even when there is no maintenance ticket to lock."""
    from app.services import contributions, lines

    project = org["project"]
    repo = "github.com/acme/app"
    target = "github.com/upstream/app"
    with SessionLocal() as db:
        lines.create_line(db, project, "Maintenance")
        contributions.set_contribution(db, project, repo, method="fork", target_repo=target)
        db.commit()

    # Only the explicit FOR UPDATE conflicts with KEY SHARE on this setting.
    # Filing a ticket normally writes the item and locks the project for numbering.
    assert _blocks_while_row_is_locked(
        "SELECT id FROM repo_contributions WHERE project_id = 'lk_prj' "
        "AND repo = 'github.com/acme/app' FOR KEY SHARE",
        lambda db: contributions.file_update_problem(
            db, project, repo, target_repo=target, target_commit="a" * 40,
            conflict_files=["shared.py"]),
    ), "the report never contended for the contribution setting"


@postgres_only
def test_a_turn_locks_the_negotiation_it_passes(org):
    """GRPH-3668: `take_turn` reads the negotiation FOR UPDATE, so two turns sent together
    queue on the row and the second finds the turn already passed."""
    from app.models import Project, ProjectLink
    from app.services import negotiations

    s = SessionLocal()
    try:
        s.add(Project(id="lk_prj2", name="Other", tag="LO", org_id=org["org"]))
        s.add(ProjectLink(id="pjl_lk", from_project_id=org["project"], to_project_id="lk_prj2"))
        s.commit()
        neg_id = negotiations.start(s, link_id="pjl_lk").id
    finally:
        s.close()

    assert _blocks_while_row_is_locked(
        f"SELECT id FROM contract_negotiations WHERE id = '{neg_id}' FOR KEY SHARE",
        lambda v: negotiations.take_turn(
            v, negotiation_id=neg_id, side="from", new_clauses=["one"]),
    ), "the turn never contended for the negotiation row — the lock is absent"


@postgres_only
def test_a_signature_locks_the_negotiation_it_signs(org):
    """GRPH-3673: `sign` reads the negotiation FOR UPDATE, so a signature and a change made
    together queue on the row and the second sees the first."""
    from app.models import Membership, Project, ProjectLink, User
    from app.services import contract_signing, negotiations

    s = SessionLocal()
    try:
        s.add(Project(id="lk_sg2", name="Other", tag="LS", org_id=org["org"]))
        s.add(ProjectLink(id="pjl_sg", from_project_id=org["project"], to_project_id="lk_sg2"))
        s.add(User(id="lk_signer", name="s", handle="lk_signer", email="s@x.test",
                   password_hash="x"))
        s.flush()
        s.add(Membership(user_id="lk_signer", project_id=org["project"], role="owner",
                         access="write"))
        s.commit()
        neg_id = negotiations.start(s, link_id="pjl_sg").id
    finally:
        s.close()

    assert _blocks_while_row_is_locked(
        f"SELECT id FROM contract_negotiations WHERE id = '{neg_id}' FOR KEY SHARE",
        lambda v: contract_signing.send_back(
            v, negotiation_id=neg_id, user_id="lk_signer", note="n"))


@postgres_only
def test_an_answer_locks_the_link_it_decides(org):
    """GRPH-3744: `decide` reads the link FOR UPDATE, so two owners answering together queue on
    the row and the second sees the first's agreement."""
    from app.models import Project, ProjectLink
    from app.services import project_links

    s = SessionLocal()
    try:
        s.add(Project(id="lk_pl2", name="Other", tag="LP", org_id=org["org"]))
        s.add(ProjectLink(id="pjl_dec", from_project_id=org["project"], to_project_id="lk_pl2",
                          consent="requested"))
        s.commit()
    finally:
        s.close()

    assert _blocks_while_row_is_locked(
        "SELECT id FROM project_links WHERE id = 'pjl_dec' FOR KEY SHARE",
        lambda v: project_links.decide(
            v, v.get(ProjectLink, "pjl_dec"), user_id="lk_nobody", accept=True, sides=("to",)),
    ), "the answer never contended for the link row — the lock is absent"
