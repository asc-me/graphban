"""CI as an attestation adapter (GRPH-551).

`fleet.sign_off` was the only adapter, so a project with no running reviewer accumulates
items in `review` that nothing can complete. This is the cheap one — and the second, which
is the smallest number that proves the port is not shaped around a single implementation.

The end-to-end path needs GitHub Actions, a configured secret and a reachable Graphban, so
it cannot run here. Everything below is what CAN be checked: which items a message refers
to, what the receipt claims, what happens when the secret is missing, and — the one that
matters most — that the attestation cannot be reached unless CI actually passed.
"""
from __future__ import annotations

import json
import pathlib
import sys

import pytest
import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "scripts"))
import attest_ci  # noqa: E402

WORKFLOW = pathlib.Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"


def _gate_steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["ci"]["steps"]


# ---- the structural guarantee --------------------------------------------------------

def test_the_attestation_cannot_be_reached_unless_ci_passed():
    """THE test. An attestation minted from a masked failure certifies work nobody checked,
    and the gate downstream has no way to tell.

    The guarantee is positional, not conditional: steps stop at the first failure, so a step
    placed after the check that exits 1 on a bad result is unreachable when the result is
    bad. If someone reorders these, the protection is gone and nothing else would say so.
    """
    steps = _gate_steps()
    names = [s.get("name", "") for s in steps]
    check = next(i for i, s in enumerate(steps)
                 if "exit 1" in (s.get("run") or ""))
    attest = next(i for i, s in enumerate(steps)
                  if "attest_ci.py" in (s.get("run") or ""))

    assert attest > check, (
        f"the attestation step runs at position {attest}, before or at the result check at "
        f"{check} — it would attest a failing run. Order: {names}")


def test_the_attestation_lives_in_the_gate_job_not_a_job_of_its_own():
    """A separate job would have to appear in `ci.needs` to satisfy
    `test_ci_gate_covers_every_job`, and a job that runs after the gate cannot be one of its
    dependencies. Adding an exclusion would weaken that guard to fit this feature."""
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert not [n for n in jobs if "attest" in n.lower()], \
        "the attestation became its own job; it belongs in the gate job's steps"


# ---- which items a run vouches for ---------------------------------------------------

def test_it_finds_the_items_a_pull_request_names():
    assert attest_ci.item_keys("Fixes GRPH-541 and AL-262") == ["GRPH-541", "AL-262"]


def test_a_version_string_is_not_an_item_key():
    """`\\b[A-Z]+-\\d+\\b` is the tempting pattern and it matches `UTF-8`, `SHA-256`,
    `RFC-2119`. A PR mentioning no item would then attest something that does not exist —
    or worse, something unrelated that does."""
    noise = "encoded UTF-8, hashed SHA-256, per RFC-2119, using AES-256 and ISO-8601"

    assert attest_ci.item_keys(noise) == [], \
        f"a version string was read as an item key: {attest_ci.item_keys(noise)}"


def test_the_same_item_named_twice_is_attested_once():
    keys = attest_ci.item_keys("GRPH-1 in the title", "GRPH-1 in the branch")

    assert keys == ["GRPH-1"]


def test_the_receipt_records_how_the_item_was_matched():
    """GRPH-992's shippable half: provenance, with no change to WHICH items are attested.

    `explicit` means a human named it in an `Attests:` line. `prose` means it was found by
    scanning, which is the weaker claim — scanning cannot tell an implementation from a
    reference, and that is how GRPH-955 acquired receipts from two PRs that named it only to
    say what they were NOT. A reader seeing `prose` now has something to go on.

    Whether prose should be a source AT ALL remains GRPH-992: removing it means a PR with no
    `Attests:` line mints nothing, the completion gate refuses `done` without an attestation,
    and eight tests here encode the current behaviour. That is a product decision."""
    assert attest_ci.matched_by("Attests: GRPH-1") == "explicit"
    assert attest_ci.matched_by("Fixes GRPH-1") == "prose"

    receipt = attest_ci.attestation(commit="a" * 40, branch="gb/grph-1", matched="prose")
    assert receipt["matched"] == "prose"
    assert receipt["branch"] == "gb/grph-1", "the ref is a field, not only prose (GRPH-983)"


