"""Machine identity and the report `gban setup` / `gban doctor` send (GRPH-1442).

The machine id is random and lives in `machine.json` in gban's home. Wiping that directory makes
a new machine, which is the intent: the id names an installation, not a person or a label.

A report that cannot be delivered NEVER counts. It comes back as an UNKNOWN line naming the
server and the reason, and the caller still exits on its own checks.
"""
from __future__ import annotations

import json
import platform
import shutil
import socket
import subprocess  # nosec B404 - fixed argv, no shell
import time
import urllib.error
import urllib.request
import uuid
from importlib import metadata

from gban import config
from gban.client import NoSession, Refused, Unreachable, authenticated
from gban.doctor import UNKNOWN, _line

MACHINE_FILE = "machine.json"

# The harness bridge contract (GRPH-P106 Detection). `gban harness serve` writes BRIDGE_FILE
# (`{"port": int, "token": str}`) when it installs, and answers
# `GET /v1/harnesses/<name>/probe` with `Authorization: Bearer <token>` by
# `{"state": "available" | "not_signed_in" | "error", "detail": str}`. No file, no listener or
# a refused connection all read as `bridge_not_running`: sign-in state is known ONLY from a
# bridge that answered, never remembered from an earlier probe once the bridge is gone.
BRIDGE_FILE = "harness.json"
BRIDGE_DEFAULT_PORT = 18765
PROBE_CACHE_FILE = "harness_probe.json"
PROBE_TTL_SECONDS = 60  # display only: a real request never waits on a probe
# The bridge runs one real one-shot answer per probe (it gives up at 30 s); wait past that.
PROBE_TIMEOUT_SECONDS = 40
# (name, binary, offered as a provider). Codex, gbagent and qwen are detected and reported,
# never offered (D6, GRPH-2547).
HARNESSES = (("claude", "claude", True), ("grok", "grok", True), ("codex", "codex", False),
             ("gbagent", "gbagent", False), ("qwen", "qwen", False))
PROBE_STATES = ("available", "not_signed_in", "bridge_not_running", "error", "not_probed")


def machine_id() -> str:
    """The stored id, minted on first use. An unwritable home still yields a (volatile) id."""
    path = config.home() / MACHINE_FILE
    existing = config._read(path).get("machine_id")
    if isinstance(existing, str) and existing:
        return existing
    fresh = "gbm_" + uuid.uuid4().hex
    try:
        config._write(path, {"machine_id": fresh})
    except OSError:
        pass
    return fresh


def identity() -> dict:
    """What a sign-in tells the server about this machine (GRPH-P137 Sessions): the stored
    id and the display label, the same pair a report carries. The session names the machine
    even before `gban setup` / `gban doctor` has ever reported from it."""
    return {"machine_id": machine_id(), "label": socket.gethostname().split(".")[0]}


def _version(dist: str) -> str:
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:
        return ""


def _gbfleet_version() -> str:
    exe = shutil.which("gbfleet")
    if not exe:
        return ""
    try:
        done = subprocess.run([exe, "--version"], capture_output=True, text=True,  # nosec B603
                              timeout=5)
        return (done.stdout or "").strip().split()[-1] if done.returncode == 0 and done.stdout.strip() else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _binary_version(exe: str) -> str:
    try:
        done = subprocess.run([exe, "--version"], capture_output=True, text=True,  # nosec B603
                              timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    out = (done.stdout or "").strip()
    return out.splitlines()[0][:40] if done.returncode == 0 and out else ""


def _bridge() -> dict:
    raw = config._read(config.home() / BRIDGE_FILE)
    port = raw.get("port")
    return {"port": port if isinstance(port, int) and 0 < port < 65536 else BRIDGE_DEFAULT_PORT,
            "token": raw.get("token") if isinstance(raw.get("token"), str) else ""}


def _probe_bridge(name: str) -> dict:
    """Ask the running bridge whether `name` can answer. Never raises."""
    bridge = _bridge()
    if not bridge["token"]:
        return {"state": "bridge_not_running", "detail": "no bridge installed"}
    req = urllib.request.Request(  # noqa: S310 - fixed loopback http URL
        f"http://127.0.0.1:{bridge['port']}/v1/harnesses/{name}/probe",
        headers={"Authorization": f"Bearer {bridge['token']}"})
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_SECONDS) as resp:  # nosec B310
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        return {"state": "error", "detail": f"bridge answered HTTP {exc.code}"}
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return {"state": "bridge_not_running",
                "detail": f"nothing answered on 127.0.0.1:{bridge['port']} ({exc})"[:200]}
    except ValueError:
        return {"state": "error", "detail": "bridge answered with something that is not JSON"}
    state = body.get("state") if isinstance(body, dict) else None
    if state not in ("available", "not_signed_in", "error"):
        return {"state": "error", "detail": f"bridge answered an unknown state: {state!r}"[:200]}
    return {"state": state, "detail": str(body.get("detail") or "")[:200]}


