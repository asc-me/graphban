"""Dev machines that reported from `gban setup` / `gban doctor` (GRPH-1442, GRPH-P67 §6).

A machine is `(user, machine_id)`. The label is for display and never merges two machines. A
report proves only what its lines say: it is `clean` only when it has lines and EVERY line is
`PASS` (§6 "all-PASS"). Any `FAIL` line makes it `failed`; no FAIL but an `UNKNOWN` (a check
that could not run) makes it `unknown` — never a pass. A report that never arrived leaves
nothing here, so "never reported" stays its own state, and only `clean` is proof for step ③.
"""
# area: fleet
from __future__ import annotations

import ipaddress
import socket
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Credential, Machine, Project, utcnow
from app.security import secrets
from app.security.net import client_ip

STATUSES = ("PASS", "FAIL", "UNKNOWN")
MAX_LINES = 200
MAX_FAILING_KEPT = 10
_FIELD_MAX = 200


def _clip(value, n: int = _FIELD_MAX) -> str:
    return str(value or "").strip()[:n]


def report(db: Session, user, *, machine_id: str, label: str = "", os: str = "",
           gban_version: str = "", gbfleet_version: str = "", harnesses: list | None = None,
           project: str = "", lines: list[dict], same_host: bool = False,
           bridge_token: str = "", repo: dict | None = None,
           roster: dict | None = None, harness_only: bool = False) -> Machine:
    """Upsert the machine and record this report against `project` ('' = no project).

    `bridge_token` is kept only when the report is `same_host`; from anywhere else it is
    discarded unread (the server can never reach that machine's bridge anyway).

    `repo` (`{path, remote}`, from `gban setup` / `gban adopt`, GRPH-2692) is kept on the
    project's entry under `repos`, keyed by its normalized remote (its path when it has none);
    a report without one — `gban doctor` — keeps the repositories already recorded.

    `harness_only` is a `gban harness test`: the harness rows are stored, and the doctor
    proof is left as the last doctor set it. Empty `lines` on that report are not a doctor
    result — they must not become `unknown` or hide FAIL lines. A project that has never
    had a doctor stays `unknown`: no lines is not a clean proof."""
    machine_id = _clip(machine_id, 80)
    if not machine_id:
        raise ValueError("machine_id is required")
    if len(lines) > MAX_LINES:
        raise ValueError(f"a report has at most {MAX_LINES} lines")
    clean_lines = []
    for ln in lines:
        status = str(ln.get("status", "")).upper()
        if status not in STATUSES:
            raise ValueError(f"line status must be one of: {', '.join(STATUSES)}")
        clean_lines.append({"status": status, "name": _clip(ln.get("name")),
                            "detail": _clip(ln.get("detail"), 400)})
    failing = [l for l in clean_lines if l["status"] == "FAIL"]
    unknown = [l for l in clean_lines if l["status"] == "UNKNOWN"]
    state = _state(clean_lines)
    now = utcnow()
    created = False
    m = db.scalar(select(Machine).where(Machine.user_id == user.id, Machine.machine_id == machine_id))
    if m is None:
        created = True
        m = Machine(id="mch_" + uuid.uuid4().hex[:12], user_id=user.id, machine_id=machine_id,
                    first_reported_at=now)
        db.add(m)
    m.label = _clip(label, 80) or m.label or ""
    m.os, m.gban_version, m.gbfleet_version = _clip(os, 80), _clip(gban_version, 40), _clip(gbfleet_version, 40)
    # The whole roster, installed or not (GRPH-2760). 10 was enough when a report
    # listed only binaries on PATH; dropping the tail would make a supported harness
    # look like one this fleet does not start.
    # A report that does not carry a new dated test leaves the one the box already
    # holds (GRPH-2761). Replacing the list outright would turn "doctor ran" into
    # "nothing has ever been tested".
    prior = {row["name"]: row for row in (m.harnesses or [])
             if isinstance(row, dict) and row.get("name")}
    kept = []
    for h in (harnesses or []):
        key = h if isinstance(h, str) else (str(h.get("name") or "") if isinstance(h, dict) else "")
        kept.append(_harness(_merge_signed_in(prior.get(_clip(key, 40)), h), same_host, roster))
    m.harnesses = kept[:MAX_HARNESSES_KEPT]
    if same_host:
        _keep_bridge_token(db, m, bridge_token)
    projects = dict(m.projects or {})
    prior_project = dict(projects.get(project or "") or {})
    repos = dict(prior_project.get("repos") or {})
    kept = _repo(repo, now)
    if kept:
        repos[kept["remote"] or kept["path"]] = kept
    repo_part = {"repos": dict(list(repos.items())[-MAX_REPOS_KEPT:])} if repos else {}
    if harness_only and prior_project.get("state") in ("clean", "failed", "unknown"):
        # Not a doctor run. Keep the proof and the FAIL lines, including `at`:
        # a harness test must not read as a fresh all-PASS.
        entry = {
            "state": prior_project["state"],
            "fails": int(prior_project.get("fails") or 0),
            "unknowns": int(prior_project.get("unknowns") or 0),
            "failing": list(prior_project.get("failing") or []),
            "at": prior_project.get("at") or now.isoformat(),
            **repo_part,
        }
    elif harness_only:
        entry = {"state": "unknown", "fails": 0, "unknowns": 0, "failing": [],
                 "at": now.isoformat(), **repo_part}
    else:
        entry = {
            "state": state, "fails": len(failing), "unknowns": len(unknown),
            "failing": (failing + unknown)[:MAX_FAILING_KEPT], "at": now.isoformat(),
            **repo_part}
    projects[project or ""] = entry
    m.projects = projects  # reassign: a mutated JSON dict is not change-tracked
    if harness_only and not created:
        m.last_reported_at = now
    elif harness_only:
        # The column default is `clean`. A first contact that never ran doctor is not proof.
        m.state, m.fail_count, m.last_reported_at = "unknown", 0, now
    else:
        m.state, m.fail_count, m.last_reported_at = state, len(failing), now
    db.commit()
    return m