# ---- what the receipt claims ---------------------------------------------------------

def test_the_receipt_names_the_one_thing_ci_checked():
    """An adapter claiming more than it checked is how a gate quietly starts accepting less
    than it appears to. The gate records WHICH predicates ran precisely so a later reader
    can see that this completion rests on a test run and nothing else."""
    receipt = attest_ci.attestation(commit="a" * 40, branch="feat/x", run_url="https://ci/1")

    assert receipt["kind"] == "attestation"
    assert receipt["adapter"] == "github-actions"
    assert [p["name"] for p in receipt["predicates"]] == ["suite_green"]
    assert receipt["run_ref"] == "https://ci/1"


def test_the_receipt_satisfies_the_gate_it_is_written_for():
    """The two halves are built in different files and could drift apart. If the shape this
    emits ever stops being one `items.has_valid_attestation` accepts, CI would attest every
    green run and every completion would still be refused."""
    from app.services import items as items_svc

    stored = items_svc.normalize_evidence(
        [attest_ci.attestation(commit="b" * 40, branch="main")])

    assert items_svc.has_valid_attestation(stored, commit="b" * 40), \
        "CI's receipt does not satisfy the completion gate"


# ---- the refusals --------------------------------------------------------------------

def test_a_missing_secret_skips_loudly_and_does_not_fail_the_build(monkeypatch, capsys):
    """Failing every PR because a repository secret is unset would be worse than the
    problem. Skipping in silence would be the ships-inert failure this whole PRD is about.
    So it skips, exits 0, and says exactly what is missing and what the consequence is."""
    monkeypatch.delenv("GRAPHBAN_URL", raising=False)
    monkeypatch.delenv("GRAPHBAN_GATE_KEY", raising=False)

    rc = attest_ci.main(["--commit", "c" * 40, "--text", "GRPH-1"])
    out = capsys.readouterr().out

    assert rc == 0, "a missing secret failed the build"
    assert "GRAPHBAN_URL" in out and "GRAPHBAN_GATE_KEY" in out, \
        "the skip does not name what is missing"
    assert "cannot reach `done`" in out, \
        "the skip does not say what it costs, so nobody has a reason to configure it"


def test_a_run_naming_no_item_is_not_an_error(monkeypatch, capsys):
    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")

    assert attest_ci.main(["--commit", "d" * 40, "--text", "no keys here"]) == 0
    assert "nothing to attest" in capsys.readouterr().out


def test_an_item_this_graphban_does_not_have_does_not_fail_the_build(monkeypatch, capsys):
    """PR #451. Suites green; the gate failed because CI's Graphban did not have GRPH-611.

    `not_found` is an answer, not a misconfigured key. Failing the required check after
    the suite has already passed blocks merge over a ledger this instance does not hold.
    Unauthorized still fails — that is the next test.
    """
    def missing(url, key, item_key, receipt=None, commit=None, timeout=15.0):
        raise attest_ci.ItemMissing(
            f"{item_key} is not on this Graphban, so this run did not attest it. "
            "It cannot reach `done` via CI until it exists here"
        )

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "post", missing)
    monkeypatch.setattr(attest_ci, "post_head", missing)

    rc = attest_ci.main(["--commit", "e" * 40, "--text", "GRPH-611", "--mode", "head"])
    out = capsys.readouterr().out
    assert rc == 0, "a missing item failed the required CI check after a green suite"
    assert "::warning" in out and "GRPH-611" in out
    assert "::error" not in out
    assert "cannot reach `done`" in out


