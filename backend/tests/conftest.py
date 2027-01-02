"""Shared fixtures.

**The schema is built once per session. Database tests restore a snapshot.**

It used to be rebuilt per test — `drop_all` plus a dropped `alembic_version`, so the
lifespan re-ran the entire migration chain for every test. Truncating instead cut that
roughly in half, and seeding (~198 ms, inside the app's lifespan) was then the largest
cost left. Hoisting the seed needed a per-test transaction the downgrade tests cannot
live inside, so it stayed.

GRPH-529 hoisted it anyway, with a TEMPLATE copy on Postgres: two snapshots per worker
(empty / seeded), restored by replacing the live database. SQLite did not get that path
and kept DELETE-every-table plus a re-seed. The suite grew from ~1,400 tests to 3,420;
SQLite CI paid the old reset 3,420 times (~19 min) while Postgres paid a file copy
(~7 min). This file now uses the snapshot restore on both engines — `CREATE DATABASE
… TEMPLATE …` on Postgres, a file copy on SQLite.

Which snapshot depends on what the test asked for. A test that uses `client` has always
seen the prototype dataset (the lifespan seeds). A test that does not has always seen
an empty database. The copy also subsumes schema repair: a test that downgrades and
fails used to leave the schema behind; the next test replaces the whole database.
"""
import contextlib
import os

# Must be set before app modules import settings. setdefault so CI can point the
# suite at Postgres (DATABASE_URL=postgresql+psycopg://...) to exercise the real
# Alembic chain and pgvector `<=>` search path; local runs default to SQLite.
os.environ.setdefault("DATABASE_URL", "sqlite:///./.pytest.db")
os.environ["SEED_ON_START"] = "true"
# The credential retry loop is OFF for the suite (PRD-25 S2b). A background task that fires
# mid-test turns an unrelated assertion into a flake, and the loop's own tests drive
# `run_once` directly rather than waiting on a timer — so nothing is lost by silencing it and
# a whole class of intermittent failure is avoided. `test_credential_retry_loop.py` turns it
# back on explicitly for the tests that are ABOUT the task.
os.environ["CREDENTIAL_RETRY_SECONDS"] = "0"
os.environ["MEMORY_JUDGE_REFRESH_SECONDS"] = "0"
os.environ["PLAN_GRANT_CHECK_SECONDS"] = "0"
# The log-export drain is OFF for the suite, for the identical reason (PRD-47 S15). Its tests
# drive `drain_once` directly and flip `mark_exporter_running()` when they are ABOUT the
# running-exporter path — which is also what makes `queue_depth` report unknown here rather
# than a reassuring zero.
os.environ["LOG_EXPORT_SECONDS"] = "0"
os.environ["AUTO_UPDATE_TICK_SECONDS"] = "0"
os.environ["QUESTION_SWEEP_SECONDS"] = "0"
os.environ["TLS_SYNC_SECONDS"] = "0"
# The project-sync flush is OFF for the suite (GRPH-1735). Its tests drive `flush_once`
# on a fake clock. A timer that reached the network mid-test would be a flake.
os.environ["SYNC_FLUSH_SECONDS"] = "0"
# The proposal pull is OFF for the suite (GRPH-1737). Its tests drive
# `project_sync_proposals.run_due` on a fake clock. A live tick would call the
# console, or the absence of one, in the middle of unrelated tests.
os.environ["PROPOSAL_POLL_SECONDS"] = "0"
# The CI pull loop is OFF for the suite (GRPH-1822). Its tests drive `ci_pull.run_once`
# on a fake clock and a fake GitHub. A timer that reached api.github.com mid-test — or
# wrote an attestation onto a fixture item — would be a flake.
os.environ["CI_PULL_SECONDS"] = "0"
# The repository-visibility refresh is OFF for the suite (GRPH-3716). Its tests drive
# `repo_visibility.refresh` / `refresh_due` directly. A timer that reached api.github.com
# mid-test would be a flake.
os.environ["REPO_VISIBILITY_SECONDS"] = "0"
# The harness review-check refresh is OFF for the suite (GRPH-3799). Its tests drive the
# loop and `check_reviews_all` directly; an immediate startup pass would rewrite fixture
# checks mid-test.
os.environ["REVIEW_CHECKS_SECONDS"] = "0"
# The registration sender is OFF for the suite (GRPH-2108). Its tests drive
# `registration.send_due` with a fake intake. A live tick would post every fixture account
# to feedback.asc-me.dev.
os.environ["REGISTRATION_SEND_SECONDS"] = "0"
# bcrypt at its minimum cost. Set before the templates are built so the SEEDED user's hash
# is cheap too: `checkpw` reads the cost from the stored hash, and at the production 12 every
# `auth` login cost ~180 ms — the single largest fixture cost in the suite (measured
# 2026-11-01: 157 s of 334 s of fixture setup on a third of the suite). Production keeps 12.
os.environ["BCRYPT_ROUNDS"] = "4"
# Placeholder email domains (GRPH-2102): the suite signs up ~112 `@example.com` accounts,
# so it runs with the check off. test_signup_email_domains turns it back on to prove the
# default blocks.
os.environ["ALLOW_PLACEHOLDER_EMAILS"] = "true"
# The suite boots the app on Postgres with the published default secret; only this machine
# reaches a test run, which is what lets a published secret start (GRPH-3499).
os.environ["BIND_ADDRESS"] = "127.0.0.1"