MAX_REPOS_KEPT = 50


def _repo(repo: dict | None, now) -> dict | None:
    """One reported checkout, `{path, remote, at}`; None when it names neither. A remote that
    does not normalize is kept as "" rather than refusing the whole report."""
    from app.services.projects import normalize_repo_url

    if not repo:
        return None
    path = _clip(repo.get("path"), 400)
    try:
        remote = normalize_repo_url(_clip(repo.get("remote"), 400)) or ""
    except ValueError:
        remote = ""
    if not (path or remote):
        return None
    return {"path": path, "remote": remote, "at": now.isoformat()}


ADOPT_COMMAND = "gban adopt --project {project}"


def project_repos(db: Session, project_id: str) -> dict:
    """Per repository on `project_id`'s list (`repos`, `repo_url` first), the machines whose
    setup / adopt reported it: `{machine, path, at}`, freshest first. A listed repository no
    machine reported is `connected: false` with `command`. A reported checkout whose remote is
    not on the list (or has none) follows as `listed: false`, so nothing reported is hidden.
    Every user's machines count: the page answers "is this repository connected anywhere"."""
    p = db.get(Project, project_id)
    if p is None:
        raise LookupError(project_id)
    listed = [r for r in ([p.repo_url] if p.repo_url else []) + list(p.repos or []) if r]
    listed = list(dict.fromkeys(listed))
    seen: dict[str, list[dict]] = {}
    for m in db.scalars(select(Machine).execution_options(populate_existing=True)).all():
        entry = (m.projects or {}).get(project_id) or {}
        for key, r in (entry.get("repos") or {}).items():
            seen.setdefault(r.get("remote") or "path:" + (r.get("path") or key), []).append(
                {"id": m.id, "machine": m.label or m.machine_id, "path": r.get("path", ""),
                 "at": r.get("at", "")})
    command = ADOPT_COMMAND.format(project=project_id)
    out = []
    for key in listed + [k for k in seen if k not in listed]:
        rows = sorted(seen.get(key, []), key=lambda r: r["at"], reverse=True)
        out.append({"repo": "" if key.startswith("path:") else key,
                    "listed": key in listed, "connected": bool(rows), "machines": rows,
                    "command": "" if rows else command})
    return {"project_id": project_id, "repos": out, "command": command}


