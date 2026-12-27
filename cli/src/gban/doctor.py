"""`gban doctor` — one answer to "is this set up correctly", across both halves (PRD-40 D7).

Two halves fail in each other's terms. `gbfleet doctor` already checks the local one — repo,
workspace, adapter binary, seats file — and nothing checked the other: whether the credential
is valid, whether the project exists, whether an agent is quarantined or being refused every
call it makes. Diagnosing a stuck worker on the deployed instance needed a database query.

**Neither half may silence the other.** A half that could not be checked prints UNKNOWN with
its reason, never a pass and never a fail — the same three states `gbfleet doctor` uses, for
the same reason: "we could not tell" must never render as "nothing is wrong".
"""
from __future__ import annotations

import html
import json
import os
import plistlib
import re
import shutil
import subprocess
from pathlib import Path

from gban import config, gitignore
from gban.client import Client, NoSession, Refused, Unreachable, authenticated
from gban import output
from gban.output import Detail, LayoutError, NotChecked, Output, Problem, Step, passes

PASS, FAIL, UNKNOWN = "PASS", "FAIL", "UNKNOWN"

#: Same classifier as `fleet/src/gbfleet/server_compat.py`. This package is stdlib
#: only and cannot import gbfleet, so the copy has to stay in step: a pre-release
#: is Beta, a final or post-release is Stable, and dev / local / unparseable is
#: unknown — not Stable.
CHANNEL_STABLE, CHANNEL_BETA, CHANNEL_UNKNOWN = "stable", "beta", "unknown"
_PEP440 = re.compile(
    r"^v?(?P<release>(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*))*)"
    r"(?P<pre>[-_.]?(?:alpha|beta|preview|rc|a|b|c)\d+)?"
    r"(?P<post>(?:[-_.]?post\d+)|(?:-\d+))?"
    r"(?P<dev>[-_.]?dev\d+)?"
    r"(?P<local>\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?$",
    re.IGNORECASE,
)


def version_channel(version: object) -> str:
    """Stable, Beta, or unknown. Unknown is not Stable."""
    if not isinstance(version, str):
        return CHANNEL_UNKNOWN
    match = _PEP440.match(version.strip())
    if match is None or match.group("dev") or match.group("local"):
        return CHANNEL_UNKNOWN
    if match.group("pre"):
        return CHANNEL_BETA
    return CHANNEL_STABLE


def install_command(channel: object, package: str) -> str:
    """The install command for the box's channel, or "" when the channel was not read.

    `@latest` with no flag is the Stable command. Naming it for an unknown channel
    would tell the operator the box is on Stable. Beta is
    `--prerelease if-necessary-or-explicit`, NOT `--prerelease allow` (GRPH-2672):
    `allow` applies to every dependency, so it resolved httpx 1.0.dev6 and gbfleet
    died at import. This strategy takes a pre-release of the named package when it
    has only pre-releases (or an exact pre-release is pinned) and otherwise prefers
    a final; dependencies resolve to finals either way. Same spelling as
    `fleet/src/gbfleet/server_compat.py`, which this copy has to stay in step with.
    """
    if channel == CHANNEL_STABLE:
        return f"uv tool install {package}@latest"
    if channel == CHANNEL_BETA:
        return f"uv tool install --prerelease if-necessary-or-explicit {package}@latest"
    return ""


def _installed_cli_version() -> str:
    """This gban's installed version, or "" when the distribution is not installed."""
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover
        return ""
    try:
        return version("graphban-cli")
    except PackageNotFoundError:
        return ""

#: Worst first. The exit code is the worst finding across BOTH halves, never whichever ran
#: last — a local pass after a ledger failure must not report success.
SEVERITY = {PASS: 0, UNKNOWN: 1, FAIL: 2}


def _line(side: str, status: str, name: str, detail: str = "", report: str = "") -> dict:
    """One finding. `detail` is this line's own reason; `report` is another tool's output,
    kept in its own field so it can never be mistaken for one."""
    return {"side": side, "status": status, "name": name, "detail": detail, "report": report}


def ledger(url: str, project: str) -> list[dict]:
    """The half nothing checked. Every line says `ledger`, because a line that does not say
    where it came from sends a reader to the wrong machine."""
    if not url:
        return [_line("ledger", UNKNOWN, "server",
                      f"no server configured; pass --server or run `gban login`")]
    try:
        client = authenticated(url)
    except NoSession as exc:
        return [_line("ledger", FAIL, "session", f"{exc} — run `gban login`")]
    except Unreachable as exc:
        # Three distinct lines for three distinct failures, because they send a reader to
        # three different places: the network, the credential, or the project.
        return [_line("ledger", UNKNOWN, "server", str(exc))]

    out = [_line("ledger", PASS, "server", url)]
    try:
        me = client.call("GET", "/api/auth/me")
        out.append(_line("ledger", PASS, "session", me.get("email") or me.get("id", "")))
    except Refused as exc:
        return out + [_line("ledger", FAIL, "session", exc.detail)]
    except Unreachable as exc:
        return out + [_line("ledger", UNKNOWN, "session", str(exc))]

    # GRPH-2625. `/health` is public; the session above is what proved the box
    # answers at all. A missing or other channel is UNKNOWN, not Stable, and it
    # does not name an install command.
    out.append(_release_channel_line(client))

    if not project:
        out.append(_line("ledger", UNKNOWN, "project",
                         "no project configured; pass --project or set one with `gban login`"))
        return out
    try:
        fleet = client.call("GET", f"/api/fleet?project_id={project}")
    except Refused as exc:
        out.append(_line("ledger", FAIL, "project",
                         f"{project}: {exc.detail}" + (f" — {exc.hint}" if exc.hint else "")))
        return out
    except Unreachable as exc:
        out.append(_line("ledger", UNKNOWN, "project", str(exc)))
        return out

    out.extend(_https_lines(client, url))
    agents = fleet.get("agents") or []
    live = [a for a in agents if a.get("state") != "offline"]
    out.append(_line("ledger", PASS, "project",
                     f"{project}: {len(live)} agent(s) online of {len(agents)}"))

    # The two states that are the whole reason a person runs this. Reported per agent, because
    # "one agent is quarantined" and "which one" are different amounts of help.
    for agent in agents:
        if agent.get("state") == "quarantined":
            out.append(_line("ledger", FAIL, f"agent {agent.get('id')}",
                             "quarantined — it kept calling tools it is not permitted"))
        refusal = agent.get("last_refusal") or {}
        if refusal.get("tool"):
            times = f" x{refusal['count']}" if refusal.get("count", 1) > 1 else ""
            out.append(_line("ledger", FAIL, f"agent {agent.get('id')}",
                             f"refused {refusal['tool']}{times} — {refusal.get('reason', '')}"))
    return out