def _database_per_worker() -> None:
    """Give each xdist worker its own database (GRPH-353).

    Not optional under `-n`. The suite empties every table between tests, so workers
    sharing one database would truncate each other's rows mid-test — and the failures would
    land on whichever test happened to be reading at the time, nowhere near the cause.

    A no-op without xdist, so a serial run is byte-for-byte what it was.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER")  # "gw0", "gw1", … ; unset when serial
    if not worker:
        return

    from tests.dbnames import refuse_if_in_use, worker_url

    url = os.environ["DATABASE_URL"]
    # Idempotent. This module rewrites the environment at IMPORT time, and pytest can load
    # it more than once — it happened, and produced `graphban_test_gw0_gw0` plus eighteen
    # stray databases without a single test failing, because the engine was already bound
    # to the first name. Cheap to make re-entrant; expensive to notice when it is not.
    if url.endswith(f"_{worker}") or url.endswith(f"_{worker}.db"):
        return

    isolated = worker_url(url, worker)
    if isolated == url:
        # REFUSE RATHER THAN NO-OP (GRPH-568). An unchanged URL means every xdist worker shares
        # one database and they race to create the schema — measured at 2,659
        # `table users already exists` errors, loud and pointing nowhere near the cause. The
        # previous derivation did this silently for any sqlite name that was not the default,
        # which broke the escape hatch GRPH-554's own lock message recommends.
        from tests.dbnames import NotIsolated

        raise NotIsolated(
            f"{url!r} did not yield a per-worker database for {worker!r}, so every worker "
            "would share it. Run serially, or use a DATABASE_URL whose final path segment can "
            "carry a worker suffix."
        )
    os.environ["DATABASE_URL"] = isolated
    if not url.startswith("sqlite"):
        base, _, _ = url.rpartition("/")
        _, _, name = worker_url(url, worker).rpartition("/")
        # Before adopting it, and before this process connects — so any backend on that
        # database belongs to another run (GRPH-534).
        refuse_if_in_use(f"{base}/postgres", name)
        _create_database(f"{base}/postgres", name)


def _create_database(admin_url: str, name: str) -> None:
    """`CREATE DATABASE` on the same server, ignoring "already exists".

    Talks to `postgres` rather than the target, because you cannot create a database from
    inside the one you are creating. Autocommit because CREATE DATABASE cannot run in a
    transaction.
    """
    from sqlalchemy import create_engine, text

    engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            exists = conn.execute(
                text("select 1 from pg_database where datname = :n"), {"n": name}
            ).first()
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        engine.dispose()


_database_per_worker()

# CLAIM THE SQLITE FILE, after the per-worker rewrite has settled DATABASE_URL and before
# anything connects (GRPH-554). Postgres got this guard in GRPH-534; SQLite did not, so two
# runs in one working tree shared one file — and because the suite deletes and rebuilds that
# file, one run unlinks the database the other has open. It surfaces as "no such table",
# "readonly database", "malformed database schema" or a UNIQUE violation in the seed, none of
# which name the cause. Refusing costs one clear error; not refusing cost this repository a
# recurring mystery.
from tests.dbnames import claim_sqlite  # noqa: E402

claim_sqlite(os.environ["DATABASE_URL"])


# A test database is thrown away, so it never needs to survive a power cut. SQLite's default
# (synchronous=FULL) waits for the disk on every commit, and the suite commits constantly.
# Measured 2026-12-24 on ms-s1-ubt with 5-6 SQLite shards running: 63-152 ms a commit at FULL,
# 0.02-0.03 ms at OFF. Every SQLite shard that started there between 21:04 and 21:22 UTC hit
# its 15-minute bound. OFF skips only the wait: locking, transactions, rollback and
# constraints are unchanged. Tests only — `app/db.py` leaves the default for a real database.
def _sqlite_tests_do_not_wait_for_the_disk() -> None:
    import sqlite3

    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    # On the class, before `app.db` is imported: it covers the app's engine and any engine a
    # test makes for itself.
    @event.listens_for(Engine, "connect")
    def _synchronous_off(dbapi_connection, _record):
        if isinstance(dbapi_connection, sqlite3.Connection):
            dbapi_connection.execute("PRAGMA synchronous=OFF")


_sqlite_tests_do_not_wait_for_the_disk()
import pytest
from fastapi.testclient import TestClient

from tests import schema_probe


# ---- outputSchema conformance (GRPH-495) ---------------------------------------------
#
# Split across three hooks because the observation happens in workers and the verdict has to
# be reached in the controller — the same shape pytest-cov uses to combine coverage data.
# See tests/schema_probe.py for what is being checked and why it is observed rather than
# read statically.


def pytest_configure(config):
    from tests import noresolver

    from app import event_setup
    event_setup.setup()  # GRPH-3596: tests are an entry point
    noresolver.install()
    # The controller mints the directory; xdist workers inherit it through the environment
    # when execnet spawns them. `setdefault` is what makes the worker keep the inherited
    # value instead of minting a second one nobody reads.
    # GRPH-3780: a directory made here is removed when the session ends; one supplied
    # through the environment (CI, or the controller's, inherited by a worker) never is.
    config._gb_probe_owned = schema_probe.claim_dir()
    schema_probe.install()
    # GRPH-2384: with GB_STACKDUMP_DIR set (CI's pytest steps), SIGUSR1 dumps every thread's
    # stack and the running test. A no-op otherwise. See tests/stackdump.py.
    config.pluginmanager.import_plugin("tests.stackdump")
    config.addinivalue_line(
        "markers", "pure: skip the per-test snapshot and refuse database connections")
    config.addinivalue_line(
        "markers", "sign_off_gate: run `review.sign_off_before_done` as production does (on)")
    _kind_gate_marker(config)
    config.addinivalue_line(
        "markers", "project_guard: checks a list of all routes, columns, tools, locks, docs, "
                   "migrations or generated files; the small backend check always selects it")
    config.addinivalue_line(
        "markers", "outside_review_switch: run `review.outside_review` as production does (off)")
    config.addinivalue_line(
        "markers", "link_consent: ask for a project link as production does (a request waits "
                   "for the linked project's owner, GRPH-3496)")


def _kind_gate_marker(config):
    config.addinivalue_line(
        "markers", "kind_gate: run the GRPH-3485 check (a type before `next`) as production does")


# Project-wide guards: tests that walk ALL routes, columns, tools, locks, docs, migrations or
# generated files. A diff can break one without touching anything the test imports, so the
# small backend check (scripts/scan_ci.py `backend_plan`) always selects them (GRPH-P172). A new
# test matching `scan_ci.GUARD_SHAPE` and missing here fails
# `test_every_project_wide_test_carries_the_guard_marker`. That test reads the list of every
# test file, so its own file, test_scan_ci.py, is on this list too. Keep this a plain literal:
# scan_ci reads it without importing.
PROJECT_GUARD_FILES = frozenset({
    "test_acceptance_mcp_surface.py", "test_agent_calls.py",
    "test_an_unreadable_revision_is_not_a_bounce.py", "test_api.py",
    "test_authority_gates.py", "test_spec_review_seat.py", "test_bootstrap.py", "test_bound_only_seat.py",
    "test_box_settings_admin.py", "test_ci_pull.py", "test_ci_shape.py",
    "test_clustering_symbols.py", "test_code_graph_analysis.py", "test_code_map_bounded.py",
    "test_collision_shared_files.py", "test_compose_settings.py",
    "test_configuration_doc.py", "test_console_link.py", "test_contributions.py",
    "test_decision_waits.py",
    "test_decompose_files_line.py", "test_decompose_prd.py",
    "test_decompose_requires_approved.py", "test_decompose_touchpoints.py",
    "test_derived_status.py", "test_docs_completeness.py", "test_docs_sync.py",
    "test_documents.py", "test_documents_reference.py", "test_fleet_adversarial_gate.py",
    "test_fleet_bounce.py", "test_fleet_enrolment.py", "test_fleet_presence.py",
    "test_fleet_roster.py", "test_fleet_spawn_independence.py", "test_flow_tool.py",
    "test_get_prd.py", "test_gitops.py", "test_graphban_release.py",
    "test_grill_goes_nowhere.py", "test_health_collation.py", "test_host_install.py",
    "test_import_sources.py", "test_infra_identity.py", "test_item_kind.py",
    "test_key_route_reach.py", "test_lean_projection.py", "test_linear_adapter.py",
    "test_live.py", "test_llm_meter.py", "test_lock_constraints.py", "test_mcp_annotations.py",
    "test_mcp_contract_snapshot.py", "test_mcp_errors.py", "test_mcp_footprint.py",
    "test_mcp_role_manifest.py", "test_negotiation_key.py", "test_origin_app.py", "test_phase4.py", "test_playbooks.py",
    "test_prd_coverage.py", "test_prd_key_own_wave.py", "test_prd_key_routes.py",
    "test_prd_sync.py", "test_presence_no_write_path.py", "test_project_delete.py",
    "test_project_link_consent.py", "test_project_link_reach.py",
    "test_project_sync_outbox.py", "test_question_subjects.py", "test_refusals.py",
    "test_release_channels.py", "test_release_cut.py", "test_review_only_seat.py",
    "test_review_seat_key.py",
    "test_rule_pack.py", "test_rule_toggles.py", "test_rules_import_buckets.py",
    "test_scan_ci.py", "test_scans.py", "test_schema_teardown.py",
    "test_signup_email_domains.py",
    "test_spec_alignment.py",
    "test_spec_guidance.py", "test_stack_app_record.py", "test_stack_publish.py",
    "test_stack_topology.py", "test_stamp_only.py", "test_subagent_fleet.py",
    "test_tier_savings.py", "test_tool_tiers.py", "test_upstream.py",
    "test_user_preferences.py", "test_wait_autolink.py",
})

#: GRPH-3485. Test files of the internal paths that create a task or promote one to `next`.
#: Every test in them runs with the check ON, so a path that starts failing on it fails
#: here. A fixture in one of these files that puts a task in `next` gives it a type. A new
#: internal path's test file belongs on this list.
KIND_GATE_FILES = frozenset({
    "test_assistant_approval.py",       # the in-app assistant's update_item / create_item
    "test_assistant_tools.py",
    "test_bench_key_limits.py",         # bench.open_run
    "test_bench_runs.py",
    "test_contributions.py",            # contributions.file_update_problem
    "test_decompose.py",                # decompose_prd, splits, walk items
    "test_decompose_blocks.py",
    "test_decompose_prd.py",
    "test_decompose_split_dependencies.py",
    "test_decompose_walk_clauses.py",
    "test_delegation.py",               # the S attempt cap's wait
    "test_dropped_scope_promotion.py",  # prds.promote_dropped
    "test_evals.py",                    # eval fixtures
    "test_negotiation_questions.py",    # negotiation_questions.ask's clause question
    "test_gitops.py",                   # gitops.file_migration_plan
    "test_item_kind.py",
    "test_line_intake.py",              # a bug request accepted onto the line
    "test_link_oversight.py",           # suggestions.file_suggestion
    "test_outside_review.py",           # outside_review.file
    "test_phase5.py",                   # the GitHub issue webhook, the platform issue route
    "test_prd_link_delivery.py",
    "test_prd_links.py",
    "test_project_link_specs.py",       # project_links' proposed contract change
    "test_project_sync_proposals.py",   # console proposals: create and edit
    "test_request_triage_actions.py",   # requests.accept_request
    "test_runs_api.py",
    "test_shard_refresh_item.py",       # the shard-weight filing
    "test_spec_cause_decisions.py",     # spec_causes files a prompt issue from a confirmed cause
    "test_spec_review_details.py",      # spec_reviews' security fix
    "test_spec_reviews.py",
    "test_triage_console_wire.py",      # triage accept, routed requests
    "test_triage_decisions.py",
    "test_triage_moves.py",
})


def pytest_collection_modifyitems(config, items):
    """Mark the `KIND_GATE_FILES` tests, then CI sharding: keep only this shard's files (see
    tests/sharding.py), a no-op unless `GRAPHBAN_TEST_SHARD` is set."""
    from tests import sharding

    for it in items:
        if it.path.name in KIND_GATE_FILES:
            it.add_marker(pytest.mark.kind_gate)
        if it.path.name in PROJECT_GUARD_FILES:
            it.add_marker(pytest.mark.project_guard)
    kept, dropped = sharding.select(items, sharding.env_value())
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept


def _is_full_run(config) -> bool:
    """Was this the whole suite, or a selection?

    Only a full run can demand that every tool was exercised. Running one file must not
    fail because the other fifty tools did not happen — that would make the ratchet
    something people learn to ignore, which is worse than not having it.
    """
    if config.option.keyword or config.option.markexpr:
        return False
    # A CI shard ran a slice of the files. The full-coverage demand belongs to the job that
    # merges every SQLite shard's observations (`schema_probe.py merge`, GRPH-1968).
    if _is_shard():
        return False
    ini = config.getini("testpaths") or []
    return all(arg in ("", ".", *ini) for arg in config.args)


def _is_shard() -> bool:
    from tests import sharding

    return sharding.parse(sharding.env_value()) not in (None, (1, 1))


def pytest_sessionfinish(session, exitstatus):
    config = session.config
    if hasattr(config, "workerinput"):   # an xdist worker: record and let the controller judge
        schema_probe.dump()
        return
    try:
        _controller_finish(session, config)
    finally:
        schema_probe.release_dir(getattr(config, "_gb_probe_owned", None))


def _controller_finish(session, config):
    schema_probe.dump()                  # serial run: this process is both halves
    if _is_shard():
        # The CI shards are judged together by a later job (`schema_probe.py merge`,
        # GRPH-1968), which needs the manifest this shard ran against beside its calls.
        schema_probe.dump_declared()
    failures = schema_probe.report(_is_full_run(config))
    if failures:
        config._gb_schema_failures = failures
        session.exitstatus = 1


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    failures = getattr(config, "_gb_schema_failures", None)
    if failures:
        terminalreporter.section("outputSchema conformance (GRPH-495)", red=True, bold=True)
        for line in failures:
            terminalreporter.write_line(line)


@pytest.fixture(autouse=True)
def _no_serve_loop_on_a_closed_socket():
    # GRPH-2333: a test that closes a server's socket without `shutdown()` leaves its
    # `serve_forever` thread spinning for the rest of the worker's session. Ten of them made
    # one test take 112s where it takes 6s, and that is what ran SQLite shard 3/3 (and
    # Postgres 2/3) into the job bound with no FAILED line. The test that leaves one fails
    # here, and the loop is stopped so later tests do not pay for it. See tests/stubserver.py.
    yield
    from tests import stubserver

    left = stubserver.closed_but_serving()
    if left:
        stubserver.stop(left)
        pytest.fail(stubserver.describe(left), pytrace=False)


@pytest.fixture(autouse=True)
def _project_links_agreed(request, monkeypatch):
    # GRPH-3496: a link made by a key is a request until the linked project's owner agrees.
    # Tests about what a live link allows make theirs live at once; `@pytest.mark.link_consent`
    # runs the real rule.
    if request.node.get_closest_marker("link_consent"):
        return
    from app.services import project_links

    monkeypatch.setattr(project_links, "_owns", lambda db, user_id, project_id: True)


@pytest.fixture(autouse=True)
def _no_name_resolution():
    # GRPH-2387: the suite must not depend on the runner's resolver. `socket.getaddrinfo` is
    # replaced for the whole process (pytest_configure): a lookup of anything but localhost
    # or a loopback literal raises, naming the host. A caller that swallows the refusal still
    # fails its test here. See tests/noresolver.py.
    from tests import noresolver

    noresolver.take()
    yield
    hosts = noresolver.take()
    if hosts:
        pytest.fail(noresolver.describe(hosts), pytrace=False)


@pytest.fixture(autouse=True)
def _kind_gate_off(request, monkeypatch):
    # GRPH-3485: production refuses an untyped new task in `next`. The existing suite files
    # many `next` tasks as bare fixtures that no type would change; a test marked
    # `kind_gate` runs the check, and so does every test in a `KIND_GATE_FILES` file.
    if request.node.get_closest_marker("kind_gate") is None:
        from app.services import items as items_svc
        monkeypatch.setattr(items_svc, "_KIND_GATE", False)
    yield


@pytest.fixture(autouse=True)
def _reset_rate_limit():
    # The spam limiter keeps in-process state; clear it so tests don't leak counts.
    from app.services import ratelimit

    ratelimit._hits.clear()
    yield


@pytest.fixture(autouse=True)
def _reset_grill_jobs():
    # GRPH-3803: grill jobs are keyed on PRD ids, which repeat across fresh test databases.
    from app.services import prds as prd_svc

    prd_svc._GRILL_JOBS.clear()
    yield
    prd_svc._GRILL_JOBS.clear()


@pytest.fixture(autouse=True)
def _reset_agent_call_counter():
    # GRPH-3335: `agent_calls._inserts` counts recorded calls per PROCESS, and every
    # SWEEP_EVERY-th one runs a DELETE inside the call being measured. Shared across tests,
    # the boundary lands on whichever test happens to be 200th and a statement-count
    # comparison reads [20, 21] at random. Each test starts its own count; production
    # behaviour is unchanged.
    from app.services import agent_calls

    agent_calls._inserts = 0
    yield


@pytest.fixture(autouse=True)
def _recommendations_shown_first(monkeypatch):
    # GRPH-3111: one recommendation in five is hidden until the person answers, drawn at random
    # when it is recorded. Tests that read the text must not flake on that draw; the ones that
    # test answering first set `_draw_answer_first` themselves.
    from app.services import rulings

    monkeypatch.setattr(rulings, "_draw_answer_first", lambda: False)
    yield


@pytest.fixture(autouse=True)
def _forget_held_waiting():
    # GRPH-2352: the Triage waiting count is held in-process per project, keyed on a
    # fingerprint of the project's rows. Every test restores the same template, so two tests
    # can share a fingerprint — drop the hold so one test never reads another's count.
    from app.services import triage

    triage.forget_held_waiting()
    yield


@pytest.fixture(autouse=True)
def _forget_measured_cache():
    # GRPH-2792: `measured` and `probe_suggestions` are held in-process per project, keyed
    # on a watermark of the project's attempts. Every test restores the same template, so
    # two tests can share a watermark — drop the memo so one test never reads another's
    # matrix. Rollups and priors are not in the watermark; a restored database must not
    # keep the previous test's cells for the ceiling.
    from app.services import delegation

    delegation.forget_measured_cache()
    yield


@pytest.fixture(autouse=True)
def _new_projects_at_advise(monkeypatch):
    # GRPH-3505: a NEW project starts at `enforce`. Most tests build a project and then review
    # on one shared key, which models an existing (advise) project, so the suite starts new
    # projects at advise. test_review_key_setting restores the real default for its own test.
    from app.services import projects as projects_svc

    monkeypatch.setattr(projects_svc, "NEW_PROJECT_REVIEW_KEY_RULE", "advise")
    yield


@pytest.fixture(autouse=True)
def _no_ci_deployment(monkeypatch):
    # GRPH-1633: on a deployment with CI (a non-zero `pr_cooldown_seconds`), an item whose work
    # is on a branch needs a linked PR, and the PR `suite_green`, before `done`. Most tests sign
    # off a branch item to exercise something else, so the suite runs as the documented
    # deployment with no CI (cooldown 0). Tests ABOUT the PR gates set a cooldown themselves
    # (test_pr_cooldown, test_done_without_pr, ...), which this does not override.
    from app.config import settings

    monkeypatch.setattr(settings, "pr_cooldown_seconds", 0, raising=False)
    yield


@pytest.fixture(autouse=True)
def _no_sign_off_gate(monkeypatch, request):
    # GRPH-1940: production refuses `done` without an independent `fleet.sign_off` unless the
    # project's `review.sign_off_before_done` rule is off. Most tests close an item with a CI
    # receipt to exercise something else, so the suite runs as a project that turned the rule
    # off. Tests ABOUT the gate mark themselves `sign_off_gate` and get the real default (on).
    if request.node.get_closest_marker("sign_off_gate") is None:
        from app.services import rule_toggles

        monkeypatch.setattr(rule_toggles, "sign_off_before_done", lambda db, project_id: False)
    yield


@pytest.fixture(autouse=True)
def _outside_review_on(monkeypatch, request):
    # GRPH-3053: production refuses `request_review` until a signed-in owner or admin turns on
    # the project's `review.outside_review` rule, and a box whose pack does not carry the rule
    # (this suite's) reads it as off. Most tests of outside review ask for one to exercise what
    # happens after it is accepted, so the suite runs as a project that turned the rule on and
    # listed no package sites. Tests ABOUT the switch mark themselves `outside_review_switch`
    # and get the real default (off).
    if request.node.get_closest_marker("outside_review_switch") is None:
        from app.services import rule_toggles

        monkeypatch.setattr(rule_toggles, "outside_review_on",
                            lambda db, project_id: bool(project_id))
        monkeypatch.setattr(rule_toggles, "outside_review_package_sites",
                            lambda db, project_id: [])
    yield


@pytest.fixture(autouse=True)
def _no_rule_library_sync(monkeypatch):
    # GRPH-1418: `get_db` re-reads the installed pack's sha at most every SYNC_TTL seconds, so
    # whether a request carries that statement depends on the wall clock. Statement-count tests
    # would flake on it. Off by default; tests of the sync opt in by setting SYNC_TTL themselves.
    from app.services import rule_toggles

    monkeypatch.setattr(rule_toggles, "SYNC_TTL", float("inf"))
    yield


def _is_sqlite() -> bool:
    from app.db import engine

    return engine.url.drivername.startswith("sqlite")


def _build_schema() -> None:
    """Bring the database to head. A no-op once it is there (~14 ms on Postgres).

    Also the repair path: a test that downgrades and fails before upgrading back leaves the
    schema behind, and every later test would fail somewhere far from the cause.
    """
    if _is_sqlite():
        from app.db import init_db

        init_db()
    else:
        from app.migrate import run_migrations

        run_migrations()


# Postgres restores each test from a TEMPLATE database rather than emptying the live one
# (GRPH-529). Two templates per worker, because the two are genuinely different states:
_TMPL_EMPTY = "_t0"    # schema at head, no rows — what a test WITHOUT `client` sees today
_TMPL_SEEDED = "_t1"   # schema at head, prototype dataset loaded


_ADMIN = None
_COPY_STRATEGY = ""


def _admin_engine():
    """A connection to `postgres`, because you cannot DROP the database you are in.

    One per worker, kept for the session: `_copy_database` runs before EVERY test, and
    building and disposing an engine each time cost a fresh connection per test."""
    global _ADMIN, _COPY_STRATEGY
    if _ADMIN is None:
        import sqlalchemy as sa

        from app.db import engine

        _ADMIN = sa.create_engine(engine.url.set(database="postgres"),
                                  isolation_level="AUTOCOMMIT", pool_size=1)
        with _ADMIN.connect() as conn:
            version = int(conn.exec_driver_sql("SHOW server_version_num").scalar())
        # Postgres 15 made WAL_LOG the default copy strategy; for a small template on tmpfs
        # FILE_COPY is the faster of the two (measured 11 ms vs 16 ms median, pg16).
        _COPY_STRATEGY = " STRATEGY FILE_COPY" if version >= 150000 else ""
    return _ADMIN


def _terminate_backends(conn, *names: str) -> None:
    """End every other connection to these databases: a session some test opened and did
    not close holds its locks until it does."""
    from sqlalchemy import text

    for name in names:
        conn.execute(text(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = :n AND pid <> pg_backend_pid()"), {"n": name})


def _copy_database(source: str, target: str) -> None:
    """Replace `target` with a copy of `source`.

    Postgres: `CREATE DATABASE target TEMPLATE source` — a file copy, and in CI a RAM
    copy since the cluster lives in tmpfs. It refuses to copy a database anyone is
    connected to, so both ends are cleared first. `engine.dispose()` handles our own
    pool; the terminate covers a connection some test opened and did not close.

    SQLite: the same idea with no server — copy the file. The caller has disposed the
    pool; leftover WAL/journal on the target is dropped so it cannot roll into the
    snapshot.
    """
    from app.db import engine

    engine.dispose()
    if _is_sqlite():
        from tests.dbnames import copy_sqlite_file

        copy_sqlite_file(source, target)
        return

    admin = _admin_engine()
    with admin.begin() as conn:
        _terminate_backends(conn, source, target)
        conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{target}"')
        conn.exec_driver_sql(f'CREATE DATABASE "{target}" TEMPLATE "{source}"{_COPY_STRATEGY}')


def _build_templates() -> None:
    """Build both templates once per worker: migrate, snapshot, seed, snapshot.

    The seed used to run inside the app's lifespan on EVERY test — this conftest's own
    docstring called it "the largest cost left", at ~198 ms, and recorded that hoisting it
    needed a per-test transaction the downgrade tests cannot live inside. A template needs
    no transaction: the seeded rows are already in the file being copied, and `seed()`
    short-circuits on `select(User).limit(1)`, so the lifespan's call becomes one SELECT.
    """
    from app.db import SessionLocal, engine
    from app.providers.llm_meter import spans_unpersisted
    from app.seed import seed

    from tests.dbnames import template_name

    live = engine.url.database
    _build_schema()
    _copy_database(live, template_name(live, _TMPL_EMPTY))
    db = SessionLocal()
    try:
        # The seed embeds its shards inside its own write transaction, so on SQLite every
        # span write waited out its busy timeout and then failed: ~7.5s of every session
        # start, no row ever written (GRPH-2393). The template carried no span rows then
        # and carries none now; the spans are still logged.
        with spans_unpersisted():
            seed(db)      # commits
    finally:
        db.close()
    _copy_database(live, template_name(live, _TMPL_SEEDED))


def _drop_templates() -> None:
    """Leave nothing behind. A worker that dies mid-session leaves its templates, and the
    next session's restore would fail on a name already taken — so the build side
    drops before creating too, and this is the tidy path rather than the only one."""
    from app.db import engine
    from tests.dbnames import template_name, unlink_sqlite_path

    live = engine.url.database
    engine.dispose()
    if _is_sqlite():
        for suffix in (_TMPL_EMPTY, _TMPL_SEEDED):
            unlink_sqlite_path(template_name(live, suffix))
        return

    from sqlalchemy import text

    admin = _admin_engine()
    try:
        with admin.begin() as conn:
            for suffix in (_TMPL_EMPTY, _TMPL_SEEDED):
                name = template_name(live, suffix)
                conn.execute(text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :n AND pid <> pg_backend_pid()"), {"n": name})
                conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')
    finally:
        admin.dispose()


def _drop_worker_database() -> None:
    """Drop the database this worker created, at the end of its session (GRPH-534).

    Nothing used to remove these: one developer machine had 76, 771 MB, four base names
    across eighteen workers, from every parallel run ever done against that container. In CI
    the job is ephemeral so it never showed.

    The decision and the DROP both live in `tests.dbnames.drop_if_ours`, which is importable
    without side effects and therefore testable. That split is not tidiness — this is the
    destructive path, and the first version kept the check inline here: `owns()` was
    thoroughly tested, and deleting the call to it from this function broke no test at all.
    The sabotage pass caught exactly that.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return
    from app.db import engine

    url = engine.url.render_as_string(hide_password=False)
    engine.dispose()

    if _is_sqlite():
        # SQLITE USED TO RETURN EARLY HERE, and its worker FILES accumulated exactly the way
        # the Postgres databases did before GRPH-534 — eighteen of them in one working tree.
        # The early return was correct about the reason (there is no server to DROP on) and
        # wrong to stop there, which GRPH-554's acceptance said and GRPH-554 did not do.
        from tests.dbnames import unlink_if_ours

        unlink_if_ours(url, worker)
        return

    from tests.dbnames import drop_if_ours

    drop_if_ours(url, worker)


