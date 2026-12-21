"""GRPH-2549: grok 2.x's two-version banner, and a `cursor-agent` that prints it.

On ms-s1-ubt `grok --version` printed `grok 2.0.21 (87734434fd21, public 1.0.112) [unified]`
and the binary named `cursor-agent` printed the same banner. The refusal for grok must quote
both versions and the one the adapter was verified on; the refusal for cursor-agent must say
whose banner it was, not that cursor-agent's version is unsupported.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet.adapters import ADAPTERS, VersionUnsupported, parse_version, resolve
from conftest import make_stub_binary  # noqa: E402

BANNER = "grok 2.0.21 (87734434fd21, public 1.0.112) [unified]"


def test_grok_2_0_21_is_refused_and_the_line_quotes_both_versions(tmp_path: Path):
    """Without the `[unified]` tag the build number is compared (GRPH-2613 changed only that)."""
    fake = make_stub_binary(tmp_path / "grok", prints=BANNER.replace(" [unified]", ""))
    with pytest.raises(VersionUnsupported) as exc:
        resolve("grok", binary=fake)
    message = str(exc.value)
    assert "2.0.21" in message
    assert "public 1.0.112" in message
    assert "verified against 1.0.25" in message
    assert "2.0.21 (compared)" in message and "1.0.112 (not compared)" in message, (
        "the line says which token it compared"
    )
    assert exc.value.parsed == (2, 0, 21)


def test_the_grok_ceiling_is_unchanged():
    """Widening it is a re-measure of the --trust seat, not a parse tweak."""
    support = ADAPTERS["grok"].support
    assert support.maximum == (2, 0)
    assert not support.permits(parse_version(BANNER))


def test_a_1_x_grok_still_resolves(tmp_path: Path):
    fake = make_stub_binary(tmp_path / "grok", prints="grok 1.0.25 (f7e67d6988e2) [stable]")
    assert resolve("grok", binary=fake).adapter.name == "grok"


def test_cursor_agent_printing_grok_banner_says_so(tmp_path: Path):
    fake = make_stub_binary(tmp_path / "cursor-agent", prints=BANNER)
    with pytest.raises(VersionUnsupported) as exc:
        resolve("cursor-agent", binary=fake)
    message = str(exc.value)
    assert "printed Grok's banner" in message
    assert BANNER in message
    assert "unsupported" not in message.lower()
    assert "supports" not in message, "it must not read as cursor-agent's range refusing"


def test_an_old_real_cursor_agent_still_gets_the_range_line(tmp_path: Path):
    """The control: only a grok banner changes the cursor line."""
    fake = make_stub_binary(tmp_path / "cursor-agent", prints="2025.01.02-abc1234")
    with pytest.raises(VersionUnsupported) as exc:
        resolve("cursor-agent", binary=fake)
    message = str(exc.value)
    assert "Grok" not in message
    assert "supports 2026.1 and below 2027.1" in message


def test_a_claude_banner_parses_as_its_first_dotted_run():
    """`parse_version` is shared; a later token must not become claude's version."""
    assert parse_version("2.1.233 (Claude Code) public 9.9.9") == (2, 1, 233)
    assert parse_version("2.1.233 (Claude Code, node 22.11.0)") == (2, 1, 233)