def _release_channel_line(client) -> dict:
    """The box's channel from `GET /health`, and the install command for it."""
    try:
        health = client.call("GET", "/health")
    except Exception as exc:  # noqa: BLE001 — a doctor line, never a traceback
        return _line("ledger", UNKNOWN, "release channel",
                     f"could not read the box's channel ({type(exc).__name__})")
    raw = health.get("release_channel") if isinstance(health, dict) else None
    if raw not in (CHANNEL_STABLE, CHANNEL_BETA):
        return _line("ledger", UNKNOWN, "release channel",
                     "this box did not say which channel it is on")
    fleet_cmd = install_command(raw, "graphban-fleet")
    cli_cmd = install_command(raw, "graphban-cli")
    own = version_channel(_installed_cli_version())
    if own in (CHANNEL_STABLE, CHANNEL_BETA) and own != raw:
        detail = (f"this gban is on {own} and this box is on {raw}. "
                  "Channel alignment is advice; this command still runs. "
                  f"gbfleet: `{fleet_cmd}`. gban: `{cli_cmd}`")
    else:
        detail = f"this box is on {raw}. gbfleet: `{fleet_cmd}`. gban: `{cli_cmd}`"
    return _line("ledger", PASS, "release channel", detail)


def _https_lines(client, url: str) -> list[dict]:
    """GRPH-1640 (P83 D6): for an http:// server URL, say where the box's HTTPS address is.

    A status call that fails says "can't tell" (UNKNOWN), never "no HTTPS"."""
    if not url.startswith("http://"):
        return []
    try:
        status = client.call("GET", "/api/https")
    except (Refused, Unreachable) as exc:
        return [_line("ledger", UNKNOWN, "https",
                      f"can't tell whether the box has an HTTPS address: {exc}")]
    address = (status or {}).get("https_url") if isinstance(status, dict) else None
    if not address:
        # A box that does not name its HTTPS address may still serve one (the box CA's
        # listener on WEB_HTTPS_PORT predates this field), so absence is not "no HTTPS".
        return [_line("ledger", UNKNOWN, "https",
                      "can't tell: this box does not report its HTTPS address yet")]
    return [_line("ledger", PASS, "https",
                  f"{address} — agent and CLI configs on http keep working while http stays on")]


def local(url: str, project: str, api_key: str) -> list[dict]:
    """`gbfleet doctor`, run as a subprocess (D5). Its output is passed through, not parsed:
    the supervisor's own report is the one under test."""
    binary = find_supervisor()
    if not binary:
        return [_line("local", UNKNOWN, "gbfleet",
                      f"not installed here — {INSTALL_SUPERVISOR} to check the local half")]
    argv = [binary, "doctor"]
    if url:
        argv += ["--server", url]
    if project:
        argv += ["--project", project]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=120,
                              env=child_environment(api_key))
    except (OSError, subprocess.SubprocessError) as exc:
        return [_line("local", UNKNOWN, "gbfleet", f"could not run: {exc}")]
    status = PASS if done.returncode == 0 else FAIL
    body = (done.stdout or done.stderr or "").strip()
    # The summary line says what HAPPENED; the child's report goes underneath, verbatim, in
    # its own field. Putting the body in `detail` put the child's banner where the reason
    # belongs — the walk read `FAIL local gbfleet  gbfleet 0.1.0 doctor`, which names a
    # version and explains nothing. Choosing some line of the body to promote instead would
    # be parsing the supervisor's output, which is the thing D5 is careful not to do.
    verdict = "every check passed" if status is PASS else f"exited {done.returncode}"
    return [_line("local", status, "gbfleet",
                  f"`gbfleet doctor` {verdict}; its own report follows", report=body)]


#: The command that actually installs the supervisor. It has been wrong twice: first naming a
#: PyPI package that did not exist, then a git spec that worked but stopped being the right
#: advice the moment `graphban-fleet` was published. A remedy a tool prints is a promise, and
#: `cli/tests/test_packaging.py` now checks this one against the same source the README uses.
INSTALL_SUPERVISOR = "uv tool install graphban-fleet"


