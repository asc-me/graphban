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
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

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
#: The last `gban harness test` per harness (GRPH-2762). The next machine report
#: carries it when the box could not be reached at the time the test finished.
HELD_TESTS_FILE = "harness_tests.json"
PROBE_TTL_SECONDS = 60  # display only: a real request never waits on a probe
# The bridge runs one real one-shot answer per probe (it gives up at 30 s); wait past that.
PROBE_TIMEOUT_SECONDS = 40
# Probed through the harness bridge (P106 D6). That probe is a test, and it carries the
# time it ran. Every other installed harness is `not_tested` until something tests it:
# the binary being on PATH is not `available` (GRPH-2761).
OFFERED = frozenset({"claude", "grok"})
PROBE_STATES = ("available", "not_signed_in", "bridge_not_running", "error", "not_probed",
                "not_tested", "not_installed")
_PROBE_TEST_STATES = ("available", "not_signed_in", "error")
_ROSTER_PATH = Path(__file__).with_name("harness_roster.json")
_ROSTER_KEYS = ("name", "binary", "display_name", "vendor", "install", "sign_in")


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


def _tested_at(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def probe(name: str, now: float | None = None) -> dict:
    """The bridge's answer for `name`, cached ~60 s for display. A `bridge_not_running` answer
    is never cached, and a cached answer never outlives the TTL, so a bridge that has gone
    away is not shown as a remembered sign-in state for longer than that.

    A real answer (`available`, `not_signed_in`, `error`) is a test. `tested_at` is when
    that probe ran, including on a cache hit: reading the cache is not a new test."""
    now = time.time() if now is None else now
    path = config.home() / PROBE_CACHE_FILE
    cache = config._read(path)
    hit = cache.get(name)
    if isinstance(hit, dict) and isinstance(hit.get("at"), (int, float)) \
            and 0 <= now - hit["at"] < PROBE_TTL_SECONDS and hit.get("state") in PROBE_STATES:
        out = {"state": hit["state"], "detail": str(hit.get("detail") or "")}
        if isinstance(hit.get("tested_at"), str) and hit["tested_at"]:
            out["tested_at"] = hit["tested_at"]
        elif hit["state"] in _PROBE_TEST_STATES:
            out["tested_at"] = _tested_at(float(hit["at"]))
        return out
    result = _probe_bridge(name)
    if result["state"] == "bridge_not_running":
        cache.pop(name, None)
    else:
        if result["state"] in _PROBE_TEST_STATES:
            result = {**result, "tested_at": _tested_at(now)}
        cache[name] = {**result, "at": now}
    try:
        config._write(path, cache)
    except OSError:
        pass
    return result


def _roster_entry(row) -> dict | None:
    """One roster row, or None when it does not name both an adapter and a binary.

    A hole is not skipped. Dropping one row would make the report look complete with a
    harness missing, which is the reading this list exists to stop."""
    if not isinstance(row, dict):
        return None
    name, binary = row.get("name"), row.get("binary")
    if not isinstance(name, str) or not name.strip():
        return None
    if not isinstance(binary, str) or not binary.strip():
        return None
    out = {"name": name.strip(), "binary": binary.strip()}
    for key in _ROSTER_KEYS[2:]:
        value = row.get(key)
        out[key] = value.strip() if isinstance(value, str) else ""
    if not out["display_name"]:
        out["display_name"] = out["name"]
    return out


def _rows(raw) -> list[dict] | None:
    """The harness list, or None when the document is not a complete list of entries."""
    rows = raw.get("harnesses") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return None
    out = []
    for row in rows:
        parsed = _roster_entry(row)
        if parsed is None:
            return None
        out.append(parsed)
    return out


def shipped_roster() -> list[dict] | None:
    """The copy shipped with gban, or None when it cannot be read.

    None is not an empty roster. An empty list is a copy that names nothing. Neither
    is filled in by scanning PATH."""
    try:
        raw = json.loads(_ROSTER_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _rows(raw)


#: What `gban setup` asks when it decides whether to install the harness bridge.
#: Offered stays claude and grok (P106 D6); the roster is a wider list than the providers.
HARNESSES = tuple(
    (e["name"], e["binary"], e["name"] in OFFERED) for e in (shipped_roster() or [])
)


def _read_gbfleet_roster() -> dict:
    """What `gbfleet harnesses --json` answered.

    `installed` is False only when `gbfleet` is not on PATH. A binary that is there and
    does not answer is not "gbfleet is missing": the caller says so, and does not treat
    the shipped copy as gbfleet's list."""
    exe = shutil.which("gbfleet")
    if not exe:
        return {"ok": False, "installed": False}
    try:
        done = subprocess.run(  # nosec B603 - fixed argv, no shell
            [exe, "harnesses", "--json"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "installed": True}
    if done.returncode != 0 or not (done.stdout or "").strip():
        return {"ok": False, "installed": True}
    try:
        body = json.loads(done.stdout)
    except ValueError:
        return {"ok": False, "installed": True}
    rows = _rows(body)
    if rows is None:
        return {"ok": False, "installed": True}
    version = body.get("version") if isinstance(body, dict) and isinstance(body.get("version"), str) else ""
    return {"ok": True, "installed": True, "version": version.strip(), "entries": rows}


def roster() -> dict:
    """The list this report uses, and which copy it came from.

    gbfleet wins when `gbfleet harnesses --json` answers, including when that list is
    empty or disagrees with the copy shipped in gban. The shipped copy is used only
    when gbfleet is not installed, or when it is installed and did not answer — and
    the note says which of those it was. A binary on PATH that the chosen list does
    not name is not added."""
    live = _read_gbfleet_roster()
    if live["ok"]:
        version = live["version"]
        note = (f"list from gbfleet {version}" if version
                else "list from gbfleet (version not reported)")
        return {"entries": live["entries"], "source": "gbfleet", "version": version, "note": note}
    label = _version("graphban-cli") or "0.8.x"
    shipped = shipped_roster()
    if shipped is None:
        note = (f"list from gban {label} could not be read — install gbfleet for the full list")
        shipped = []
    elif live["installed"]:
        note = (f"list from gban {label} — gbfleet is installed but "
                "`gbfleet harnesses --json` did not answer")
    else:
        note = f"list from gban {label} — install gbfleet for the full list"
    return {"entries": shipped, "source": "gban", "version": label, "note": note}


def _held_tests() -> dict:
    raw = config._read(config.home() / HELD_TESTS_FILE)
    return raw if isinstance(raw, dict) else {}


def remember_test(name: str, result: dict, now: float | None = None) -> None:
    """Keep one test so a later machine report can carry it. A result with no
    state is not a test and is not stored — an empty file must not read as a pass."""
    state = result.get("state") if isinstance(result, dict) else None
    if state not in _PROBE_TEST_STATES or not isinstance(name, str) or not name:
        return
    now = time.time() if now is None else now
    blob = _held_tests()
    blob[name] = {
        "state": state,
        "detail": str(result.get("detail") or "")[:200],
        "reply": str(result.get("reply") or "")[:200],
        "tested_at": _tested_at(now),
    }
    try:
        config._write(config.home() / HELD_TESTS_FILE, blob)
    except OSError:
        pass


def _with_held_test(row: dict, held: dict) -> dict:
    """The newer of the bridge probe and the last explicit test. A missing binary
    stays `not_installed`: an old reply is not evidence the harness is still there."""
    if not row.get("installed"):
        return row
    remembered = held.get(row.get("name"))
    if not isinstance(remembered, dict):
        return row
    state = remembered.get("state")
    tested_at = remembered.get("tested_at")
    if state not in _PROBE_TEST_STATES or not isinstance(tested_at, str) or not tested_at:
        return row
    current = row.get("tested_at")
    if isinstance(current, str) and current > tested_at:
        return row
    detail = str(remembered.get("detail") or "")
    if state == "available":
        detail = str(remembered.get("reply") or detail)
    return {**row, "state": state, "detail": detail[:200], "tested_at": tested_at}


def _harnesses(chosen: dict | None = None, *, probe_offered: bool = True) -> list[dict]:
    """Every harness on the roster this report used.

    One that is not on PATH is `installed: false` with state `not_installed`. It is not
    left out, and it is not probed: sign-in is known only from a bridge that answered,
    and a missing binary has no bridge to ask. Claude and grok, when installed, are
    still probed (P106 D6), and that probe is the test. Every other installed harness
    is `not_tested`: finding the binary is not `available`. A `gban harness test` that
    finished later than the probe replaces that row, including one the probe never ran."""
    chosen = roster() if chosen is None else chosen
    held = _held_tests()
    out = []
    for entry in chosen["entries"]:
        exe = shutil.which(entry["binary"])
        row = {
            "name": entry["name"], "display_name": entry["display_name"],
            "vendor": entry["vendor"], "install": entry["install"], "sign_in": entry["sign_in"],
            "installed": bool(exe), "version": _binary_version(exe) if exe else "",
        }
        if not exe:
            row.update({"state": "not_installed", "detail": ""})
        elif probe_offered and entry["name"] in OFFERED:
            row.update(probe(entry["name"]))
        else:
            row.update({"state": "not_tested", "detail": ""})
        out.append(_with_held_test(row, held))
    return out


def publish_test(name: str, result: dict, *, server: str | None = None,
                 project: str | None = None) -> list[dict]:
    """Tell the box now. When it cannot be reached, the UNKNOWN line names the server
    and the reason, and `remember_test` has already kept the result for the next report."""
    remember_test(name, result)
    url = config.resolve(server, config.URL_ENV, "url")
    project_id = config.resolve(project, config.PROJECT_ENV, "project")
    if not url:
        return [_unreported("(no server configured)", "no server configured")]
    # The test already ran. Probing again here would start a second one-shot and,
    # being newer, would replace the result this send exists to deliver.
    # `harness_only` so an empty `lines` list does not replace the last doctor:
    # the server would otherwise store `_state([]) == "unknown"` and hide FAIL lines.
    return send(url, project_id, [], probe_offered=False, harness_only=True)


def repo_info(repo) -> dict:
    """`{path, remote}` of the checkout a setup or adopt wired (GRPH-2692): its absolute path
    and its first remote normalized (`origin` first; "" for a checkout with no remote)."""
    from pathlib import Path

    from gban.playbooks import checkout
    from gban.setup import git_remotes  # setup imports this module; only this needs it

    path = (checkout(Path(repo)) or Path(repo)).resolve()
    remotes = git_remotes(path)
    return {"path": str(path), "remote": remotes[0] if remotes else ""}


def payload(project: str, lines: list[dict], repo=None, *, probe_offered: bool = True,
            harness_only: bool = False) -> dict:
    """The report. It carries the bridge token when `harness.json` has one (GRPH-2084), so a
    person can use a local harness in one click: the server keeps it only from a report made on
    its own host, encrypted, and never shows it back. `repo` is the checkout `gban setup` /
    `gban adopt` wired (GRPH-2692); `gban doctor` sends none."""
    chosen = roster()
    out = {
        "machine_id": machine_id(), "label": socket.gethostname().split(".")[0],
        "os": f"{platform.system()} {platform.release()}".strip(),
        # `gban_version` is the wire name. The distribution is graphban-cli
        # (cli/pyproject.toml); "gban" is not a package, so version() was always "".
        "gban_version": _version("graphban-cli"), "gbfleet_version": _gbfleet_version(),
        "harnesses": _harnesses(chosen, probe_offered=probe_offered), "project": project,
        "roster": {"source": chosen["source"], "version": chosen["version"], "note": chosen["note"]},
        "lines": [{"status": l["status"], "name": l["name"], "detail": l.get("detail", "")}
                  for l in lines],
    }
    if repo is not None:
        out["repo"] = repo_info(repo)
    token = _bridge()["token"]
    if token:
        out["bridge_token"] = token
    # Absent on a doctor report. An older server's extra=forbid refuses the field;
    # `send` does not drop it and retry, because a retry with `lines=[]` would wipe
    # the doctor result this flag exists to keep.
    if harness_only:
        out["harness_only"] = True
    return out


#: Fields a newer report carries that an older server's `extra="forbid"` refuses: dropped one
#: at a time on that 422, so a current gban still reports to an older server. `roster` is
#: which copy the harness list came from (GRPH-2760).
_OPTIONAL_FIELDS = ("bridge_token", "repo", "roster")


def _reconcile_older_server(body: dict, detail: str) -> bool:
    """One change an older server needs before it will take this report.

    A field it has never heard of is dropped. `not_installed` and `not_tested` are
    rewritten to `not_probed` when the refusal names that word, and `installed`
    stays false: that server already shows an uninstalled harness as not installed,
    and it refuses the newer state word. `tested_at` is dropped the same way.
    Returns whether the body changed. A second 422 that names nothing left to
    change is the server's refusal, not a loop."""
    changed = False
    drop = next((f for f in _OPTIONAL_FIELDS if f in body and f in detail), None)
    if drop is not None:
        body.pop(drop, None)
        changed = True
    if "not_installed" in detail:
        for h in body.get("harnesses") or []:
            if isinstance(h, dict) and h.get("state") == "not_installed":
                h["state"] = "not_probed"
                changed = True
    # `not_tested` is the word for an installed harness nobody has tested. A server
    # that has never heard it lists the states it does know; the input value is in
    # that 422, so this rewrites only when the server named the word it refused.
    if "not_tested" in detail:
        for h in body.get("harnesses") or []:
            if isinstance(h, dict) and h.get("state") == "not_tested":
                h["state"] = "not_probed"
                changed = True
    if "tested_at" in detail:
        for h in body.get("harnesses") or []:
            if isinstance(h, dict) and "tested_at" in h:
                h.pop("tested_at", None)
                changed = True
    return changed


def send(url: str, project: str, lines: list[dict], repo=None, *,
         probe_offered: bool = True, harness_only: bool = False) -> list[dict]:
    """Deliver the report. Returns the line to append when it could not be delivered, else [].

    `probe_offered` is forwarded. A caller that just finished `gban harness test` passes
    False: probing here would start a second one-shot and, being newer, replace the
    result this send exists to deliver. That caller also passes `harness_only`: the
    report carries no doctor lines, and the server must leave the last doctor alone."""
    try:
        # The session first: without one there is nothing to send, so nothing is probed.
        client = authenticated(url, act="report")
        body = payload(project, lines, repo, probe_offered=probe_offered,
                       harness_only=harness_only)
        while True:
            try:
                client.call("POST", "/api/machines/report", body)
                break
            except Refused as exc:
                # A server older than the field or the `not_installed` state refuses it.
                # Report without that field, or with the state that server already stores.
                # `harness_only` is not one of those fields: dropping it and retrying
                # would post `lines=[]` and replace a clean doctor with `unknown`.
                detail = str(exc.detail)
                if exc.status == 422 and _reconcile_older_server(body, detail):
                    continue
                if (exc.status == 422 and body.get("harness_only")
                        and "harness_only" in detail):
                    return [_unreported(
                        url, "this server would replace the doctor report to store a harness test")]
                raise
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
