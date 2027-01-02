"""A read timeout posting scans_clean must not kill the Security scans job (GRPH-1731).

urllib raises TimeoutError and ConnectionResetError from getresponse, outside the handler
that wraps OSError as URLError. The job used to die with a traceback after the scans had
already passed, and the red job was read as a scan finding.

The job also died on an HTTP 502 the box answered after clean scans (GRPH-2676). By the
project owner's decision, 502/503/504 on the attestation write retry like the transient
errors, each answer confirmed with `_receipt_landed` before any retry so a write that
landed is not posted twice; every other 5xx and every 4xx stays fatal.

A connect-time URLError — connection refused, errno 111 — is the same class of miss
(GRPH-2783). urllib raises it from `h.request`, so it is a URLError, not the read-phase
TimeoutError. It is retried with the same budget. The job stays red only after those
attempts fail, and the annotation says the scans were clean and the write failed.
"""
from __future__ import annotations

import http
import pathlib
import sys
import time
import urllib.error

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import attest_ci  # noqa: E402
import scan_ci  # noqa: E402

from tests.test_scan_ci import _pr, fakes, repo  # noqa: E402  pytest fixtures

_TRANSIENT = {
    TimeoutError: "timed out",
    ConnectionResetError: "Connection reset by peer",
}


def _raise_transient(exc_type):
    """The exception urllib raises for this failure, not a stand-in type."""
    if exc_type is urllib.error.URLError:
        # urlopen wraps the connect error: `<urlopen error [Errno 111] Connection refused>`.
        return urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
    return exc_type(_TRANSIENT[exc_type])


def _ledger(monkeypatch, exc_type, *, times, on="update_item"):
    """`call_tool` raises `exc_type` the first `times` calls whose tool name is `on`."""
    calls: list[tuple[str, dict]] = []
    sleeps: list[float] = []
    seen = {"n": 0}

    def call_tool(url, key, name, arguments, *, timeout=15.0):
        calls.append((name, arguments))
        # A neighbour in this process also sleeps. Postgres does, in 0.001s steps,
        # while the attestation write is in flight. That wait is not the retry.
        time.sleep(0.001)
        if name == on:
            seen["n"] += 1
            if seen["n"] <= times:
                raise _raise_transient(exc_type)

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "call_tool", call_tool)
    # Record the retry's own wait. Patching scan_ci.time.sleep replaces time.sleep
    # for the whole process, so a Postgres run's sleeps land in this list.
    monkeypatch.setattr(scan_ci, "_retry_backoff", sleeps.append)
    return calls, sleeps


def _updates(calls):
    return [a for name, a in calls if name == "update_item"]


def _run(repo, head):
    return scan_ci.main(["--repo", str(repo), "--base", repo.base, "--head", head,
                         "--branch", "gb/x", "--text", "Attests: GRPH-1110"])


def test_a_read_timeout_is_retried_and_the_item_is_written_once(repo, fakes, monkeypatch,
                                                                capsys):
    """One TimeoutError, then the write lands. Drop TimeoutError from ATTEST_TRANSIENT and
    this raises instead of exiting 0 — the except no longer names the exception urllib raises
    on a read."""
    calls, sleeps = _ledger(monkeypatch, TimeoutError, times=1)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 0
    out = capsys.readouterr()
    written = _updates(calls)
    assert len(written) == 2  # the timed-out attempt, then the one write that landed
    assert written[0] == written[1]
    assert written[0]["id"] == "GRPH-1110"
    assert written[0]["evidence"][0]["predicates"][0]["passed"] is True
    assert out.out.count("GRPH-1110: scans_clean passed") == 1
    assert "attestation failed" not in out.out
    assert "Traceback" not in out.err
    assert sleeps == [attest_ci.LEDGER_BACKOFF]


def test_a_connection_reset_is_retried_the_same_way(repo, fakes, monkeypatch, capsys):
    calls, sleeps = _ledger(monkeypatch, ConnectionResetError, times=1)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 0
    out = capsys.readouterr()
    assert len(_updates(calls)) == 2
    assert out.out.count("GRPH-1110: scans_clean passed") == 1
    assert "Traceback" not in out.err
    assert sleeps == [attest_ci.LEDGER_BACKOFF]