def test_mode_head_does_not_write_an_attestation(monkeypatch):
    """THE CALL. `--mode head` records the observed commit even when CI failed; `post`
    is the attestation and must not run on this path (GRPH-555 bounce). The existing
    head test patches both post and post_head to the same handler, so a head run
    that called post() still looked correct.
    """
    posted = {"attest": 0, "head": 0}

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "post",
                        lambda *a, **k: posted.__setitem__("attest", posted["attest"] + 1))
    monkeypatch.setattr(attest_ci, "post_head",
                        lambda *a, **k: posted.__setitem__("head", posted["head"] + 1))

    rc = attest_ci.main(["--commit", "e" * 40, "--text", "GRPH-611", "--mode", "head"])

    assert rc == 0
    assert posted["head"] == 1 and posted["attest"] == 0, (
        f"--mode head posted attest={posted['attest']} head={posted['head']} — "
        "a failing run would be attested"
    )


def test_mcp_update_item_forwards_head_commit(client, auth):
    """THE OTHER CALL. A source pin of `head_commit=args.get` stayed green when that
    line was commented out — schema_probe wraps `_call_tool`, so the substring was
    still in a file the probe never executes. CI can still exit 0 with
    `item.head_commit` empty and the weaker check remains (GRPH-555 bounce).

    The pin is the ORM column after a gate-key MCP round-trip, not the source.
    `_item_dict` does not even emit `head_commit`, so a response-body check would
    also pass while the currency gate still had nothing to compare.
    """
    from app.db import SessionLocal
    from app.services import items as items_svc

    sha = "c" * 40
    item = client.post("/api/items", json={"title": "head-pin"}, headers=auth).json()
    key = client.post(
        "/api/api-keys",
        json={"name": "gate", "scopes": ["read", "write", "gate"], "project_id": "core"},
        headers=auth,
    ).json()["plaintext"]

    out = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "update_item",
                   "arguments": {"id": item["id"], "head_commit": sha}},
    }, headers={"X-API-Key": key}).json()
    result = out.get("result") or {}
    assert not result.get("isError"), out

    db = SessionLocal()
    try:
        row = items_svc.get_item(db, item["id"])
        assert row is not None, f"item {item['id']} vanished after the MCP write"
        db.refresh(row)
        assert row.head_commit == sha, (
            f"item.head_commit is {row.head_commit!r} after a gate-key MCP "
            "update_item that passed head_commit — the dispatcher no longer "
            "forwards it, so the currency gate still has nothing to compare"
        )
    finally:
        db.close()


def test_not_found_from_the_server_is_item_missing(monkeypatch):
    """Sabotage the CALL: a handler that only special-cases a raised ItemMissing, while
    `_call` still wraps not_found as RuntimeError, would leave the CI failure in place."""
    payload = {
        "jsonrpc": "2.0", "id": 1,
        "result": {"isError": True, "structuredContent": {
            "error": {"code": "not_found", "message": "item not found: GRPH-611",
                      "hint": "use search_items to find a valid id"}}},
    }

    class _Resp:
        def read(self):
            return json.dumps(payload).encode()
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(attest_ci.urllib.request, "urlopen", lambda *a, **k: _Resp())
    with pytest.raises(attest_ci.ItemMissing, match="GRPH-611"):
        attest_ci._call("https://example.invalid", "k", {"id": "GRPH-611"})


def test_a_refused_attestation_fails_the_step(monkeypatch, capsys):
    """Swallowing the error would make a misconfigured key look identical to a successful
    attestation — the item stays uncompletable and the operator goes looking at the gate,
    which is working correctly."""
    def refuse(url, key, item_key, receipt, timeout=15.0):
        raise RuntimeError(f"{item_key}: graphban refused the attestation: unauthorized")

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "post", refuse)

    rc = attest_ci.main(["--commit", "e" * 40, "--text", "GRPH-1"])

    assert rc == 1, "a refused attestation reported success"
    assert "::error" in capsys.readouterr().out


def test_every_item_is_attempted_before_anything_is_reported(monkeypatch, capsys):
    """Stopping at the first failure would leave a multi-item PR half attested with no
    record of which half."""
    tried = []

    def flaky(url, key, item_key, receipt, timeout=15.0):
        tried.append(item_key)
        if item_key == "GRPH-1":
            raise RuntimeError("nope")

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "post", flaky)

    rc = attest_ci.main(["--commit", "f" * 40, "--text", "GRPH-1 and GRPH-2"])

    assert tried == ["GRPH-1", "GRPH-2"], f"it gave up after the first failure: {tried}"
    assert rc == 1