# Tables dropped per transaction. One `drop_all` held every table's locks (and those of its
# indexes, toast tables and foreign keys) until a single commit: 191 tables is well past
# 64 x max_connections shared lock slots once four xdist workers do it together
# (GRPH-3633, "out of shared memory"). Small batches cap one worker's peak.
_DROP_BATCH = 10


def _drop_tables_in_batches(engine, tables, batch: int = _DROP_BATCH) -> int:
    """Drop `tables` (children before parents) `batch` per transaction; returns the
    number of transactions used."""
    from sqlalchemy.schema import DropTable

    ordered = list(reversed(list(tables)))
    n = 0
    for i in range(0, len(ordered), batch):
        with engine.begin() as conn:
            for t in ordered[i:i + batch]:
                conn.execute(DropTable(t, if_exists=True))
        n += 1
    return n


def _drop_schema(*, teardown: bool = False) -> None:
    from sqlalchemy import text

    from app.db import Base, engine

    if not _is_sqlite():
        # The last test on a worker has no next test whose snapshot restore would terminate
        # a session it leaked; an idle-in-transaction one blocks DROP TABLE forever
        # (GRPH-2236: a post-commit refresh left an AccessShareLock on rule_decision_pull).
        engine.dispose()
        with _admin_engine().begin() as conn:
            _terminate_backends(conn, engine.url.database)
        if teardown and os.environ.get("PYTEST_XDIST_WORKER"):
            # `_drop_worker_database` drops this whole database straight after; dropping
            # each table first only spent shared lock slots (GRPH-3633).
            return
        _drop_tables_in_batches(engine, Base.metadata.sorted_tables)
        # alembic_version isn't in Base.metadata; drop it too or a later `upgrade head`
        # would think the (now-dropped) schema is still current.
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
        return
    Base.metadata.drop_all(engine)


