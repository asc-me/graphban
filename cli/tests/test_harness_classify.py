"""GRPH-2058 (P106 Failure modes): each harness's errors are classified against fixtures
captured from that CLI's real output. "Not signed in" is only what a sign-in fixture
proves; a usage limit is gbfleet's detection; anything else is a timeout or a harness
error — never guessed to be a usage limit or a sign-in problem."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gban import config, harness

FIXTURES = Path(__file__).parent / "fixtures" / "harness"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr(harness.shutil, "which", lambda b: f"/bin/{b}")
    return tmp_path


def replay(fx: dict):
    return lambda argv, stdin, cwd, timeout, env=None: (fx["code"], fx["stdout"], fx["stderr"])


def call(model: str, run, timeout=None) -> tuple[int, dict]:
    return harness.handle_completion(
        {"model": model, "messages": [{"role": "user", "content": "Grade this."}]},
        timeout=timeout, run=run)


@pytest.mark.parametrize("model", ["claude", "grok"])
def test_captured_sign_in_output_is_not_signed_in(home, model):
    status, got = call(model, replay(fixture(f"{model}_not_signed_in")))
    assert status == 401 and got["error"]["type"] == harness.NOT_SIGNED_IN
    assert "choices" not in got


def test_captured_usage_limit_is_a_usage_limit(home):
    pytest.importorskip("gbfleet.adapters")
    status, got = call("claude", replay(fixture("claude_usage_limit")))
    assert status == 429 and got["error"]["type"] == harness.USAGE_LIMIT
    assert "resets 12:20pm" in got["error"]["message"]


def test_sign_in_fixture_is_not_recognised_across_harnesses(home):
    # Grok's sign-in text is not Claude's: each harness matches only its own captures.
    fx = fixture("grok_not_signed_in")
    status, got = call("claude", replay({**fx, "stderr": ""}))
    assert got["error"]["type"] == harness.HARNESS_ERROR


UNRECOGNISED = [
    # A generic 401 the fixtures do not match.
    (1, json.dumps({"type": "result", "is_error": True,
                    "result": "API Error: 401 {\"error\":{\"type\":\"authentication_error\"}}"}), ""),
    (1, "", "Error: 401 Unauthorized\n"),
    (1, "", "Error: 403 Forbidden: authentication required\n"),
    # A network error.
    (1, "", "Error: getaddrinfo ENOTFOUND api.anthropic.com\n"),
    # Output with no text answer.
    (0, json.dumps({"type": "result", "is_error": False, "result": None}), ""),
    (0, json.dumps({"type": "result", "is_error": False, "result": [{"type": "tool_use"}]}), ""),
    (0, "", ""),
    # An error that merely mentions logging in, not at the start of an error field.
    (1, "", "warning: could not refresh; Not logged in · Please run /login later\n"),
    # An exit-0 error shape.
    (0, json.dumps({"type": "error", "message": "internal error"}), ""),
]


@pytest.mark.parametrize("model", ["claude", "grok"])
@pytest.mark.parametrize("code,out,err", UNRECOGNISED)
def test_unrecognised_output_is_a_harness_error(home, model, code, out, err):
    status, got = call(model, lambda *a, **k: (code, out, err))
    assert status == 502 and got["error"]["type"] == harness.HARNESS_ERROR
    assert got["error"]["type"] not in (harness.USAGE_LIMIT, harness.NOT_SIGNED_IN)


@pytest.mark.parametrize("model", ["claude", "grok"])
def test_a_hang_is_a_timeout_not_signed_out(home, model):
    def hang(argv, stdin, cwd, timeout, env=None):
        raise subprocess.TimeoutExpired(argv[0], timeout)
    status, got = call(model, hang, timeout=3)
    assert status == 504 and got["error"]["type"] == harness.TIMEOUT


def test_an_answer_that_mentions_login_is_still_an_answer(home):
    out = json.dumps({"type": "result", "is_error": False,
                      "result": "Not logged in · Please run /login"})
    status, got = call("claude", lambda *a: (0, out, ""))
    assert status == 200
    assert got["choices"][0]["message"]["content"] == "Not logged in · Please run /login"


def test_grok_with_no_auth_file_is_not_signed_in_not_a_crash(home, monkeypatch, tmp_path):
    # GRPH-2092: the isolated run points GROK_AUTH_PATH at a file that may not exist; grok
    # then prints its signed-out output, which still classifies as not_signed_in.
    monkeypatch.setenv("GROK_AUTH_PATH", str(tmp_path / "missing" / "auth.json"))
    seen = {}

    def run(argv, stdin, cwd, timeout, env=None):
        seen["env"] = env
        fx = fixture("grok_not_signed_in")
        return fx["code"], fx["stdout"], fx["stderr"]
    status, got = call("grok", run)
    assert seen["env"]["GROK_AUTH_PATH"] == str(tmp_path / "missing" / "auth.json")
    assert status == 401 and got["error"]["type"] == harness.NOT_SIGNED_IN
