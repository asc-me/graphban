"""GRPH-3381: --on stuck/wait-decision refuses every adapter the watcher cannot start, once."""
from __future__ import annotations

import pytest

from gbfleet import cli, watcher

@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("GBFLEET_API_KEY", "k")


BASE = ["until", "--server", "http://x", "--project", "p"]


def _run(capsys, *extra):
    try:
        code = cli.main([*BASE, *extra])
    except SystemExit as exc:
        code = exc.code
    return code, capsys.readouterr().err


@pytest.mark.parametrize("event", ["stuck", "wait-decision"])
def test_unsupported_adapter_and_tier_named_together_without_codex_advice(capsys, event):
    code, err = _run(capsys, "--on", event, "--adapter", "codex", "--model", "gpt-6.2-sol",
                     "--tier", "frontier=grok:grok-4.7")
    assert code == 2
    assert "'codex'" in err and "frontier" in err and "grok" in err
    assert "claude" in err
    assert "--adapter codex:" not in err


def test_supported_adapter_with_model_still_gets_todays_advice(capsys):
    code, err = _run(capsys, "--on", "stuck", "--adapter", "claude", "--model", "m")
    assert code == 2
    assert "--adapter claude:m" in err


def test_supported_adapter_in_advice_form_gets_past_both_checks(capsys):
    _, err = _run(capsys, "--on", "stuck", "--adapter", "claude:m")
    assert "not --model" not in err and "no default command" not in err


def test_helper_ok_for_claude():
    assert watcher.unsupported_prompt_adapters("claude:x", ["frontier=claude:y"]) == []


def test_unavailable_tier_model_still_names_every_unsupported_vendor(capsys):
    code, err = _run(capsys, "--on", "stuck", "--adapter", "codex", "--model", "m",
                     "--tier", "cheap=codex:no-such-model",
                     "--tier", "frontier=grok:grok-4.7")
    assert code == 2
    assert "'codex'" in err and "cheap" in err and "frontier" in err and "grok" in err
    assert "claude" in err
    assert "--adapter codex:" not in err


def test_unreadable_catalog_still_names_unsupported_vendors(monkeypatch):
    from gbfleet.matrix import MatrixError

    def boom(*_a, **_k):
        raise MatrixError("catalog unreadable")

    monkeypatch.setattr("gbfleet.matrix.check_cells", boom)
    named = watcher.unsupported_prompt_adapters(
        "codex", ["cheap=codex:no-such-model", "frontier=grok:grok-4.7"])
    assert named == ["adapter 'codex'", "tier 'cheap' ('codex')", "tier 'frontier' ('grok')"]


@pytest.mark.parametrize("event", ["stuck", "wait-decision"])
def test_template_with_unsupported_adapter_does_not_recommend_vendor_model(capsys, event):
    code, err = _run(capsys, "--on", event, "--adapter", "codex", "--model", "m",
                     "--", "echo", "{prompt}")
    assert code == 2
    assert "--adapter codex:" not in err
    assert "--model" in err


def test_template_without_model_still_gets_past_the_adapter_check(capsys):
    _, err = _run(capsys, "--on", "stuck", "--adapter", "codex",
                  "--", "echo", "{prompt}")
    assert "no default command" not in err
    assert "--adapter codex:" not in err
    assert "not --model" not in err
