"""`gbfleet arbiter setup --server URL` (GRPH-3434, P163 "Setting it up and seeing it work").

One command on the machine that will host the whole-server arbiter: read the watcher's key
(a hidden prompt or standard input, never an argument), check it against the server, read the
model the admin chose, check that model's harness is here and signed in, install the one
`arbiter` service running `until --on ruling-wanted --all-projects`, and make one check-in
directly so nobody waits a restart interval to learn it worked.

Every check runs before anything is written. Running it again replaces the key and the unit
under the same name, so there is never a second service. A per-project arbiter service already
on the machine is named and left alone. The key goes only to `write_env`'s 0600 file.
"""
from __future__ import annotations

import getpass
import os
import socket
import sys
from collections.abc import Callable
from pathlib import Path

from . import server_compat
from . import service as service_mod
from . import watcher as watcher_mod
from .client import Graphban, NotPermitted, ObservationRefused, ServerUnreachable, ToolFailed

NAME = "arbiter"
_CLAUDE_TOKENS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


def read_key(*, stdin=None, prompt: Callable[[str], str] = getpass.getpass) -> str:
    """The key from standard input when it is piped, else a hidden prompt."""
    stream = stdin if stdin is not None else sys.stdin
    if not stream.isatty():
        return stream.readline().strip()
    return prompt("Arbiter watcher key (hidden): ").strip()


def signed_in(vendor: str, home: Path | None = None) -> bool | None:
    """Whether `vendor` has a login this machine can carry. None: not something we can read."""
    home = home or Path.home()
    if vendor == "claude":
        return (any(os.environ.get(k) for k in _CLAUDE_TOKENS)
                or (home / ".claude" / ".credentials.json").is_file())
    if vendor == "codex":
        return (home / ".codex" / "auth.json").is_file() or bool(os.environ.get("OPENAI_API_KEY"))
    return None


def per_project_services() -> list[str]:
    """Installed services that run the per-project arbiter watcher (`--on ruling-wanted`
    without `--all-projects`) under a name other than ours."""
    found = []
    for name in service_mod.installed_names():
        if name == NAME:
            continue
        args = service_mod.until_args_of(name, service_mod.host().kind) or []
        if watcher_mod.RULING_WANTED in args and "--all-projects" not in args:
            found.append(name)
    return found


def _fail(out, msg: str) -> int:
    print(f"gbfleet arbiter setup: {msg} Nothing was installed.", file=out)
    return 1


def setup(server: str, key: str, *, out=None,
          client_factory: Callable[..., Graphban] = Graphban,
          harness_check: Callable[[str, str], str] | None = None,
          machine: str | None = None) -> int:
    """Run the setup. 0 on success; 1 when a step stopped it, naming what to do."""
    out = out if out is not None else sys.stderr
    if not server:
        return _fail(out, "pass --server URL (the address of your Graphban server).")
    if not key:
        return _fail(out, "no key was given. Pipe it in on standard input, or run this in a "
                          "terminal and type it at the prompt.")
    client = client_factory(base_url=server, api_key=key, allowed=watcher_mod.WATCHER_TOOLS)
    try:
        box = server_compat.check(client)
        if box.refused:
            return _fail(out, f"this server is too old for this gbfleet ({box.detail}). "
                              "Upgrade the server, or install an older gbfleet.")
        try:
            wanted = client.get_arbiter_wanted()
        except ObservationRefused as exc:
            if exc.status in (401, 403):
                return _fail(out, "the server did not accept that key. It is wrong or revoked: "
                                  "make a new arbiter watcher key on the Arbiter page.")
            if exc.status == 404:
                return _fail(out, "this server is too old for the whole-server arbiter (it has "
                                  "no /api/arbiter). Upgrade the server.")
            return _fail(out, f"could not read the arbiter settings ({exc}). Check --server "
                              "and that the server is reachable.")
        except (ServerUnreachable, ToolFailed, NotPermitted, OSError) as exc:
            return _fail(out, f"could not reach the server ({exc}). Check --server.")
        model = str(wanted.get("model") or "")
        if ":" not in model:
            return _fail(out, "no arbiter model is chosen on the server. Choose one on the "
                              "Arbiter page, then run this again.")
        vendor = model.partition(":")[0]
        why = (harness_check or _check_harness)(vendor, model)
        if why:
            return _fail(out, why)

        others = per_project_services()
        try:
            plan = service_mod.make_plan(
                ["--server", server, "--on", watcher_mod.RULING_WANTED, "--all-projects",
                 "--adapter", vendor],
                name=NAME)
            done = service_mod.install(plan, key)
        except service_mod.Refused as exc:
            return _fail(out, f"{exc}.")
        print(f"installed the {NAME} service ({plan.unit_path}); the key is in {plan.env_path} "
              "(owner-only)", file=out)
        for warning in done.warnings:
            print(f"WARNING {warning}", file=out)
        for name in others:
            print(f"left the per-project arbiter service {name!r} alone; it still runs. "
                  f"Remove it with `gbfleet service uninstall --name {name}` if the whole-server "
                  "one replaces it.", file=out)
        try:
            client.put_arbiter_watcher(machine=machine or socket.gethostname(), model=model,
                                       check_every_seconds=plan.every)
        except (ObservationRefused, ServerUnreachable, ToolFailed, OSError) as exc:
            print(f"gbfleet arbiter setup: the service is installed but the first check-in "
                  f"failed ({exc}). See {plan.log_path} and {plan.err_path}; the service tries "
                  f"again every {plan.every}s.", file=out)
            return 1
        print(f"the server has seen this machine check in. Model {model}; checks every "
              f"{plan.every}s. Logs: {plan.log_path}", file=out)
        return 0
    finally:
        client.close()


def _check_harness(vendor: str, model: str) -> str:
    from .adapters import AdapterError, resolve
    from .harnesses import ROSTER

    entry = next((e for e in ROSTER if e.name == vendor), None)
    try:
        resolve(vendor)
    except AdapterError as exc:
        how = f" Install it with: {entry.install}" if entry else ""
        return f"the arbiter model {model} needs {vendor}, which is not usable here ({exc}).{how}"
    if signed_in(vendor) is False:
        how = f" Sign in: {entry.sign_in}." if entry else ""
        return f"{vendor} is installed but not signed in on this machine.{how}"
    return ""