# ---- a PR body is not a shell script -------------------------------------------------

UNTRUSTED = ("github.event", "github.head_ref")


def test_no_workflow_interpolates_untrusted_input_into_a_shell_script():
    """Script injection, and the reason it is asserted rather than remembered.

    GitHub Actions substitutes a `${{ }}` expression into the script TEXT before any shell
    sees it. A pull request title, body or branch name is writable by whoever opened the
    pull request — so interpolating one into `run:` makes it shell source. The gate job
    holds `GRAPHBAN_GATE_KEY`, so a payload would run with the credential that certifies
    completion, and exfiltrating it is one `curl` away.

    This is not a theoretical class. The first version of the attestation step interpolated
    the PR body directly; the PR that exposed it was an ordinary one whose markdown carried
    backticks and quotes, and CI reported a shell syntax error — the harmless end of exactly
    the same defect.

    The fix is to pass values through `env`, where they are handed to the process rather
    than pasted into the program. `needs.*.result` stays permitted: it is a fixed set of
    runner-produced words, not anything a contributor can write.
    """
    import re

    root = pathlib.Path(__file__).resolve().parents[2] / ".github/workflows"
    workflows = sorted(root.glob("*.yml"))
    # THE CONTROL, and this sweep needed it. Every assertion below is "no matches found",
    # which is also what an empty file list produces — so pointing `root` at a directory that
    # does not exist reported a clean sweep of nothing and the whole file still passed.
    # Measured: renaming the target to `.github/workflows-renamed` left 15 tests green,
    # including this one. A rename is not hypothetical in a repository that has renamed
    # itself once already.
    assert workflows, (
        f"no workflows found under {root} — this sweep is reporting a clean result for a "
        "directory it cannot read, and the injection it guards against would be invisible")

    offenders = []
    for wf in workflows:
        spec = yaml.safe_load(wf.read_text())
        for job_name, job in (spec.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                for expr in re.findall(r"\$\{\{([^}]*)\}\}", step.get("run") or ""):
                    if any(u in expr for u in UNTRUSTED):
                        offenders.append(
                            f"{wf.name}:{job_name}: `${{{{{expr.strip()}}}}}` in a run: block")

    # And that the scan reached inside them: a workflow list that parses to zero steps is the
    # same silence one level down.
    assert any((job.get("steps") or [])
               for wf in workflows
               for job in (yaml.safe_load(wf.read_text()).get("jobs") or {}).values()), (
        f"{len(workflows)} workflow(s) found but none has any steps — nothing was scanned")

    assert not offenders, (
        "attacker-controllable values are interpolated into shell scripts: "
        + "; ".join(offenders)
        + " — pass them through `env:` and read them as shell variables instead"
    )


def test_the_attestation_step_still_receives_what_it_needs():
    """The control. Deleting the interpolation entirely would satisfy the test above and
    leave the step attesting nothing, with no item keys and no commit to bind to."""
    steps = _gate_steps()
    step = next(s for s in steps if "attest_ci.py" in (s.get("run") or ""))
    env = step.get("env") or {}

    assert {"HEAD_SHA", "HEAD_REF", "PR_TITLE", "PR_BODY"} <= set(env), \
        f"the step lost the inputs it needs to identify and bind an attestation: {sorted(env)}"
    for var in ("HEAD_SHA", "HEAD_REF", "PR_TITLE", "PR_BODY"):
        assert f"${var}" in step["run"], f"{var} is set but never read"


def test_the_head_is_recorded_even_when_ci_failed():
    """The load-bearing half of GRPH-555, and it lives in step ordering rather than code.

    A passing run writes a receipt for the new head, so staleness never arises there. The
    dangerous sequence is: attested at A, push B, CI FAILS on B, no receipt written — and
    unless the head still moves, A's receipt goes on vouching for code that has since
    broken.

    A step without `if: always()` is skipped once an earlier step has failed, so dropping
    that one line silently restores the hole while every other test here still passes.
    """
    steps = _gate_steps()
    head = next(s for s in steps if "--mode head" in (s.get("run") or ""))
    checkout = next(s for s in steps if "checkout" in str(s.get("uses", "")))

    assert head.get("if") == "always()", (
        "the head-recording step is conditional, so a failed run would skip it and leave "
        "the previous passing attestation valid — the exact case GRPH-555 exists for")
    assert checkout.get("if") == "always()", \
        "the checkout it depends on is conditional, so the step above cannot run either"


def test_the_attestation_step_is_not_unconditional():
    """The mirror, and the control. Making everything `always()` would satisfy the test
    above and attest failing runs — which is the defect GRPH-551 was written against."""
    steps = _gate_steps()
    attest = next(s for s in steps
                  if "attest_ci.py" in (s.get("run") or "") and "--mode head" not in s["run"]
                  and "--mode failed" not in s["run"])

    assert "if" not in attest, (
        "the attestation step is conditional; it must inherit the default, which is 'only "
        "if nothing before it failed'")


# ---- what a PR CLAIMS, versus what it merely mentions (GRPH-799) -------------------------

class _Server:
    """A Graphban that accepts its own project's ids and refuses everyone else's, the way the
    deployed one does — `unauthorized`, "outside this key's project scope"."""

    def __init__(self, mine=("GRPH",), broken=False):
        self.mine, self.broken, self.written = mine, broken, []

    def __call__(self, url, key, arguments, *, timeout=15.0):
        item = arguments["id"]
        if self.broken or not item.split("-")[0] in self.mine:
            raise attest_ci.OutOfScope(
                f"{item}: graphban refused the write: "
                "{'code': 'unauthorized', 'message': \"outside this key's project scope\"}")
        self.written.append(item)


@pytest.fixture()
def wired(monkeypatch):
    def _wire(server):
        monkeypatch.setattr(attest_ci, "_call", server)
        # `items_on_branch` asks the server too, and would resolve gb.invalid for real
        # (GRPH-2387). It is the unreachable server: nothing recorded on the branch.
        monkeypatch.setattr(attest_ci, "_search_items", lambda *a, **k: [])
        monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
        monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_test")
        return server
    return _wire


def _run(text, mode="head"):
    return attest_ci.main(["--commit", "a" * 40, "--branch", "b", "--mode", mode,
                           "--text", text])


def test_an_id_from_another_project_no_longer_fails_the_run(wired, capsys):
    """The defect. A PR that MENTIONED super-arc items turned CI red — the step failed on ids
    nobody asked it to write, and every other job had passed."""
    server = wired(_Server())

    code = _run("Fixes GRPH-797. Reported from a wave that touched SA-202 and SA-417.")

    assert code == 0
    assert server.written == ["GRPH-797"]
    out = capsys.readouterr().out
    assert "another project" in out
    assert "SA-202" in out, "skipped it silently"


def test_a_key_that_writes_nothing_still_fails(wired, capsys):
    """The protection this must not remove. `post` refuses to swallow errors because a
    misconfigured key that looked like success leaves an item uncompletable with nothing
    saying why — and a broken key is refused on everything, so nothing succeeds."""
    wired(_Server(broken=True))

    code = _run("Fixes GRPH-797 and GRPH-798.")

    assert code == 1
    assert "CI attestation failed" in capsys.readouterr().out


def test_the_stated_gap_is_the_stated_gap(wired):
    """A PR whose every id is foreign still fails, because it is indistinguishable here from
    a broken key. Asserted rather than left implicit: it is the honest half of an ambiguity,
    and `Attests: none` is the escape."""
    wired(_Server())

    assert _run("Only mentions SA-202 and SA-417.") == 1


# ---- Attests: names them exactly ------------------------------------------------------------

def test_an_attests_line_beats_the_prose(wired):
    server = wired(_Server())

    code = _run("Implements GRPH-797. Background: GRPH-397 and GRPH-611 explain why.\n"
                "Attests: GRPH-797\n")

    assert code == 0
    assert server.written == ["GRPH-797"], "attested items it was only told about"


def test_attests_none_means_none(wired):
    """A docs PR discussing ids should be able to say so. An empty list is a real answer, and
    is why `declared` returns None for absence rather than []."""
    server = wired(_Server())

    code = _run("This explains GRPH-397 and GRPH-611 and changes neither.\nAttests: none\n")

    assert code == 0
    assert server.written == []


def test_without_the_line_nothing_changes(wired):
    """Opt-in. Every PR written before this landed must mean exactly what it meant."""
    server = wired(_Server())

    assert _run("Fixes GRPH-797 and GRPH-798.") == 0
    assert server.written == ["GRPH-797", "GRPH-798"]


def test_declared_distinguishes_absent_from_empty():
    assert attest_ci.declared("no line here") is None
    assert attest_ci.declared("Attests: none") == []
    assert attest_ci.declared("Attests: GRPH-1 GRPH-2") == ["GRPH-1", "GRPH-2"]
    assert attest_ci.declared("attests:   GRPH-1") == ["GRPH-1"], "case-sensitive"


# ---- the ROUND TRIP, which PR #905's bounce found had no test ---------------------------
#
# `append_evidence` rebuilds an attestation row from a CLOSED SET of keys, so anything the
# adapter sends and it does not name is silently discarded. That is what happened to GRPH-983's
# `branch` for two weeks: attest_ci started sending it, and the receipts stored on GRPH-983 for
# 33b193be and dc7e24a3 carry no `branch` key at all. The test asserted the dict CI BUILDS and
# never what the server STORES, so the fix shipped green and did nothing.
#
# Producer-side tests cannot see this. Only a round trip can.


@pytest.fixture()
def gate_key(client, auth):
    """A key that may write an attestation — the `gate` scope, held by completion adapters."""
    return client.post("/api/api-keys",
                       json={"name": "ci", "scopes": ["read", "write", "gate"],
                             "project_id": "core"}, headers=auth).json()["plaintext"]


@pytest.fixture()
def an_item(client, gate_key):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "create_item", "arguments": {"title": "attested work"}}}
    res = client.post("/api/mcp", json=body,
                      headers={"X-API-Key": gate_key}).json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]["id"]


