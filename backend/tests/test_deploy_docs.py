"""The deployment docs have to describe the tree they ship with (GRPH-36).

Deployment docs rot in a specific way: they are read once during setup, then only again at
3am when something is broken — which is the worst moment to discover the runbook describes a
command that no longer exists. This session already fixed two instances of the class
(GRPH-424, PRD copies drifting; GRPH-528, doc tables drifting from the adapters) and created
a third: `deploy.md` documented `uvicorn --port ${PORT:-8000}` for a day after the image
moved to `python -m app.serve`.

Asserted against source, and here that is the right instrument rather than a compromise —
the claim genuinely is "the file says X", and `test_observability.py` carries the longer
argument about when source-reading is and is not enough.
"""
from __future__ import annotations

import pathlib

REPO = pathlib.Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"


def _read(rel: str) -> str:
    path = REPO / rel
    assert path.exists(), f"{rel} does not exist — this suite is asserting about nothing"
    return path.read_text()


def test_railway_lives_in_exactly_one_document():
    """GRPH-36 asked for a `deploy-railway.md`. Written as a NEW file beside deploy.md's
    Railway section it would have been a second environment-variable table, and two variable
    tables disagree within a month — the failure GRPH-424 was filed for. The section moved;
    deploy.md points at it. This fails if a copy grows back."""
    railway = _read("docs/deploy-railway.md")
    deploy = _read("docs/deploy.md")

    assert "| `JWT_SECRET` |" in railway, "the variable table is not in deploy-railway.md"
    assert "| `JWT_SECRET` |" not in deploy, (
        "deploy.md has grown its own copy of the Railway variable table — one of the two is "
        "already wrong and nothing says which"
    )
    assert "deploy-railway.md" in deploy, "deploy.md no longer points anywhere for Railway"


def test_the_pgvector_requirement_is_documented_where_it_bites():
    """The single thing that stops a Railway deploy dead, and it was documented nowhere in
    the Railway section before this item. Migration 0001's FIRST statement creates the
    extension, migrations run on startup, and Railway's stock Postgres does not ship it."""
    migration = (BACKEND / "alembic" / "versions" / "0001_initial.py").read_text()
    assert 'CREATE EXTENSION IF NOT EXISTS vector' in migration, (
        "migration 0001 no longer creates the vector extension — if that is deliberate, the "
        "warnings in deploy-railway.md and README are now scaremongering and should go"
    )

    for doc in ("docs/deploy-railway.md", "README.md"):
        body = _read(doc)
        assert "vector" in body and "pgvector" in body, f"{doc} does not mention pgvector"
        assert "CREATE EXTENSION IF NOT EXISTS vector" in body, (
            f"{doc} warns about pgvector without showing the statement that fails, so a "
            f"reader cannot match it against what they see in the logs"
        )


def test_the_smoke_script_exists_and_is_executable():
    """A runbook step nobody can run is prose. The README tells operators to run this after
    every deploy."""
    script = REPO / "scripts" / "smoke-deployment.sh"
    assert script.exists(), "scripts/smoke-deployment.sh is gone; README still points at it"
    assert script.stat().st_mode & 0o111, "smoke-deployment.sh is not executable"

    body = script.read_text()
    assert "GRAPHBAN_API_KEY" in body, "the write-path check vanished"
    assert "/api/mcp" in body, "the MCP check vanished"


def test_the_smoke_script_never_counts_a_check_it_could_not_run():
    """The first version printed a green `pgvector ok` for a SQLite deployment, reasoning
    that `db=ok` implies migration 0001 ran. True on Postgres, vacuous on SQLite — which uses
    `create_all` and runs no migration at all. That is the exact false pass this script
    exists to prevent, produced by the script itself.

    `skip` must therefore touch neither counter.
    """
    body = (REPO / "scripts" / "smoke-deployment.sh").read_text()

    start = body.index("skip()")
    assert "PASS=$((PASS+1))" not in body[start:body.index("\n", start)], \
        "skip() increments the pass count — an unrunnable check would report as passed"
    assert "FAIL=$((FAIL+1))" not in body[start:body.index("\n", start)], \
        "skip() increments the fail count — an unrunnable check would report as a failure"