# --- Harness detection (GRPH-P106 Detection) --------------------------------------------------

#: Offered as a built-in AI provider in v1 (D6): Codex is detected and reported, never offered.
OFFERED_HARNESSES = {"claude": "Claude Code", "grok": "Grok CLI"}
BRIDGE_START_COMMAND = "gban harness serve"
_PROBE_STATES = {"available", "not_signed_in", "bridge_not_running", "error", "not_probed",
                 "not_tested", "not_installed"}
#: A signed-in result (GRPH-2761). `not_tested` is the absence of one of these with a time,
#: never a guess from the binary being installed. `bridge_not_running` and `not_probed` are
#: "this report did not test", which leaves whatever the box already holds.
_TEST_STATES = frozenset({"available", "not_signed_in", "error"})
#: After this, the last test is still what it said, and `freshness` is `not_tested_recently`
#: so a tier warning does not trust it. The page greys the row; nothing here retries.
_TEST_FRESH = timedelta(hours=24)
#: How many harness rows one report keeps. The roster is eight today; the cap is
#: above that so adding an adapter does not silently drop the last one.
MAX_HARNESSES_KEPT = 64
#: Best first: the state shown for a harness reported by several same-host machines.
_RANK = ("available", "not_signed_in", "bridge_not_running", "error", "not_offered", "not_installed")


MAX_BRIDGE_TOKEN = 512


class NoBridgeToken(Exception):
    """The server holds no bridge token for this harness: an older `gban` reported it."""


def _keep_bridge_token(db: Session, m: Machine, token: str) -> None:
    """Store a same-host report's bridge token, encrypted. A different token than the one held
    means the bridge was reinstalled: every `local_harness` credential built from the old token
    gets the new one, so grading does not silently start failing. An empty token (an older
    `gban`, or no bridge installed) leaves what is held alone."""
    token = (token or "").strip()
    if not token:
        return
    if len(token) > MAX_BRIDGE_TOKEN:
        raise ValueError(f"bridge_token is at most {MAX_BRIDGE_TOKEN} characters")
    old = secrets.decrypt(m.bridge_token) if m.bridge_token else ""
    if old == token:
        return
    m.bridge_token = secrets.encrypt(token)
    if not old:
        return
    from app.providers import registry as provider_registry

    for cred in db.scalars(select(Credential).where(
            Credential.kind == provider_registry.LOCAL_HARNESS)).all():
        if cred.api_key and secrets.decrypt(cred.api_key) == old:
            cred.api_key = secrets.encrypt(token)


def _parse_time(value) -> datetime | None:
    """A test time, or None when it is not one. An unparseable value is not 'now'."""
    text = str(value or "").strip()
    if not text or len(text) > 40:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _merge_signed_in(previous: dict | None, incoming) -> dict:
    """The last dated test wins. A report with no time does not erase one, and does not
    become a fresh `available` because the binary was found.

    `last_available_at` is the previous good result, kept beside a later error so a
    one-off failure is not the only thing the row can show. The client does not send
    it: the box is what holds it."""
    if isinstance(incoming, str):
        incoming = {"name": incoming}
    elif not isinstance(incoming, dict):
        incoming = {}
    out = dict(incoming)
    prev = previous or {}
    inc_when = _parse_time(out.get("tested_at"))
    prev_state = str(prev.get("test_state") or "")
    prev_when = _parse_time(prev.get("tested_at"))
    prev_good = _parse_time(prev.get("last_available_at"))
    inc_state = str(out.get("state") or "")
    if inc_state in _TEST_STATES and inc_when is not None and (
            prev_when is None or inc_when >= prev_when):
        out["test_state"] = inc_state
        out["tested_at"] = inc_when.isoformat()
        # When the box took the result, not when the test ran. A result that was held
        # on the machine and posted later keeps an older `tested_at` and a new receipt.
        out["received_at"] = utcnow().isoformat()
        reply = _clip(out.get("reply"), 200)
        if reply:
            out["reply"] = reply
        else:
            out.pop("reply", None)
        if inc_state == "available":
            out["last_available_at"] = inc_when.isoformat()
        elif prev_good is not None:
            out["last_available_at"] = prev_good.isoformat()
        else:
            out.pop("last_available_at", None)
    elif prev_state in _TEST_STATES and prev_when is not None:
        out["test_state"] = prev_state
        out["tested_at"] = prev_when.isoformat()
        kept_received = _parse_time(prev.get("received_at"))
        if kept_received is not None:
            out["received_at"] = kept_received.isoformat()
        kept_reply = _clip(prev.get("reply"), 200)
        if kept_reply:
            out["reply"] = kept_reply
        if prev_good is not None:
            out["last_available_at"] = prev_good.isoformat()
        else:
            out.pop("last_available_at", None)
    else:
        out.pop("test_state", None)
        out.pop("tested_at", None)
        out.pop("last_available_at", None)
    return out