def _post_attestation(client, key, item_id, **extra):
    """Send a receipt through the real `update_item` and read the stored row back."""
    args = {"id": item_id, "evidence": [{
        "kind": "attestation", "adapter": "github-actions", "commit": "a" * 40,
        "predicates": [{"name": "suite_green", "passed": True, "detail": "CI passed"}],
        **extra,
    }]}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "update_item", "arguments": args}}
    res = client.post("/api/mcp", json=body, headers={"X-API-Key": key}).json()["result"]
    assert not res.get("isError"), res
    stored = [e for e in res["structuredContent"]["evidence"] if e.get("kind") == "attestation"]
    assert stored, "the attestation was dropped entirely"
    return stored[-1]


def test_the_branch_and_matched_fields_survive_the_round_trip(client, gate_key, an_item):
    """THE BOUNCE. Both fields are useless unless they are stored: `_already_in_base` reads
    `branch` to tell this item's own attestation from a sibling PR's, and a reader weighs
    `matched` to know whether an id was named or merely mentioned."""
    row = _post_attestation(client, gate_key, an_item,
                            branch="gb/grph-992", matched="explicit")

    assert row["branch"] == "gb/grph-992"
    assert row["matched"] == "explicit"


def test_an_older_receipt_naming_neither_stores_empty_not_missing(client, gate_key, an_item):
    """Receipts written before these fields existed name neither. Empty is "not recorded",
    which is what a consumer must be able to read — and for `branch` specifically, absent is
    the BELIEVED case in `_already_in_base`, so the difference between "" and a missing key
    must not decide anything."""
    row = _post_attestation(client, gate_key, an_item)

    assert row["branch"] == ""
    assert row["matched"] == ""