def test_a_read_timeout_that_persists_names_the_box_and_is_not_a_scan_finding(
        repo, fakes, monkeypatch, capsys):
    """Scans passed. The write still failed after 3 attempts, and the annotation says so."""
    calls, sleeps = _ledger(monkeypatch, TimeoutError, times=attest_ci.LEDGER_ATTEMPTS)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 1
    out = capsys.readouterr()
    assert len(_updates(calls)) == attest_ci.LEDGER_ATTEMPTS
    assert sleeps == [attest_ci.LEDGER_BACKOFF, attest_ci.LEDGER_BACKOFF * 2]
    assert "scans_clean passed" in out.out
    assert "::error title=scans_clean attestation failed::" in out.out
    assert "scans were clean" in out.out
    assert "attestation write to the box timed out" in out.out
    assert "This is not a scan finding." in out.out
    assert "failed check" not in out.out
    assert "Traceback" not in out.err
    assert out.out.count("::error title=scans_clean failed::") == 0


def test_a_connection_reset_that_persists_names_the_reset(repo, fakes, monkeypatch, capsys):
    calls, _ = _ledger(monkeypatch, ConnectionResetError, times=attest_ci.LEDGER_ATTEMPTS)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 1
    out = capsys.readouterr().out
    assert len(_updates(calls)) == attest_ci.LEDGER_ATTEMPTS
    assert "scans were clean" in out
    assert "hit a connection reset" in out
    assert "This is not a scan finding." in out
    assert "::error title=scans_clean failed::" not in out


def test_a_connection_refused_is_retried_and_the_item_is_written_once(repo, fakes, monkeypatch,
                                                                      capsys):
    """One URLError wrapping connection refused, then the write lands.

    Drop URLError from ATTEST_TRANSIENT and this exits 1 after a single attempt: the
    except no longer names the exception urllib raises when the connect is refused.
    """
    calls, sleeps = _ledger(monkeypatch, urllib.error.URLError, times=1)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 0
    out = capsys.readouterr()
    written = _updates(calls)
    assert len(written) == 2  # the refused attempt, then the one write that landed
    assert written[0] == written[1]
    assert written[0]["id"] == "GRPH-1110"
    assert written[0]["evidence"][0]["predicates"][0]["passed"] is True
    assert out.out.count("GRPH-1110: scans_clean passed") == 1
    assert "attestation failed" not in out.out
    assert "Traceback" not in out.err
    assert sleeps == [attest_ci.LEDGER_BACKOFF]


def test_a_connection_refused_that_persists_names_the_write_and_is_not_a_scan_finding(
        repo, fakes, monkeypatch, capsys):
    """Scans passed. The box refused the connection on every attempt, and the annotation
    says the write failed — not a scan finding."""
    calls, sleeps = _ledger(monkeypatch, urllib.error.URLError,
                            times=attest_ci.LEDGER_ATTEMPTS)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 1
    out = capsys.readouterr()
    assert len(_updates(calls)) == attest_ci.LEDGER_ATTEMPTS
    assert sleeps == [attest_ci.LEDGER_BACKOFF, attest_ci.LEDGER_BACKOFF * 2]
    assert "scans_clean passed" in out.out
    assert "::error title=scans_clean attestation failed::" in out.out
    assert "scans were clean" in out.out
    assert "the attestation write to the box failed" in out.out
    assert "Connection refused" in out.out
    assert f"after {attest_ci.LEDGER_ATTEMPTS} attempts" in out.out
    assert "This is not a scan finding." in out.out
    assert "failed check" not in out.out
    assert "Traceback" not in out.err
    assert out.out.count("::error title=scans_clean failed::") == 0


def test_a_read_timeout_posting_a_scan_row_warns_and_still_attests(repo, fakes, monkeypatch,
                                                                   capsys):
    """The row post is before the attestation. A timeout there used to traceback first."""
    calls, sleeps = _ledger(monkeypatch, TimeoutError, times=1, on="record_scan")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 0
    out = capsys.readouterr()
    assert "scan row not recorded" in out.out
    assert "Traceback" not in out.err
    assert len(_updates(calls)) == 1
    assert sleeps == []  # a row post is not retried; the attestation is what retries


