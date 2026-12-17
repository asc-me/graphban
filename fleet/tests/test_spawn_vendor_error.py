"""A qwen-code 403 on stdout is a vendor refusal, not the yolo warning (GRPH-2629).

Measured on fleet 0.18.75, qwen-code 0.23.0: three bench tasks came back
`never_registered (... stderr tail: Warning: running headless with --yolo ...)`.
Each child's stdout was stream-json: the graphban MCP server was connected, the only
assistant turn was `[API Error: 403 Access to model denied. ...]`, `result.is_error`
was false, and the process exited 0. The operator was told the harness measured nothing.

Sabotage: stop reading stdout in `unregistered_exit_reason` (stderr only). The child
test goes red — the message no longer contains `403 Access to model denied` ahead of
the yolo warning.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet.adapters import vendor_api_error
from gbfleet.bench.run import finish_bench, unmeasured_notice
from gbfleet.bench.score import TaskOutcome, score_run
from gbfleet.seat import Seat
from gbfleet.spawn import (
    VENDOR_REFUSED, Launch, NeverRegistered, VendorRefused, await_registration, spawn,
)

REFUSAL = (
    "[API Error: 403 Access to model denied. "
    "Please make sure you are eligible for using the model.]"
)
YOLO = "Warning: running headless with --yolo; approvals are skipped"
SEAT = Seat(code="WORKER-J3J4SS", server_url="https://gb.invalid", api_key="gbk_test")


def _events() -> list[dict]:
    """The stream the measured child wrote: connected, one assistant turn, a clean result."""
    return [
        {"type": "system", "subtype": "init",
         "mcp_servers": [{"name": "graphban", "status": "connected"}]},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": REFUSAL}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": REFUSAL,
         "usage": {"input_tokens": 0, "output_tokens": 0}},
    ]


def _stream(shape: str) -> str:
    events = _events()
    if shape == "array":
        return json.dumps(events)
    return "\n".join(json.dumps(event) for event in events)


def _child(scripts, tmp_path: Path, log_dir: Path, stdout: str, stderr: str, *, adapter: str):
    script = tmp_path / "vendor.py"
    out = tmp_path / "stdout.txt"
    err = tmp_path / "stderr.txt"
    out.write_text(stdout, encoding="utf-8")
    err.write_text(stderr, encoding="utf-8")
    script.write_text(
        "import sys\n"
        f"sys.stdout.reconfigure(encoding='utf-8')\n"
        f"sys.stderr.reconfigure(encoding='utf-8')\n"
        f"sys.stdout.write(open({str(out)!r}, encoding='utf-8').read())\n"
        f"sys.stderr.write(open({str(err)!r}, encoding='utf-8').read())\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    launch = Launch(
        adapter=adapter,
        argv=[str(scripts["python"]), str(script)],
        seat_path=tmp_path / "mcp.json",
        config=SEAT.mcp_config(),
        instruction="",
    )
    return spawn(launch, tmp_path, "gb/w", log_dir)


def _cause(message: str) -> str:
    """The part of the never-registered message that names why, before the stderr tail."""
    return message.partition("stderr tail:")[0]


@pytest.mark.parametrize("shape", ["ndjson", "array"])
def test_a_qwen_403_on_stdout_is_quoted_ahead_of_the_yolo_warning(
    scripts, tmp_path: Path, log_dir: Path, caplog, shape,
):
    """Sabotage: build the message from stderr only. The 403 drops out of the cause
    and this fails; the yolo warning is then what the 200-character bench cut shows."""
    child = _child(
        scripts, tmp_path, log_dir, _stream(shape), YOLO + "\n", adapter="qwen-code")
    with caplog.at_level(logging.INFO, logger="gbfleet"):
        with pytest.raises(VendorRefused) as exc:
            await_registration(child, lambda: {"agents": []}, window=5, poll=0.05,
                               sleep=lambda _: None)
    text = str(exc.value)
    cause = _cause(text)
    assert "403 Access to model denied" in cause
    assert "403 Access to model denied" in text[:200]
    assert "yolo" not in cause.lower()
    assert "vendor_refused" in cause
    assert isinstance(exc.value, NeverRegistered)
    assert exc.value.said.startswith("[API Error: 403")
    rows = [r for r in caplog.records if r.message == "child_exit_unregistered"]
    assert rows and rows[0].gbfleet["reason"] == VENDOR_REFUSED
    assert "403 Access to model denied" in rows[0].gbfleet["said"]


def test_an_empty_stdout_keeps_the_never_registered_message(
    scripts, tmp_path: Path, log_dir: Path,
):
    child = _child(scripts, tmp_path, log_dir, "", "adapter crashed\n", adapter="fake")
    with pytest.raises(NeverRegistered) as exc:
        await_registration(child, lambda: {"agents": []}, window=5, poll=0.05,
                           sleep=lambda _: None)
    text = str(exc.value)
    assert not isinstance(exc.value, VendorRefused)
    assert text.startswith("adapter 'fake': child exited 0 before registering.")
    assert "stderr tail:" in text and "adapter crashed" in text
    assert "vendor_refused" not in text


def test_vendor_api_error_reads_an_assistant_text_or_a_result():
    assistant = json.dumps({"type": "assistant", "message": {"content": [{"text": REFUSAL}]}})
    result = json.dumps({"type": "result", "is_error": False, "result": REFUSAL})
    assert vendor_api_error(assistant) == REFUSAL
    assert vendor_api_error(result) == REFUSAL
    assert vendor_api_error(json.dumps([{"type": "assistant", "message": {
        "content": [{"text": "I'll register as an agent."}]}}])) == ""
    assert vendor_api_error("") == ""
    assert vendor_api_error(YOLO) == ""


def test_a_vendor_refusal_is_excluded_from_the_score_and_not_called_plumbing():
    score = score_run([TaskOutcome("t1", "build", ("A1",), "vendor_refused")])
    assert (score.n, score.excluded, score.score) == (0, 1, None)
    notice = unmeasured_notice([
        SimpleNamespace(task_id="t1", outcome="vendor_refused",
                        detail=f"vendor_refused: {REFUSAL}\nstderr tail:\n{YOLO}")])
    assert notice is not None
    assert "403 Access to model denied" in notice
    assert "plumbing" not in notice
    plumbing = unmeasured_notice([
        SimpleNamespace(task_id="t1", outcome="never_registered", detail="stderr tail: boom")])
    assert plumbing is not None and "plumbing" in plumbing and "never_registered" in plumbing


class _Server:
    def __init__(self):
        self.posted = None

    def open_bench_run(self, body):
        return {"id": "bnr_1", "project_id": "scratch", "api_key": "k",
                "seats": [{"task_id": "t1", "enrolment_code": "C-t1", "item_id": "I-t1",
                           "kind": "build"}]}

    def post_bench_result(self, body):
        self.posted = body
        return {"id": "bnb_1", **body}


def test_bench_run_posts_vendor_refused_and_prints_the_vendors_error(git_repo, tmp_path, capsys):
    """The bench caller. Sabotage: map every LaunchFailed to never_registered and this
    posts plumbing, and the stderr line says the run measured nothing."""
    from gbfleet.bench.run import build_plan, run_plan
    from gbfleet.bench.suite import Task

    sha = __import__("subprocess").run(
        ["git", "-C", str(git_repo), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True).stdout.strip()
    task = Task(id="t1", kind="build", base_sha=sha, title="t", description="d",
                acceptance=(), touchpoints=(), capabilities=("A1",), size_band="S")
    plan = build_plan([task], adapter="qwen-code", model="qwen3.8-max",
                      suite_id="template", suite_version="1")
    message = (
        "adapter 'qwen-code': child exited 0 before registering.\n"
        f"vendor_refused: {REFUSAL}\n"
        f"stderr tail:\n{YOLO}\n"
    )

    def start(*_a, **_k):
        raise VendorRefused(message, adapter="qwen-code", said=REFUSAL)

    server = _Server()
    posted = run_plan(
        plan, repo=git_repo, client=server, open_scratch=lambda run: None,
        start=start, cut=lambda _t: SimpleNamespace(path=tmp_path / "absent", branch=""),
        limits=SimpleNamespace(child_wall_clock=1.0), reap=lambda _t: None,
    )
    # The posted record names the outcome and carries no detail (GRPH-2277). The
    # error text lives on the Result that `gbfleet bench run` prints.
    detail = posted["results"][0].detail
    assert server.posted["outcomes"][0]["outcome"] == "vendor_refused"
    assert posted["results"][0].outcome == "vendor_refused"
    assert "403 Access to model denied" in detail
    assert "yolo" not in detail.partition("stderr tail:")[0].lower()
    code = finish_bench(posted["results"], adapter="qwen-code:qwen3.8-max")
    captured = capsys.readouterr()
    assert code == 1
    assert "t1: vendor_refused" in captured.out
    assert "403 Access to model denied" in captured.err
    assert "plumbing" not in captured.err
    assert "every task came back as plumbing" not in captured.err