def test_the_fields_are_stripped(client, gate_key, an_item):
    """A ref with whitespace would never equal the item's branch, so the comparison in
    `_already_in_base` would silently read every receipt as naming a different ref."""
    row = _post_attestation(client, gate_key, an_item,
                            branch="  gb/grph-992  ", matched=" prose ")

    assert row["branch"] == "gb/grph-992"
    assert row["matched"] == "prose"


# ---- the range a run covered (GRPH-1411) -----------------------------------------------

def test_a_pr_run_receipt_carries_its_range_and_a_push_run_an_empty_one(monkeypatch):
    class Done:
        stdout = "b" * 40 + "\n" + "c" * 40 + "\n"

    monkeypatch.setattr(attest_ci.subprocess, "run", lambda *a, **k: Done())
    pr = attest_ci.attestation(commit="c" * 40, branch="x",
                               commits=attest_ci.covered_commits("a" * 40, "c" * 40))
    push = attest_ci.attestation(commit="c" * 40, branch="main",
                                 commits=attest_ci.covered_commits("", "c" * 40))

    assert pr["range"] == ["b" * 40, "c" * 40]
    assert push["range"] == []


def test_the_range_survives_normalization():
    from app.services import items as items_svc

    stored = items_svc.normalize_evidence(
        [attest_ci.attestation(commit="c" * 40, branch="x", commits=["b" * 40, "zz"])])
    assert stored[0]["range"] == ["b" * 40]