def _run_with_ref(repo, head, run_url):
    return scan_ci.main(["--repo", str(repo), "--base", repo.base, "--head", head,
                         "--branch", "gb/x", "--text", "Attests: GRPH-1110",
                         "--run-url", run_url, "--run-attempt", "1"])


_RUN = "https://github.com/asc-me/graphban/actions/runs/44672690291"


def _stored_shape(sent: dict) -> dict:
    """The row the server keeps: rebuilt, not the dict the client posted."""
    return {
        "kind": "attestation",
        "detail": f"github-actions attested {str(sent.get('commit') or '')[:12]}",
        "url": "",
        "adapter": sent.get("adapter"),
        "commit": sent.get("commit"),
        "run_ref": sent.get("run_ref"),
        "branch": sent.get("branch") or "",
        "matched": sent.get("matched") or "",
        "range": list(sent.get("range") or []),
        "schema_version": 1,
        "predicates": [
            {"name": p.get("name"), "passed": p.get("passed"),
             "detail": str(p.get("detail") or "")}
            for p in (sent.get("predicates") or []) if isinstance(p, dict)
        ],
    }


def _timeout_then(monkeypatch, on_read):
    """Every `update_item` times out. `on_read(sent_receipt)` is what the read returns."""
    calls: list[tuple[str, dict]] = []
    posted: dict = {}

    def call_tool(url, key, name, arguments, *, timeout=15.0):
        calls.append((name, arguments))
        time.sleep(0.001)
        if name == "update_item":
            posted["evidence"] = arguments["evidence"]
            raise TimeoutError("timed out")
        if name == "get_item_details":
            sent = (posted.get("evidence") or [None])[0] or {}
            result = on_read(sent)
            if isinstance(result, BaseException):
                raise result
            return result

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "call_tool", call_tool)
    monkeypatch.setattr(scan_ci, "_retry_backoff", lambda _seconds: None)
    return calls


def test_a_timeout_after_the_ledger_stored_the_receipt_does_not_fail(
        repo, fakes, monkeypatch, capsys):
    """The write committed and the response timed out. The same run_ref is already
    on the item, so the job is green. Skip the read and this exits 1."""
    calls = _timeout_then(
        monkeypatch,
        lambda sent: {"id": "GRPH-1110", "evidence": [_stored_shape(sent)]})
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run_with_ref(repo, head, _RUN) == 0
    out = capsys.readouterr()
    assert len(_updates(calls)) == attest_ci.LEDGER_ATTEMPTS
    assert any(name == "get_item_details" for name, _ in calls)
    assert out.out.count("GRPH-1110: scans_clean passed") == 1
    assert "attestation failed" not in out.out
    assert "Traceback" not in out.err
    assert "::error title=scans_clean failed::" not in out.out


def test_a_timeout_with_a_different_runs_receipt_still_fails(
        repo, fakes, monkeypatch, capsys):
    """Another run's scans_clean on the same commit is not this write."""
    def on_read(sent):
        stored = _stored_shape(sent)
        stored["run_ref"] = _RUN + "/attempts/9"
        return {"id": "GRPH-1110", "evidence": [stored]}

    _timeout_then(monkeypatch, on_read)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run_with_ref(repo, head, _RUN) == 1
    out = capsys.readouterr().out
    assert "scans were clean" in out
    assert "attestation write to the box timed out" in out
    assert "This is not a scan finding." in out
    assert "::error title=scans_clean failed::" not in out


def test_a_timeout_whose_read_also_times_out_still_fails(repo, fakes, monkeypatch, capsys):
    """A read we cannot finish is not a stored receipt."""
    _timeout_then(monkeypatch, lambda _sent: TimeoutError("timed out"))
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run_with_ref(repo, head, _RUN) == 1
    out = capsys.readouterr().out
    assert "scans were clean" in out
    assert "attestation write to the box timed out" in out
    assert "::error title=scans_clean failed::" not in out


