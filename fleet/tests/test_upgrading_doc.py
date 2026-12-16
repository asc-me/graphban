"""GRPH-2520 — the fleet upgrade and rollback commands in docs/upgrading.md actually work.

**Accept:** a test runs the documented fleet upgrade and rollback commands against a scratch
uv tool directory and asserts the installed version after each.

The commands are READ FROM THE DOC, not retyped here: a doc that drifts from what works is the
defect this guards against, and a copy in the test would drift with it (GRPH-984 was exactly
that — `uv tool upgrade` documented as the way forward while it is a no-op on a pinned
install).

What gets installed is a stand-in `graphban-fleet` wheel built in the test: the real package's
name and console script, two versions, no dependencies, served from a PEP 503 index on disk
(`UV_DEFAULT_INDEX=file://…`). That keeps the test offline and deterministic, and it is uv's
resolution of the documented specs — `@latest`, `==<version>`, the pin a rollback leaves —
that is under test, not the contents of the wheel.

An INDEX, not `--no-index --find-links`: measured on uv 0.10.9, `install …@latest` against
find-links alone answers "Audited 1 package" and leaves the older version installed, so a
find-links harness would report the documented upgrade as broken when it is not.

The stand-in cannot say whether a `gbfleet …` or `gban …` line in the doc is a command that
exists — the first attempt documented `gban --version`, which the cli has never had, as the
check after every cli procedure. So every such line in a ```bash block is also parsed against
the REAL parsers (`gbfleet.cli.build_parser`, and `gban.cli._parser` read from the checkout:
the cli is stdlib-only, the same way `test_gban_pack_reload.py` reads it).

GRPH-2521 — the same doc says what does NOT go back. Rollback is the clients' only; the box is
fixed forward or restored from the pre-upgrade backup, never downgraded in place. Two things
there can drift from the code and are read from the doc the same way: the refusal `gbfleet`
prints for a box older than the one it was released with (quoted so an operator can find the
page from the message), and the absence of any downgrade command.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from gbfleet import server_compat
from gbfleet.cli import build_parser as _gbfleet_parser

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "cli" / "src"))
from gban.cli import _parser as _gban_parser  # noqa: E402  (stdlib-only, read from the checkout)

DOC = REPO / "docs" / "upgrading.md"

OLD = "0.0.1"
NEW = "0.0.2"

# Only the test that runs `uv` needs it; the ones that read the doc run everywhere.
needs_uv = pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not on PATH")


# --- reading the doc --------------------------------------------------------------------


def _section(text: str, heading: str) -> str:
    """The body under `heading` (any level), up to the next heading of the same or higher level."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(#+) (.*)$", line)
        if m and m.group(2).strip() == heading:
            level = len(m.group(1))
            out = []
            for rest in lines[i + 1:]:
                n = re.match(r"^(#+) ", rest)
                if n and len(n.group(1)) <= level:
                    break
                out.append(rest)
            return "\n".join(out)
    raise AssertionError(f"docs/upgrading.md has no heading {heading!r}")


def _commands(section: str) -> list[str]:
    """Every line of every ```bash block in `section`, in order."""
    out: list[str] = []
    for block in re.findall(r"```bash\n(.*?)```", section, flags=re.S):
        out.extend(line.strip() for line in block.splitlines() if line.strip())
    return out


def _fleet() -> str:
    return _section(DOC.read_text(encoding="utf-8"), "Fleet (graphban-fleet)")


def _installs(heading: str) -> list[str]:
    cmds = [c for c in _commands(_section(_fleet(), heading)) if c.startswith("uv tool")]
    assert cmds, f"no `uv tool` command under {heading!r} in docs/upgrading.md"
    return cmds


def _parses(line: str) -> str:
    """'' when `line` is a command its real parser accepts, else what the parser said.

    `<version>` is the doc's one placeholder and stands for a release number. An `action=
    "version"` flag prints and exits 0, which is a command that exists; argparse exits 2 on
    anything it does not know."""
    argv = shlex.split(line.replace("<version>", "0.0.0"))
    parser = {"gbfleet": _gbfleet_parser, "gban": _gban_parser}[argv[0]]()
    err = io.StringIO()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            parser.parse_args(argv[1:])
    except SystemExit as exc:
        if exc.code not in (0, None):
            return err.getvalue().strip() or f"exit {exc.code}"
    return ""