def test_a_failed_runs_receipt_carries_its_range_too():
    """A red PR run must be findable from a commit it carried, or it could not block it."""
    rec = attest_ci.failed_attestation(commit="c" * 40, branch="x", jobs=["backend"], tests=[],
                                       commits=["b" * 40, "c" * 40])
    assert rec["range"] == ["b" * 40, "c" * 40]
    assert rec["predicates"][0]["passed"] is False


# ---- GRPH-1541: a bare mention in the body attaches nothing ------------------------------
#
# asc-me/graphban#1597 changed only AGENTS.md, on `docs/standing-decisions`. Its body said
# "GRPH-1536 has worked examples", and the ledger attached `suite_green` and `scans_clean` at
# 33ad34d4 to GRPH-1536 — whose work is on `ci/self-hosted-runners`. That receipt could have
# satisfied `merge.done_predicates` for code that never ran.

class _Recorder:
    """A Graphban that accepts every write and keeps the arguments."""

    def __init__(self):
        self.calls: list[dict] = []

    @property
    def written(self) -> list[str]:
        return [c["id"] for c in self.calls]

    def __call__(self, url, key, arguments, *, timeout=15.0):
        self.calls.append(arguments)


@pytest.fixture()
def ledger(monkeypatch):
    """`(server, branches)`: writes are recorded; `branches` maps an item to its recorded
    branch, which is what `items_on_branch` asks the server for."""
    server, branches = _Recorder(), {}

    def search(url, key, **arguments):
        if arguments.get("status") != "review":
            return []
        return [{"id": k, "branch": b} for k, b in branches.items()]

    monkeypatch.setattr(attest_ci, "_call", server)
    monkeypatch.setattr(attest_ci, "_search_items", search)
    monkeypatch.setenv("GRAPHBAN_URL", "http://gb.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_test")
    return server, branches


def _pr(title, body, branch, mode="attest"):
    return attest_ci.main(["--commit", "3" * 40, "--branch", branch, "--mode", mode,
                           "--title", title, "--body", body])


def test_a_body_mention_on_another_branch_attaches_nothing(ledger, capsys):
    """The #1597 repro, in every mode that writes to the item."""
    server, branches = ledger
    branches["GRPH-1536"] = "ci/self-hosted-runners"

    for mode in ("attest", "head", "started", "failed"):
        assert _pr("Docs: standing decisions in AGENTS.md",
                   "Standing decisions for agents. GRPH-1536 has worked examples.",
                   "docs/standing-decisions", mode=mode) == 0
    assert server.written == [], f"a bare body mention was attested: {server.written}"
    assert "GRPH-1536: only mentioned in the PR body" in capsys.readouterr().out