def offer_to_install(stream=None) -> bool:
    """Ask, then install `graphban-fleet` with uv. Returns whether it is there afterwards.

    **Asked, never assumed.** Installing software is not a side effect anybody should get
    from `gban fleet ps`: it writes outside this program, it takes a minute, and a person
    who typed a read-only command did not consent to it. So it happens only at an
    interactive prompt, only on an explicit `y`, and only when the wall has actually been
    hit — a missing supervisor, on the command that needs one.

    Nothing is installed into `gban`'s OWN environment. `uv tool install` gives the
    supervisor its own, which is the only correct answer when `gban` may itself live in a
    Homebrew Cellar that brew will replace: a `pip install` next to it would be silently
    undone by the next upgrade.

    Declines, non-interactive shells and a machine without uv all return False and leave the
    caller to print the command — a prompt nobody can answer is a hang, and a hang in a
    script is worse than the error it replaced.
    """
    import sys

    out = stream or sys.stderr
    if not sys.stdin.isatty():
        return False
    if not shutil.which("uv"):
        return False
    output.progress("gban: gbfleet is not installed here.", out)
    try:
        answer = input(f"       run `{INSTALL_SUPERVISOR}` now? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        output.progress("", out)
        return False
    if answer not in ("y", "yes"):
        return False
    done = subprocess.run(INSTALL_SUPERVISOR.split())
    if done.returncode != 0:
        output.progress(f"gban: that install failed ({done.returncode}); nothing changed here.",
                        out)
        return False
    return bool(find_supervisor())


def install_supervisor(timeout: float = 600.0) -> tuple[bool, str]:
    """Install it, without asking. `(installed, why_not)`.

    `offer_to_install` prompts because it is reached from `gban fleet`, where a person typed a
    read-only command and did not consent to software being installed. `gban setup` is the
    other case entirely: it mints a credential and rewrites the harness config, and installing
    the supervisor is squarely inside what "enable delegation on this project" asks for. So
    the consent argument is satisfied by the verb rather than by a second prompt — which an
    agent driving this could not answer anyway.

    Still nothing into `gban`'s own environment: `uv tool install` gives the supervisor its
    own, which is the only correct answer when `gban` may live in a Homebrew Cellar that brew
    will replace.
    """
    if not shutil.which("uv"):
        return False, ("uv is not on PATH, so there is nothing to install with — "
                       "`brew install uv`, or see https://docs.astral.sh/uv/")
    try:
        done = subprocess.run(INSTALL_SUPERVISOR.split(), capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"`{INSTALL_SUPERVISOR}` could not run: {exc}"
    if done.returncode != 0:
        tail = (done.stderr or done.stdout or "").strip().splitlines()
        return False, (f"`{INSTALL_SUPERVISOR}` failed ({done.returncode})"
                       + (f": {tail[-1][:160]}" if tail else ""))
    if not find_supervisor():
        # It reported success and the binary is not resolvable. Almost always uv's tool bin
        # directory missing from PATH, which is a real state and not a failed install.
        return False, ("installed, but `gbfleet` is not on PATH — run `uv tool update-shell` "
                       "and open a new shell")
    return True, ""


def _sibling_binary(name: str) -> str:
    """An executable beside this interpreter, trying the platform suffix that actually
    exists. On Windows a `pip install` of both packages drops `gbfleet.exe` into
    `Scripts\\`; on Unix it drops `gbfleet` into `bin/`. Checking the bare name on Windows
    is the same hole the Unix sibling check used to have — the file is there and the lookup
    says it is not.

    `os.access(X_OK)` is true of almost every file on Windows, so a leftover extensionless
    `gbfleet` (chmod 0644 even) would win over `gbfleet.exe` if we asked for the bare name
    first (GRPH-855).
    """
    import sys

    parent = Path(sys.executable).parent
    bare, exe = parent / name, parent / f"{name}.exe"
    if os.name == "nt":
        # X_OK is true of almost every file here, so a leftover extensionless
        # `gbfleet` would win over `gbfleet.exe` (GRPH-855).
        return str(exe) if exe.is_file() else ""
    for candidate in (bare, exe):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return ""


def find_supervisor() -> str:
    """`gbfleet`, from beside this interpreter first and only then from PATH.

    **A sibling install is invisible to `PATH` alone**, and that is not a corner case: a
    `graphban-cli[fleet]` extra, or a plain `pip install` of both into one virtualenv, puts
    `gbfleet` in the same `bin/` as `gban` — and `uv tool install` deliberately exposes only
    the requested package's executables, so the supervisor lands there and on no path at all.
    Measured: with the extra installed, `gban fleet` said "gbfleet is not installed here"
    while `gbfleet` sat in the very environment it was running from.

    PATH still wins for a supervisor the operator installed separately and put there on
    purpose — a sibling is a fallback for the case PATH cannot see, not an override of it.
    """
    found = shutil.which("gbfleet")
    if found:
        return found
    return _sibling_binary("gbfleet")


#: What `gbfleet` reads. `gban` names it once, here, and both paths that launch a supervisor
#: go through this function (GRPH-782).
SUPERVISOR_KEY_ENV = "GBFLEET_API_KEY"


def supervisor_key_candidates(project: str, repo: Path | None = None) -> list[tuple[str, str]]:
    """Every key we could hand the supervisor, as (source name, key), in preference order.

    The names are for messages; the values never are (GRPH-1346).
    """
    found: list[tuple[str, str]] = []
    env_key = (os.environ.get(config.API_KEY_ENV) or "").strip()
    if env_key:
        found.append((f"${config.API_KEY_ENV}", env_key))
    stored = config.stored_supervisor_key(project)
    if stored:
        found.append(("the key `gban setup` stored for this project", stored))
    for key in _harness_supervisor_keys(repo):
        found.append(("a key `gban setup` wrote into a harness config", key))
    unique: list[tuple[str, str]] = []
    for name, key in found:
        if key not in [k for _, k in unique]:
            unique.append((name, key))
    return unique


# GRPH-1346: the same body as `gbfleet.client.OBSERVATION_PROBE`. It must validate: the
# route's `item_id` is required, and a body without it is 422 before the credential check,
# so every key would read as able. A real kind and an item no key resolves: 401/403 is the
# refusal, 404 "no such item" is the pass, and nothing is written either way.
PROBE_BODY = {"item_id": "__gbfleet_probe_no_such_item__", "kind": "cut_from"}


def can_supervise(url: str, key: str, timeout: float = 5.0) -> bool | None:
    """Whether the observations route accepts this key: False on 401/403, True on 404 (the
    probe item does not exist, so the credential gate passed) or 2xx, None when the server
    could not be asked or answered anything else — a check that did not run is not a pass."""
    import json
    import urllib.error
    import urllib.request

    if not url.startswith(("http://", "https://")):
        # urlopen would read `file:` and friends too, and send the credential with it.
        return None
    req = urllib.request.Request(
        url.rstrip("/") + "/api/fleet/observations", data=json.dumps(PROBE_BODY).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST")
    try:
        # bandit B310: the scheme is checked to be http(s) above.
        urllib.request.urlopen(req, timeout=timeout).close()  # nosec B310
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False
        return True if exc.code == 404 else None
    except Exception:  # noqa: BLE001 — could not ask is not a verdict
        return None
    return True


def resolve_supervisor_key(project: str, repo: Path | None = None, url: str = "") -> str:
    """The agent key we hand `child_environment` as `api_key`.

    Order (GRPH-782 remaining hole): `$GRAPHBAN_API_KEY`, then the project-scoped key
    `gban setup` stored next to `session.json`, then the key setup already wrote into a
    harness dest for this repository. `$GBFLEET_API_KEY` the caller set is preserved
    inside `child_environment`, so it is not resolved here.

    With `url`, a candidate the observations route refuses is passed over for the next one
    that it accepts (GRPH-1346): a key that can build but not supervise cost a whole wave its
    base, lease and PR records. When none can, the first is returned and `until` refuses it
    by name; `supervisor_key_verdict` says why. Without `url` the order alone decides.

    Never the login session. A refresh token is a different kind of credential.
    """
    candidates = supervisor_key_candidates(project, repo)
    if not candidates:
        return ""
    if url:
        for _, key in candidates:
            if can_supervise(url, key) is not False:
                return key
    return candidates[0][1]


def key_fingerprint(key: str) -> str:
    """A short hash for a person to compare by eye; never the key, not a script contract."""
    import hashlib

    return hashlib.sha256(key.encode()).hexdigest()[:8]


def supervisor_key_source(project: str, key: str) -> tuple[str, str]:
    """(source name, fingerprint) of the key `gban fleet` hands the supervisor.

    A caller-set `$GBFLEET_API_KEY` wins (empty counts as unset). ("", "") with no key.
    """
    caller = (os.environ.get(SUPERVISOR_KEY_ENV) or "")
    if caller:
        return f"${SUPERVISOR_KEY_ENV} (caller env)", key_fingerprint(caller)
    if not key:
        return "", ""
    for name, candidate in supervisor_key_candidates(project):
        if candidate == key:
            return name, key_fingerprint(key)
    return "the resolved key", key_fingerprint(key)


def supervisor_key_verdict(project: str, url: str, repo: Path | None = None) -> str:
    """Why no candidate key can supervise, naming sources and never values; "" when one can
    or when the server could not be asked."""
    candidates = supervisor_key_candidates(project, repo)
    if not candidates or not url:
        return ""
    results = [(name, can_supervise(url, key)) for name, key in candidates]
    if any(r is not False for _, r in results):
        return ""
    return ("no key can supervise (the server refused each for observations; recording needs "
            "the planner role and a fleet wave or project scope): "
            + "; ".join(name for name, _ in results))


def _harness_supervisor_key(repo: Path | None) -> str:
    keys = _harness_supervisor_keys(repo)
    return keys[0] if keys else ""


def _harness_supervisor_keys(repo: Path | None) -> list[str]:
    """The keys `gban setup` already wrote into a parent-harness dest.

    Lazy-imports setup: that module imports this one, and a top-level cycle would
    make `gban doctor` fail to import on a machine that has never run setup.
    """
    from gban import setup as setup_mod

    repo = (repo or Path.cwd()).resolve()
    seen: list[str] = []
    for scope in ("user", "project"):
        dests, _ = setup_mod.destinations(
            repo, scope, setup_mod.claude_home(), setup_mod.grok_home())
        for dest in dests:
            key = (setup_mod.dest_key(dest, repo) or "").strip()
            if key.startswith(config.AGENT_KEY_PREFIX) and key not in seen:
                seen.append(key)
    return seen


def child_environment(api_key: str) -> dict:
    """The environment a `gbfleet` child is launched with, for `doctor` AND for `fleet`.

    **The two used to disagree, and that made the doctor a liar.** `doctor` translated
    `$GRAPHBAN_API_KEY` into `$GBFLEET_API_KEY` for the child; `gban fleet` was a bare
    `subprocess.run` and did not. So on a machine set up the way this tool's own premise
    assumes — one key exported, under `gban`'s name — `gban doctor` reported the local half
    green using a credential it manufactured, and `gban fleet up`, which `gban seats issue`
    sends people to by name, started the supervisor with nothing. D7's promise is
    "everything that can be checked before anything is spawned"; a local verdict that does
    not predict what the next command does is the failure that promise exists to prevent.

    In the ENVIRONMENT, never argv: `ps` shows argv to every process on the machine. And
    never over a value the caller set themselves — somebody who exported `$GBFLEET_API_KEY`
    deliberately, to run the supervisor on a different credential, means it.
    """
    import os

    env = dict(os.environ)
    if api_key and not env.get(SUPERVISOR_KEY_ENV):
        env[SUPERVISOR_KEY_ENV] = api_key
    return env


def playbooks_line(result: dict | None) -> dict | None:
    """The hourly poll as one finding (GRPH-P65).

    A fresh stamp means nothing was asked of the server: the line gives the stored poll time
    and sha and is UNKNOWN, never a PASS — a skipped poll reported as a clean check is the bug.
    """
    if not result:
        return None
    note = result.get("note", "")
    if result.get("skipped"):
        return _line("local", UNKNOWN, "playbooks", f"not checked now — {note}")
    if result.get("failed") or "polled" not in result:
        return _line("local", UNKNOWN, "playbooks", note)
    return _line("local", PASS, "playbooks", f"polled just now — {note}")


def harness_entries(repo: Path) -> list[dict]:
    """Does each harness config that exists still declare the graphban MCP entry?

    `gban setup` writes the entry and says so once; nothing re-reads it. Remove it and Claude
    Code can no longer reach the ledger while every server-side check stays PASS. A harness
    counts as configured when one of its files exists; a missing file is not checked (never
    set up here), a file without the entry is a FAIL named after the file.
    """
    import tomllib
    from gban import setup  # lazy: setup imports this module

    server = setup.LEDGER_SERVER
    key = str(repo.resolve())

    def read(path: Path, toml: bool):
        try:
            text = path.read_text(encoding="utf-8")
            return tomllib.loads(text) if toml else json.loads(text)
        except (OSError, ValueError):
            return None  # unreadable counts as lacking the entry

    claude = [(setup.claude_home(), lambda b: (((b.get("projects") or {}).get(key) or {})
                                                .get("mcpServers") or {})),
              (repo / ".mcp.json", lambda b: b.get("mcpServers") or {})]
    grok = [(setup.grok_home(), lambda b: b.get("mcp_servers") or {}),
            (repo / ".grok" / "config.toml", lambda b: b.get("mcp_servers") or {})]
    # GRPH-2323: only when Codex is installed — setup writes it under the same condition, so
    # a FAIL here is always one `gban setup` can clear.
    codex = ([(setup.codex_home(), lambda b: b.get("mcp_servers") or {})]
             if setup.codex_installed() else [])
    out: list[dict] = []
    for harness, files, toml in (("claude", claude, False), ("grok", grok, True),
                                 ("codex", codex, True)):
        present = [(p, pick) for p, pick in files if p.exists()]
        if not present:
            continue
        if any(server in pick(read(p, toml) or {}) for p, pick in present):
            out.append(_line("local", PASS, f"{harness} mcp", f"{server} entry present"))
        else:
            names = ", ".join(str(p) for p, _ in present)
            out.append(_line("local", FAIL, f"{harness} mcp",
                             f"no {server} entry for this project in {names} — "
                             f"{harness} cannot reach the ledger; run `gban setup`"))
    return out


def repo_projects(repo: Path) -> list[str]:
    """The projects this repository's `gbfleet` entries name, from every harness file setup
    writes. An entry counts when its `--repo` is this repository: Grok's user file holds one
    entry for the whole machine, and the one there may belong to another checkout."""
    import tomllib
    from gban import setup  # lazy: setup imports this module

    here = repo.resolve()

    def read(path: Path, toml: bool) -> dict:
        try:
            text = path.read_text(encoding="utf-8")
            got = tomllib.loads(text) if toml else json.loads(text)
        except (OSError, ValueError):
            return {}
        return got if isinstance(got, dict) else {}

    claude_user = (read(setup.claude_home(), False).get("projects") or {}).get(str(here)) or {}
    found = [
        (claude_user.get("mcpServers") or {}).get(setup.FLEET_SERVER),
        (read(repo / ".mcp.json", False).get("mcpServers") or {}).get(setup.FLEET_SERVER),
        (read(repo / ".grok" / "config.toml", True).get("mcp_servers") or {})
        .get(setup.FLEET_SERVER),
        (read(setup.grok_home(), True).get("mcp_servers") or {}).get(setup.FLEET_SERVER),
        (read(setup.codex_home(), True).get("mcp_servers") or {}).get(setup.FLEET_SERVER),
    ]
    out: list[str] = []
    for spec in found:
        if not isinstance(spec, dict):
            continue
        args = [str(a) for a in (spec.get("args") or [])]

        def after(flag: str) -> str:
            return args[args.index(flag) + 1] if flag in args[:-1] else ""

        named_repo, named = after("--repo"), after("--project")
        try:
            ours = not named_repo or Path(named_repo).resolve() == here
        except (OSError, ValueError):
            ours = False
        if named and ours and named not in out:
            out.append(named)
    return out


def key_context(url: str, key: str, project: str) -> dict | str:
    """`get_context` as `key` sees it, or why it could not be read. The key never leaves
    this function in any message."""
    try:
        got = Client(url, api_key=key).call(
            "POST", "/api/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "get_context", "arguments": {"project_id": project}}})
        ctx = json.loads(got["result"]["content"][0]["text"])
    except Refused as exc:
        return f"the server refused it ({exc.status})"
    except Unreachable as exc:
        return f"the server could not be asked ({exc})"
    except (KeyError, IndexError, TypeError, ValueError):
        return "get_context answered in a shape this version cannot read"
    return ctx if isinstance(ctx, dict) else "get_context answered in a shape this version cannot read"


# The 403 `record_observation` raises. Quoted, not paraphrased: setup used to say the
# key "works" while the drain printed this sentence on every base and every lease
# (GRPH-1300). `fleet._supervisor_wave_key` is the predicate; these are its words.
OBSERVATIONS_REFUSAL = (
    "this credential is not a supervisor key: recording a cut needs planner "
    "among its roles, and either a fleet wave or a project-scoped key (the "
    "credential gban setup mints). A worker-only key and an unscoped key are "
    "refused here"
)


def supervisor_verdict(ctx: dict, project: str) -> tuple[str, str]:
    """Whether `/api/fleet/observations` would accept `ctx` for `project`.

    The same rule as `fleet._supervisor_wave_key`: planner in the ceiling, and either
    a fleet-wave tag or a key scoped to this project. PASS only when that holds. FAIL
    carries the route's own sentence. UNKNOWN when get_context omitted a field the
    rule needs — a missing field is not a pass, which is how an unscoped key that can
    write the project was reused.

    `fleet_wave` of `None` (the field was sent, and it is empty) is "not a wave". A
    missing field is "the server did not say", which is a different fact.
    """
    if not isinstance(ctx, dict) or not project:
        return UNKNOWN, "get_context answered in a shape this version cannot read"
    if "eligible_roles" not in ctx or not isinstance(ctx.get("eligible_roles"), list):
        return UNKNOWN, (
            "get_context does not say whether this key holds planner, so whether "
            "/api/fleet/observations would accept it is unchecked")
    planner = "planner" in [str(r) for r in ctx["eligible_roles"]]
    if "fleet_wave" in ctx:
        raw = ctx.get("fleet_wave")
        wave = raw.strip() if isinstance(raw, str) else ""
    else:
        wave = None
    if planner and wave:
        return PASS, "a fleet-wave key with planner; the observations route accepts it"
    if not planner:
        return FAIL, f"the key does not hold planner. {OBSERVATIONS_REFUSAL}"
    if "key_project_id" not in ctx:
        return UNKNOWN, (
            "get_context does not say which project this key is scoped to, so whether "
            "/api/fleet/observations would accept it is unchecked")
    scoped = ctx.get("key_project_id")
    if scoped == project:
        return PASS, (
            f"scoped to {project} and holds planner; the observations route accepts it")
    if scoped is None:
        which = "the key is unscoped — it spans several projects"
    else:
        which = f"the key is pinned to {scoped}, not {project}"
    return FAIL, f"{which}. {OBSERVATIONS_REFUSAL}"


def stored_key_lines(url: str, project: str, repo: Path) -> list[dict]:
    """What the key `gban setup` stored is FOR: its project and whether it holds planner
    (GRPH-1317). Never the key itself.

    `gbfleet until` hands this key to the observations route, which wants planner and a
    project scope or a fleet wave — `supervisor_verdict`, the same rule as
    `fleet._supervisor_wave_key` (GRPH-1300). A key that lacked either cost a wave its
    base, lease and PR records, and nothing here could say which. Reported for this
    repository's project — the one its `gbfleet` entry names — as well as the login
    default, because the two differ in every repository but the one `gban login` was
    run in.
    """
    here = repo_projects(repo)
    wanted = list(dict.fromkeys([*here, *([project] if project else [])]))
    out: list[dict] = []
    for name in wanted:
        where = "this repository's project" if name in here else "the login default"
        key = config.stored_supervisor_key(name)
        if not key:
            if name in here:
                out.append(_line("local", UNKNOWN, "stored key",
                                 f"{name} ({where}): no supervisor key stored — "
                                 f"`gban setup --project {name}` stores one"))
            continue
        if not url:
            out.append(_line("local", UNKNOWN, "stored key",
                             f"{name} ({where}): stored, not checked — no server configured"))
            continue
        ctx = key_context(url, key, name)
        if isinstance(ctx, str):
            out.append(_line("local", UNKNOWN, "stored key", f"{name} ({where}): {ctx}"))
            continue
        if "key_project_id" not in ctx:
            scope_text = "scope unreported"
        elif ctx.get("key_project_id"):
            scope_text = f"scoped to {ctx.get('key_project_id')}"
        else:
            scope_text = "unscoped (spans several projects)"
        if "eligible_roles" in ctx and isinstance(ctx.get("eligible_roles"), list):
            roles = [str(r) for r in ctx.get("eligible_roles") or []]
            planner = "planner" in roles
            role_text = (f"roles {', '.join(roles) or 'none'}; "
                         f"planner {'yes' if planner else 'NO'}")
        else:
            role_text = "planner unknown (this server does not report a key's roles)"
        status, why = supervisor_verdict(ctx, name)
        out.append(_line("local", status, "stored key",
                         f"{name} ({where}): {scope_text}; {role_text} — {why}"))
    return out


def bridge_lines(port: int | None = None) -> list[dict]:
    """The harness bridge, checked by a token-authenticated health call (GRPH-P106).

    Process presence is not the check: anything can listen on a port, and a stranger on the
    bridge's port must read as "taken by something else", never as a running bridge. No
    token stored and nothing on the port means the bridge was never installed here — no
    line, the same as a harness file that does not exist."""
    from gban import harness

    port = harness.stored_port() if port is None else port
    token = harness.stored_token()
    if not token:
        # Never installed here: whatever happens to listen on the port is not our business,
        # and a stranger there must not fail a doctor run on a machine without a bridge.
        return []
    configured = harness.configured_hosts()
    if configured:
        try:
            harness.bind_hosts(configured)
        except harness.Refused as exc:
            # A configured wildcard or LAN address: the bridge refuses to start on it.
            return [_line("local", FAIL, "harness bridge", f"configured hosts refused: {exc}")]
    state = harness.health(port, token)
    if state == harness.NOT_RUNNING:
        how = ("the service is installed but the bridge is not answering — see "
               f"{harness.log_paths()[1]}" if harness.installed() else
               "install the service with `gban harness install`, or run `gban harness serve`")
        return [_line("local", UNKNOWN, "harness bridge", f"not running on port {port} — {how}")]
    if state == harness.TAKEN:
        return [_line("local", FAIL, "harness bridge",
                      f"port {port} is taken by something else: {harness.port_holder(port)} — "
                      f"not the bridge")]
    if state == harness.BAD_TOKEN:
        return [_line("local", FAIL, "harness bridge",
                      f"a bridge on port {port} refused this machine's stored token — "
                      f"reinstall the bridge so the server and the bridge share one")]
    out = [_line("local", PASS, "harness bridge", f"running on port {port}, token accepted")]
    exposed = harness.reachable_from_outside(port)
    if exposed:
        out.append(_line("local", FAIL, "harness bridge",
                         f"reachable from outside this machine on {', '.join(exposed)}:{port} — "
                         f"the bridge must bind loopback and the Docker gateway only"))
    return out


def run(url: str, project: str, api_key: str = "",
        repo: Path | None = None) -> tuple[list[dict], int]:
    here = repo or Path.cwd()
    lines = (ledger(url, project) + local(url, project, api_key)
             + gitignore.check(here) + harness_entries(here)
             + stored_key_lines(url, project, here) + bridge_lines())
    worst = max((SEVERITY[l["status"]] for l in lines), default=0)
    # FAIL exits 1, UNKNOWN exits 0: "could not check" is not "broken", and a doctor that
    # failed a script because a laptop lacked `gbfleet` would stop being run.
    return lines, (1 if worst == SEVERITY[FAIL] else 0)


def render(lines: list[dict]) -> str:
    width = max((len(l["name"]) for l in lines), default=0)
    out = []
    for l in lines:
        out.append(f"{l['status']:<7} {l['side']:<6} {l['name']:<{width}}  {l['detail']}".rstrip())
        # Indented, so a reader scanning the summary column can skip a page of somebody
        # else's report without losing the two lines they came for.
        out += [f"    {row}".rstrip() for row in (l.get("report") or "").splitlines()]
    return "\n".join(out)


# ---- the default view (GRPH-P151, Commands) --------------------------------------------------
#
# `render` above is the whole table and is what `--verbose` prints. The default counts the
# passes and lists only what is wrong, or could not be checked, for THIS repository.

#: One finding line of `gbfleet doctor`'s report. Read for the default view only: the report
#: itself is still kept, and printed by `--verbose`, exactly as the supervisor wrote it.
_FLEET_FINDING = re.compile(r"^  \[(PASS|FAIL|UNKNOWN) *\] (.*?)(?: — (.*))?$")
_FLEET_REMEDY = " " * 12
_SERVICE = re.compile(r"^fleet service \((.+)\)$")
#: A command a finding names in backticks, that can be printed on its own line.
_COMMAND = re.compile(r"`((?:gban|gbfleet|uv|loginctl|gh) [^`]+)`")
#: How many unchecked items the default view names, and how wide each may be, so a run with
#: no failures stays within 15 lines on an 80-column terminal.
UNCHECKED_SHOWN = 3
UNCHECKED_WIDTH = 76


def fleet_findings(report: str) -> list[dict]:
    """The findings in a `gbfleet doctor` report; [] when it is not in that shape."""
    found: list[dict] = []
    open_finding = False
    for row in (report or "").splitlines():
        match = _FLEET_FINDING.match(row)
        if match:
            status, name, detail = match.groups()
            found.append({"status": status, "name": name, "detail": detail or "", "remedy": ""})
            open_finding = True
        elif not row.strip():
            open_finding = False
        elif open_finding and row.startswith(_FLEET_REMEDY):
            found[-1]["remedy"] = row.strip()
    return found


def service_repo(name: str) -> str:
    """The repository an installed `gbfleet` service drains, read from its unit file; "" when
    no unit file says. gban cannot import gbfleet, so these paths follow `gbfleet.service`."""
    home = Path.home()
    plist = home / "Library" / "LaunchAgents" / f"dev.graphban.fleet.{name}.plist"
    try:
        if plist.is_file():
            with plist.open("rb") as fh:
                return str(plistlib.load(fh).get("WorkingDirectory") or "")
        unit = home / ".config" / "systemd" / "user" / f"gbfleet-{name}.service"
        if unit.is_file():
            match = re.search(r"^WorkingDirectory=(.+)$", unit.read_text("utf-8"), re.M)
            return match.group(1).strip() if match else ""
        task = home / ".config" / "gbfleet" / "tasks" / f"gbfleet-{name}.xml"
        if task.is_file():
            match = re.search(r"<WorkingDirectory>(.*?)</WorkingDirectory>",
                              task.read_text("utf-16"))
            return html.unescape(match.group(1)) if match else ""
    except Exception:  # noqa: BLE001 — an unreadable unit is "could not tell", not a crash
        return ""
    return ""


def _repo_roots(repo: Path) -> set[Path]:
    """This checkout's root and, for a linked worktree, the main checkout's."""
    here = repo.resolve()
    for folder in (here, *here.parents):
        dot = folder / ".git"
        if dot.is_dir():
            return {folder}
        if dot.is_file():
            roots = {folder}
            try:
                gitdir = Path(dot.read_text("utf-8").partition("gitdir:")[2].strip())
            except (OSError, ValueError):
                return roots
            if gitdir.parent.name == "worktrees":
                roots.add(gitdir.parent.parent.parent.resolve())
            return roots
    return {here}


def _is_elsewhere(name: str, roots: set[Path]) -> bool:
    """Is this finding a fleet service for another repository? One whose repository cannot
    be told stays listed: hiding it would read as nothing wrong."""
    match = _SERVICE.match(name)
    where = service_repo(match.group(1)) if match else ""
    if not where:
        return False
    return Path(where).resolve() not in roots


def _fix(text: str, remedy: str) -> tuple[str, Step | str]:
    """(the problem's words, its fix) — a command on its own line when one is named, and
    then not repeated in the words."""
    source = remedy or text
    match = _COMMAND.search(source)
    # A remedy that opens with anything else is advice that mentions a command.
    if match and (not remedy or source[:match.start()].strip() in ("", "run")):
        command = match.group(1)
        after = source[match.end():].strip(" ,;.—") if remedy else ""
        try:
            step = Step(command, after or "fixes this")
        except LayoutError:
            pass
        else:
            trimmed = re.sub(rf"\s*(?:—|;)\s*(?:run )?`{re.escape(command)}`$", "", text)
            return trimmed, step
    return text, remedy or Step("gban doctor --verbose", "read the full report")


def layout(lines: list[dict]) -> tuple[list[Problem], list[NotChecked], list[Detail]]:
    """Check lines as the parts of the shared layout, each line in one part only: a failure
    is a problem with its fix, one that could not be checked says why, a pass is a detail."""
    problems = [Problem(*_fix(f"{l['name']}: {l['detail']}", ""))
                for l in lines if l["status"] == FAIL]
    unchecked = [NotChecked(l["name"], l["detail"]) for l in lines if l["status"] == UNKNOWN]
    passed = [l for l in lines if l["status"] not in (FAIL, UNKNOWN)]
    return problems, unchecked, output.rows([render(passed)])


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= UNCHECKED_WIDTH else text[:UNCHECKED_WIDTH - 1].rstrip() + "…"


def summary(lines: list[dict], *, repo: Path | None = None, project: str = "",
            source: str = "", next_step: Step | None = None) -> Output:
    """What `gban doctor` prints by default: failures, unchecked items and a count of passes,
    for this repository. Fleet services of other repositories are only counted."""
    roots = _repo_roots(repo or Path.cwd())
    passed = 0
    elsewhere = 0
    problems: list[Problem] = []
    unchecked: list[str] = []

    def take(status: str, label: str, detail: str, remedy: str = "") -> None:
        nonlocal passed
        if status == PASS:
            passed += 1
            return
        words = f"{label}: {detail}" if detail else label
        if status == FAIL:
            problems.append(Problem(*_fix(words, remedy)))
        else:
            unchecked.append(words)

    for line in lines:
        findings = fleet_findings(line.get("report") or "")
        if line["name"] == "playbooks" and line["detail"].startswith("not checked now"):
            continue  # a poll that was not due asks nothing of the reader
        if not findings:
            detail = line["detail"]
            rows = (line.get("report") or "").strip().splitlines()
            if line["status"] == FAIL and rows:
                detail = f"`gbfleet doctor` failed: {rows[-1].strip()}"
            take(line["status"], line["name"], detail)
            continue
        failed = False
        for found in findings:
            failed = failed or found["status"] == FAIL
            if _is_elsewhere(found["name"], roots):
                elsewhere += found["status"] == FAIL
            # `gban doctor` names no adapter, so this one is never about the repository.
            elif not (found["name"] == "adapter" and found["status"] == UNKNOWN):
                take(found["status"], found["name"], found["detail"], found["remedy"])
        if line["status"] == FAIL and not failed:
            take(FAIL, "gbfleet", "`gbfleet doctor` failed without naming a failed check")

    named = f" for {project}" + (f" ({source})" if source else "") if project else ""
    if problems:
        count = ("1 problem needs" if len(problems) == 1
                 else f"{len(problems)} problems need")
        result = f"{count} attention{named}."
    elif elsewhere:
        result = f"No problems in this repository{named}."
    elif unchecked:
        result = f"No problems found{named}; {len(unchecked)} not checked."
    else:
        result = f"Everything is fine{named}."

    shown = [NotChecked(_short(t)) for t in unchecked[:UNCHECKED_SHOWN]]
    if len(unchecked) > UNCHECKED_SHOWN:
        shown.append(NotChecked(f"and {len(unchecked) - UNCHECKED_SHOWN} more"))
    details = [Detail("Checks", passes(passed, len(problems), len(unchecked)))]
    if elsewhere:
        details.append(Detail("Failing fleet services in other repositories", str(elsewhere)))
    return Output(result=result, problems=problems, not_checked=shown, details=details,
                  next=[next_step] if next_step else [])