@pytest.fixture(scope="session", autouse=True)
def _schema():
    """Build the schema once for the whole session, and leave nothing behind.

    Both engines restore from snapshots now, so the session fixture is one path:
    drop whatever a previous run left, build empty+seeded templates, yield, then
    drop templates and the worker's own database. SQLite used to return before
    `_drop_worker_database` — a `-n 4` run left all four `.pytest_gw*.db` behind
    with the helper fully tested and correctly called from a function nothing reached.
    """
    _drop_schema()  # a previous run may have died mid-test
    _build_templates()
    yield
    _drop_schema(teardown=True)
    _drop_templates()
    _drop_worker_database()


_PURE_REFUSED = "Database access in a pure test"


class _Refusals:
    """The database calls one armed guard refused, each as `(seam, thread name)`."""

    def __init__(self):
        self._seen: list[tuple[str, str]] = []

    def add(self, seam: str) -> None:
        import threading

        self._seen.append((seam, threading.current_thread().name))

    def take(self) -> list[str]:
        """The seams refused since the last call, in order, and forget them.

        A test that provokes a refusal on purpose takes it; one left at the end of the
        test fails it."""
        seen, self._seen = self._seen, []
        return [seam for seam, _ in seen]

    def left(self) -> list[str]:
        return [f"{seam} in {thread}" for seam, thread in self._seen]