# --- a stand-in graphban-fleet ----------------------------------------------------------


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}"


def _wheel(dest: Path, version: str) -> Path:
    """A minimal, valid `graphban-fleet` wheel whose `gbfleet --version` prints `version`."""
    dist = f"graphban_fleet-{version}.dist-info"
    files = {
        "gbfleet_standin/__init__.py": (
            "import sys\n"
            "def main():\n"
            f"    print('gbfleet {version}')\n"
            "    return 0\n"
        ).encode(),
        f"{dist}/METADATA": (
            "Metadata-Version: 2.1\n"
            "Name: graphban-fleet\n"
            f"Version: {version}\n"
        ).encode(),
        f"{dist}/WHEEL": (
            "Wheel-Version: 1.0\n"
            "Generator: test_upgrading_doc\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ).encode(),
        f"{dist}/entry_points.txt": b"[console_scripts]\ngbfleet = gbfleet_standin:main\n",
    }
    record = [_record_line(n, d) for n, d in files.items()] + [f"{dist}/RECORD,,"]
    files[f"{dist}/RECORD"] = ("\n".join(record) + "\n").encode()
    path = dest / f"graphban_fleet-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


@pytest.fixture
def scratch(tmp_path: Path):
    """An environment in which `uv tool` touches only tmp_path: its tools, its bin directory,
    its cache, and an index with nothing in it but the two stand-in releases."""
    project = tmp_path / "simple" / "graphban-fleet"
    project.mkdir(parents=True)
    names = [_wheel(project, v).name for v in (OLD, NEW)]
    links = "".join(f'<a href="{n}">{n}</a>\n' for n in names)
    (project / "index.html").write_text(f"<html><body>\n{links}</body></html>\n")
    env = dict(os.environ)
    for key in [k for k in env if k.startswith("UV_")]:
        del env[key]
    env.update({
        "UV_TOOL_DIR": str(tmp_path / "tools"),
        "UV_TOOL_BIN_DIR": str(tmp_path / "bin"),
        "UV_CACHE_DIR": str(tmp_path / "cache"),
        "UV_DEFAULT_INDEX": (tmp_path / "simple").as_uri(),
        "UV_NO_CONFIG": "1",
        "UV_PYTHON": sys.executable,
        "UV_PYTHON_DOWNLOADS": "never",
    })
    return env


def _run(argv: list[str], env: dict) -> subprocess.CompletedProcess:
    proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, f"{argv} exited {proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
    return proc


def _doc_command(line: str, env: dict, *, version: str = "") -> None:
    if "<version>" in line:
        assert version, f"{line!r} needs a version and none was given"
        line = line.replace("<version>", version)
    argv = shlex.split(line)
    argv[0] = shutil.which(argv[0]) or argv[0]
    _run(argv, env)


def _installed_version(env: dict) -> str:
    """What `gbfleet --version` says, run from the scratch tool bin directory."""
    exe = shutil.which("gbfleet", path=env["UV_TOOL_BIN_DIR"])
    assert exe, f"no gbfleet in {env['UV_TOOL_BIN_DIR']}"
    out = _run([exe, "--version"], env).stdout.strip()
    m = re.fullmatch(r"gbfleet (\S+)", out)
    assert m, out
    return m.group(1)


# --- the tests --------------------------------------------------------------------------


def test_the_doc_names_the_commands_this_test_runs():
    """The upgrade is `install …@latest` and the rollback pins with `==<version>` — not
    `uv tool upgrade`, which is the no-op on a pinned install (GRPH-984)."""
    assert _installs("Upgrade") == ["uv tool install graphban-fleet@latest"]
    assert _installs("Roll back to a pinned version") == [
        'uv tool install "graphban-fleet==<version>"']
    assert not any(c.startswith("uv tool upgrade") for c in _commands(_fleet()))


def test_every_gbfleet_and_gban_line_in_the_doc_is_a_command_that_exists():
    """Whole doc, not only the fleet section: the defect this was written for sat in the cli
    section, where the stand-in wheel never looks."""
    lines = [c for c in _commands(DOC.read_text(encoding="utf-8"))
             if c.split()[0] in ("gbfleet", "gban")]
    assert "gbfleet --version" in lines, "the doc lost the fleet version check"
    refused = {line: said for line in lines if (said := _parses(line))}
    assert not refused, f"docs/upgrading.md documents commands the parsers refuse: {refused}"


def test_the_guard_refuses_a_flag_that_does_not_exist():
    """The guard can fail, on both parsers. Made-up names rather than `gban --version` (the
    line that was documented without existing), so the day the cli grows that flag this
    test does not turn a legitimate change red."""
    assert _parses("gbfleet --version") == ""
    assert _parses("gbfleet service status") == ""
    assert "no-such-verb" in _parses("gbfleet no-such-verb")
    assert "no-such-verb" in _parses("gban no-such-verb")
    assert _parses("gban --no-such-flag")


@needs_uv
def test_documented_upgrade_then_rollback_then_upgrade(scratch):
    """Install the older release, then run the doc's commands in the order an operator would
    and read the installed version after each."""
    _run([shutil.which("uv"), "tool", "install", f"graphban-fleet=={OLD}"], scratch)
    assert _installed_version(scratch) == OLD

    for cmd in _installs("Upgrade"):
        _doc_command(cmd, scratch)
    assert _installed_version(scratch) == NEW

    for cmd in _installs("Roll back to a pinned version"):
        _doc_command(cmd, scratch, version=OLD)
    assert _installed_version(scratch) == OLD

    # The doc's claim about the pin a rollback leaves: `uv tool upgrade` does not move it…
    _run([shutil.which("uv"), "tool", "upgrade", "graphban-fleet"], scratch)
    assert _installed_version(scratch) == OLD

    # …and the documented upgrade does.
    for cmd in _installs("Upgrade"):
        _doc_command(cmd, scratch)
    assert _installed_version(scratch) == NEW

    # The cli's documented check, `uv tool list`, names a tool as `<package> v<version>`.
    listed = _run([shutil.which("uv"), "tool", "list"], scratch).stdout.splitlines()
    assert f"graphban-fleet v{NEW}" in listed, listed


# --- GRPH-2521: what does not go back ---------------------------------------------------


def _flat(text: str) -> str:
    return " ".join(text.split())


def _quoted_refusal() -> str:
    """The one ```text block under the fleet section's box-compatibility heading."""
    blocks = re.findall(r"```text\n(.*?)```",
                        _section(_fleet(), "Which box a fleet release runs against"), flags=re.S)
    assert len(blocks) == 1, f"expected one quoted refusal, found {len(blocks)}"
    return _flat(blocks[0])


def test_the_refusal_the_doc_quotes_is_the_one_gbfleet_prints():
    """The versions are the doc's own example; the sentence around them is the code's. A
    reworded refusal in `server_compat` with the old one left here sends an operator who
    searches the doc for what they were just told to a page that does not contain it."""
    quoted = _quoted_refusal()
    m = re.match(r"this box runs (\S+), older than (\S+),", quoted)
    assert m, quoted
    verdict = server_compat.judge(m.group(1), required=m.group(2))
    assert verdict.refused, "the doc's example is not a box gbfleet refuses"
    assert quoted == _flat(verdict.detail)


def test_the_doc_promises_rollback_for_the_clients_and_never_for_the_box():
    """GRPH-2521's acceptance, read from the section an operator of a bad CalVer lands in:
    fixed forward or restored from the pre-upgrade backup, never downgraded in place — and
    no command block anywhere in the doc that downgrades anything."""
    text = DOC.read_text(encoding="utf-8")
    box = _flat(_section(text, "The box"))
    assert "never downgraded in place" in box
    assert "Fix forward." in box
    assert "Restore the pre-upgrade backup." in box
    # The backup the restore needs is one the upgrade steps tell you to take first.
    upgrade = _section(_section(text, "The box"), "Upgrade")
    assert "Take a backup" in upgrade
    assert any(c.startswith("docker compose exec -T db pg_dump ")
               for c in _commands(_section(text, "Back up before Install")))
    assert "Rollback is promised for the two clients only." in _flat(
        _section(text, "What goes back, and what does not"))
    assert not [c for c in _commands(text) if "downgrade" in c]
