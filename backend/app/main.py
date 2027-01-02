import asyncio
import pathlib
import re
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import event, text
from starlette.routing import Match

import logging

from app.config import settings
from app.errors import QuotaExceeded, Refused
from app.observability import RequestIdMiddleware
from app.db import SessionLocal, init_db
from app.version import __version__
from app.mcp_server import router as mcp_router
from app.routers import (
    artifacts,
    admin,
    agent,
    analytics,
    apikeys,
    arbiter as arbiter_routes,
    assistant,
    auth,
    bench,
    cli_pair,
    documents,
    fleet,
    harness,
    items,
    learning,
    linear,
    live,
    memory,
    orgs,
    oversight,
    platform,
    prds,
    projects,
    public,
    reports,
    requests,
    rules,
    slice_pull,
    specs,
    sync,
    tracker_links,
    usage,
)

from app import event_setup  # noqa: E402  (GRPH-3596)
event_setup.setup()


logger = logging.getLogger("graphban.main")


def setup_url_banner() -> str:
    """The line a self-hoster reads in `docker compose up` (GRPH-P67 G3)."""
    import os

    url = os.environ.get("PUBLIC_WEB_URL") or "http://localhost:8080"
    return f"Graphban is ready at {url} - open this to continue setup"


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.observability import configure_logging
    from app.security.startup import check_security

    configure_logging()  # structured logs + request-id stamping (AL-56)
    from app import serve

    serve.start_malloc_trim()  # this worker hands freed memory back to the kernel (GRPH-3627)
    check_security()  # refuse/warn on a weak JWT secret before serving (AL-44)
    from app.services import upstream as _upstream

    _upstream.warn_if_unconfigured()  # name a missing UPSTREAM_FEEDBACK_TOKEN (GRPH-1982)

    from app import leader

    # Once-per-deploy boot work runs under a Postgres advisory lock so N uvicorn workers
    # queue instead of racing (GRPH-1241); the later ones find it all already done.
    with leader.boot_lock():
        if settings.is_sqlite:
            # SQLite (tests / zero-infra dev): create tables directly.
            init_db()
        else:
            # Postgres: schema is owned by Alembic migrations.
            from app.migrate import run_migrations

            run_migrations()

        if settings.seed_on_start:
            from app.seed import seed

            db = SessionLocal()
            try:
                if seed(db):
                    logger.info("seed: loaded Graphban prototype dataset")
            finally:
                db.close()

        # SQLite create_all never runs 0301's stamp; start the unowned window here so a
        # key minted before owners still authenticates on the day this ships (GRPH-2722).
        db = SessionLocal()
        try:
            from app.security.apikey import stamp_unowned_idle_windows

            stamp_unowned_idle_windows(db)
        except Exception:  # noqa: BLE001
            logger.warning("unowned idle window stamp failed", exc_info=True)
        finally:
            db.close()

    # A release-story draft still `running` whose heartbeat has gone quiet has no worker
    # (GRPH-3779). A live draft in another worker is left alone.
    db = SessionLocal()
    try:
        from app.services import release_story_runs

        release_story_runs.mark_interrupted(db)
    except Exception:  # noqa: BLE001
        logger.warning("release story draft recovery failed", exc_info=True)
    finally:
        db.close()

    # The installed rule pack (GRPH-1329): every worker re-verifies and registers it, since
    # the library is per-process. Never fatal: a pack that no longer verifies is refused with
    # its reason (shown in the Library group) and the server serves without it.
    db = SessionLocal()
    try:
        from app.services import rule_pack

        rule_pack.reload_persisted(db)
    except Exception:  # noqa: BLE001
        logger.warning("installed rule pack reload failed", exc_info=True)
    finally:
        db.close()

    # The installed plan grant (GRPH-1343): verified here once, then only its expiry is compared.
    db = SessionLocal()
    try:
        from app.services import plan_grant

        plan_grant.load(db)
    except Exception:  # noqa: BLE001
        logger.warning("installed plan grant load failed", exc_info=True)
    finally:
        db.close()

    # The browser push key pair (GRPH-1582): every worker resolves it before serving, so push
    # needs no operator setup. `ensure_keys` never raises; this guard is for a broken import.
    db = SessionLocal()
    try:
        from app.services import push

        push.ensure_keys(db)
    except Exception:  # noqa: BLE001
        logger.error("push key pair ensure failed; browser push is off", exc_info=True)
    finally:
        db.close()

    # The box's own certificate authority and leaf (GRPH-1634). Never fatal.
    db = SessionLocal()
    try:
        from app.services import tls_ca

        tls_ca.ensure_ca(db)
        tls_ca.sync_leaf(db)
    except Exception:  # noqa: BLE001
        logger.error("box certificate authority ensure failed", exc_info=True)
    finally:
        db.close()

    # LLM span retention (GRPH-225), once before serving and never fatal: janitorial
    # work on telemetry does not justify taking the box down, and a boot that dies on
    # a DELETE is exactly the "unhandled error takes down every self-host install"
    # failure the retry loop above goes out of its way to avoid.
    try:
        from app.providers import llm_meter

        llm_meter.purge_expired()
        from app.services import runs as runs_svc

        with SessionLocal() as _rdb:
            runs_svc.purge_expired(_rdb)
    except Exception:  # noqa: BLE001
        logger.warning("llm span retention pass failed; spans keep accumulating until "
                       "the next boot", exc_info=True)

    # The build-flow stage record (GRPH-2978), each step guarded alone so neither one's
    # failure skips the other. The backfill reads the event log once per box, before serving
    # so no request writes a live row while an item's history is being derived; later boots
    # find its marker. The boot lock keeps two workers from both deriving the same history.
    from app.services import flow_stages as flow_stages_svc

    try:
        with leader.boot_lock(), SessionLocal() as _fdb:
            derived = flow_stages_svc.backfill_once(_fdb)
        if derived:
            logger.info("flow stages: derived %s row(s) from the event log", derived)
    except Exception:  # noqa: BLE001
        logger.warning("flow stage backfill failed; history before the recorder reads as not "
                       "measured until a later boot completes it", exc_info=True)
    try:
        with SessionLocal() as _fdb:
            flow_stages_svc.purge_expired(_fdb)
    except Exception:  # noqa: BLE001
        logger.warning("flow stage retention pass failed; expired rows stay until the next "
                       "boot", exc_info=True)

    # GRPH-3731: the kept instruction text is deleted 180 days after its last use.
    try:
        from app.services import agent_instructions as instructions_svc

        with SessionLocal() as _idb:
            instructions_svc.purge_expired(_idb)
    except Exception:  # noqa: BLE001
        logger.warning("instruction text retention pass failed; expired text stays until the "
                       "next boot", exc_info=True)

    # GRPH-3688: migration 0374 moved attempts between size bands; rebuild those weeks now.
    try:
        from app.services import harness as harness_svc

        with leader.boot_lock(), SessionLocal() as _hdb:
            harness_svc.reroll_rebanded(_hdb)
    except Exception:  # noqa: BLE001
        logger.warning("harness rollup re-banding failed; marked weeks re-roll when the "
                       "harness page is next read", exc_info=True)

    # GRPH-55's deferral, evaluated (GRPH-540). It parked real scaling work behind a precise
    # trigger — first project over ~5k items — and nothing checked it, so the condition could
    # only fire if somebody re-measured on a hunch. Here rather than beside `check_security`
    # because that runs before the schema exists, and this one has to count rows.
    db = SessionLocal()
    try:
        from app.scaling import check_scaling_triggers

        check_scaling_triggers(db)
    except Exception:  # pragma: no cover - a tripwire must never keep the app down
        logger.exception("scaling trigger check failed")
    finally:
        db.close()

    # Apply any persisted platform LLM config so it drives the live providers.
    # Use the first existing project (there may be none on a freshly wiped DB).
    from sqlalchemy import select

    from app.models import Project
    from app.services.platform import apply_llm, get_config

    db = SessionLocal()
    try:
        # The CHAT provider still comes from a project, and still the alphabetically first one.
        # That is a real wart and it is not this slice's (PRD-25 S4 covers the EMBEDDER); it is
        # left visible rather than tidied silently.
        first = db.scalars(select(Project).order_by(Project.name)).first()
        if first is not None:
            apply_llm(get_config(db, first.id))

        # The EMBEDDER no longer rides on that. It used to be configured by whichever project
        # sorted first alphabetically, so on a multi-project deployment a project RENAME could
        # silently change which model produced every vector written afterwards — and nothing
        # recorded that it had. It is now the deployment's own credential, falling back to the
        # environment when none is set (PRD-25 D-c).
        # **The credential migration runs BEFORE anything serves** (GRPH-538). PRD-25 S6
        # removed resolution step 0 — the branch that read each project's legacy `providers`
        # blob — and every project configured the old way depends on this having moved its
        # configuration into a credential row first. Without it: step 0 gone, pointers
        # unwritten, every such project silently resolving to the offline stub. That is the
        # downgrade step 0 existed to prevent, arriving in the slice that removed it.
        #
        # Idempotent by construction: a project that already has a pointer is skipped, so on a
        # migrated deployment this costs one query per boot.
        #
        # It must NOT be able to stop the app starting. A deployment that cannot boot is worse
        # than one whose migration needs another attempt — and because it is idempotent, the
        # next boot simply tries again. The failure is logged loudly rather than swallowed.
        from app.services import credential_migration

        try:
            with leader.boot_lock():  # one worker migrates; the rest see it done (GRPH-1241)
                report = credential_migration.migrate(db)
            if report["credentials_created"]:
                logger.info("credential migration: %s", report)
        except Exception:  # noqa: BLE001 — see above: booting matters more
            logger.exception("credential migration failed; projects configured the old way "
                             "will resolve to the stub until it succeeds")

        from app.services.embedder import apply_embedder

        apply_embedder(db)
    finally:
        db.close()

    # The service's FIRST background task (PRD-25 S2b). Three properties it must have, each
    # of them a test rather than a hope:
    #
    #   1. It must not throw its way out. A credential probe reaches the network, and an
    #      unhandled error here would take down every self-hosted install on startup.
    #   2. It must not hold a session open. A Session held for the process lifetime pins a
    #      connection and serves increasingly stale identity-map reads; each pass opens and
    #      closes its own.
    #   3. Cancelling it must not hang shutdown.
    #
    # `create_task` rather than awaiting: the loop runs FOR the app, not before it. Awaiting
    # here would mean the first probe's timeout is added to every boot.
    # Under N uvicorn workers exactly one process owns both loops (GRPH-1241).
    is_leader = leader.claim_background_leader()
    if is_leader:
        logger.info(setup_url_banner())
    if not is_leader:
        logger.info("background loops: not the leader; another worker runs them")
    retry_task = None
    if is_leader and settings.credential_retry_seconds > 0:
        logger.info("credential retry loop started")
        retry_task = asyncio.create_task(_credential_retry_loop())

    # The log-export drain (PRD-47 S15) gets its OWN task rather than becoming a third job in
    # `_one_background_pass`: a collector POST can sit for its whole timeout, and that pass
    # exists precisely so the credential retry is never blocked behind long work. Same three
    # properties as the loop above, and `0` disables it for the same reason — the suite drives
    # `logexport.drain_once` directly instead of waiting on a timer.
    export_task = None
    if is_leader and settings.log_export_seconds > 0:
        logger.info("log export loop started")
        export_task = asyncio.create_task(_log_export_loop())

    # The memory judge refresh (GRPH-1242) gets its own task too: the memory pages read
    # stored verdicts only, so this is the one place a judge is asked about them, and a slow
    # decider must not hold up credential retries. Same three properties; `0` disables it.
    # Leader-only like the loops above; the pass's own advisory lock is the second guard.
    judge_task = None
    if is_leader and settings.memory_judge_refresh_seconds > 0:
        judge_task = asyncio.create_task(_memory_judge_loop())

    # Auto-update (GRPH-1299): its own task, leader-only, `0` disables. Each tick opens and
    # closes its own session; the claims inside `auto_update.tick` are conditional UPDATEs,
    # so a second process that also believed it led could not start a second install.
    update_task = None
    if is_leader and settings.auto_update_tick_seconds > 0:
        update_task = asyncio.create_task(_auto_update_loop())

    # Plan grant fetch/refresh (GRPH-1344): leader-only, `0` disables. The first pass runs at
    # once (the startup fetch); an unlinked box makes no call.
    grant_task = None
    if is_leader and settings.plan_grant_check_seconds > 0:
        grant_task = asyncio.create_task(_plan_grant_loop())

    # Question grace sweep (GRPH-1527): leader-only, `0` disables.
    sweep_task = None
    if is_leader and settings.question_sweep_seconds > 0:
        sweep_task = asyncio.create_task(_question_sweep_loop())

    # Box certificate re-sync (GRPH-1634): renews the leaf and covers names that were debounced.
    # Leader-only, `0` disables.
    tls_task = None
    if is_leader and settings.tls_sync_seconds > 0:
        tls_task = asyncio.create_task(_tls_sync_loop())

    # Project-sync flush (GRPH-1735): leader-only, `0` disables. Each pass opens and closes
    # its own session. Backoff and the per-minute budget live on the flusher, so a pass that
    # wakes early still sends nothing while `Retry-After` is in force.
    flush_task = None
    if is_leader and settings.sync_flush_seconds > 0:
        flush_task = asyncio.create_task(_project_sync_flush_loop())

    # Cloud proposal pull (GRPH-1737): leader-only, `0` disables. The tick is
    # not the poll interval; `run_due` decides 60s versus 10s per project.
    proposal_task = None
    if is_leader and settings.proposal_poll_seconds > 0:
        proposal_task = asyncio.create_task(_proposal_poll_loop())

    # CI pull (GRPH-1822): leader-only, `0` disables. Reads GitHub check-runs for
    # items in review and writes `suite_green` itself, so a box behind NAT does not
    # need an inbound path. Each pass opens and closes its own session.
    ci_pull_task = None
    if is_leader and settings.ci_pull_seconds > 0:
        logger.info("ci pull loop started")
        ci_pull_task = asyncio.create_task(_ci_pull_loop())

    # Repository visibility (GRPH-3716): leader-only, `0` disables. The public roadmap
    # only reads the recorded answer; this loop is what asks GitHub.
    repo_visibility_task = None
    if is_leader and settings.repo_visibility_seconds > 0:
        logger.info("repo visibility loop started")
        repo_visibility_task = asyncio.create_task(_repo_visibility_loop())

    # Harness review checks (GRPH-3799): leader-only, `0` disables. The first pass runs
    # immediately at startup, so an upgrade re-works stored checks under the current rule
    # without waiting a day. Each pass opens its own session and runs off the request path.
    review_checks_task = None
    if is_leader and settings.review_checks_seconds > 0:
        logger.info("harness review checks loop started")
        review_checks_task = asyncio.create_task(_review_checks_loop())

    # Registration sender (GRPH-2108): leader-only, `0` stops it (the suite drives
    # `registration.send_due`). There is no setting that turns registration itself off —
    # a stopped loop leaves rows pending, never drops them.
    registration_task = None
    if is_leader and settings.registration_send_seconds > 0:
        registration_task = asyncio.create_task(_registration_send_loop())
    # Registration forwarder (GRPH-2115): INTAKE deployment only — it starts only where the
    # sheet and Resend credentials are set (never on a box), leader-only, `0` stops it.
    forward_task = None
    if is_leader and settings.registration_forward_seconds > 0:
        from app.services import registration_intake

        if registration_intake.forwarder_configured():
            forward_task = asyncio.create_task(_registration_forward_loop())

    try:
        yield
    finally:
        for task in (retry_task, export_task, judge_task, update_task, grant_task, sweep_task,
                     tls_task, flush_task, proposal_task, ci_pull_task, repo_visibility_task,
                     review_checks_task, registration_task, forward_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        leader.release_background_leader()


def _loop_session(name: str):
    """A session for one background pass, named for the loop that owns it (GRPH-2797).

    On Postgres every transaction it opens sets `application_name` to `graphban:<name>`, so
    `pg_stat_activity` names the loop behind a long or idle transaction instead of showing
    one more anonymous backend. `SET LOCAL` ends with the transaction: the pooled connection
    goes back unnamed, and the request that takes it next is not blamed for a loop's work.
    """
    db = SessionLocal()
    db.info["application_name"] = f"graphban:{name}"
    event.listen(db, "after_begin", _name_transaction)
    return db


def _name_transaction(session, _transaction, connection) -> None:
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql(
            f"SET LOCAL application_name = '{session.info['application_name']}'")


def _one_background_pass() -> int:
    """One pass of the background work, session included. Runs inside a worker thread.

    Owning the session here is what makes cancellation safe: nothing outside this function can
    close a session while this function is using it (GRPH-535).

    Two jobs share the pass, and the ORDER is deliberate. The retry is bounded and cheap — a
    handful of rows at most. The re-index is long, so it goes second and does exactly ONE batch
    per pass: a loop that drained the whole re-index inside a single pass would block the retry
    behind a job measured in minutes, and the two would stop being independent.
    """
    from app.services import credential_retry, reindex

    db = _loop_session("credential_retry")
    try:
        did = credential_retry.run_once(db)
        try:
            did += reindex.run_batch(db)
        except Exception:  # noqa: BLE001 — a stuck re-index must not stop credential retries
            logger.warning("re-index batch failed; retries continue", exc_info=True)
        return did
    finally:
        db.close()


def _plan_grant_pass(startup: bool) -> None:
    from app.services import plan_grant

    db = _loop_session("plan_grant")
    try:
        plan_grant.refresh_if_due(db, startup=startup)
    finally:
        db.close()


def _question_sweep_pass() -> None:
    from app.services import waits as waits_svc

    db = _loop_session("question_sweep")
    try:
        waits_svc.sweep_questions(db)
    finally:
        db.close()
    # GRPH-P137: idle keys ride the same leader-only timer, in their own session — revoke
    # what lapsed and tell a person- or org-key's owner 7 days ahead. A failure is logged.
    from app.security import apikey as apikey_sec

    db = _loop_session("idle_key_sweep")
    try:
        apikey_sec.sweep_idle(db)
    except Exception:  # noqa: BLE001
        logger.warning("idle key sweep failed", exc_info=True)
    finally:
        db.close()
    # GRPH-P104 S5: the PRD-link stale alert rides the same leader-only timer, in its own
    # session; its failure is logged and never stops the question sweep.
    from app.services import oversight as oversight_svc

    db = _loop_session("prd_link_sweep")
    try:
        oversight_svc.sweep(db)
    except Exception:  # noqa: BLE001
        logger.warning("prd link stale sweep failed", exc_info=True)
    finally:
        db.close()
    # GRPH-2859: a GitLab project token this box handed out is revoked at GitLab when its
    # window ends — GitLab's own expiry is a date, so nothing else ends it inside the hour.
    # Same leader-only timer, own session; a failure is logged and the next pass tries again.
    from app.services import gitlab as gitlab_svc

    db = _loop_session("gitlab_token_revoke")
    try:
        gitlab_svc.revoke_due(db)
    except Exception:  # noqa: BLE001
        logger.warning("gitlab minted-token revoke sweep failed", exc_info=True)
    finally:
        db.close()


async def _question_sweep_loop() -> None:
    """Hand overdue decision waits to a person. Same properties as `_plan_grant_loop`."""
    while True:
        try:
            await asyncio.to_thread(_question_sweep_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("question sweep pass failed", exc_info=True)
        await asyncio.sleep(settings.question_sweep_seconds)


def _tls_sync_pass() -> None:
    from app.services import tls_ca

    db = _loop_session("tls_sync")
    try:
        tls_ca.sync_leaf(db)
    finally:
        db.close()


async def _tls_sync_loop() -> None:
    """Re-check the box certificate on a timer. Same properties as `_plan_grant_loop`."""
    while True:
        await asyncio.sleep(settings.tls_sync_seconds)
        try:
            await asyncio.to_thread(_tls_sync_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("box certificate sync pass failed", exc_info=True)


def _project_sync_flush_pass() -> int:
    """One outbox drain, session included. Runs inside a worker thread (GRPH-535)."""
    from datetime import datetime, timezone

    from app.services import box_push
    from app.services import project_sync_flush as flush
    from app.services import stack_publish

    db = _loop_session("project_sync_flush")
    try:
        sent = flush.flush_once(db, now=datetime.now(timezone.utc))
        # The stack report rides the running sync too (GRPH-3193): only the report, never
        # the code graph, specs or digests. It never raises.
        # The box push (at most hourly) tells the box what the console advertises (GRPH-3407).
        box_push.push_due(db)
        stack_publish.send_due(db)
        return sent
    finally:
        db.close()


def _proposal_poll_pass() -> None:
    from datetime import datetime, timezone

    from app.services import project_sync_proposals as proposals

    db = _loop_session("proposal_poll")
    try:
        proposals.run_due(db, datetime.now(timezone.utc))
    finally:
        db.close()


async def _project_sync_flush_loop() -> None:
    """Drain the project-sync outbox. Same three properties as `_plan_grant_loop`."""
    while True:
        try:
            sent = await asyncio.to_thread(_project_sync_flush_pass)
            if sent:
                logger.info("project sync flush: %d batch(es)", sent)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — silence here is the failure
            logger.warning("project sync flush pass failed", exc_info=True)
        await asyncio.sleep(settings.sync_flush_seconds)


def _ci_pull_pass() -> None:
    """One GitHub check-run pull, session included. Runs inside a worker thread (GRPH-535)."""
    from app.services import ci_pull

    db = _loop_session("ci_pull")
    try:
        ci_pull.run_once(db)
    finally:
        db.close()


def _registration_send_pass() -> None:
    """One registration outbox drain, session included (GRPH-2108)."""
    from app.services import registration

    db = _loop_session("registration_send")
    try:
        registration.send_due(db)
    finally:
        db.close()


async def _registration_send_loop() -> None:
    """Post due registration rows to the intake. Same properties as `_ci_pull_loop`."""
    while True:
        try:
            await asyncio.to_thread(_registration_send_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — silence here is the failure
            logger.warning("registration send pass failed", exc_info=True)
        await asyncio.sleep(settings.registration_send_seconds)


def _registration_forward_pass() -> None:
    """One intake → sheet/audience forward, session included (GRPH-2115)."""
    from app.services import registration_intake

    db = _loop_session("registration_forward")
    try:
        registration_intake.forward_due(db)
    finally:
        db.close()


async def _registration_forward_loop() -> None:
    """Forward accepted intake rows. Same properties as `_registration_send_loop`."""
    while True:
        try:
            await asyncio.to_thread(_registration_forward_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — silence here is the failure
            logger.warning("registration forward pass failed", exc_info=True)
        await asyncio.sleep(settings.registration_forward_seconds)


async def _ci_pull_loop() -> None:
    """Read GitHub check-runs and attest `suite_green`. Same properties as `_plan_grant_loop`:
    broad `except` inside, own session per pass, cancel re-raised. A pass that raises must
    not take the process down, and must not end the loop — the next wake tries again."""
    while True:
        try:
            await asyncio.to_thread(_ci_pull_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — silence here is the failure
            logger.warning("ci pull pass failed", exc_info=True)
        await asyncio.sleep(settings.ci_pull_seconds)


async def _repo_visibility_loop() -> None:
    """Ask GitHub whether each project's repositories are public. Same properties as
    `_ci_pull_loop`: own session per pass, broad `except` inside, cancel re-raised."""
    while True:
        try:
            await asyncio.to_thread(_repo_visibility_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — silence here is the failure
            logger.warning("repo visibility pass failed", exc_info=True)
        await asyncio.sleep(settings.repo_visibility_seconds)


def _repo_visibility_pass() -> int:
    """One visibility refresh, session included. Runs inside a worker thread."""
    from app.services import repo_visibility

    db = _loop_session("repo_visibility")
    try:
        return repo_visibility.refresh_due(db)
    finally:
        db.close()


async def _review_checks_loop() -> None:
    """Re-work stored harness review checks once a day (GRPH-3799).

    Same properties as `_ci_pull_loop`: own session per pass, broad `except` inside, cancel
    re-raised. The pass runs before the first sleep so a fresh boot or an upgrade works
    stored checks out under the current rule at once rather than waiting a day.
    """
    while True:
        try:
            await asyncio.to_thread(_review_checks_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — silence here is the failure
            logger.warning("harness review checks pass failed", exc_info=True)
        await asyncio.sleep(settings.review_checks_seconds)


def _review_checks_pass() -> int:
    """One review-check pass over every project, session included. Runs in a worker thread."""
    from app.services import harness as harness_svc

    db = _loop_session("review_checks")
    try:
        return harness_svc.check_reviews_all(db)
    finally:
        db.close()


async def _proposal_poll_loop() -> None:
    """Pull due cloud proposals. Same properties as `_tls_sync_loop`: own session
    per pass, broad `except` inside, cancel re-raised. Sleeps first so boot
    does not wait on the console."""
    while True:
        await asyncio.sleep(settings.proposal_poll_seconds)
        try:
            await asyncio.to_thread(_proposal_poll_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("proposal poll pass failed", exc_info=True)


async def _plan_grant_loop() -> None:
    """Fetch the plan grant at startup, then re-check on a timer. Same properties as
    `_credential_retry_loop`: broad `except` inside, own session per pass, cancel re-raised."""
    startup = True
    while True:
        try:
            await asyncio.to_thread(_plan_grant_pass, startup)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("plan grant fetch pass failed", exc_info=True)
        startup = False
        await asyncio.sleep(settings.plan_grant_check_seconds)


async def _credential_retry_loop() -> None:
    """Re-ask credentials that could not be asked, forever, without ever raising.

    The `except Exception` is deliberately broad and deliberately INSIDE the loop. A narrower
    one would let an unanticipated failure kill the task silently — the task dies, nothing
    logs, and `pending_validation` rows simply stop being retried while the console still shows
    them as scheduled. Catching everything and continuing means a persistent fault produces a
    persistent log line instead of silence.

    `CancelledError` is re-raised rather than swallowed: it is how shutdown asks this to stop,
    and catching it would hang the process on exit.
    """
    from app.services import credential_retry

    interval = settings.credential_retry_seconds
    while True:
        try:
            await asyncio.sleep(interval)
            # **The thread opens and closes its own session.** The previous shape held the
            # session out here and closed it in a `finally` — and `asyncio.to_thread` cannot
            # cancel the thread it started, so `retry_task.cancel()` during shutdown made the
            # AWAIT raise while the worker thread was still inside `run_once(db)`. The
            # `finally` then closed a session that thread was actively using.
            #
            # Worse for shutdown: `to_thread` runs on the loop's default ThreadPoolExecutor,
            # whose threads are NON-DAEMON and joined at interpreter exit. A thread left
            # working on a closed session can block the process from exiting at all — which
            # is what "Terminate orphan process (python)" looked like in CI.
            made = await asyncio.to_thread(_one_background_pass)
            if made:
                logger.info("credential retry: %d attempt(s)", made)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — see the docstring: silence here is the failure
            logger.warning("credential retry pass failed; continuing", exc_info=True)


async def _log_export_loop() -> None:
    """Hand records to the OTLP collector forever, without ever raising (PRD-47 S15).

    The same three properties as `_credential_retry_loop`, for the same reasons: a collector
    that is down must not take the API process with it, a broad `except` INSIDE the loop turns
    an unanticipated fault into a repeated log line instead of a silent death, and
    `CancelledError` is re-raised so shutdown is not hung by it.

    `mark_exporter_running` / `mark_exporter_stopped` bracket the loop because the status strip
    reports a queue depth ONLY while this is alive. The flag is set in the `finally`, so a
    cancelled or crashed loop stops claiming to be draining — an exporter that died and left
    `queue depth: 0` on the panel is the exact absence-reads-as-clean this item is about.
    """
    from app.services import logexport

    interval = settings.log_export_seconds
    logexport.mark_exporter_running()
    try:
        while True:
            try:
                await asyncio.sleep(interval)
                moved = await asyncio.to_thread(_one_log_export_pass)
                if moved:
                    logger.info("log export: %d record(s) sent", moved)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — silence here is the failure
                logger.warning("log export pass failed; continuing", exc_info=True)
    finally:
        logexport.mark_exporter_stopped()


def _one_log_export_pass() -> int:
    """One export drain, session included. Runs inside a worker thread.

    Owns its session for the same reason `_one_background_pass` does: `asyncio.to_thread`
    cannot cancel the thread it started, so a session held outside could be closed underneath a
    drain that is still using it (GRPH-535).
    """
    from app.services import logexport

    db = _loop_session("log_export")
    try:
        return logexport.run_once(db)
    finally:
        db.close()


async def _memory_judge_loop() -> None:
    """Judge memory rows off the request path, forever, without ever raising (GRPH-1242).

    The same three properties as `_credential_retry_loop`. Only the background leader starts
    it (GRPH-1241), and `memory.run_judge_refresh` also takes its own advisory lock, so a pass
    is single-runner even if two processes ever both believe they lead."""
    interval = settings.memory_judge_refresh_seconds
    while True:
        try:
            await asyncio.sleep(interval)
            await asyncio.to_thread(_one_memory_judge_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — silence here is the failure
            logger.warning("memory judge refresh failed; continuing", exc_info=True)


def _one_memory_judge_pass() -> int:
    """One judge refresh, session included. Runs inside a worker thread; owns its session
    for the reason `_one_background_pass` does (GRPH-535)."""
    from app.services import memory as mem_svc

    db = _loop_session("judge_refresh")
    try:
        return mem_svc.run_judge_refresh(db)
    finally:
        db.close()


async def _auto_update_loop() -> None:
    """Run the auto-update tick forever without ever raising (GRPH-1299)."""
    interval = settings.auto_update_tick_seconds
    while True:
        try:
            await asyncio.sleep(interval)
            await asyncio.to_thread(_one_auto_update_pass)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — silence here is the failure
            logger.warning("auto-update pass failed; continuing", exc_info=True)


def _one_auto_update_pass() -> dict:
    """One tick, session included. Runs inside a worker thread (GRPH-535)."""
    from app.services import auto_update

    db = _loop_session("auto_update")
    try:
        return auto_update.tick(db)
    finally:
        db.close()


app = FastAPI(title="Graphban API", version=__version__, lifespan=lifespan)

@app.exception_handler(QuotaExceeded)
async def _quota_handler(_: Request, exc: QuotaExceeded):
    """A hosted plan limit hit via a REST route → HTTP 402 Payment Required. (The MCP
    dispatcher maps the same exception to a ``quota_exceeded`` tool error itself.)"""
    detail = str(exc) + (f" — {exc.hint}" if exc.hint else "")
    return JSONResponse(status_code=402, content={"detail": detail})


@app.exception_handler(Refused)
async def _refused_handler(request: Request, exc: Refused):
    """The one handler that records every REST refusal (GRPH-1158). Recording never breaks
    the response: `events.record` swallows its own failures."""
    from app.services import events as events_svc

    params = request.path_params
    # The matched route's own template (`path_format`), never rebuilt by substituting
    # parameter values back out of the concrete path, which broke when a value equalled a
    # literal segment or contained `/` (GRPH-1197). The route omits the include prefix, so
    # that is recovered as whatever the concrete path carries in front of the route's own
    # rendering. No matched route falls back to the concrete path.
    route = request.scope.get("route")
    template = getattr(route, "path_format", None)
    if template is None:
        template = request.url.path
    else:
        concrete = request.scope["path"]
        try:
            rendered = template.format(**params)
        except (KeyError, IndexError, ValueError):
            rendered = ""
        if rendered and concrete.endswith(rendered):
            template = concrete[: len(concrete) - len(rendered)] + template
    where = f"{request.method} {template}"
    target_type, target_id = "", ""
    if params.get("prd_id"):
        target_type, target_id = "prd", params["prd_id"]
    elif params.get("item_id"):
        target_type, target_id = "item", params["item_id"]
    if exc.target:
        target_type, target_id = exc.target
    db = SessionLocal()
    try:
        events_svc.record_refusal(
            db, rule_id=exc.rule_id, surface="rest", where=where, status=exc.status_code,
            detail=str(exc.detail),
            actor=getattr(request.state, "actor", ("system", "", "")),
            target_type=target_type, target_id=target_id, meta=exc.meta,
            project_id=params.get("project_id"))
    finally:
        db.close()
    body: dict = {"detail": exc.detail, "rule_id": exc.rule_id}
    if exc.hint:
        body["hint"] = exc.hint
    return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Added last = outermost, so a request id is assigned before anything else runs and
# every downstream log line carries it (AL-56).
app.add_middleware(RequestIdMiddleware)


@app.middleware("http")
async def fence_arbiter_watcher_key(request, call_next):
    """The arbiter watcher key reaches its four calls and nothing else (GRPH-3426). Its text
    says what it is (`gb_wk_`), so this refuses it on every other path with no lookup, on a
    route that reads no key and on a path with no route as well. One rule names the refusal."""
    from app.security.apikey import WATCHER_PREFIX
    from app.security.authz import ARBITER_WATCHER_KEY_RULE
    from app.security.deps import ARBITER_WATCHER_KEY_ROUTES, watcher_route_allowed

    raw = request.headers.get("x-api-key") or ""
    auth = request.headers.get("authorization") or ""
    if not raw and auth.lower().startswith("bearer "):
        raw = auth.split(" ", 1)[1]
    if raw.startswith(WATCHER_PREFIX) and not watcher_route_allowed(request.url.path):
        return await _refused_handler(request, Refused(
            403, f"the arbiter watcher key reaches only its own calls; it cannot call "
            f"{request.url.path}", rule_id=ARBITER_WATCHER_KEY_RULE,
            hint="this key reaches only " + ", ".join(sorted(ARBITER_WATCHER_KEY_ROUTES))))
    return await call_next(request)


_seen_hosts: set[str] = set()


@app.middleware("http")
async def box_cert_host_middleware(request, call_next):
    """The first time a Host is seen, offer it to the box certificate's name allowlist
    (GRPH-1634). Later requests with the same Host cost one set lookup."""
    host = request.headers.get("host", "")
    if host and host not in _seen_hosts and len(_seen_hosts) < 256:
        _seen_hosts.add(host)
        from starlette.concurrency import run_in_threadpool

        def _offer() -> None:
            from app.services import tls_ca

            db = SessionLocal()
            try:
                tls_ca.see_host(db, host)
            except Exception:  # noqa: BLE001
                logger.warning("seen-host offer failed", exc_info=True)
            finally:
                db.close()

        await run_in_threadpool(_offer)
    return await call_next(request)

# REST API under /api; MCP endpoint at /api/mcp.
API = "/api"
app.include_router(auth.router, prefix=API)
app.include_router(cli_pair.router, prefix=API)
from app.routers import playbooks as playbooks_routes  # noqa: E402
app.include_router(playbooks_routes.router, prefix=API)
from app.routers import setup as setup_routes  # noqa: E402
app.include_router(setup_routes.router, prefix=API)
from app.routers import machines as machines_routes  # noqa: E402
app.include_router(machines_routes.router, prefix=API)
from app.routers import runs as runs_routes  # noqa: E402
app.include_router(runs_routes.router, prefix=API)
from app.routers import me_alerts as me_alerts_routes  # noqa: E402
app.include_router(me_alerts_routes.router, prefix=API)
from app.routers import https as https_routes  # noqa: E402
app.include_router(https_routes.router, prefix=API)
from app.routers import releases as releases_routes  # noqa: E402
app.include_router(releases_routes.router, prefix=API)
# OAuth discovery for the MCP endpoint (GRPH-3068, P148): the RFC 9728 / RFC 8414 documents
# live under the root `/.well-known/`, so this router has no /api prefix.
from app.routers import oauth as oauth_routes  # noqa: E402
app.include_router(oauth_routes.router)
app.include_router(projects.router, prefix=API)
app.include_router(projects.links_router, prefix=API)
app.include_router(items.router, prefix=API)
from app.routers import lines as lines_routes  # noqa: E402
app.include_router(lines_routes.router, prefix=API)
app.include_router(requests.router, prefix=API)
app.include_router(memory.router, prefix=API)
app.include_router(artifacts.router, prefix=API)
app.include_router(fleet.router, prefix=API)
app.include_router(harness.router, prefix=API)
app.include_router(bench.router, prefix=API)
app.include_router(live.router, prefix=API)
app.include_router(learning.router, prefix=API)
app.include_router(apikeys.router, prefix=API)
app.include_router(arbiter_routes.router, prefix=API)
app.include_router(agent.router, prefix=API)
app.include_router(assistant.router, prefix=API)
app.include_router(prds.router, prefix=API)
app.include_router(analytics.router, prefix=API)
app.include_router(usage.router, prefix=API)
app.include_router(platform.router, prefix=API)
app.include_router(rules.router, prefix=API)
from app.routers import flow as flow_routes  # noqa: E402
app.include_router(flow_routes.router, prefix=API)
# Deployment settings with no project to be scoped by (PRD-47 S15). Aliased because the
# module name `settings` is already this process's configuration object, and shadowing it
# here would turn every `settings.foo` below into an AttributeError at import time.
from app.routers import settings as settings_routes
app.include_router(settings_routes.router, prefix=API)
app.include_router(public.router, prefix=API)
app.include_router(reports.router, prefix=API)
app.include_router(sync.router, prefix=API)
app.include_router(documents.router, prefix=API)
app.include_router(specs.router, prefix=API)
app.include_router(linear.router, prefix=API)
app.include_router(slice_pull.router, prefix=API)
app.include_router(mcp_router, prefix=API)
# The Organization layer is a hosted-SaaS surface only (AL-74). It's mounted here but
# every route is gated by a hosted-only dependency (see routers/orgs.require_hosted):
# with HOSTED_MODE off, every org/invite endpoint 404s, so self-host has no usable
# org surface. Gating per-request (vs. a build-time `if`) keeps the flag authoritative
# at runtime and lets the test suite exercise the surface under a monkeypatched flag.
app.include_router(orgs.router, prefix=API)
app.include_router(oversight.router, prefix=API)
app.include_router(tracker_links.router, prefix=API)
# Operator plane (AL-91): hosted + platform-admin gated at the router level; every
# route 404s for tenants, so the surface is invisible outside the operator allowlist.
app.include_router(admin.router, prefix=API)
app.include_router(admin.box_router, prefix=API)
# PRD-43 D8: Host-header routing for public surfaces ({org}.graphban.dev/{path}/{surface}).
# Mounted at root level (no prefix), BEFORE the SPA catch-all. Only activates when
# hosted_mode is on and the Host header matches a known org subdomain.
from app.routers.public import host_router
app.include_router(host_router)


@app.get("/api/config")
def public_config():
    """Unauthenticated deploy flags the SPA needs before login to shape onboarding:
    whether this is a hosted (org) deployment and whether self-serve signup is open.
    Deliberately tiny — no secrets, just the switches that change the UI.

    `has_users` (GRPH-1581) lets the login page open on "Create your account" for the first
    visitor to a box with no users. A bare boolean: it says whether ANY account exists, never
    whose, so it is no account-enumeration oracle. A DB failure reads as True (the ordinary
    Sign in page) rather than raising."""
    from app.models import User

    try:
        with SessionLocal() as s:
            has_users = s.query(User.id).first() is not None
    except Exception:  # noqa: BLE001 — config must never raise
        has_users = True
    return {
        "hosted_mode": settings.hosted_mode,
        "signup_mode": settings.signup_mode,
        "has_users": has_users,
    }


from app.services import agent_calls as agent_calls_svc  # noqa: E402 — PRD-34 D18
from app.services import ci_pull as ci_pull_svc  # noqa: E402 — GRPH-1822
from app.services import upstream as upstream_svc  # noqa: E402 — GRPH-1982


def _collation_health(s) -> dict:
    """Whether the operating system still sorts text the way this database's indexes were
    built (GRPH-3082). A Postgres image update can move glibc under an existing volume;
    Postgres then warns in each session and rebuilds nothing.

    Reads only. The repair takes a backup and locks every index, so it is a person's step:
    docs/deploy.md, "Collation version mismatch". `state`:
      match / mismatch  both versions are known and compared
      not_applicable    SQLite, or a Postgres locale that carries no version (C, POSIX)
      unknown           one version is missing or the read failed. Not a clean result.
    The versions are named only on a mismatch: this endpoint is unauthenticated."""
    try:
        if s.get_bind().dialect.name != "postgresql":
            return {"state": "not_applicable"}
        recorded, actual = s.execute(text(
            "SELECT datcollversion, pg_database_collation_actual_version(oid) "
            "FROM pg_database WHERE datname = current_database()")).one()
    except Exception:  # noqa: BLE001 — health must never raise; Postgres < 15 has no such column
        return {"state": "unknown"}
    if recorded is None and actual is None:
        return {"state": "not_applicable"}
    if recorded is None or actual is None:
        return {"state": "unknown"}
    if recorded == actual:
        return {"state": "match"}
    return {"state": "mismatch", "database_version": recorded, "system_version": actual}


@app.get("/health")
def health():
    """Liveness + release identity. Always HTTP 200 while the process is up (so the
    container healthcheck tracks the API, not the DB); `db` reports readiness, and
    `version`+`git_sha` tell you exactly what revision is running (see docs/deploy.md)."""
    db_ok = True
    collation = {"state": "unknown"}
    try:
        with SessionLocal() as s:
            s.execute(text("SELECT 1"))
            collation = _collation_health(s)
    except Exception:  # noqa: BLE001 — health must never raise
        db_ok = False
    # Local import, looked up at call time: `gban doctor` reads the channel here
    # with no credential (GRPH-2625). Importing fleet at module level would cycle
    # through the services this process loads while starting.
    from app.services import fleet as fleet_svc
    return {
        "status": "ok" if db_ok else "degraded",
        "service": "graphban-api",
        "version": __version__,
        "git_sha": settings.resolved_git_sha,
        "db": "ok" if db_ok else "down",
        # GRPH-3082. `status` stays "ok" on a mismatch: the box serves, and a caller that
        # waits for "ok" after an update must not hang on a repair only a person can run.
        "db_collation": collation,
        # Embedding readiness (AL-248). The startup check already warns on a stub embedder
        # in hosted mode — but stdout is not a surface anyone watches, and the hosted
        # instance ran for days on stub embeddings with that warning scrolling past in the
        # logs unread. `db` is here for exactly this reason; the embedder belongs beside it.
        # Boolean only: enough to notice and go look, without advertising the stack on an
        # unauthenticated endpoint.
        #
        # Chat is deliberately absent. It is per-project BYOK resolved from the DB, so no
        # instance-wide field can describe it — `settings.chat_provider` is only a legacy
        # mirror. Per-project truth is `PlatformConfigOut.effective_chat_provider`.
        "providers": {
            "embed_ok": settings.embed_provider != "stub",
        },
        # The observed feed's retention sweep (PRD-34 D18). Runs on the write path and
        # swallows nothing silently: a count here is a table growing past retention.
        "agent_calls_sweep_failed": agent_calls_svc.SWEEP_FAILED,
        # The CI pull loop (GRPH-1822). `last_error` is null when no pass has finished
        # — the loop is off, or it has not run — which is not the same as a clean read.
        # "" means the last pass had nothing it could not read. A string is why it
        # could not (no token, 401, 404, rate limit). It is not a verdict on a suite.
        # Read from `ci_pull_notes`, not this process: the loop runs on the leader
        # and this request may be a different worker.
        "ci_pull": {"last_error": ci_pull_svc.last_error()},
        # Upstream issue reporting (GRPH-1982). `missing` names the setting a report
        # needs and lacks — never its value — so the gap shows here instead of as a lost
        # report_graphban_issue call. null = reports can be sent.
        "upstream_feedback": {
            "configured": upstream_svc.report_enabled(),
            "missing": upstream_svc.unconfigured_reason(),
        },
        # GRPH-2625. The channel `gban` and gbfleet install for. Stable until the
        # Updates setting stores a choice. A value other than stable or beta was
        # not read — it is not the Stable default wearing an empty field.
        "release_channel": fleet_svc.published_box_channel(),
    }


# ---------------------------------------------------------------------------------------
# THE SPA, SERVED BY THE API (GRPH-577, PRD-27 S1)
#
# In Docker, nginx serves the bundle and proxies `/api/` here. That is a second service to
# install and supervise, and it is where GRPH-523 came from — nginx resolved the backend
# address once at boot. A native install has no reason to pay for it: this is a Python
# process and some static files.
#
# MOUNTED LAST, deliberately. Every `/api/` route and `/health` is registered above, so the
# catch-all below cannot shadow one — an ordering bug here would turn a real endpoint into
# an HTML page and the failure would look like a frontend routing problem. "Last" is not
# enough on its own, though: a greedy path still MATCHES an `/api/*` request that nothing
# above handled, and a match on path without a match on method is a 405 the router produces
# before any handler runs. `_SpaCatchAll` below is what makes the guarantee real.
#
# CONDITIONAL ON THE BUNDLE EXISTING, rather than on a setting. The api container has no
# `web/dist`, so the Docker path is untouched BY CONSTRUCTION instead of by a flag somebody
# has to set correctly on one deployment and not the other.
_DIST = pathlib.Path(__file__).resolve().parents[2] / "web" / "dist"

#: What nginx sets with `add_header … always`. The `always` is the whole point: nginx applies
#: these to ERROR responses too, and middleware that only decorated 2xx would drop them on
#: exactly the responses an attacker can most easily provoke.
SPA_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Content-Security-Policy": "frame-ancestors 'self' https:",
}

#: The MCP client approval page (GRPH-3070) may not be framed by any site: a frame would let
#: another page lay it under its own content and trick a click on Approve. Only that page;
#: every other page keeps `SPA_SECURITY_HEADERS`, which the roadmap embed needs.
UNFRAMED_PAGE = "/oauth/authorize"
_SLASHES = re.compile(r"/{2,}")


def unframed(path: str) -> bool:
    """Is this address one the web app routes to the approval page?

    The app's router matches without regard to case, with any number of trailing slashes,
    and after percent-decoding, so an exact compare is bypassed by `/OAuth/Authorize`,
    `/oauth/authorize//` or `/oauth/authoriz%65`: each rendered the page with the embed
    policy. So decide on the normalised path. It also collapses repeated slashes and decodes
    once more than the server already has, which covers more than the router matches: the
    strict header on a page that turns out not to be the approval page costs nothing, and
    the embed policy on one that is costs the click.
    """
    from urllib.parse import unquote

    return _SLASHES.sub("/", unquote(path)).lower().rstrip("/") == UNFRAMED_PAGE


UNFRAMED_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}

#: nginx `location /assets/` and `location /` — asserted against the template in tests.
SPA_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
SPA_SHELL_CACHE_CONTROL = "no-cache"


def _safe_dist_file(dist: pathlib.Path, relative: str) -> pathlib.Path | None:
    """Resolve `relative` under `dist` and return the file, or None if outside or missing.

    nginx `root` + `try_files` never escapes the bundle directory. Without this check,
    `dist / "../.env"` resolves to a sibling file and the catch-all serves it (GRPH-577).
    """
    if not relative or relative.endswith("/"):
        return None
    if relative.startswith("/") or ".." in pathlib.PurePosixPath(relative).parts:
        return None
    root = dist.resolve()
    target = (root / relative).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return target


class _SpaCatchAll(APIRoute):
    """The SPA catch-all, declining every `/api/*` path instead of answering it.

    A greedy `/{full_path:path}` still MATCHES the path of an API request nothing else
    handled, and Starlette reports a path-match without a method-match as `405 Method Not
    Allowed`. So on a deployment where the bundle is mounted — which is every deployment
    that serves its own console, and every worktree where somebody ran `pnpm build` —
    `PUT /api/orgs/x/rule-toggles/y` on a retired route answered 405 where the product says
    the resource is gone, and a `/api/*` route appended after import was swallowed whole.

    The exclusion has to be HERE rather than in the handler: a 405 is produced by the router
    before any handler runs, so no response-body logic can prevent it. With `/api/*`
    unmatched, those requests fall through to FastAPI's own JSON 404, which is the answer
    an agent expects where it would otherwise get an HTML shell (GRPH-1931).
    """

    def matches(self, scope):
        if scope.get("path", "").startswith("/api/"):
            return Match.NONE, {}
        return super().matches(scope)


def _mount_spa(application: FastAPI, dist: pathlib.Path) -> None:
    """Serve the built SPA, matching what `web/nginx.conf.template` does today.

    Kept as a function taking its directory so the behaviour is testable against a fixture
    bundle rather than only against a tree that happens to have been built — a mount that is
    only ever exercised when `web/dist` exists is one nobody tests.
    """
    from fastapi.responses import FileResponse, JSONResponse
    from starlette.staticfiles import StaticFiles

    @application.middleware("http")
    async def _security_headers(request, call_next):
        response = await call_next(request)
        path = request.url.path
        if unframed(path):
            for name, value in UNFRAMED_HEADERS.items():
                response.headers[name] = value
        for name, value in SPA_SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if path.startswith("/assets/"):
            response.headers.setdefault("Cache-Control", SPA_ASSET_CACHE_CONTROL)
        elif not path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", SPA_SHELL_CACHE_CONTROL)
        return response

    # `html=False` so a miss raises 404 rather than falling back to index.html. nginx spells
    # this `try_files $uri =404` and the reason is not tidiness: a missing bundle that returns
    # index.html answers 200 with HTML where the browser asked for JavaScript, which surfaces
    # as a MIME-type error pointing at the wrong thing entirely — while a stale index.html
    # naming a hashed file that no longer exists reads as a working deploy.
    application.mount("/assets", StaticFiles(directory=dist / "assets", html=False),
                      name="assets")

    async def _spa(full_path: str):
        """Anything not matched above is a client-side route."""
        from urllib.parse import unquote

        if full_path:
            relative = unquote(full_path)
            if relative.startswith("/") or ".." in pathlib.PurePosixPath(relative).parts:
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            target = _safe_dist_file(dist, relative)
            if target is not None:
                return FileResponse(
                    target,
                    headers={"Cache-Control": SPA_SHELL_CACHE_CONTROL},
                )
        return FileResponse(
            dist / "index.html",
            headers={"Cache-Control": SPA_SHELL_CACHE_CONTROL},
        )

    # `add_api_route` rather than the `@application.get` decorator because the decorator
    # cannot take `route_class_override`, and `_SpaCatchAll` is what keeps an unmatched
    # `/api/*` off this route entirely instead of letting the router answer it with a 405
    # for every method it does not declare.
    application.router.add_api_route(
        "/{full_path:path}",
        _spa,
        methods=["GET"],
        include_in_schema=False,
        route_class_override=_SpaCatchAll,
    )


if _DIST.is_dir():  # pragma: no cover - exercised via `_mount_spa` against a fixture
    _mount_spa(app, _DIST)