def test_the_readme_and_the_runbook_name_the_same_start_command():
    """`docs/deploy.md` drifted on exactly this a day ago. Now two files describe the
    deployment, so there are two places to drift from `backend/Dockerfile`."""
    dockerfile = (BACKEND / "Dockerfile").read_text()
    assert "app.serve" in dockerfile, "the image no longer starts through app.serve"

    for doc in ("docs/deploy-railway.md", "README.md"):
        assert "uvicorn --port" not in _read(doc), \
            f"{doc} documents the old uvicorn CLI invocation the image stopped using"


def _smoke_against(tmp_path, health_body: str, status: int = 404) -> str:
    """Run the smoke script against a stub serving `health_body` at /health, return its output.

    RUN rather than read. Every other assertion in this file is a source-read, which the
    docstring above argues for on the grounds that the claim genuinely is "the file says X".
    The claim here is different — *the script fails on this input* — and a source-read of the
    `case` arm would pass against an arm that printed a failure and counted a pass, which is
    precisely the bug class this script exists to prevent. So it is driven.

    Everything after the identity check fails against the stub, which is fine and deliberate:
    the assertions read the identity line only.
    """
    import http.server
    import socket
    import subprocess
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            health = self.path.startswith("/health")
            body = health_body.encode() if health else b"{}"
            # `status` drives the PUBLIC surface only; /health must answer 200 or the script
            # stops at the reachability check and never reaches what is being tested.
            self.send_response(200 if health else status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET  # noqa: N815
        def log_message(self, *a):  # noqa: D102 — keep the test output readable
            pass

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    server = http.server.HTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        return subprocess.run(
            ["sh", str(REPO / "scripts" / "smoke-deployment.sh"), f"http://127.0.0.1:{port}"],
            capture_output=True, text=True, timeout=120,
        ).stdout
    finally:
        server.shutdown()


def test_the_smoke_script_refuses_an_instance_that_cannot_state_its_revision(tmp_path):
    """`unknown` is a SENTINEL, not a revision (GRPH-426).

    The check was `[ -n "$sha" ]`, and `unknown` is not empty — so an instance that could not
    work out what it was running reported a green `release identity: git_sha=unknown`. The
    API returns that value *deliberately*, so absence stays legible rather than answering
    blank; the smoke script then read the admission as a pass.

    That is the same shape as `skip()` counting toward the pass total, one input over: a
    report that overstates what it saw. And it defeats the check's own stated purpose —
    Railway reports SUCCESS for a deploy serving stale code, and `git_sha` is how you tell.
    With `unknown` there is nothing to compare against `origin/main` at all.
    """
    out = _smoke_against(tmp_path, '{"status":"ok","git_sha":"unknown","db":"ok"}')
    identity = [ln for ln in out.splitlines() if "git_sha" in ln or "release identity" in ln]
    assert identity, f"the release-identity check did not run at all:\n{out}"
    assert any("FAIL" in ln for ln in identity), (
        f"git_sha=unknown was not reported as a failure: {identity}")
    assert not any("ok " in ln and "release identity" in ln for ln in identity), (
        f"git_sha=unknown was counted as a pass: {identity}")


def test_the_smoke_script_still_accepts_a_real_revision(tmp_path):
    """The complement, and the reason it is here: failing on every value would satisfy the
    test above while making the check useless. A real sha must still read as a pass."""
    out = _smoke_against(tmp_path, '{"status":"ok","git_sha":"26427c4","db":"ok"}')
    identity = [ln for ln in out.splitlines() if "release identity" in ln]
    assert identity, f"the release-identity check did not run at all:\n{out}"
    assert any("26427c4" in ln and "FAIL" not in ln for ln in identity), (
        f"a real revision was not accepted: {identity}")


def test_the_release_identity_check_covers_the_hosted_instance(tmp_path):
    """GRPH-426's fourth acceptance point. The runbook said release identity "applies to
    Railway as well" while the only command in the section was
    `ssh ubuntu-srv 'curl … localhost:8001/health'` — which cannot run there.

    A runbook that claims coverage it does not have is worse than one that admits a gap: the
    hosted instance is the one an operator cannot check by hand, so it is exactly where the
    unrunnable instruction costs the most. Either the section covers both, or it names what
    it does not cover.
    """
    verify = _read("docs/deploy.md")
    start = verify.index("## Verify (release identity)")
    section = verify[start:verify.index("\n## ", start + 1)]

    # The hosted HEALTH command specifically, not merely the domain appearing somewhere in
    # the section. Sabotage caught this: deleting the hosted `curl` line left the domain
    # present in the smoke-script example below it, and a bare substring check passed while
    # the direct check it is asserting about was gone.
    assert "https://cloud.graphban.dev/health" in section, (
        "the Verify section has no health check against the hosted endpoint — it verifies "
        "the self-host only, while deploy.md tells the reader this section applies to "
        "Railway too")
    assert "smoke-deployment.sh https://cloud.graphban.dev" in section, (
        "the section no longer points at the smoke script for the hosted instance, which is "
        "the check that fails on an unidentifiable build")
    assert "unknown" in section, (
        "the section does not say that git_sha=unknown is a failed verification rather than "
        "an acceptable default")
    # GRPH-1626: there is no hosted offering; the instance is named as the owner's Railway
    # deployment. The fact asserted is unchanged: the alembic check does not reach it.
    assert "does not cover the owner's Railway deployment" in section, (
        "the alembic check is self-host-only (no ssh, no docker compose on Railway) and the "
        "section no longer says so — an inapplicable step that reads as universal")


def test_the_rate_limit_probe_does_not_fire_at_an_unprobeable_endpoint(tmp_path):
    """A check must not FAIL on a condition the script itself just called unprobeable
    (GRPH-564).

    Against the hosted instance the script reported `FAIL 70 requests, never a 429` — three
    lines after its own check established the endpoint answers 404 and labelled it
    "unprobeable". It then fired 70 requests at it and called the absent 429 a defect.

    It is not one. `_public_project` resolves the project and 404s BEFORE `_rate_or_429` runs,
    so a request without a share token never reaches the limiter — deliberately, because
    limiting before resolution would let anyone exhaust another tenant's bucket by naming
    their project, and a 404 does no roadmap query so there is nothing to bound.

    Driven rather than read: a stub that always 404s must produce no failure, and the 70
    requests must not be sent. `skip` is the right outcome and already counts as neither pass
    nor fail — the same mechanism the pgvector check uses, for the same reason.
    """
    out = _smoke_against(tmp_path, '{"status":"ok","git_sha":"abc1234","db":"ok"}', status=404)

    rate_lines = [ln for ln in out.splitlines() if "429" in ln or "rate limit" in ln]
    assert rate_lines, f"the rate-limit check vanished entirely:\n{out}"
    assert not any("FAIL" in ln for ln in rate_lines), (
        f"the script reports a failure against an endpoint it cannot probe: {rate_lines}")
    assert any("not probed" in ln for ln in rate_lines), (
        f"it should say the probe was skipped and why: {rate_lines}")


def test_the_rate_limit_probe_still_runs_when_the_endpoint_serves(tmp_path):
    """The complement, and the reason the gate is on `200` rather than on nothing. Skipping
    unconditionally would satisfy the test above while removing the check the script exists to
    make — an unbounded public endpoint is what GRPH-32 added the limit for."""
    out = _smoke_against(tmp_path, '{"status":"ok","git_sha":"abc1234","db":"ok"}', status=200)

    assert any("never a 429" in ln for ln in out.splitlines()), (
        "the endpoint is serving 200 and the rate limit was not probed at all")


def test_no_doc_presents_the_railway_deployment_as_the_product(tmp_path):
    """GRPH-1626. The owner decided (2026-11-06) there is no hosted offering: every customer
    runs their own box, and the cloud is the console. deploy-railway.md is the owner's own
    deployment, kept; a customer install is deploy.md or native-install.md; and the fleet
    adapter guide's examples are the reader's box.

    Sabotage: restore "The hosted multi-tenant offering runs on Railway." as the opening, or
    put `cloud.graphban.dev` back in a fleet-adapters example, and this fails."""
    railway = _read("docs/deploy-railway.md")
    opening = railway.split("\n## ", 1)[0]
    assert "hosted multi-tenant offering" not in railway
    assert "owner's own Railway deployment" in opening
    assert "not\na customer install" in opening or "not a customer install" in opening
    assert "[deploy.md](deploy.md)" in opening and "[native-install.md](native-install.md)" in opening
    # The Railway steps that are still true of that deployment stay.
    assert "## Before anything else: Postgres must have pgvector" in railway
    assert "bootstrap-hosted" in railway

    adapters = _read("docs/fleet-adapters.md")
    assert "cloud.graphban.dev" not in adapters

    deploy = _read("docs/deploy.md")
    start = deploy.index("## Verify (release identity)")
    verify = deploy[start:deploy.index("\n## ", start + 1)]
    # The self-host check comes first and is the box's own /health; the cloud curl is labelled.
    assert verify.index("localhost:8001/health") < verify.index("https://cloud.graphban.dev/health")
    assert "Not a step of a customer install" in verify


def test_the_remote_runbook_says_a_prd_watcher_starts_only_opted_in_prds():
    """GRPH-2558. `until --on prd-approved` exiting 0 is not a drain of every approved
    PRD. The runbook's standing-watcher section has to say what an operator misread:
    `--cap` is optional (GRPH-2750) and the lower of it and the org's limit binds, a
    cycle starts a drain only for an approved opted-in PRD with tasks filed, and a
    cycle that starts nothing exits 0 into the `--every` gap while the unit is not a
    live process.

    The section is sliced out of the file. Phrases that also appear later (`idle between
    runs`) must not satisfy this on their own.

    Sabotage: delete the heading, or the "exits 0" sentence, and this fails."""
    doc = _read("docs/fleet-remote.md")
    heading = "### A standing PRD watcher starts only opted-in PRDs"
    assert heading in doc, "the runbook has no standing-watcher section"
    start = doc.index(heading)
    end = doc.index("### Linger, or it dies when you log out", start)
    section = doc[start:end]

    assert "--on prd-approved" in section
    example = section[section.index("```bash"):section.index("```", section.index("```bash") + 3)]
    assert "--cap" not in example
    assert "50000000" not in section
    prose = " ".join(section.split())
    assert "--cap TOKENS` is optional" in prose
    assert "the lower of it and the org's limit binds" in prose
    assert "is required with `--on`" not in prose
    assert "has `watcher_opt_in` set, and" in section
    assert "has tasks filed" in section
    assert "A cycle that starts nothing exits 0." in section
    assert "not opted in to a standing watcher" in section
    assert "not approved" in section
    assert "no tasks filed" in section
    assert "The exit is the poll gap." in section
    assert "`--every` seconds" in section
    assert "`RestartSec`" in section
    assert "the unit is not a live process" in section
    assert "idle between runs, last exit 0" in section

    # The quoted skip lines are the ones watcher.cycle prints, not a paraphrase.
    watcher = (REPO / "fleet/src/gbfleet/watcher.py").read_text()
    for line in (
        "skipped: not opted in to a standing watcher",
        "skipped: no tasks filed",
        "skipped: status is {prd.get('status')!r}, not approved",
    ):
        assert line in watcher, f"watcher.cycle no longer logs {line!r}"
