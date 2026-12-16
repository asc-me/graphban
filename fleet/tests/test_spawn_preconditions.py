"""A tier that cannot spawn does not report PASS (GRPH-805).

Reported from super-arc: the cheap tier resolved to `gbagent:qwen3.6:…`, was marked verified,
and doctor printed `[PASS]`. Spawning exited 78 — no model endpoint. **The one check that
looked green was the broken one**, which is worse than no check at all, because it is what an
operator consults instead of trying it.

The mechanism is a distinction that was right in one place and swallowed in another.
`known_models` returns `None` for "cannot be asked", and its docstring correctly argues that
refusing every model because we could not look would break a working setup. But "there is no
endpoint to ask" is not "we could not ask" — it is a configuration the adapter can read, and
one it will certainly refuse on. `installed_checker` treated the two the same and passed.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import matrix as matrix_mod
from gbfleet.adapters import ADAPTERS

BIN = Path("/usr/bin/does-not-matter")


@pytest.fixture()
def no_endpoint(monkeypatch):
    monkeypatch.delenv("GBAGENT_BASE_URL", raising=False)


@pytest.fixture()
def endpoint(monkeypatch):
    monkeypatch.setenv("GBAGENT_BASE_URL", "http://localhost:11434")


# ---- the precondition itself -----------------------------------------------------------------

def test_gbagent_says_a_spawn_would_fail_when_there_is_no_endpoint(no_endpoint):
    said = ADAPTERS["gbagent"].spawn_blocked(BIN)

    assert said, "reported nothing for a configuration that exits 78"
    assert "GBAGENT_BASE_URL" in said, "did not name the variable to set"
    assert "78" in said, "did not name the exit code an operator will actually see"


def test_it_says_nothing_when_an_endpoint_is_configured(endpoint):
    assert ADAPTERS["gbagent"].spawn_blocked(BIN) == ""


def test_it_asks_no_network(no_endpoint, monkeypatch):
    """Configuration only. A precondition that needed the network could not tell "unset" from
    "down" — which is the whole distinction it exists to make."""
    import socket

    monkeypatch.setattr(socket, "socket",
                        lambda *a, **k: pytest.fail("spawn_blocked opened a socket"))

    assert ADAPTERS["gbagent"].spawn_blocked(BIN)


@pytest.mark.parametrize("name", sorted(ADAPTERS))
def test_every_adapter_answers_the_question(name, endpoint):
    """The default is "nothing says a spawn will fail", and every adapter must be able to say
    so without raising — a precondition check that itself explodes is not a check."""
    assert isinstance(ADAPTERS[name].spawn_blocked(BIN), str)


# ---- and what the matrix does with it ----------------------------------------------------------

class _Resolved:
    def __init__(self, adapter):
        self.adapter, self.binary = adapter, BIN


def _checked(monkeypatch, harness="gbagent"):
    """`installed_checker` with adapter resolution stubbed, so the assertion is about the
    precondition and not about which binaries this machine happens to have."""
    monkeypatch.setattr(matrix_mod.adapters_mod, "resolve",
                        lambda h, binary=None: _Resolved(ADAPTERS[h]))
    row = next(r for r in matrix_mod.load().rows if r.harness == harness)
    return matrix_mod.installed_checker()(row)


def test_the_matrix_marks_the_row_unusable_when_a_spawn_would_fail(no_endpoint, monkeypatch):
    """THE REGRESSION. This returned (True, "") and doctor printed PASS."""
    ok, why = _checked(monkeypatch)

    assert ok is False
    assert "GBAGENT_BASE_URL" in why


def test_the_row_is_usable_again_once_the_endpoint_is_set(endpoint, monkeypatch):
    """The control. A check that failed the row unconditionally would satisfy the test above
    while telling an operator their working setup is broken."""
    ok, why = _checked(monkeypatch)

    assert ok is True, why


def test_the_precondition_is_asked_before_the_model_listing(no_endpoint, monkeypatch):
    """Order matters: `known_models` returning None is exactly what used to swallow this, so
    asking it first would let the same collapse happen again."""
    asked = []
    monkeypatch.setattr(matrix_mod.adapters_mod, "resolve",
                        lambda h, binary=None: _Resolved(ADAPTERS[h]))
    monkeypatch.setattr(type(ADAPTERS["gbagent"]), "known_models",
                        lambda self, b: asked.append("models") or None)

    _checked(monkeypatch)

    assert asked == [], "asked what models are served by an adapter that cannot spawn"


# ---- GRPH-2551: binary present, endpoint missing is not "not installed" ------------------------

def _doctor_line(monkeypatch, probe_answer: str) -> str:
    """The doctor's row line for a verified gbagent row, adapter resolution stubbed and the
    local-endpoint probe answering `probe_answer` — no socket opened by the test."""
    monkeypatch.setattr(matrix_mod.adapters_mod, "resolve",
                        lambda h, binary=None: _Resolved(ADAPTERS[h]))
    monkeypatch.setattr(matrix_mod, "probe_local_endpoint", lambda *a, **k: probe_answer)
    mat = matrix_mod.load()
    import dataclasses

    row = next(r for r in mat.rows if r.harness == "gbagent")
    row = dataclasses.replace(row, status="verified", evidence=row.evidence or mat.rows[0].evidence)
    one = matrix_mod.Matrix(rows=(row,), path=Path("<test>"))
    lines = matrix_mod.doctor_lines(one, matrix_mod.installed_checker(), None, None)
    return next(d for n, s, d in lines if n == f"matrix {row.key}")


def test_a_present_binary_with_no_endpoint_is_not_called_not_installed(no_endpoint, monkeypatch):
    detail = _doctor_line(monkeypatch, "")

    assert "not installed here" not in detail
    assert "installed: no" not in detail
    assert f"binary present at {BIN}" in detail and "endpoint missing" in detail
    assert "GBAGENT_BASE_URL" in detail and "78" in detail
    # The probe found nothing, so no endpoint is invented.
    assert "11434" not in detail and "listening" not in detail


def test_a_listener_on_the_ollama_default_is_named_as_a_hint(no_endpoint, monkeypatch):
    import os

    detail = _doctor_line(monkeypatch, "127.0.0.1:11434")

    assert "127.0.0.1:11434" in detail
    assert "not installed here" not in detail
    # A hint, not a setting: the variable stays unset and a spawn is still refused.
    assert "GBAGENT_BASE_URL" not in os.environ
    assert "78" in ADAPTERS["gbagent"].spawn_blocked(BIN)


def test_the_row_is_still_refused_for_resolve(no_endpoint, monkeypatch):
    """Naming the binary does not make the row spawnable (GRPH-805 still holds)."""
    monkeypatch.setattr(matrix_mod, "probe_local_endpoint", lambda *a, **k: "127.0.0.1:11434")
    ok, why = _checked(monkeypatch)

    assert ok is False and isinstance(why, matrix_mod.BinaryPresent)


def test_the_probe_names_a_real_listener_and_nothing_otherwise(monkeypatch):
    import socket

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    from gbagent import llm

    try:
        monkeypatch.setattr(llm, "LOCAL_ENDPOINT", ("127.0.0.1", port))
        # Through the matrix's name, so this also proves the delegation reaches the door.
        assert matrix_mod.probe_local_endpoint() == f"127.0.0.1:{port}"
    finally:
        server.close()
    assert matrix_mod.probe_local_endpoint() == "", "a closed port was reported as listening"


def test_the_matrix_opens_no_socket_itself():
    """THE BOUNCE. The probe first lived in `matrix.py`, a third network door that the
    `test_client.py` guard missed because it only knew the HTTP libraries by name."""
    source = Path(matrix_mod.__file__).read_text(encoding="utf-8")
    assert "import socket" not in source and "create_connection" not in source


def test_the_gbagent_adapter_still_opens_no_socket():
    source = (Path(matrix_mod.__file__).parent / "adapters" / "gbagent.py").read_text(encoding="utf-8")
    assert "socket" not in source.replace("open a socket", "")