def probe(name: str, now: float | None = None) -> dict:
    """The bridge's answer for `name`, cached ~60 s for display. A `bridge_not_running` answer
    is never cached, and a cached answer never outlives the TTL, so a bridge that has gone
    away is not shown as a remembered sign-in state for longer than that."""
    now = time.time() if now is None else now
    path = config.home() / PROBE_CACHE_FILE
    cache = config._read(path)
    hit = cache.get(name)
    if isinstance(hit, dict) and isinstance(hit.get("at"), (int, float)) \
            and 0 <= now - hit["at"] < PROBE_TTL_SECONDS and hit.get("state") in PROBE_STATES:
        return {"state": hit["state"], "detail": str(hit.get("detail") or "")}
    result = _probe_bridge(name)
    if result["state"] == "bridge_not_running":
        cache.pop(name, None)
    else:
        cache[name] = {**result, "at": now}
    try:
        config._write(path, cache)
    except OSError:
        pass
    return result


def _harnesses() -> list[dict]:
    """Per supported harness on PATH: installed, version, and whether it can answer through the
    bridge. A harness not on PATH is left out, so a PATH with none of them reports an empty list
    (GRPH-2547)."""
    out = []
    for name, binary, offered in HARNESSES:
        exe = shutil.which(binary)
        if not exe:
            continue
        entry = {"name": name, "installed": True, "version": _binary_version(exe)}
        if offered:
            entry.update(probe(name))
        else:
            entry.update({"state": "not_probed", "detail": ""})
        out.append(entry)
    return out


def repo_info(repo) -> dict:
    """`{path, remote}` of the checkout a setup or adopt wired (GRPH-2692): its absolute path
    and its first remote normalized (`origin` first; "" for a checkout with no remote)."""
    from pathlib import Path

    from gban.playbooks import checkout
    from gban.setup import git_remotes  # setup imports this module; only this needs it

    path = (checkout(Path(repo)) or Path(repo)).resolve()
    remotes = git_remotes(path)
    return {"path": str(path), "remote": remotes[0] if remotes else ""}


def payload(project: str, lines: list[dict], repo=None) -> dict:
    """The report. It carries the bridge token when `harness.json` has one (GRPH-2084), so a
    person can use a local harness in one click: the server keeps it only from a report made on
    its own host, encrypted, and never shows it back. `repo` is the checkout `gban setup` /
    `gban adopt` wired (GRPH-2692); `gban doctor` sends none."""
    out = {
        "machine_id": machine_id(), "label": socket.gethostname().split(".")[0],
        "os": f"{platform.system()} {platform.release()}".strip(),
        "gban_version": _version("gban"), "gbfleet_version": _gbfleet_version(),
        "harnesses": _harnesses(), "project": project,
        "lines": [{"status": l["status"], "name": l["name"], "detail": l.get("detail", "")}
                  for l in lines],
    }
    if repo is not None:
        out["repo"] = repo_info(repo)
    token = _bridge()["token"]
    if token:
        out["bridge_token"] = token
    return out


#: Fields a newer report carries that an older server's `extra="forbid"` refuses: dropped one
#: at a time on that 422, so a current gban still reports to an older server.
_OPTIONAL_FIELDS = ("bridge_token", "repo")


def send(url: str, project: str, lines: list[dict], repo=None) -> list[dict]:
    """Deliver the report. Returns the line to append when it could not be delivered, else []."""
    try:
        # The session first: without one there is nothing to send, so nothing is probed.
        client = authenticated(url, act="report")
        body = payload(project, lines, repo)
        while True:
            try:
                client.call("POST", "/api/machines/report", body)
                break
            except Refused as exc:
                # A server older than GRPH-2084 / GRPH-2692 forbids the unknown field: report
                # without it.
                drop = next((f for f in _OPTIONAL_FIELDS
                             if exc.status == 422 and f in body and f in str(exc.detail)), None)
                if drop is None:
                    raise
                body.pop(drop)
    except NoSession as exc:
        return [_unreported(url, exc.why)]
    except Refused as exc:
        return [_unreported(url, exc.detail)]
    except Unreachable as exc:
        return [_unreported(url, str(exc))]
    except Exception as exc:  # noqa: BLE001 - a report must never take the command down
        return [_unreported(url, f"{type(exc).__name__}: {exc}")]
    return []


def _unreported(url: str, reason: str) -> dict:
    return _line("report", UNKNOWN, "report", f"could not report to {url}: {reason}")