def _harness(h, same_host: bool, roster: dict | None = None) -> dict:
    """One stored harness entry. A bare string is an older CLI's 'on PATH, nothing probed'.

    Display fields and the roster note are kept when the report carried them, so a card
    can render the list the machine actually used. An older report that omitted them
    does not grow blank vendor lines."""
    if isinstance(h, str):
        h = {"name": h}
    state = str(h.get("state") or "not_probed")
    out = {"name": _clip(h.get("name"), 40), "installed": bool(h.get("installed", True)),
           "version": _clip(h.get("version"), 40),
           "state": state if state in _PROBE_STATES else "error",
           "detail": _clip(h.get("detail")), "same_host": bool(same_host)}
    for key, limit in (("display_name", 80), ("vendor", 40), ("install", 400), ("sign_in", 400)):
        text = _clip(h.get(key), limit)
        if text:
            out[key] = text
    # `view` runs every stored row back through here. The roster note is not a field of
    # the harness the CLI sent; it was stamped on the stored row. Dropping it makes a
    # report that named its list look like one that never said (GRPH-2760).
    for key, limit in (("roster_source", 20), ("roster_version", 40), ("roster_note", 200)):
        text = _clip(h.get(key), limit)
        if text:
            out[key] = text
    if isinstance(roster, dict) and (roster.get("source") or roster.get("note")):
        out["roster_source"] = _clip(roster.get("source"), 20)
        out["roster_version"] = _clip(roster.get("version"), 40)
        note = _clip(roster.get("note"), 200)
        if note:
            out["roster_note"] = note
        else:
            out.pop("roster_note", None)
    # Kept across a re-read of the stored row. `state` above is what this report said
    # (the offer still reads that). `test_state` is the last dated test, which a later
    # `bridge_not_running` report must not wipe.
    test_state = str(h.get("test_state") or "")
    tested_at = _parse_time(h.get("tested_at"))
    if test_state in _TEST_STATES and tested_at is not None:
        out["test_state"] = test_state
        out["tested_at"] = tested_at.isoformat()
        last_good = _parse_time(h.get("last_available_at"))
        if last_good is not None:
            out["last_available_at"] = last_good.isoformat()
    reply = _clip(h.get("reply"), 200)
    if reply:
        out["reply"] = reply
    received = _parse_time(h.get("received_at"))
    if received is not None:
        out["received_at"] = received.isoformat()
    return out


def _roster_view(rows: list[dict]) -> dict | None:
    """Which copy the report used, once. Absent when the report never said — an older
    machine is not shown as 'list from gban'."""
    for h in rows:
        if h.get("roster_source") or h.get("roster_note"):
            return {"source": h.get("roster_source", ""), "version": h.get("roster_version", ""),
                    "note": h.get("roster_note", "")}
    return None


def _harness_rows(m: Machine) -> list[dict]:
    return [_harness(h, isinstance(h, dict) and h.get("same_host", False)) for h in (m.harnesses or [])]


