"""GRPH-2613: a `[unified]` grok is compared on its public version, not its build number.

ms-s1-ubt's grok came from the unified channel and printed
`grok 2.0.21 (87734434fd21, public 1.0.112) [unified]`. The adapter compared 2.0.21 and
refused, though 1.0.112 — the CLI surface the `--trust` seat depends on — is inside the
1.x range, and the unified channel has no 1.x artifact to pin back to.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import doctor
from gbfleet.adapters import ADAPTERS, VersionUnsupported, resolve
from conftest import make_stub_binary  # noqa: E402

UNIFIED = "grok 2.0.21 (87734434fd21, public 1.0.112) [unified]"
UNIFIED_PUBLIC_2 = "grok 3.1.4 (87734434fd21, public 2.0.0) [unified]"
PLAIN_2 = "grok 2.0.21 (87734434fd21) [stable]"


def test_a_unified_banner_compares_its_public_version():
    grok = ADAPTERS["grok"]
    assert grok.compared_version(UNIFIED) == (1, 0, 112)
    assert grok.support.permits(grok.compared_version(UNIFIED))


def test_a_unified_grok_with_a_1_x_public_version_resolves(tmp_path: Path):
    fake = make_stub_binary(tmp_path / "grok", prints=UNIFIED)
    found = resolve("grok", binary=fake)
    assert found.adapter.name == "grok"
    assert "public 1.0.112 compared" in found.compared
    assert "build 2.0.21 not compared" in found.compared


def test_doctor_passes_it_and_names_public_as_the_compared_version(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    make_stub_binary(bin_dir / "grok", prints=UNIFIED)
    monkeypatch.setenv("PATH", str(bin_dir))
    report = doctor.Report()
    doctor.check_adapter(report, "grok")
    [line] = [f for f in report.findings if f.name == "adapter grok"]
    assert line.status == doctor.PASS, line.detail
    assert "public 1.0.112 compared" in line.detail


def test_a_unified_banner_with_a_2_x_public_version_is_refused_naming_it(tmp_path: Path):
    fake = make_stub_binary(tmp_path / "grok", prints=UNIFIED_PUBLIC_2)
    with pytest.raises(VersionUnsupported) as exc:
        resolve("grok", binary=fake)
    message = str(exc.value)
    assert "public 2.0.0 (compared)" in message
    assert "build 3.1.4 (not compared" in message
    assert exc.value.parsed == (2, 0, 0)


def test_a_plain_2_x_banner_is_still_refused_on_its_build_number(tmp_path: Path):
    fake = make_stub_binary(tmp_path / "grok", prints=PLAIN_2)
    with pytest.raises(VersionUnsupported) as exc:
        resolve("grok", binary=fake)
    message = str(exc.value)
    assert "version 2.0.21 (compared)" in message
    assert exc.value.parsed == (2, 0, 21)
    assert ADAPTERS["grok"].compared_note(PLAIN_2) == ""