@contextlib.contextmanager
def _database_refused():
    """Refuse every database connection until exit, then fail for a refusal nobody took.

    Blocks the pool and direct calls to either driver. `Pool.connect` is the one that
    matters for a connection ALREADY in the pool: checking it out never calls a driver,
    so without it a pure test reads the rows the test before it committed.

    The refusal raises `pytest.fail` where the call was made. That fails the test only
    when the caller is the test's own thread and nothing in between catches it: a worker
    thread ends with a warning, and `decompose._work` catches BaseException, so the
    mislabelled test stayed green (GRPH-2951 bounce). Each refusal is therefore recorded
    too and the exit fails for any still there, as `noresolver.take()` does with
    `_no_name_resolution` for a swallowed lookup.
    """
    import sqlite3

    import psycopg
    from sqlalchemy.pool import Pool

    refusals = _Refusals()

    def refuse(seam):
        def refused(*args, **kwargs):
            refusals.add(seam)
            pytest.fail(f"{_PURE_REFUSED} ({seam}). Remove @pytest.mark.pure to restore a snapshot.")

        return refused

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Pool, "connect", refuse("Pool.connect"))
        patch.setattr(sqlite3, "connect", refuse("sqlite3.connect"))
        patch.setattr(sqlite3.dbapi2, "connect", refuse("sqlite3.dbapi2.connect"))
        patch.setattr(psycopg, "connect", refuse("psycopg.connect"))
        yield refusals
    left = refusals.left()
    if left:
        pytest.fail(
            f"{_PURE_REFUSED}: {left} was refused and the refusal did not fail the test. "
            "It was made off the test's thread, or something caught it. "
            "Remove @pytest.mark.pure to restore a snapshot.", pytrace=False)