def _signed_in_view(h: dict, now: datetime) -> dict:
    """What the last test said, aged from when it ran.

    Installed with no dated test is `not_tested`, never `available`. A test older than
    24 hours stays the state it reported and is `not_tested_recently`, so a warning can
    refuse to trust it without the row pretending the test did not happen. Not installed
    stays `not_installed`: there is no signed-in result to age."""
    empty = {"tested_at": None, "last_available_at": None}
    if not h.get("installed", True):
        return {**empty, "test_state": "not_installed", "freshness": "not_installed"}
    when = _parse_time(h.get("tested_at"))
    test_state = str(h.get("test_state") or "")
    if test_state not in _TEST_STATES or when is None:
        return {**empty, "test_state": "not_tested", "freshness": "not_tested"}
    last = _parse_time(h.get("last_available_at"))
    fresh = "not_tested_recently" if now - when >= _TEST_FRESH else "current"
    return {"test_state": test_state, "tested_at": when.isoformat(),
            "last_available_at": last.isoformat() if last else None, "freshness": fresh}


def _harness_view(h: dict) -> dict:
    """What a person sees and may do. `available` (and so selectable) only when the harness is
    offered, installed, on the server's own host, and its bridge answered that it can answer.
    Anything the bridge did not confirm reads as 'bridge not running' with the command that
    starts it, never as a remembered sign-in state."""
    name, label = h["name"], OFFERED_HARNESSES.get(h["name"], h["name"])
    out = {"name": name, "label": label, "installed": h["installed"], "version": h["version"],
           "same_host": h["same_host"], "available": False, "command": "", "detail": h["detail"]}
    for key in ("display_name", "vendor", "install", "sign_in", "reply"):
        if h.get(key):
            out[key] = h[key]
    if h.get("received_at"):
        out["received_at"] = h["received_at"]
    if not h["installed"]:
        return {**out, "state": "not_installed"}
    if name not in OFFERED_HARNESSES:
        return {**out, "state": "not_offered", "detail": "not offered as an AI provider"}
    if not h["same_host"]:
        return {**out, "state": "not_this_host",
                "detail": "this machine is not the server's own host"}
    if h["state"] == "available":
        return {**out, "state": "available", "available": True}
    if h["state"] == "not_signed_in":
        return {**out, "state": "not_signed_in", "detail": f"sign in to {label}, then run `gban doctor`"}
    if h["state"] == "error":
        return {**out, "state": "error"}
    return {**out, "state": "bridge_not_running", "command": BRIDGE_START_COMMAND,
            "detail": h["detail"] or "the harness bridge is not running"}


def _best(db: Session, user) -> dict[str, tuple[dict, Machine]]:
    best: dict[str, tuple[dict, Machine]] = {}
    for m in db.scalars(select(Machine).where(Machine.user_id == user.id)
                        .order_by(Machine.last_reported_at.desc())).all():
        for h in _harness_rows(m):
            v = _harness_view(h)
            if v["state"] in ("not_installed", "not_offered", "not_this_host"):
                continue
            v["machine"] = m.label or m.machine_id
            # Whether the one-click "use" can run: a boolean, never the token itself.
            v["token_held"] = bool(m.bridge_token)
            cur = best.get(v["name"])
            if cur is None or _RANK.index(v["state"]) < _RANK.index(cur[0]["state"]):
                best[v["name"]] = (v, m)  # ties keep the freshest machine (rows are freshest first)
    return best


def harness_offer(db: Session, user) -> list[dict]:
    """Per offered harness reported installed on one of `user`'s same-host machines, its best
    state. A server whose reporting machines are not its own host offers nothing."""
    best = _best(db, user)
    return [best[n][0] for n in OFFERED_HARNESSES if n in best]