def test_a_refused_write_is_still_not_retried(repo, fakes, monkeypatch):
    """A RuntimeError is the ledger refusing the payload. Backoff would hide a bad key."""
    calls: list[tuple[str, dict]] = []
    sleeps: list[float] = []

    def call_tool(url, key, name, arguments, *, timeout=15.0):
        calls.append((name, arguments))
        time.sleep(0.001)  # a neighbour's sleep, same as _ledger; not the retry
        if name == "update_item":
            raise RuntimeError(f"{arguments['id']}: graphban refused the write")

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "call_tool", call_tool)
    monkeypatch.setattr(scan_ci, "_retry_backoff", sleeps.append)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 1
    assert len(_updates(calls)) == 1
    assert sleeps == []


# ---- HTTP 502/503/504 on the attestation write (GRPH-2676) -------------------------------

def _http_ledger(monkeypatch, code, *, times, land=(), on_read=None):
    """`update_item` answers HTTP `code` the first `times` calls, then succeeds.

    Attempt numbers in `land` (1-based) COMMIT the receipt before answering — the gateway
    stored the write and lost the response. `get_item_details` reads what committed, in the
    shape the server keeps; `on_read(sent)` overrides that read, as in `_timeout_then`.
    """
    calls: list[tuple[str, dict]] = []
    sleeps: list[float] = []
    stored: list[dict] = []
    posted: list[dict] = []
    seen = {"n": 0}

    def call_tool(url, key, name, arguments, *, timeout=15.0):
        calls.append((name, arguments))
        time.sleep(0.001)  # a neighbour's sleep, same as _ledger; not the retry
        if name == "update_item":
            seen["n"] += 1
            posted[:] = arguments["evidence"]
            if seen["n"] in land:
                stored.append(arguments["evidence"][0])
            if seen["n"] <= times:
                raise urllib.error.HTTPError(url, code, http.HTTPStatus(code).phrase,
                                             {}, None)
            stored.append(arguments["evidence"][0])
            return None
        if name == "get_item_details":
            if on_read is not None:
                result = on_read((posted or [None])[0] or {})
                if isinstance(result, BaseException):
                    raise result
                return result
            return {"id": arguments["id"], "evidence": [_stored_shape(s) for s in stored]}
        return None

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "call_tool", call_tool)
    monkeypatch.setattr(scan_ci, "_retry_backoff", sleeps.append)
    return calls, sleeps, stored


@pytest.mark.parametrize("code", [502, 503, 504])
def test_a_gateway_error_is_retried_and_the_attestation_lands_once(
        repo, fakes, monkeypatch, capsys, code):
    """One 502/503/504, then the write lands. Drop the code from ATTEST_RETRY_HTTP and the
    first answer is fatal — exit 1 after a single attempt."""
    calls, sleeps, stored = _http_ledger(monkeypatch, code, times=1)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 0
    out = capsys.readouterr()
    written = _updates(calls)
    assert len(written) == 2  # the gateway-error attempt, then the one write that landed
    assert written[0] == written[1]
    assert len(stored) == 1  # posted exactly once
    assert out.out.count("GRPH-1110: scans_clean passed") == 1
    assert "attestation failed" not in out.out
    assert "Traceback" not in out.err
    assert sleeps == [attest_ci.LEDGER_BACKOFF]


def test_a_503_whose_write_landed_is_confirmed_and_not_posted_twice(
        repo, fakes, monkeypatch, capsys):
    """The first write committed and the gateway answered 503. `_receipt_landed` confirms
    it and no second attestation is posted. Skip the read and this posts twice."""
    calls, sleeps, stored = _http_ledger(monkeypatch, 503, times=1, land=(1,))
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run_with_ref(repo, head, _RUN) == 0
    out = capsys.readouterr()
    assert len(_updates(calls)) == 1
    assert len(stored) == 1
    assert any(name == "get_item_details" for name, _ in calls)
    assert sleeps == []  # confirmed before any retry, so no backoff either
    assert out.out.count("GRPH-1110: scans_clean passed") == 1
    assert "attestation failed" not in out.out
    assert "Traceback" not in out.err