@pytest.fixture(autouse=True)
def _clean_database(_schema, request):
    """Every test with database access starts against a known database.

    Autouse because the alternative is an invariant held by convention. Before the schema
    was hoisted, a test that reached the database WITHOUT `client` found no tables at all
    and failed loudly; now it would quietly read whatever the previous test left, which is
    the kind of thing that surfaces as an unexplained flake months later.

    This is a snapshot restore rather than a truncate-and-reseed (GRPH-529): the seeded
    rows arrive in the file copy instead of being INSERTed again for every test. SQLite
    used to DELETE every table and re-seed; that is the 19-minute CI job.

    **Which template depends on what the test asked for**, read off its own fixture
    closure. A test that uses `client` gets the app's lifespan, which seeds — so it has
    always seen the prototype dataset. A test that does not has always seen an empty
    database. Copying the seeded template to both would hand ~109 tests rows they have
    never had, and the ones that break would break in ways unrelated to what they test.

    The copy also subsumes the schema repair the old path needed: a test that downgrades
    and fails before upgrading back used to leave the schema behind for everything after
    it. The next test does not repair that schema, it replaces the whole database.
    """
    from app.db import engine
    from tests.dbnames import template_name

    # GRPH-2951: only explicitly audited tests can skip the copy. Fixture names
    # alone cannot tell us whether a test opens a session in its body, so database
    # access is refused for the whole test, including dependent fixtures and their
    # teardown, and a refusal the test did not take fails it here.
    if request.node.get_closest_marker("pure"):
        with _database_refused() as refusals:
            yield refusals
        return

    live = engine.url.database
    seeded = "client" in request.fixturenames
    _copy_database(template_name(live, _TMPL_SEEDED if seeded else _TMPL_EMPTY), live)
    yield None