def use_harness(db: Session, user, project_id: str, name: str) -> Credential:
    """Point `project_id`'s chat at harness `name` through the bridge token the server holds
    (GRPH-2084). Reuses a `local_harness` credential in the project's scope already built from
    that token, else creates one. Refused (ValueError) unless the harness is `available`, and
    `NoBridgeToken` when no same-host report carried a token. The caller has already checked
    the project is writable."""
    from app.providers import registry as provider_registry
    from app.services import platform as platform_svc

    platform_svc.check_harness_offered(db, user, name)
    _view, m = _best(db, user)[name]
    token = secrets.decrypt(m.bridge_token) if m.bridge_token else ""
    if not token:
        raise NoBridgeToken(
            f"no bridge token is held for {OFFERED_HARNESSES[name]}: run `gban doctor` on the host "
            "with a current gban, or paste the token")
    scope = platform_svc.scope_for(db, project_id)
    cred = next((c for c in db.scalars(select(Credential).where(
        Credential.kind == provider_registry.LOCAL_HARNESS, Credential.model == name,
        Credential.org_id == (scope or None))).all()
        if c.api_key and secrets.decrypt(c.api_key) == token), None)
    if cred is None:
        cred = platform_svc.create_credential(
            db, scope, kind=provider_registry.LOCAL_HARNESS, label=OFFERED_HARNESSES[name],
            api_key=token, model=name, user=user)
    platform_svc.set_project_credential(db, project_id, credential_id=cred.id)
    return cred


#: The web Test waits this long for the bridge (GRPH-2763). The bridge's own test gives
#: up at 30s; these extra seconds are the margin for that reply to reach the box.
WEB_TEST_TIMEOUT = 35.0
#: A connection that is refused fails inside this, not after the test's own wait.
WEB_TEST_CONNECT_TIMEOUT = 3.0
NO_REPLY_FROM_MACHINE = "no reply from the machine"


class BridgeRefused(Exception):
    """The bridge did not accept the connection. The test did not start."""


class BridgeSilent(Exception):
    """The bridge was asked and did not answer before WEB_TEST_TIMEOUT."""


def harness_test_command(name: str) -> str:
    return f"gban harness test {name}"


def _bridge_reachable(m: Machine, rows: list[dict]) -> bool:
    """The box can call this machine's bridge: the report is from this host and a token is held.

    A remote machine is never reachable from here. A same-host report that left no token
    cannot authenticate, so the page shows the command instead of a button that would fail.
    The token itself is not part of this answer."""
    return bool(m.bridge_token) and any(h.get("same_host") for h in rows)


def _bridge_base() -> str:
    from app.providers.local_harness import DEFAULT_BASE_URL
    return DEFAULT_BASE_URL.rstrip("/")


