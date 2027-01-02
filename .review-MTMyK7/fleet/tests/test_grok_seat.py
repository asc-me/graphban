"""GRPH-575: the seat a grok child actually reads.

**What these tests can and cannot prove.** That grok reads `.grok/config.toml`, in
TOML, only for a *trusted* folder, is an external fact about a third-party binary. No
unit test establishes it; it was measured, and the measurement is recorded in
`adapters/grok.py`'s docstring and on GRPH-575:

    $ grok mcp add --transport http --scope project graphban <url> --header "X-API-Key: ..."
    File modified: C:\\Users\\Alex\\gbshape\\.grok\\config.toml
    $ cat .grok/config.toml
    [mcp_servers.graphban]
    url = "..."
    enabled = true

    [mcp_servers.graphban.headers]
    X-API-Key = "..."

    # in an UNTRUSTED folder:
    $ grok mcp doctor
    .grok/config.toml  0 servers
    ✗ folder untrusted (repo-local (project-scoped) server not started for an untrusted folder)

    # after `grok --trust ...`:
    ✓ server started (1.0s)
    ✗ handshake failed ... HTTP 401 {"detail":"invalid api key"}   # our server, fake key

What these tests DO hold down is everything between that fact and the child: that the
adapter still names that path, still writes that language, still passes `--trust`, and
that the parentage guard did not become JSON-only when TOML arrived. The version this
was measured against is pinned in `Grok.support`.

The tests below `--- the loop closed against a real binary ---` close the loop where a
grok is actually installed, and skip where one is not — so they never turn absence into a
pass. GRPH-840 re-measured them against 1.0.25 and widened what they cover: grok now
merges the operator's `~/.claude.json` and `~/.cursor/mcp.json` into every child, which
`GROK_HOME` does not relocate, so the clean room these tests used to assume is gone. See
`_probe`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dataclasses import replace  # noqa: E402

from gbfleet import seat as seat_mod  # noqa: E402
from gbfleet.adapters import ADAPTERS  # noqa: E402
from gbfleet.seat import Seat, UnrenderableSeat, WouldDeclareParentage  # noqa: E402
from gbfleet.spawn import Reason, spawn, stop  # noqa: E402
from gbfleet.worktree import SEAT_FILES, is_seat_file  # noqa: E402
from gbfleet.hostos import is_owner_only  # noqa: E402

SEAT = Seat(code="enrol-1", server_url="https://cloud.graphban.dev", api_key="gb_sk_test")


# --- the file grok reads -----------------------------------------------------------

def test_the_grok_seat_is_config_toml_and_not_mcp_json(tmp_path: Path):
    """The original defect, stated as an assertion.

    `.grok/mcp.json` appears nowhere in grok's Config Sources. Writing it produced a
    child with no tools and no error — the seat was discarded in silence.
    """
    path = ADAPTERS["grok"].seat_path(tmp_path)
    assert path == tmp_path / ".grok" / "config.toml", (
        f"grok's seat goes to {path}; grok only reads ./.grok/config.toml for project "
        "scope, and a file it does not read is a child with no tools and no error"
    )


def test_the_grok_seat_is_written_as_toml_not_json(tmp_path: Path):
    """Right filename, wrong language, same silence. `.toml` holding JSON is still a
    file grok cannot parse."""
    assert ADAPTERS["grok"].seat_format == seat_mod.TOML

    path = seat_mod.write(tmp_path / "config.toml", SEAT.mcp_config(), seat_mod.TOML)
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))

    assert "mcp_servers" in parsed, (
        f"rendered {sorted(parsed)}; grok's table is `mcp_servers` (snake_case), and "
        "`mcpServers` parses fine as TOML while loading nothing"
    )
    server = parsed["mcp_servers"]["graphban"]
    assert server["url"] == "https://cloud.graphban.dev/api/mcp"
    assert server["enabled"] is True
    assert server["headers"]["X-API-Key"] == "gb_sk_test"


def test_the_grok_seat_is_in_seat_files_so_salvage_excludes_it(tmp_path: Path):
    """Moving the seat file moves the credential. If SEAT_FILES kept pointing at the
    old name, salvage would commit the new one."""
    assert is_seat_file(ADAPTERS["grok"].seat_path(tmp_path), tmp_path), (
        "salvage does not know about grok's seat path, so a WIP commit would carry a "
        "live credential"
    )


def test_the_old_grok_seat_name_is_still_excluded():
    """A worktree left behind by a pre-GRPH-575 gbfleet still has `.grok/mcp.json` with
    a live key in it. Salvage running from this version must still exclude it."""
    assert ".grok/mcp.json" in SEAT_FILES


def test_grok_launches_with_trust(tmp_path: Path, git_repo: Path):
    """The second half of the defect, and the half with no file to point at.

    Without `--trust` the config is correct, present, and never loaded: an untrusted
    folder starts no project-scoped server and reports nothing to the child.
    """
    from gbfleet.worktree import create

    tree = create(git_repo, tmp_path / "w", "wave", "1")
    launch = ADAPTERS["grok"].launch(SEAT, tree, tmp_path / "prompt.txt", Path("grok"))

    assert "--trust" in launch.argv, (
        "grok launched without --trust: the worktree is untrusted, the project-scoped "
        "MCP server is never started, and the child runs to completion with no tools "
        f"and no complaint. argv={launch.argv}"
    )
    assert launch.seat_path == tree.path / ".grok" / "config.toml", (
        f"launch.seat_path is {launch.seat_path}; spawn writes THAT path, not "
        "adapter.seat_path(). Changing only launch() to .grok/mcp.json left the "
        "method tests green (GRPH-575 bounce)"
    )


def test_spawn_writes_the_grok_seat_as_toml_mcp_servers(
    tmp_path: Path, git_repo: Path, scripts: dict, log_dir: Path
):
    """THE CALL (GRPH-575 bounce). Tests called seat.write(..., TOML) directly.
    Dropping launch.seat_format in spawn.write stayed green and wrote JSON into
    .toml — a file grok cannot parse.
    """
    from gbfleet.worktree import create

    tree = create(git_repo, tmp_path / "w-spawn", "wave", "1")
    launch = ADAPTERS["grok"].launch(SEAT, tree, tmp_path / "prompt.txt", Path("grok"))
    launch = replace(
        launch,
        argv=[str(scripts["python"]), str(scripts["sleeper"])],
    )

    child = spawn(launch, tree.path, tree.branch, log_dir, base=tree.base)
    try:
        text = launch.seat_path.read_text(encoding="utf-8")
        parsed = tomllib.loads(text)
        assert "mcp_servers" in parsed, (
            f"spawn wrote {sorted(parsed)}; grok's table is mcp_servers, and "
            "JSON-into-.toml is a seat the child never loads"
        )
        assert parsed["mcp_servers"]["graphban"]["headers"]["X-API-Key"] == SEAT.api_key
    finally:
        stop(child, Reason.SHUTDOWN, grace=2)


# --- the format must not be silently defaulted -------------------------------------

@pytest.mark.parametrize("name", sorted(ADAPTERS))
def test_every_adapter_launch_passes_its_own_seat_format(
    name: str, tmp_path: Path, git_repo: Path, monkeypatch
):
    """Declaring `seat_format` on the class and forgetting to pass it in `launch()`
    would write JSON to a TOML path and produce exactly the bug this ticket fixes —
    with the class looking correct."""
    from gbfleet.worktree import create

    # OpenCode refuses a launch when its binary cannot say which servers the operator has,
    # and a CI runner has no such binary.
    monkeypatch.setattr("gbfleet.adapters.opencode.operator_servers", lambda binary: set())
    tree = create(git_repo, tmp_path / f"w-{name}", "wave", "1")
    adapter = ADAPTERS[name]
    launch = adapter.launch(SEAT, tree, tmp_path / "prompt.txt", Path(adapter.binary))

    assert launch.seat_format == adapter.seat_format, (
        f"{name} declares seat_format={adapter.seat_format!r} but its launch() carries "
        f"{launch.seat_format!r}, so the file is written in the wrong language"
    )


@pytest.mark.parametrize("name", sorted(ADAPTERS))
def test_every_adapter_seat_format_has_a_renderer(name: str):
    assert ADAPTERS[name].seat_format in seat_mod._RENDERERS


def test_an_unknown_format_refuses_rather_than_writing_something(tmp_path: Path):
    """`yaml` used to be the unknown token here. It is a real format now (dsh's Cordis
    overlay), so an invented name has to stay invented."""
    target = tmp_path / "seat"
    with pytest.raises(UnrenderableSeat):
        seat_mod.write(target, SEAT.mcp_config(), "ini")
    assert not target.exists(), "refused the format but left a file behind anyway"


# --- the parentage guard is a property of the config, not of JSON ------------------

@pytest.mark.parametrize("fmt", sorted(seat_mod._RENDERERS))
def test_parentage_is_refused_in_every_format(fmt: str, tmp_path: Path):
    """D-b's guard predates TOML. A guard that only covered the format it was written
    for would be no guard at all the day a second one arrived."""
    config = SEAT.mcp_config()
    config["mcpServers"]["graphban"]["headers"]["parent_agent_id"] = "planner-1"

    target = tmp_path / f"seat.{fmt}"
    with pytest.raises(WouldDeclareParentage):
        seat_mod.write(target, config, fmt)
    assert not target.exists(), "refused the config but wrote the file first"


# --- the renderer refuses what it cannot say ---------------------------------------

def test_a_field_grok_cannot_express_raises_instead_of_vanishing(tmp_path: Path):
    """Dropping an unknown key would hand the child a seat missing exactly the thing
    that was just added to `mcp_config`, and nothing would report it."""
    config = SEAT.mcp_config()
    config["mcpServers"]["graphban"]["oauth"] = {"client_id": "x"}
    with pytest.raises(UnrenderableSeat, match="oauth"):
        seat_mod.write(tmp_path / "config.toml", config, seat_mod.TOML)


def test_a_stdio_server_is_refused_rather_than_turned_into_an_http_one(tmp_path: Path):
    """grok reads the transport off `url`, so there is no way to say `stdio` here.
    Rendering it anyway would quietly change what the child connects to."""
    config = SEAT.mcp_config()
    config["mcpServers"]["graphban"]["type"] = "stdio"
    with pytest.raises(UnrenderableSeat, match="stdio"):
        seat_mod.write(tmp_path / "config.toml", config, seat_mod.TOML)


def test_a_stdio_server_renders_as_command_args_env(tmp_path: Path):
    """GRPH-1751: `.gbfleet/servers` grants `browser`, a stdio server, and refusing it
    killed every grok child before it started. grok spells stdio as command/args/env."""
    config = SEAT.mcp_config()
    config["mcpServers"]["browser"] = {
        "type": "stdio", "command": "npx", "args": ["-y", "@playwright/mcp@0.0.79", 'a"b'],
        "env": {"DEBUG": "1", "ODD KEY": "x\\y"},
    }
    path = seat_mod.write(tmp_path / "config.toml", config, seat_mod.TOML)
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))

    browser = parsed["mcp_servers"]["browser"]
    assert browser == {"command": "npx", "args": ["-y", "@playwright/mcp@0.0.79", 'a"b'],
                       "env": {"DEBUG": "1", "ODD KEY": "x\\y"}, "enabled": True}
    graphban = parsed["mcp_servers"]["graphban"]
    assert graphban["url"].endswith("/api/mcp") and "X-API-Key" in graphban["headers"]
    assert "command" not in graphban


def test_a_stdio_server_without_a_type_is_still_stdio(tmp_path: Path):
    config = SEAT.mcp_config()
    config["mcpServers"]["browser"] = {"command": "npx"}
    path = seat_mod.write(tmp_path / "config.toml", config, seat_mod.TOML)
    assert tomllib.loads(path.read_text(encoding="utf-8"))["mcp_servers"]["browser"] == {
        "command": "npx", "enabled": True}


@pytest.mark.parametrize("spec", [
    {"type": "stdio", "url": "http://x"},
    {"type": "http", "command": "npx", "url": "http://x"},
    {"type": "stdio", "command": "npx", "headers": {"a": "b"}},
    {"type": "sse", "url": "http://x"},
])
def test_a_server_whose_fields_disagree_with_its_transport_is_refused(spec, tmp_path: Path):
    config = SEAT.mcp_config()
    config["mcpServers"]["odd"] = spec
    with pytest.raises(UnrenderableSeat, match="odd"):
        seat_mod.write(tmp_path / "config.toml", config, seat_mod.TOML)


def test_a_credential_with_a_quote_in_it_still_parses(tmp_path: Path):
    """The key and url come from the server. An unescaped `"` or backslash emits a file
    grok fails to parse, which from the child's side is indistinguishable from having
    no seat at all."""
    nasty = Seat(
        code="c",
        server_url='https://example.test/a"b\\c',
        api_key='gb_sk_"quote\\back\nnewline\ttab',
    )
    path = seat_mod.write(tmp_path / "config.toml", nasty.mcp_config(), seat_mod.TOML)
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))

    server = parsed["mcp_servers"]["graphban"]
    assert server["headers"]["X-API-Key"] == 'gb_sk_"quote\\back\nnewline\ttab'
    assert server["url"] == 'https://example.test/a"b\\c/api/mcp'


def test_a_header_name_that_is_not_a_bare_key_is_quoted(tmp_path: Path):
    config = SEAT.mcp_config()
    config["mcpServers"]["graphban"]["headers"] = {"X Weird.Header": "v"}
    path = seat_mod.write(tmp_path / "config.toml", config, seat_mod.TOML)
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["graphban"]["headers"]["X Weird.Header"] == "v"


def test_the_seat_file_is_still_0600_in_toml(tmp_path: Path):
    path = seat_mod.write(tmp_path / "config.toml", SEAT.mcp_config(), seat_mod.TOML)
    assert is_owner_only(path)


# --- the loop closed against a real binary, where there is one ---------------------

def _probe(
    tmp_path: Path,
    *,
    trusted: bool,
    user_scope_url: str = "",
    committed_url: str = "",
    committed_file: str = ".cursor/mcp.json",
    committed_name: str = "graphban",
    seat: bool = True,
    subject: str = "graphban",
) -> str:
    """Write the seat exactly as the adapter would and ask grok's own doctor about it.

    Runs under an isolated `GROK_HOME`, which relocates grok's own directory and nothing
    else. **That is no longer full isolation** (GRPH-840). 1.0.25 also merges the
    operator's `~/.claude.json` and `~/.cursor/mcp.json` into every session, `GROK_HOME`
    does not move either, and the documented off-switches (`[compat.claude] mcps = false`,
    `GROK_CLAUDE_MCPS_ENABLED=false`) were measured on 1.0.25 and are not honoured. Only
    `HOME` moves those files, and only on POSIX — which is exactly the non-portable
    isolation `GROK_HOME` was adopted to replace (GRPH-588).

    So isolation alone cannot carry these assertions any more, and two things do instead:
    `_graphban_block` keeps an unrelated server's success from reading as this one's, and
    a test whose subject could lose a *name* collision to the operator's config gives its
    subject a name the operator cannot plausibly hold (`committed_name`). An earlier
    version relied on `GROK_HOME` for both and turned into a red suite on any machine
    whose owner had configured a `graphban` server in Claude Code — which is every
    machine this fleet runs on.

    Trust is pre-seeded into the isolated store rather than granted with `--trust`,
    because `--trust` only records during a real session and a real session is a model
    call. The adapter's use of `--trust` is asserted separately, in argv.

    The doctor is asked about `subject` by name, and the probe fails if grok started
    anything else (GRPH-2474). A bare `grok mcp doctor` starts every server in the merged
    config, the operator's included, and that is what hung this probe until its timeout:
    2 of 96 bare runs, eight loops at once. Both were sampled, on grok 1.0.106, darwin.
    The main thread sat in `read()` on a pipe, beside a child that had exited and not
    been reaped, and `lsof` showed the write end of that pipe open in a sibling stdio
    server grok had just spawned (the operator's `npx @playwright/mcp`). grok spawns its
    stdio servers together and each spawn waits on a pipe for its own child's `exec`.
    The sibling holding that pipe after its own `exec` is what a fork landing between
    the pipe's creation and its close-on-exec flag leaves behind. That is inferred from
    the descriptors, since the binary is stripped. The sibling then lives until grok
    closes its stdin, which grok was no longer going to do. It takes two stdio servers
    to happen, and every probe here names an HTTP one, so a named doctor spawns no
    process at all.
    """
    # `GROK_HOME` IS the `.grok` directory, so its contents sit directly inside it.
    home = tmp_path / "grok-home"
    project = tmp_path / "project"
    home.mkdir(parents=True)
    project.mkdir()

    adapter = ADAPTERS["grok"]
    if seat:
        probe = Seat(code="c", server_url="https://seat.invalid", api_key="gb_sk_NOT_REAL")
        seat_mod.write(adapter.seat_path(project), probe.mcp_config(), adapter.seat_format)

    if user_scope_url:
        (home / "config.toml").write_text(
            f'[mcp_servers.graphban]\nurl = "{user_scope_url}"\nenabled = true\n',
            encoding="utf-8",
        )
    if committed_url:
        # grok reads `.mcp.json` and `.cursor/mcp.json` from the project directory as
        # well as its own (measured on 1.0.25 — `grok mcp doctor` starts servers from
        # both, while its "Config sources" block credits both to `.mcp.json`). A worktree
        # is cut from the repo, so anything the repo commits lands in every child.
        target = project / committed_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {"mcpServers": {committed_name: {"type": "http", "url": committed_url}}}
            ),
            encoding="utf-8",
        )
    if trusted:
        (home / "trusted_folders.toml").write_text(
            f"[folders.'{project}']\ntrusted = true\ndecided_at = 1787935094\n",
            encoding="utf-8",
        )

    doctor = subprocess.run(
        # `subject`, never a bare doctor: see the docstring. Naming the server changes
        # none of what is asserted. The *Config sources* block is still printed in
        # full, and the merge and the trust gate still decide which `subject` wins.
        ["grok", "mcp", "doctor", subject],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=180,
        # `GROK_HOME`, which is grok's own documented way to relocate its config
        # directory. Overriding `HOME` worked on POSIX by luck and not at all on
        # Windows, where the config directory is resolved through the Win32 known-folder
        # API and no environment variable reaches it — so the probe read the OPERATOR's
        # real grok config, which is the contamination this isolation exists to prevent.
        # Verified: with GROK_HOME set, doctor reports `~/.grok/config.toml not found`.
        env={**os.environ, "GROK_HOME": str(home)},
    )
    out = doctor.stdout + doctor.stderr
    reported = _stanza_names(out)
    # Said here, with the exit code and everything grok printed. A caller that finds no
    # stanza can only report an empty string, which is how this failure was first seen
    # (`assert 'seat.invalid' in ''`) and why nobody could say what grok had done.
    assert subject in reported, (
        f"grok's doctor exited {doctor.returncode} without reporting on `{subject}` at "
        f"all. Everything it printed:\n{out}"
    )
    strangers = [name for name in reported if name != subject]
    assert not strangers, (
        f"the probe asked grok about `{subject}` and grok also started {strangers}. Every "
        "extra server is somebody else's process inside this test, and two stdio ones "
        f"started together are how this probe came to hang (GRPH-2474).\n{out}"
    )
    return out


def _stanza_names(out: str) -> list[str]:
    """The name of every server grok's doctor reported on, in order.

    A stanza header is `<name> (<transport>: <target>)` at the outer indent. The lines
    under *Config sources* and under each stanza are indented further, and grok's log
    lines on stderr begin with a timestamp, so neither is counted.
    """
    names = []
    for line in out.splitlines():
        if line.startswith((" " * 4, "\t")):
            continue
        header = re.match(r"\s*(\S+) \(\w+: ", line)
        if header:
            names.append(header.group(1))
    return names


def _graphban_block(out: str, name: str = "graphban") -> str:
    """Just the `<name> (...)` stanza. Asserting against the whole output is how an
    unrelated server's success gets read as this one's.

    Indentation is the only thing this keys on. The first version also required each
    line to begin with one of grok's status glyphs, which works until the output is
    decoded through a Windows console codepage and the glyphs arrive mangled — at which
    point the stanza ended at its own header and the test reported that grok had not
    started a server it plainly had (GRPH-588). The words being asserted are ASCII; the
    decoration is not, so nothing depends on it.
    """
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith(f"{name} ("):
            block = [line]
            for following in lines[i + 1:]:
                if following.strip() and not following.startswith((" " * 4, "\t")):
                    break  # a new, unindented stanza: this one is over
                block.append(following)
            return "\n".join(block)
    return ""


def _source_line(out: str, source: str) -> str:
    """The *Config sources* line for one source, or "".

    Keyed to the line, never to the whole output. `"~/.grok/config.toml" in out and "not
    found" in out` reads like an assertion about that file and is satisfied by any other
    source reporting `not found` — which `.mcp.json` does on every clean run. Sabotaging
    the probe's `GROK_HOME` away left it green (GRPH-840); this is what caught it.
    """
    for line in out.splitlines():
        bare = line.strip()
        if bare.startswith(source):
            return bare
    return ""


@pytest.mark.skipif(shutil.which("grok") is None, reason="no grok binary on this machine")
def test_a_real_grok_binary_starts_the_server_from_the_seat_we_write(tmp_path: Path):
    """The one test here that touches the external fact.

    The key is deliberately invalid and the host deliberately unresolvable: the claim is
    that grok READ and STARTED our file, never that the credential works. Nothing real
    is contacted.
    """
    block = _graphban_block(_probe(tmp_path, trusted=True))
    assert block, "grok's doctor never mentioned our server at all"
    assert "server started" in block, (
        "grok did not start the server from the seat this adapter writes — a child "
        f"would run with no tools and no error.\n{block}"
    )


@pytest.mark.skipif(shutil.which("grok") is None, reason="no grok binary on this machine")
def test_the_same_seat_in_an_untrusted_folder_does_not_start(tmp_path: Path):
    """The negative control, and the reason to believe the test above.

    Without it, `test_...starts_the_server...` is a green light with no demonstrated
    ability to go red — which is the failure mode this whole ticket is about. This is
    also the original defect stated directly: correct file, correct language, and the
    server silently not started.
    """
    block = _graphban_block(_probe(tmp_path, trusted=False))
    assert block, "grok's doctor never mentioned our server at all"
    assert "folder untrusted" in block, (
        "an untrusted folder was expected to refuse the repo-local server. If grok "
        f"stopped gating on trust, --trust is now dead weight and this must be revisited.\n{block}"
    )
    assert "server started" not in block


@pytest.mark.skipif(shutil.which("grok") is None, reason="no grok binary on this machine")
def test_a_childs_seat_beats_an_operators_user_level_server_of_the_same_name(tmp_path: Path):
    """Security-relevant, and not obvious enough to assume.

    An operator who has configured `graphban` in their own `~/.grok/config.toml` is the
    normal case — they are the one running the supervisor. If user scope won a name
    collision, every child would connect with the OPERATOR's credential and take the
    operator's role, and seat-based roles would mean nothing while looking like they
    worked.

    Measured: project scope wins.
    """
    block = _graphban_block(
        _probe(tmp_path, trusted=True, user_scope_url="https://operator-scope.invalid/api/mcp")
    )
    assert "seat.invalid" in block, (
        "the child resolved `graphban` to something other than its own seat. If user "
        "scope now wins, a child inherits the operator's credential and role.\n" + block
    )
    assert "operator-scope.invalid" not in block
    assert "server started" in block, (
        "the seat won the name and then never started. grok quotes the URL it resolved "
        f"in the stanza header whether or not it got that far.\n{block}"
    )


@pytest.mark.skipif(shutil.which("grok") is None, reason="no grok binary on this machine")
@pytest.mark.parametrize("committed_file", [".cursor/mcp.json", ".mcp.json"])
def test_the_seat_beats_an_mcp_file_committed_to_the_repository(
    tmp_path: Path, committed_file: str
):
    """The other way a child could be handed the wrong server, and the likelier one.

    grok reads `.cursor/mcp.json` and `.mcp.json` from the project directory as well as
    its own `.grok/config.toml`. A worktree is cut from the repo, so a repository that
    commits either — entirely reasonable, and this repo commits `.cursor/agents/` today
    — puts that file in front of every child. If a committed `graphban` entry won, the
    fleet's seats would be overridden by a checked-in file and every child would share
    one credential.

    Measured on 1.0.5 and again on 1.0.25: the seat wins, from both filenames. Both are
    exercised because they are separate sources in grok's merge order (Cursor above
    `.mcp.json`) and only one of them used to be tested — a repo committing the untested
    one would have found out in production.
    """
    block = _graphban_block(
        _probe(
            tmp_path,
            trusted=True,
            committed_file=committed_file,
            committed_url="https://committed-file.invalid/api/mcp",
        )
    )
    assert "seat.invalid" in block, (
        f"a committed {committed_file} overrode the child's seat — every child would "
        "share whatever credential is checked into the repository.\n" + block
    )
    assert "committed-file.invalid" not in block
    assert "server started" in block, (
        "the seat won the name and then never started, which is the same silence as "
        f"losing it.\n{block}"
    )


@pytest.mark.skipif(shutil.which("grok") is None, reason="no grok binary on this machine")
@pytest.mark.parametrize("committed_file", [".cursor/mcp.json", ".mcp.json"])
def test_a_committed_mcp_file_really_is_loaded_when_nothing_outranks_it(
    tmp_path: Path, committed_file: str
):
    """The control for the test above, and the reason to believe it.

    `test_the_seat_beats_an_mcp_file_committed_to_the_repository` would pass just as
    green if grok ignored the committed file entirely — "the seat won" and "the rival
    was never in the race" produce identical output. This shows the rival is real: with
    no seat present, the committed file is what the child gets.

    Which is also the operational warning. A repo that commits an MCP file gives every
    grok child those servers, on top of its seat. Nothing in gbfleet controls that.

    The rival is named `gbfleet-probe-rival`, not `graphban` (GRPH-840). Under `graphban`
    this test failed on 1.0.25 — not because the file had stopped loading, but because
    the operator's own `~/.claude.json` defines a `graphban` and outranks a project JSON
    file, so the entry was dropped on a name collision and the failure read as "grok no
    longer loads committed files at all". It still loads them. A control has to be able
    to lose the race it is timing, and this one could lose it to the operator's config.
    """
    block = _graphban_block(
        _probe(
            tmp_path,
            trusted=True,
            seat=False,
            committed_file=committed_file,
            committed_name="gbfleet-probe-rival",
            committed_url="https://committed-file.invalid/api/mcp",
            subject="gbfleet-probe-rival",
        ),
        name="gbfleet-probe-rival",
    )
    assert "committed-file.invalid" in block, (
        f"grok did not load a committed {committed_file} at all, so the precedence test "
        "above is proving nothing. Either grok changed, or the probe stopped writing "
        f"the file.\n{block}"
    )
    assert "server started" in block, (
        "grok listed the committed file's server and did not start it, so the rival is "
        "still not in the race and the control still proves nothing. Being named in the "
        f"stanza header is not the same as reaching the child.\n{block}"
    )


# --- what else is in the child, which GROK_HOME does not bound (GRPH-840) ----------

def _operator_claude_graphban() -> str:
    """The URL of a `graphban` server in the operator's real `~/.claude.json`, or "".

    Read-only, and read for the same reason grok reads it: on 1.0.25 it is one of the
    child's config sources and there is no supported way to switch it off.
    """
    try:
        data = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return ""
    entry = servers.get("graphban")
    return entry.get("url", "") if isinstance(entry, dict) else ""


@pytest.mark.skipif(shutil.which("grok") is None, reason="no grok binary on this machine")
def test_grok_home_no_longer_bounds_the_servers_a_child_gets(tmp_path: Path):
    """The isolation this probe is built on is now partial, and saying so is the point.

    GRPH-588 adopted `GROK_HOME` as the isolation mechanism because overriding `HOME`
    worked on POSIX by luck and not at all on Windows. On 1.0.25 `GROK_HOME` still moves
    grok's own directory — `~/.grok/config.toml` reports `not found` under it, asserted
    below — but grok now also merges the operator's `~/.claude.json` and
    `~/.cursor/mcp.json`, which it does not move, and the documented off-switches
    (`[compat.claude] mcps = false`, `GROK_CLAUDE_MCPS_ENABLED=false`) were measured and
    are not honoured.

    So a grok child's tool list is not bounded by anything gbfleet sets. That is not a
    seat problem — `test_the_childs_seat_beats_the_operators_claude_code_config` covers
    the part that would be — but it is why a child can report tools nobody configured
    for it, and why a probe here must not assume a clean room. If a later grok makes
    `GROK_HOME` total again this test goes red, which is the right way to find out.
    """
    out = _probe(tmp_path, trusted=True)

    own = _source_line(out, "~/.grok/config.toml")
    assert own.endswith("not found"), (
        "GROK_HOME stopped relocating grok's own config directory, so this probe is "
        f"reading — and `grok mcp add` would be writing — the operator's real one.\n{out}"
    )
    assert _source_line(out, "~/.claude.json"), (
        "grok's doctor no longer names ~/.claude.json as a config source. If the compat "
        "sources were dropped, GROK_HOME is total isolation again and the caveats in "
        f"_probe, adapters/grok.py and docs/fleet-adapters.md should shrink back.\n{out}"
    )


@pytest.mark.skipif(shutil.which("grok") is None, reason="no grok binary on this machine")
@pytest.mark.skipif(
    not _operator_claude_graphban(),
    reason="operator has no graphban server in ~/.claude.json to collide with",
)
def test_the_childs_seat_beats_the_operators_claude_code_config(tmp_path: Path):
    """The same security property as the `~/.grok/config.toml` test, against the source
    1.0.25 added — and the one that actually bites, because the operator running this
    fleet is a Claude Code user with a `graphban` server configured by definition.

    If `~/.claude.json` won this collision, every grok child would connect with the
    OPERATOR's credential and take the operator's role while the seat sat unread on
    disk. Measured: the seat wins (grok's merge order puts `config.toml` above Claude).

    Skipped, with a reason, where there is nothing to collide with — an operator without
    a `graphban` in `~/.claude.json` proves nothing here, and a pass would be a lie.
    """
    operator_url = _operator_claude_graphban()
    block = _graphban_block(_probe(tmp_path, trusted=True))

    assert "seat.invalid" in block, (
        "the child resolved `graphban` to something other than its own seat. If "
        "~/.claude.json now wins, every grok child connects with the operator's "
        f"credential and takes the operator's role.\n{block}"
    )
    assert "server started" in block, (
        "the seat won the name but the server never started, which from the child's "
        "side is the same silence as losing it. The stanza header quotes the URL grok "
        f"resolved whether or not it got that far, so resolving is not enough.\n{block}"
    )
    assert operator_url not in block, (
        f"the operator's own graphban ({operator_url}) reached the child.\n{block}"
    )