@pytest.fixture()
def database_refusals(_clean_database):
    """What the running pure test's guard refused. A test that provokes a refusal on
    purpose calls `.take()`; any other refusal fails the test when it ends."""
    assert _clean_database is not None, "database_refusals is for a @pytest.mark.pure test"
    return _clean_database


@pytest.fixture()
def refuse_database():
    """The pure guard as a context manager, for a test that has to reach the database
    first (to leave a connection in the pool) or has to see the guard's exit fail."""
    return _database_refused


@pytest.fixture()
def client(_clean_database):
    """Depends on the reset EXPLICITLY rather than trusting autouse ordering — the app's
    lifespan seeds on startup, and a reset that ran afterwards would wipe the seed."""
    from app.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture()
def auth(client):
    r = client.post(
        "/api/auth/login", json={"email": "alex@ascme-labs.com", "password": "graphban"}
    )
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture()
def decoy(client):
    """A populated SECOND project, for any test asserting that a read is project-scoped.

    Depends on `client` for the same reason every `db` fixture here does: the app's lifespan
    seeds on startup, so a session opened before it has no user to own a project.

    Opens its own session and commits, so a suite's own `db` fixture sees the rows without
    the two sharing identity map state. See `tests/decoy.py` for why this exists (GRPH-436).
    """
    from app.db import SessionLocal

    from tests.decoy import seed_decoy

    s = SessionLocal()
    try:
        yield seed_decoy(s)
    finally:
        s.close()