def test_a_503_on_the_last_attempt_whose_write_landed_is_not_a_failure(
        repo, fakes, monkeypatch, capsys):
    """The confirmation runs after every failed attempt, the last one included — the
    GRPH-1784 rule for timeouts, applied to the gateway statuses."""
    calls, sleeps, stored = _http_ledger(monkeypatch, 503, times=attest_ci.LEDGER_ATTEMPTS,
                                         land=(attest_ci.LEDGER_ATTEMPTS,))
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run_with_ref(repo, head, _RUN) == 0
    out = capsys.readouterr()
    assert len(_updates(calls)) == attest_ci.LEDGER_ATTEMPTS
    assert len(stored) == 1
    assert sleeps == [attest_ci.LEDGER_BACKOFF, attest_ci.LEDGER_BACKOFF * 2]
    assert out.out.count("GRPH-1110: scans_clean passed") == 1
    assert "attestation failed" not in out.out


def test_a_gateway_error_with_a_different_runs_receipt_still_fails(
        repo, fakes, monkeypatch, capsys):
    """Another run's scans_clean on the same commit is not this write — the confirmation
    is identity, not 'any attestation is present'."""
    def on_read(sent):
        stored = _stored_shape(sent)
        stored["run_ref"] = _RUN + "/attempts/9"
        return {"id": "GRPH-1110", "evidence": [stored]}

    calls, _, stored = _http_ledger(monkeypatch, 502, times=attest_ci.LEDGER_ATTEMPTS,
                                    on_read=on_read)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run_with_ref(repo, head, _RUN) == 1
    out = capsys.readouterr().out
    assert len(stored) == 0
    assert "scans were clean" in out
    assert "answered HTTP 502" in out
    assert "This is not a scan finding." in out
    assert "::error title=scans_clean failed::" not in out


@pytest.mark.parametrize("code", [500, 501, 401, 404])
def test_other_http_statuses_stay_fatal_without_retrying(repo, fakes, monkeypatch, capsys,
                                                         code):
    """Every other 5xx and every 4xx is fatal on the first answer. Retry all 5xx (as
    `attest_ci.is_transient` would) and this makes three attempts and reads the item."""
    calls, sleeps, stored = _http_ledger(monkeypatch, code, times=attest_ci.LEDGER_ATTEMPTS)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 1
    out = capsys.readouterr()
    assert len(_updates(calls)) == 1
    assert sleeps == []
    assert stored == []
    assert not any(name == "get_item_details" for name, _ in calls)
    assert f"HTTP Error {code}" in out.out
    assert "::error title=scans_clean attestation failed::" in out.out
    assert "::error title=scans_clean failed::" not in out.out
    assert "Traceback" not in out.err


@pytest.mark.parametrize("code", [502, 503, 504])
def test_persistent_gateway_errors_name_the_status_and_the_attempts(
        repo, fakes, monkeypatch, capsys, code):
    """Past the retry budget the job is red, and the annotation names the status and how
    many attempts it made — not a scan finding, and not a bare traceback."""
    calls, sleeps, stored = _http_ledger(monkeypatch, code, times=attest_ci.LEDGER_ATTEMPTS)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _run(repo, head) == 1
    out = capsys.readouterr()
    assert len(_updates(calls)) == attest_ci.LEDGER_ATTEMPTS
    assert sum(name == "get_item_details" for name, _ in calls) == attest_ci.LEDGER_ATTEMPTS
    assert sleeps == [attest_ci.LEDGER_BACKOFF, attest_ci.LEDGER_BACKOFF * 2]
    assert stored == []
    assert "scans_clean passed" in out.out
    assert "::error title=scans_clean attestation failed::" in out.out
    assert "scans were clean" in out.out
    assert f"answered HTTP {code}" in out.out
    assert f"after {attest_ci.LEDGER_ATTEMPTS} attempts" in out.out
    assert "This is not a scan finding." in out.out
    assert "::error title=scans_clean failed::" not in out.out
    assert "Traceback" not in out.err