def test_the_items_own_pr_still_attaches_through_its_branch_as_prose(ledger):
    """The `matched: prose` path the fix must keep: the item's own PR, whose body only
    mentions it, attaches because the item's recorded branch IS this head."""
    server, branches = ledger
    branches["GRPH-1536"] = "ci/self-hosted-runners"

    assert _pr("CI on self-hosted runners", "Moves the jobs. See GRPH-1536 for why.",
               "ci/self-hosted-runners") == 0
    assert server.written == ["GRPH-1536"]
    receipt = server.calls[0]["evidence"][0]
    assert receipt["matched"] == "prose"
    assert receipt["branch"] == "ci/self-hosted-runners"


@pytest.mark.parametrize("title,body", [
    ("GRPH-1536: CI on self-hosted runners", ""),
    ("CI on self-hosted runners (GRPH-1536)", ""),
    ("CI on self-hosted runners", "Fixes GRPH-1536"),
    ("CI on self-hosted runners", "This closes: GRPH-1536."),
    ("CI on self-hosted runners", "resolves GRPH-1536 and mentions GRPH-9"),
    ("CI on self-hosted runners", "Background only.\nAttests: GRPH-1536\n"),
])
def test_a_closing_reference_or_the_title_binds(ledger, title, body):
    server, _ = ledger
    assert _pr(title, body, "some/other-branch") == 0
    assert server.written == ["GRPH-1536"]


def test_an_id_in_the_head_branch_name_binds(ledger):
    server, _ = ledger
    assert _pr("Tidy", "mentions GRPH-9", "fix/GRPH-1536-runners") == 0
    assert server.written == ["GRPH-1536"]


def test_bound_keys_separates_claims_from_mentions():
    bound, mentioned = attest_ci.bound_keys(
        title="GRPH-1: thing", body="Fixes GRPH-2. GRPH-3 explains why; see also GRPH-1.",
        branch="gb/x")
    assert bound == ["GRPH-1", "GRPH-2"]
    assert mentioned == ["GRPH-3"]
    assert attest_ci.bound_keys(body="UTF-8 fixes SHA-1") == ([], [])


def test_the_legacy_text_argument_keeps_its_meaning():
    """`--text` could not tell title from body; a caller that never split it is unchanged."""
    assert attest_ci.bound_keys(text="Mentions GRPH-3 only") == (["GRPH-3"], [])


def test_no_workflow_step_hands_the_body_over_as_title_text():
    """The control on the wiring. The script can only tell a body mention from a claim if the
    workflow passes the two apart; `--text "$PR_TITLE $PR_BODY"` restores the #1597 bug with
    every unit test above still green."""
    workflow = WORKFLOW.read_text()
    assert "$PR_BODY" in workflow
    for job in yaml.safe_load(workflow)["jobs"].values():
        for step in job.get("steps") or []:
            run = step.get("run") or ""
            if "attest_ci.py" in run or "scan_ci.py" in run:
                assert "--text" not in run, f"{step.get('name')}: passes --text"
                if "$PR_BODY" in run:
                    assert '--body "$PR_BODY"' in run, step.get("name")


def test_covers_attests_each_dropped_commit_like_its_own_run(monkeypatch) -> None:
    """GRPH-3551: a passing main run also attests commits whose runs were dropped."""
    seen: list[str] = []
    monkeypatch.setenv("GRAPHBAN_URL", "")
    monkeypatch.setattr(attest_ci, "covered_commits",
                        lambda base, head: ["c3", "c2", "c1"] if base == "c0" else [])
    real_main = attest_ci.main

    def spy(argv=None):
        if argv and "--covers" in argv and argv[argv.index("--covers") + 1] == "":
            seen.append(argv[argv.index("--commit") + 1])
        return real_main(argv)

    monkeypatch.setattr(attest_ci, "main", spy)
    assert spy(["--commit", "c3", "--covers", "c0", "--branch", "main"]) == 0
    assert seen == ["c1", "c2"]
