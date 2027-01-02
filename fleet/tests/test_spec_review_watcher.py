"""`gbfleet until --on spec-review`: starting the spec reviewer (GRPH-3468, P165 "The reviewer").

Sabotage: make `cycle_spec_reviews` skip its `record.exists()` check and
`test_a_spec_already_being_reviewed_starts_no_second_reviewer` fails; drop the back-off test in
the same function and `test_a_review_that_ended_without_a_result_waits_out_its_back_off` fails.
Replace the `elif event == SPEC_REVIEW` branch in `watcher.watch()` with `pass` and
`test_watch_starts_one_reviewer_for_one_waiting_spec` fails. Drop `post_seat_launch` from the
command's `start` and `test_the_spec_review_command_starts_its_child_through_the_real_watch`
fails. Skip retiring the seat in `Minter.spec_review_credentials` and
`test_the_seat_of_a_refused_spec_review_key_is_retired` fails. Drop the bound-reply check in
`mint_spec_review_key` and `test_mint_spec_review_key_drops_a_key_not_bound_to_the_seat` fails.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from gbfleet import client as client_mod
from gbfleet import watcher
from gbfleet.client import ArbiterKeyUnsupported, ObservationRefused

WATCHER_KEY = "gbk_watcher_SECRET_0123456789"
REVIEWER_KEY = "gbk_spec_review_only_9876"


@pytest.fixture(autouse=True)
def _start_tokens(monkeypatch):
    if watcher._start_token(os.getpid()) is None:
        monkeypatch.setattr(watcher, "_start_token",
                            lambda pid: f"fake-{pid}" if watcher._alive(pid) else None)


class View:
    def __init__(self, rows):
        self.rows = rows

    def waiting(self):
        return self.rows


def _row(slug="auth-flow", version="v1.0"):
    return {"slug": slug, "spec_version": version}


def _cycle(view, tmp_path, started, **kw):
    return watcher.cycle_spec_reviews(
        view, directory=tmp_path, log=lambda _m: None,
        start=lambda slug, version: started.append((slug, version)), **kw)


def test_one_waiting_review_starts_one_reviewer(tmp_path):
    started: list = []
    got = _cycle(View([_row()]), tmp_path, started)
    assert got == ["auth-flow"] and started == [("auth-flow", "v1.0")]


def test_a_spec_already_being_reviewed_starts_no_second_reviewer(tmp_path):
    started: list = []
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        record = tmp_path / f"auth-flow{watcher.SPEC_REVIEW_FILE}"
        record.write_text(json.dumps({
            "pid": proc.pid, "token": watcher._start_token(proc.pid),
            "started": __import__("time").time(), "spec_version": "v1.0"}))
        assert _cycle(View([_row()]), tmp_path, started) == []
        assert started == [] and record.exists()
    finally:
        proc.kill()
        proc.wait()


def test_a_review_that_ended_without_a_result_waits_out_its_back_off(tmp_path):
    started: list = []
    clock = [1000.0]
    record = tmp_path / f"auth-flow{watcher.SPEC_REVIEW_FILE}"
    # A child that is gone (no live pid) while its spec still waits: it ended with no review.
    record.write_text(json.dumps({"pid": 2 ** 22 + 7, "token": "gone", "started": 900.0,
                                  "spec_version": "v1.0"}))
    assert _cycle(View([_row()]), tmp_path, started, now=lambda: clock[0]) == []
    assert started == [] and not record.exists()
    clock[0] += watcher.SPEC_REVIEW_BACKOFF - 1
    assert _cycle(View([_row()]), tmp_path, started, now=lambda: clock[0]) == []
    assert started == []
    clock[0] += 2
    assert _cycle(View([_row()]), tmp_path, started, now=lambda: clock[0]) == ["auth-flow"]
    assert started == [("auth-flow", "v1.0")]


def test_a_new_spec_version_is_not_held_by_an_old_back_off(tmp_path):
    started: list = []
    (tmp_path / f"auth-flow{watcher.SPEC_REVIEW_ENDED}").write_text(
        json.dumps({"ended": 1000.0, "spec_version": "v1.0"}))
    assert _cycle(View([_row(version="v2.0")]), tmp_path, started,
                  now=lambda: 1001.0) == ["auth-flow"]


def test_a_reviewed_spec_clears_its_back_off(tmp_path):
    ended = tmp_path / f"auth-flow{watcher.SPEC_REVIEW_ENDED}"
    ended.write_text(json.dumps({"ended": 1000.0, "spec_version": "v1.0"}))
    assert _cycle(View([]), tmp_path, []) == [] and not ended.exists()


def test_a_box_without_the_route_starts_nothing(tmp_path):
    started: list = []
    assert _cycle(View(None), tmp_path, started) == [] and started == []


def test_a_start_that_fails_is_tried_again_next_cycle(tmp_path):
    calls: list = []

    def start(slug, version):
        calls.append(slug)
        raise ObservationRefused("refused", status=500)

    for _ in range(2):
        assert watcher.cycle_spec_reviews(View([_row()]), directory=tmp_path,
                                          log=lambda _m: None, start=start) == []
    assert calls == ["auth-flow", "auth-flow"]


def test_the_default_child_is_limited_to_the_reviewers_tools():
    argv = watcher.spec_review_argv([], "auth-flow", "v1.0", ["claude"], seat_file="/s",
                                    mcp_config="/c.json")
    grant = argv[argv.index("--allowedTools") + 1]
    assert "mcp__graphban__record_spec_review" in grant and "claim_next" not in grant
    assert "Bash" in argv[argv.index("--disallowedTools") + 1]


def test_the_spawned_child_never_carries_the_watchers_key(tmp_path):
    with pytest.raises(OSError):
        watcher.spawn_spec_review(
            ["echo", "{prompt}", "WATCHERKEY"], tmp_path, "auth-flow", "v1.0", code="c",
            seat_id="s", key="reviewer-key", server="http://x", watcher_key="WATCHERKEY")


def test_watch_starts_one_reviewer_for_one_waiting_spec(tmp_path):
    """Drive `watcher.watch` (not `cycle_spec_reviews`): one waiting row starts exactly one
    child. Sabotage: replace the `elif event == SPEC_REVIEW` branch in `watch()` with `pass`
    and this starts nothing."""
    started: list = []
    procs: list = []
    rows = [_row()]

    class LiveView:
        def waiting(self):
            return list(rows)

    def start(slug, version):
        started.append((slug, version))
        proc = watcher.spawn_spec_review(
            [sys.executable, "-c", "import time; time.sleep(0.3)"],
            tmp_path, slug, version, code="SEAT-1", seat_id="s1",
            key=REVIEWER_KEY, server="http://gb.invalid", watcher_key=WATCHER_KEY)
        procs.append(proc)
        return proc

    def sleep(_seconds):
        for proc in procs:
            proc.wait(timeout=20)

    watcher.watch(LiveView(), directory=tmp_path, start=start, every=0,
                  event=watcher.SPEC_REVIEW, log=lambda _m: None, sleep=sleep)
    for proc in procs:
        proc.wait(timeout=20)
    assert started == [("auth-flow", "v1.0")]


class _Minting:
    """A client whose spec-review key mint is refused by rule; `retire` may fail too."""

    def __init__(self, retire=None):
        self.calls: list[tuple[str, dict]] = []
        self.retire = retire

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "register_agent":
            return {"agent_id": "GRPH-A1", "tools_off_limits": []}
        if tool == "retire_wave" and self.retire is not None:
            raise self.retire
        return {"enrolment_code": "SEAT-1", "seat_id": "s1"}

    def mint_spec_review_key(self, **kw):
        self.calls.append(("mint_spec_review_key", kw))
        raise ObservationRefused("/api/fleet/keys: HTTP 403: refused", status=403)


def test_the_seat_of_a_refused_spec_review_key_is_retired():
    """The seat minted for a spec reviewer whose key is then refused is revoked, on the wave
    it was minted on, and the refusal still reaches the cycle."""
    c = _Minting()
    with pytest.raises(ObservationRefused) as err:
        watcher.Minter(c, label="t").spec_review_credentials("auth-flow", project="core")
    assert err.value.status == 403
    assert [t for t, _ in c.calls] == ["register_agent", "mint_enrolment",
                                       "mint_spec_review_key", "retire_wave"]
    minted = c.calls[1][1]["wave"]
    assert minted == f"{watcher.wave_tag(watcher.SPEC_REVIEW)}auth-flow"
    assert c.calls[2][1] == {"seat": "s1", "slug": "auth-flow", "wave": minted,
                             "project_id": "core"}
    assert c.calls[3] == ("retire_wave", {"agent_id": "GRPH-A1", "wave": minted})


def test_mint_spec_review_key_drops_a_key_not_bound_to_the_seat(monkeypatch):
    gb = client_mod.Graphban(base_url="http://gb.invalid", api_key=WATCHER_KEY,
                             project_id="core")
    replies = iter([{"plaintext": "gbk_wave", "role": "worker", "roles": []},
                    {"plaintext": REVIEWER_KEY, "role": "worker", "roles": [],
                     "spec_review_seat": "seat-1", "spec_slug": "auth-flow"}])
    sent = []
    monkeypatch.setattr(gb, "_post", lambda path, payload, **kw: (sent.append(payload),
                                                                  next(replies))[1])
    with pytest.raises(ArbiterKeyUnsupported):
        gb.mint_spec_review_key(seat="seat-1", slug="auth-flow", wave="w")
    assert gb.mint_spec_review_key(seat="seat-1", slug="auth-flow", wave="w") == REVIEWER_KEY
    assert sent[0]["spec_review_seat"] == "seat-1" and sent[0]["spec_slug"] == "auth-flow"
    assert "also" not in sent[0]


def test_the_spec_review_command_starts_its_child_through_the_real_watch(tmp_path, monkeypatch):
    """Nothing is stubbed between `gbfleet until --on spec-review` and the child: the real
    `watch()` calls the command's own `start` (`spec_review_credentials` → `post_seat_launch`
    → `spawn_spec_review`). Sabotage: drop the SPEC_REVIEW branch in `watch()` or in
    `cli._watch` and this starts nothing; drop `post_seat_launch` and `launches` is []."""
    import functools
    import socket

    import httpx

    from gbfleet import cli
    from gbfleet import service as service_mod

    started: list[str] = []
    launches: list[dict] = []
    monkeypatch.setattr(socket, "gethostname", lambda: "spec-host")
    prompt = tmp_path / "prompt.txt"

    def tool(payload: dict, id_: int) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": id_, "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload}})

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/api/fleet/spend-limits":
            return httpx.Response(200, json={"deployment": None, "org": None})
        if path == "/api/fleet/watchers/paused":
            return httpx.Response(200, json={"paused": []})
        if path == "/api/fleet/seat-launches":
            launches.append(body)
            return httpx.Response(200, json={"seat_id": body.get("enrolment_code"),
                                             "launched": {}})
        if path == "/api/fleet/keys":
            started.append(body["spec_slug"])
            return httpx.Response(201, json={
                "plaintext": REVIEWER_KEY, "role": "worker", "roles": [],
                "spec_review_seat": body["spec_review_seat"],
                "spec_slug": body["spec_slug"]})
        if path == "/api/specs/reviews/waiting":
            return httpx.Response(200, json={"wanted": [
                {"slug": "auth-flow", "spec_version": "v1.0"}] if not started else []})
        if body.get("method") == "tools/call":
            if body["params"]["name"] == "register_agent":
                return tool({"agent_id": "GRPH-A1", "tools_off_limits": []}, body["id"])
            return tool({"enrolment_code": "SEAT-1", "seat_id": "s1"}, body["id"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})

    monkeypatch.setattr(cli, "Graphban", functools.partial(
        client_mod.Graphban, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda on: tmp_path / "state")
    monkeypatch.setenv(watcher.WATCHER_KEY_ENV, WATCHER_KEY)
    monkeypatch.setenv(service_mod.SERVICE_EVERY_ENV, "1")
    child = "import sys; open(sys.argv[1], 'w', encoding='utf-8').write(sys.argv[2])"

    rc = cli.main(["until", "--on", "spec-review", "--project", "core", "--adapter",
                   "claude:opus", "--server", "http://gb.invalid", "--repo", str(tmp_path),
                   "--", sys.executable, "-c", child, str(prompt), "{prompt}"])

    assert rc == 0 and started == ["auth-flow"]
    text = prompt.read_text(encoding="utf-8")
    assert "auth-flow" in text and "v1.0" in text
    assert launches == [{"enrolment_code": "SEAT-1", "host": "spec-host"}]


def test_the_spec_review_prompt_names_the_four_design_review_duties():
    """GRPH-3469: the reviewer child is told the attackers, the project's rules, the as-built
    check, and the after-edit read. GRPH-3797: the prompt no longer asks it to check the
    controls the project chose; that list lives only in the cloud console."""
    text = " ".join(watcher.SPEC_REVIEW_PROMPT.split())
    for phrase in (
        "no account",
        "another organization",
        "read-only member",
        "stolen key or session",
        "narrow key",
        "linked project",
        "leaves out",
        "harness and custom rules",
        "accepted as built",
        "each statement against the code",
        "sections_read",
        "finding still open",
    ):
        assert phrase in text, phrase
    assert "controls the project" not in text