def _call_bridge(token: str, name: str) -> dict:
    """POST the bridge's test route. A refused connection raises BridgeRefused at once.
    Silence until WEB_TEST_TIMEOUT raises BridgeSilent."""
    import httpx

    url = _bridge_base() + "/harnesses/" + urllib.parse.quote(name, safe="") + "/test"
    timeout = httpx.Timeout(WEB_TEST_TIMEOUT, connect=WEB_TEST_CONNECT_TIMEOUT)
    try:
        response = httpx.post(
            url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
    except httpx.ConnectError as exc:
        raise BridgeRefused(str(exc) or "connection refused") from exc
    except httpx.TimeoutException as exc:
        raise BridgeSilent(str(exc) or NO_REPLY_FROM_MACHINE) from exc
    try:
        body = response.json()
    except ValueError as exc:
        raise BridgeRefused("bridge answered with something that is not JSON") from exc
    if not isinstance(body, dict):
        raise BridgeRefused("bridge answered with something that is not a test result")
    if response.status_code == 401:
        raise BridgeRefused("the bridge refused the token")
    if response.status_code >= 400:
        err = body.get("error") if isinstance(body.get("error"), dict) else {}
        message = str(err.get("message") or body.get("detail") or response.status_code)
        raise BridgeRefused(message[:200])
    return body


def _unreachable(name: str, detail: str) -> dict:
    return {"reachable": False, "name": name, "state": "error", "reply": "",
            "detail": detail[:300], "tested_at": None, "received_at": None,
            "seconds": 0, "command": harness_test_command(name)}


def _store_web_test(db: Session, m: Machine, name: str, result: dict) -> dict:
    """Write one harness's test onto the machine. Display fields already stored stay."""
    rows = list(m.harnesses or [])
    prior = next((h for h in rows if isinstance(h, dict) and h.get("name") == name), None)
    if prior is None:
        raise LookupError(name)
    tested = _parse_time(result.get("tested_at")) or utcnow()
    state = str(result.get("state") or "error")
    if state not in _TEST_STATES:
        state = "error"
    # The sentence a person reads. The bridge puts it on `reply` or, when that is
    # empty, on `detail` (what `gban harness test` sends). An empty one stays empty.
    text = _clip(result.get("reply") or result.get("detail"), 200)
    # `state` and `detail` on the stored row are the probe the report carried. The
    # test outcome goes to `test_state` / `reply`. Writing the test over `state`
    # would take an offered harness off the box's own AI because one test timed out.
    incoming = {**prior, "name": name, "state": state, "detail": prior.get("detail") or "",
                "tested_at": tested.isoformat(), "reply": text}
    merged = _merge_signed_in(prior, incoming)
    if "state" in prior:
        merged["state"] = prior.get("state")
    else:
        merged.pop("state", None)
    merged["detail"] = prior.get("detail") or ""
    stored = _harness(merged, bool(prior.get("same_host")))
    m.harnesses = [stored if isinstance(h, dict) and h.get("name") == name else h for h in rows]
    db.commit()
    db.refresh(m)
    return stored


def test_harness(db: Session, user, row_id: str, name: str) -> dict:
    """Run `name`'s test through this machine's bridge, or say the bridge cannot be reached.

    A refused connection returns at once and leaves the last stored result alone.
    Silence for WEB_TEST_TIMEOUT is recorded as `error` with "no reply from the machine".
    A result keeps the bridge's `tested_at` and the time this box received it.
    """
    name = _clip(name, 40)
    if not name:
        raise LookupError(name)
    m = db.get(Machine, row_id)
    if m is None or m.user_id != user.id:
        raise LookupError(row_id)
    rows = _harness_rows(m)
    if not any(h.get("name") == name for h in rows):
        raise LookupError(name)
    if not _bridge_reachable(m, rows):
        return _unreachable(name, "the harness bridge on this machine is not reachable from here")
    token = secrets.decrypt(m.bridge_token) if m.bridge_token else ""
    if not token:
        return _unreachable(name, "no bridge token is held for this machine")
    try:
        body = _call_bridge(token, name)
    except BridgeRefused as exc:
        return _unreachable(name, f"bridge connection refused: {exc}")
    except BridgeSilent:
        body = {"state": "error", "reply": "", "detail": NO_REPLY_FROM_MACHINE,
                "seconds": WEB_TEST_TIMEOUT}
    stored = _store_web_test(db, m, name, body)
    # The reply is the test. `stored["detail"]` is still the probe's sentence, and
    # returning that here would show the old probe line as this test's result.
    shown = stored.get("reply") or ""
    return {"reachable": True, "name": name,
            "state": stored.get("test_state") or "error",
            "reply": shown,
            "detail": shown,
            "tested_at": stored.get("tested_at"),
            "received_at": stored.get("received_at"),
            "seconds": body.get("seconds") or 0,
            "command": harness_test_command(name)}


def _host_addresses() -> set[str]:
    """Addresses the server's own host reaches this process from: inside a container that is
    the default gateway (Linux Docker bridge), and the names Docker Desktop publishes for the
    host: `host.docker.internal`, and `gateway.docker.internal` — the address a connection from
    the host to a published port arrives from (192.168.65.1 on Docker Desktop for Mac). Only
    names Docker itself publishes are trusted; no address range is widened, so a LAN peer is
    still another machine (D1). On Linux Docker neither name need resolve."""
    out: set[str] = set()
    try:
        with open("/proc/net/route", encoding="ascii") as fh:
            for line in fh.readlines()[1:]:
                f = line.split()
                if len(f) > 2 and f[1] == "00000000":
                    out.add(socket.inet_ntoa(int(f[2], 16).to_bytes(4, "little")))
    except (OSError, ValueError):
        pass
    for name in ("host.docker.internal", "gateway.docker.internal"):
        try:
            out.update(i[4][0] for i in socket.getaddrinfo(name, None))
        except OSError:
            pass
    return out


def is_same_host(request) -> bool:
    """Did this report come from the machine the server runs on? Loopback, or the address the
    host has from inside this container. Anything else — a LAN peer, an unparseable peer — is
    another machine, whose harness the server can never reach (D1)."""
    host = client_ip(request)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or host in _host_addresses()


def _state(lines: list[dict]) -> str:
    if any(l["status"] == "FAIL" for l in lines):
        return "failed"
    if not lines or any(l["status"] != "PASS" for l in lines):
        return "unknown"  # nothing checked, or something could not be checked: not a pass
    return "clean"


def _shown_reply(h: dict) -> str:
    """The last result a person reads on the row.

    The offer lens overwrites `detail` with why the harness cannot be chosen for the
    box's own chat. That sentence is not the test. A stored `reply` wins. A report
    that only carried the text in `detail` — what `gban harness test` sends — is
    still a result, and an empty one stays empty rather than borrowing the offer line."""
    reply = _clip(h.get("reply"), 200)
    if reply:
        return reply
    if str(h.get("test_state") or "") in _TEST_STATES:
        return _clip(h.get("detail"), 200)
    return ""


def _state_row(h: dict, now: datetime) -> dict:
    row = {**_harness_view(h), **_signed_in_view(h, now)}
    shown = _shown_reply(h)
    if shown:
        row["reply"] = shown
    else:
        row.pop("reply", None)
    return row


def view(m: Machine) -> dict:
    rows = _harness_rows(m)
    now = utcnow()
    out = {"id": m.id, "machine_id": m.machine_id, "label": m.label, "os": m.os,
           "gban_version": m.gban_version, "gbfleet_version": m.gbfleet_version,
           "harnesses": [h["name"] for h in rows if h["installed"]],
           "harness_states": [_state_row(h, now) for h in rows],
           "state": m.state,
           "fail_count": m.fail_count, "projects": m.projects or {},
           "first_reported_at": m.first_reported_at.isoformat(),
           "last_reported_at": m.last_reported_at.isoformat(),
           "bridge_reachable": _bridge_reachable(m, rows)}
    roster = _roster_view(rows)
    if roster is not None:
        out["roster"] = roster
    return out


def list_for(db: Session, user) -> list[dict]:
    rows = db.scalars(select(Machine).where(Machine.user_id == user.id)
                      .order_by(Machine.last_reported_at.desc())).all()
    return [view(m) for m in rows]


def remove(db: Session, user, row_id: str) -> bool:
    m = db.get(Machine, row_id)
    if m is None or m.user_id != user.id:
        return False
    db.delete(m)
    db.commit()
    return True


def project_proof(db: Session, project_id: str, user_id: str | None = None) -> dict:
    """What machine reports say about `project_id`: the freshest clean machine (the proof),
    the freshest unproven one, and every machine's latest report there (`machines`, freshest
    first — the card lists each separately). `user_id` limits it to that user's machines."""
    q = select(Machine).execution_options(populate_existing=True)
    if user_id:
        q = q.where(Machine.user_id == user_id)
    best_clean = best_failed = None
    rows = []
    for m in db.scalars(q).all():
        entry = (m.projects or {}).get(project_id)
        if not entry:
            continue
        pick = (m.label or m.machine_id, entry)
        rows.append({"id": m.id, "machine": pick[0], "state": entry.get("state"),
                     "fails": entry.get("fails", 0), "unknowns": entry.get("unknowns", 0),
                     "failing": entry.get("failing", []), "at": entry["at"]})
        if entry.get("state") == "clean":
            if best_clean is None or entry["at"] > best_clean[1]["at"]:
                best_clean = pick
        elif best_failed is None or entry["at"] > best_failed[1]["at"]:
            best_failed = pick
    rows.sort(key=lambda r: r["at"], reverse=True)
    return {"clean": best_clean, "failed": best_failed, "machines": rows}
