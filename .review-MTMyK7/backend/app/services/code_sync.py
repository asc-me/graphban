"""Local→cloud code-graph push (AL-139) — the client side of the sync (cloud receiver is
AL-137, `POST /api/sync/code-graph`).

Incremental by content hash: only nodes whose describe output changed since the last confirmed
push ship. The last-pushed manifest ({path: content_hash}) lives in `CodeSyncState` and is
updated **per confirmed batch**, so an interrupted push resumes without re-sending confirmed
work (the resumability guarantee, D4). Paths removed locally are pruned on the cloud (the
staleness guard). Vectors never leave the box — the payload is summaries + hashes; the cloud
re-embeds (D1).
"""
# area: knowledge
from __future__ import annotations

import threading
from datetime import datetime

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    ApiKey, CodeNode, CodeSyncState, Membership, OrgMembership, Organization, PlatformConfig,
    Project, SyncLink, SyncProject, Team, User, utcnow,
)
from app.security import authz, secrets
from app.services import code_graph, link_device, quotas, single_row

_BATCH = 200      # nodes per request — bounds payload size and sets resumability granularity
# Edges per request. The console's POST /api/sync/code-graph refuses more than 20000 edges in
# one request with a 413 (GBC-82); one oversized request would refuse the project every push.
_EDGE_BATCH = 20000
_TIMEOUT = 30.0
_LINK_ID = "instance"  # the singleton SyncLink row


class NotLinked(Exception):
    """No cloud sync target configured — a pure local-only instance never pushes (D2)."""


class ConsoleRefused(Exception):
    """The console answered a definite 4xx no (401/403/404, 400, 413...), with its reason
    (GRPH-1518, L3/L5). 408/425/429 are not a no: see `_classify`."""

    def __init__(self, reason: str, status: int = 0):
        super().__init__(reason)
        self.reason, self.status = reason, status


class ConsoleUnknown(Exception):
    """No answer we can act on: a network error, timeout, 5xx, 408/425/429 or unreadable body.
    Never a no."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ---- instance-wide cloud link (AL-141): the web-managed link + status --------------------

def get_link(db: Session) -> SyncLink | None:
    """The instance link row, or None when the box has never been linked. A row whose
    `cloud_url` is blank counts as unlinked."""
    link = db.get(SyncLink, _LINK_ID)
    return link if (link and link.cloud_url) else None


def set_link(db: Session, *, cloud_url: str, api_key: str, org: str = "") -> SyncLink:
    """Link this instance to a cloud tenant. The sync key is stored encrypted at rest and
    never read back out to the UI; a blank `api_key` on a re-link keeps the stored one so the
    redacted round-trip from the form can't wipe it. Overrides env SYNC_CLOUD_URL/KEY."""
    link, _ = single_row.get_or_insert(db, SyncLink, {"id": _LINK_ID})
    new_url = cloud_url.strip().rstrip("/")
    if new_url != link.cloud_url:
        forget_capabilities(db, link)
    link.cloud_url = new_url
    if api_key:
        link.api_key_enc = secrets.encrypt(api_key)
    link.org = org.strip()
    link.linked_at = utcnow()
    link.scan_categories = ""  # a new link has not been told what its console advertises
    db.commit()
    db.refresh(link)
    _reset_org_cache()
    # Linking turns publishing off now. The URL and branch arrive on the pull, which is not
    # done here: this call must not open a connection (every existing link test would pay it).
    from app.services import sync_storage
    sync_storage.note_link(db)
    return link


def forget_capabilities(db: Session, link: SyncLink) -> None:
    """Another console may not list what the last one did, and holds no report from this box
    (GRPH-3440): forget both capabilities, the scan categories (GRPH-3407) and what each
    project last reported. Every path to another console calls this."""
    link.scan_categories = ""
    link.triage_facts_seen = False
    link.detail_sharing_seen = False
    for mapping in db.scalars(select(SyncProject)).all():
        mapping.reported_sends = None
        mapping.reported_detail_sharing = None


def clear_link(db: Session) -> None:
    """Unlink — stops all sync. Local data (graph, manifests) is untouched; the row is
    blanked so a later re-link starts clean."""
    link = db.get(SyncLink, _LINK_ID)
    if link is not None:
        link.cloud_url = ""
        forget_capabilities(db, link)
        link.api_key_enc = ""
        link.org = ""
        link.linked_at = None
        link.scan_categories = ""
        db.commit()
    _reset_org_cache()
    from app.services import sync_storage
    sync_storage.note_unlink(db)


# ---- who may link (GRPH-1223) ------------------------------------------------------------

def box_operator_id(db: Session) -> str | None:
    """The box's first account — the operator `graphban bootstrap` or the first signup made.
    The one durable fact a self-host has about who owns the deployment: nothing else on the
    box is instance-wide (every role is a project seat, and any user may found a project)."""
    return db.scalar(select(User.id).order_by(User.created_at, User.id).limit(1))


def is_box_admin(db: Session, user: User) -> bool:
    """May this user link, re-point or unlink the whole deployment?

    Hosted: only a platform operator — a tenant must never re-point the cloud's own link.
    Self-host: the operator, or someone the operator has made owner/admin of a project the
    operator owns. "Owner of any project" is not enough: any user can create a project and
    own it, which would hand every member of the box the unlink button."""
    if settings.hosted_mode:
        return quotas.is_platform_admin(user)
    operator = box_operator_id(db)
    if operator is None or user.id == operator:
        return operator is not None
    operator_projects = select(Membership.project_id).where(
        Membership.user_id == operator, Membership.role == "owner")
    return db.scalar(
        select(Membership.project_id).where(
            Membership.user_id == user.id, Membership.role.in_(("owner", "admin")),
            Membership.project_id.in_(operator_projects),
        ).limit(1)
    ) is not None


def link_status(db: Session) -> dict:
    """Link state for the UI — the cloud URL and org label, whether a credential is set, and
    where the link comes from (db web-link vs. an env-baked link). Never leaks the key."""
    link = get_link(db)
    if link is not None:
        return {"linked": True, "source": "web", "cloud_url": link.cloud_url,
                "org": link.org, "credential_set": bool(link.api_key_enc),
                "linked_at": link.linked_at,
                "telemetry_share": bool(link.telemetry_share),
                "last_contribution_at": (link.last_contribution_at.isoformat()
                                         if link.last_contribution_at else None),
                "last_contribution_rows": link.last_contribution_rows,
                "last_floors": link.last_floors,
                "last_redacted_models": link.last_redacted_models,
                "last_snapshot_at": link.last_snapshot_at,
                "last_savings_rows": link.last_savings_rows}
    if settings.sync_cloud_url and settings.sync_api_key:
        return {"linked": True, "source": "env", "cloud_url": settings.sync_cloud_url,
                "org": "", "credential_set": True, "linked_at": None,
                "telemetry_share": False, "last_contribution_at": None,
                "last_contribution_rows": None, "last_floors": None,
                "last_redacted_models": None, "last_snapshot_at": None,
            "last_savings_rows": None}
    return {"linked": False, "source": "", "cloud_url": "", "org": "",
            "credential_set": False, "linked_at": None,
            "telemetry_share": False, "last_contribution_at": None,
            "last_contribution_rows": None, "last_floors": None,
            "last_redacted_models": None, "last_snapshot_at": None,
            "last_savings_rows": None}


def compute_diff(local: dict[str, str], pushed: dict[str, str]) -> tuple[list[str], list[str]]:
    """(changed, removed): paths whose hash is new or differs from the last push, and paths
    that were pushed before but are gone locally now."""
    changed = sorted(p for p, h in local.items() if pushed.get(p) != h)
    removed = sorted(p for p in pushed if p not in local)
    return changed, removed


def _node_payload(n) -> dict:
    return {"path": n.path, "kind": n.kind, "name": n.name, "lang": n.lang,
            "summary": n.summary, "content_hash": n.content_hash}


def _reason(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        found = data.get("reason") or data.get("error") or data.get("detail")
        if isinstance(found, str) and found:
            return found
    return f"http_{resp.status_code}"


_TRANSIENT_4XX = (408, 425, 429)  # timeout / too early / rate limit: try again, not a no


def _classify(resp: httpx.Response) -> httpx.Response:
    """Three states, never two, for EVERY status (GRPH-1518): a 2xx is returned for the
    caller to read. 408/425/429 (request timeout, too early, rate limited) and any 5xx are
    `ConsoleUnknown`: the console has not said no, only "not now", so the next push re-asks.
    Every other 4xx (401/403/404, and 400/409/413/422...) is `ConsoleRefused` with the
    console's reason: a definite answer about this request. Anything else (1xx, an
    unfollowed 3xx) is `ConsoleUnknown`. No status escapes as `httpx.HTTPStatusError`."""
    code = resp.status_code
    if 200 <= code < 300:
        return resp
    if code in _TRANSIENT_4XX:
        raise ConsoleUnknown(f"the console answered {code} ({_reason(resp)})")
    if 400 <= code < 500:
        raise ConsoleRefused(_reason(resp), code)
    raise ConsoleUnknown(f"the console answered {code}")


def _send(method: str, url: str, headers: dict, *, body: dict | None = None,
          timeout: float = _TIMEOUT) -> httpx.Response:
    try:
        if method == "GET":
            resp = httpx.get(url, headers=headers, timeout=timeout)
        else:
            resp = httpx.post(url, json=body, headers=headers, timeout=timeout)
    except (httpx.HTTPError, OSError) as e:
        raise ConsoleUnknown(f"could not reach {url.split('/api/')[0]}: {e.__class__.__name__}")
    return _classify(resp)


def _post(url: str, api_key: str, body: dict, headers: dict | None = None) -> None:
    _send("POST", f"{url.rstrip('/')}/api/sync/code-graph",
          headers or {"X-API-Key": api_key}, body=body)


def _target(db: Session, cloud_url: str, api_key: str) -> tuple[str, str]:
    """Resolve the cloud target, most-specific first: explicit args (the CLI passes its
    config-file creds) → the web-managed DB link → the env link. A pure local-only instance
    matches none and never pushes (D2)."""
    if cloud_url and api_key:
        return cloud_url, api_key
    link = get_link(db)
    if link is not None:
        key = secrets.decrypt(link.api_key_enc)
        if link.cloud_url and key:
            return link.cloud_url, key
    if settings.sync_cloud_url and settings.sync_api_key:
        return settings.sync_cloud_url, settings.sync_api_key
    raise NotLinked("no cloud sync target configured — link an instance or set SYNC_CLOUD_URL / SYNC_API_KEY")


def cloud_credentials(db: Session) -> tuple[str, str] | None:
    """The link+env cloud URL and key, or None when this box has no cloud target."""
    try:
        return _target(db, "", "")
    except NotLinked:
        return None


def push(db: Session, *, project_id: str, cloud_url: str = "", api_key: str = "",
         batch_size: int = _BATCH, headers: dict | None = None) -> dict:
    """Push the local code graph for `project_id` to the linked cloud tenant, incrementally.
    `headers` replaces the `X-API-Key` auth (a deployment token push, `push_mapped`); the
    key-only rule/box tail is skipped then, since it speaks the key's protocol."""
    if headers is not None:
        url, key = cloud_url, ""
    else:
        url, key = _target(db, cloud_url, api_key)
    tail = ((lambda: {}) if headers is not None
            else (lambda: _sync_tail(db, url, key, project_id=project_id)))

    # Privacy (D8): a project can opt out of ever pushing its graph off-network.
    cfg = db.get(PlatformConfig, project_id)
    if cfg is not None and not cfg.sync_graph:
        return {"project_id": project_id, "skipped": True, "reason": "graph kept local (sync_graph off)",
                "pushed": 0, "edges": 0, **tail()}

    nodes = {n.path: n for n in code_graph.list_nodes(db, project_id)}
    local = {p: (n.content_hash or "") for p, n in nodes.items()}

    state = db.get(CodeSyncState, project_id)
    pushed = dict(state.manifest or {}) if state is not None else {}

    def save_progress() -> None:
        # The row is created here, not before the posts: an uncommitted insert held across a
        # network call would block another first push of this project (GRPH-3233).
        row, _ = single_row.get_or_insert(db, CodeSyncState, {"project_id": project_id})
        row.manifest = dict(pushed)
        row.last_synced_at = utcnow()
        db.commit()

    changed, removed = compute_diff(local, pushed)

    # GRPH-1553: an unchanged push still makes one authenticated request (an empty batch), so
    # a removed grant or seat is observed on every push instead of reading ok unseen.
    if not changed and not removed:
        _post(url, key, {"nodes": []}, headers)

    sent = 0
    for i in range(0, len(changed), batch_size):
        chunk = changed[i:i + batch_size]
        _post(url, key, {"nodes": [_node_payload(nodes[p]) for p in chunk]}, headers)
        for p in chunk:
            pushed[p] = local[p]
        save_progress()     # persist progress BEFORE the next batch → resumable
        sent += len(chunk)

    if removed:
        _post(url, key, {"remove": removed}, headers)
        for p in removed:
            pushed.pop(p, None)
        save_progress()

    # Edges are lightweight and idempotent on the cloud (upsert_edge skips dupes); push the
    # current set whenever nodes moved. Edge-level incrementality is a follow-up.
    edges_sent = 0
    if changed or removed:
        edges = code_graph.list_edges(db, project_id)
        # Batched within the console's limit (GRPH-1555). A 413 on a batch is still that
        # project's refusal, with the console's stated reason (`_classify`).
        for i in range(0, len(edges), _EDGE_BATCH):
            chunk = edges[i:i + _EDGE_BATCH]
            _post(url, key, {"edges": [{"src": e.src, "dst": e.dst, "type": e.type} for e in chunk]},
                  headers)
            edges_sent += len(chunk)

    return {"project_id": project_id, "pushed": sent, "removed": len(removed),
            "unchanged": len(local) - len(changed), "edges": edges_sent,
            **tail()}


def purge(db: Session, *, project_id: str, cloud_url: str = "", api_key: str = "") -> dict:
    """Delete this project's code graph FROM the cloud (AL-137 D8) and reset the local sync
    manifest, so a later re-enable does a clean full re-push.

    It authenticates the way the push does (GRPH-1567). Explicit args (the CLI's config-file
    key) send `X-API-Key`. A deployment link sends its own auth — the token as Bearer, else
    the migrated key — with `X-Cloud-Project` naming the project's mapped cloud project; a
    project with no mapping has nothing published and the console is not called. Otherwise
    the old key link / env sends `X-API-Key`."""
    if cloud_url and api_key:
        url, headers = cloud_url, {"X-API-Key": api_key}
    else:
        try:
            url, auth = _console_auth(db)
        except NotLinked:
            url, key = _target(db, cloud_url, api_key)
            headers = {"X-API-Key": key}
        else:
            row = link_device.mappings(db).get(project_id)
            if row is None or not row.cloud_project_id:
                return {"project_id": project_id, "skipped": True,
                        "reason": "project is not mapped to a console project"}
            headers = {**auth, "X-Cloud-Project": row.cloud_project_id}
    resp = httpx.request("DELETE", f"{url.rstrip('/')}/api/sync/code-graph",
                         headers=headers, timeout=_TIMEOUT)
    resp.raise_for_status()
    state = db.get(CodeSyncState, project_id)
    if state is not None:
        state.manifest = {}
        state.last_synced_at = utcnow()
        db.commit()
    return resp.json()


def project_states(db: Session, project_ids: list[str]) -> list[dict]:
    """Per-project sync state for the Sync/Link page: total local nodes, how many the cloud
    last confirmed, how many are pending (changed/new since the last push), the last sync
    time, whether the project opted out of pushing (`sync_graph`), and a rolled-up status.

    All derived from local truth — the manifest + current node hashes — so this reflects
    exactly what the next push would send without calling the cloud.

    Three statements for any number of projects (GRPH-1896). `GET /api/sync/status` runs on
    every page, and `CodeNode` carries an embedding: selecting the row would pull that vector
    for every node just to read `path` and `content_hash`."""
    if not project_ids:
        return []
    # Preserve the caller's order, including a repeated id. The lookups below are by id.
    ids = list(project_ids)
    local: dict[str, dict[str, str]] = {pid: {} for pid in ids}
    for project_id, path, content_hash in db.execute(
        select(CodeNode.project_id, CodeNode.path, CodeNode.content_hash)
        .where(CodeNode.project_id.in_(ids))
    ):
        local[project_id][path] = content_hash or ""
    states = {
        row.project_id: row
        for row in db.scalars(select(CodeSyncState).where(CodeSyncState.project_id.in_(ids)))
    }
    sync_graphs = dict(db.execute(
        select(PlatformConfig.project_id, PlatformConfig.sync_graph)
        .where(PlatformConfig.project_id.in_(ids))
    ).all())

    out: list[dict] = []
    for pid in ids:
        hashes = local[pid]
        state = states.get(pid)
        pushed = dict(state.manifest or {}) if state is not None else {}
        changed, removed = compute_diff(hashes, pushed)
        pending = len(changed) + len(removed)
        # A project with no platform row has not opted out. Same as `db.get` missing.
        sync_graph = sync_graphs.get(pid, True)

        if not sync_graph:
            status = "paused"
        elif not hashes:
            status = "empty"
        elif pending == 0 and pushed:
            status = "live"
        elif pushed or (state is not None and state.last_synced_at):
            status = "stale"
        else:
            status = "unsynced"

        out.append({
            "project_id": pid,
            "sync_graph": sync_graph,
            "total_nodes": len(hashes),
            "synced_nodes": len(pushed),
            "pending": pending,
            "last_synced_at": state.last_synced_at if state is not None else None,
            "status": status,
        })
    return out


# ---- project mapping and per-project push (GRPH-1518, P67 §6 L3/L4/L5) -------------------

def _console_auth(db: Session) -> tuple[str, dict]:
    """The console URL and auth headers for a deployment link: the token, else a migrated
    key (`legacy_key`). Raises `NotLinked` when the box holds neither."""
    link = db.get(SyncLink, _LINK_ID)
    if link is not None:
        base = (link.console_url or link.cloud_url or "").rstrip("/")
        token = secrets.decrypt(link.token_enc) if link.token_enc else ""
        if base and token:
            return base, {"Authorization": f"Bearer {token}"}
        key = secrets.decrypt(link.legacy_key) if link.legacy_key else ""
        if base and key:
            return base, {"X-API-Key": key}
    raise NotLinked("this box is not signed in to a console: start with POST /api/sync/link/start")


def console_projects(db: Session) -> dict:
    """The cloud projects the linked engineer can reach, read live with the token:
    `ok {projects}` (possibly empty), `refused {reason}` or `unknown {reason}`. An
    unreachable console is never an empty `ok`."""
    base, headers = _console_auth(db)
    try:
        resp = _send("GET", f"{base}/api/sync/projects", headers, timeout=_ORG_TIMEOUT)
        try:
            data = resp.json()
        except ValueError:
            data = None
        rows = data.get("projects") if isinstance(data, dict) else data
        if resp.status_code != 200 or not isinstance(rows, list):
            raise ConsoleUnknown(f"the console answered {resp.status_code} without a project list")
    except ConsoleRefused as e:
        return {"status": "refused", "reason": e.reason}
    except ConsoleUnknown as e:
        return {"status": "unknown", "reason": e.reason}
    listed = [r for r in rows if isinstance(r, dict) and r.get("id")]
    projects = [{"id": str(r["id"]), "tag": str(r.get("tag") or ""),
                 "name": str(r.get("name") or r["id"])} for r in listed]
    _refresh_tags(db, {p["id"]: p["tag"] for p in projects if p["tag"]})
    # GBC-P23 (GRPH-1978): each entry's `sync` and `home` are stored on the mapping. A
    # missing `home` stays unknown, never false: such a box pushes as it always has.
    from app.services import project_sync_lifecycle
    project_sync_lifecycle.note_console_choice(
        db, [{"id": str(r["id"]), **{k: r[k] for k in ("sync", "home") if k in r}}
             for r in listed])
    return {"status": "ok", "projects": projects}


def console_project_names(db: Session) -> dict[str, str] | None:
    """Cloud project id -> the exact name the console holds, for the projects this box's token
    reaches; None when the console did not answer with a list. Unlike `console_projects` it
    stores nothing: naming a push must not change a project's tag or sync choice."""
    base, headers = _console_auth(db)
    try:
        resp = _send("GET", f"{base}/api/sync/projects", headers, timeout=_ORG_TIMEOUT)
        data = resp.json()
    except (ConsoleRefused, ConsoleUnknown, ValueError):
        return None
    rows = data.get("projects") if isinstance(data, dict) else None
    if resp.status_code != 200 or not isinstance(rows, list):
        return None
    return {str(r["id"]): r["name"] for r in rows
            if isinstance(r, dict) and r.get("id") and isinstance(r.get("name"), str) and r["name"]}


def _refresh_tags(db: Session, tags: dict[str, str]) -> None:
    """Store the console's current tag on every mapping it names (GRPH-1562). A project the
    console did not name, or named without a tag, keeps what it had: absence is not a rename."""
    changed = False
    for row in link_device.mappings(db).values():
        tag = tags.get(row.cloud_project_id)
        if tag and row.cloud_project_tag != tag:
            row.cloud_project_tag = tag
            changed = True
    if changed:
        db.commit()


def set_project_map(db: Session, mappings: list[tuple[str, str]],
                    tags: dict[str, str] | None = None) -> None:
    """Replace the local → cloud mapping. A project left out is local only. A kept row whose
    cloud project is unchanged keeps its last result; a re-pointed one is pending again.

    `tags` maps a cloud project id to its tag, from the reachable-projects answer the mapping
    was chosen from (GRPH-1562). A row with no tag given keeps its own if its cloud project is
    unchanged, else starts at "" (`☁ ?`) until the next projects read fills it."""
    tags = {k: v for k, v in (tags or {}).items() if v}
    existing = link_device.mappings(db)
    wanted = {local: cloud for local, cloud in mappings}
    for local, row in existing.items():
        if local not in wanted:
            db.delete(row)
    for local, cloud in wanted.items():
        row = existing.get(local)
        if row is None:
            db.add(SyncProject(local_project_id=local, cloud_project_id=cloud,
                               cloud_project_tag=tags.get(cloud, "")))
            continue
        if row.cloud_project_id != cloud:
            row.cloud_project_id = cloud
            row.cloud_project_tag = ""
            # The console's choice and the stored level were the old project's.
            row.console_sync = row.console_home = row.reported_sync = None
            row.share_details = False  # an admin's yes was for the old console project (GRPH-3481)
            row.last_push_at = row.last_push_result = row.last_push_reason = None
        if cloud in tags:
            row.cloud_project_tag = tags[cloud]
    db.commit()


def _store_result(row: SyncProject, result: str, reason: str | None) -> None:
    row.last_push_at, row.last_push_result, row.last_push_reason = utcnow(), result, reason


def _link_refusal(e: ConsoleRefused, auth: dict) -> str | None:
    """The reason a refusal refuses the whole link, else None (one project's no).

    A 401 `seat_removed` / `token_revoked` is the credential's. On a migrated key link
    (`X-API-Key` auth) ANY 401 is the key's: the key is the link's only credential and has no
    per-project grant to be missing, so it is stored as `key_refused` (the console's own words
    ride along as `console_reason`)."""
    if e.reason in link_device.LINK_REFUSALS:
        return e.reason
    if e.status == 401 and "X-API-Key" in auth:
        return link_device.KEY_REFUSED
    return None


def push_mapped(db: Session) -> list[dict]:
    """Push every mapped project and return a result per project (box admin's trigger).

    `done {nodes, edges}` / `refused {reason}` / `unknown {reason}`, each stored on its
    `sync_project` row. One project's refusal never stops the others. A 401 `seat_removed` or
    `token_revoked` is the credential's, not the project's: the whole link is refused, so
    every mapped project is stored refused with that reason (L5); so is any 401 on a migrated
    key (`_link_refusal`). Mappings are never touched
    here, so after a takeover each one is re-checked by this next push."""
    base, auth = _console_auth(db)
    results: list[dict] = []
    rows = sorted(link_device.mappings(db).values(), key=lambda m: m.local_project_id)
    for i, row in enumerate(rows):
        headers = {**auth, "X-Cloud-Project": row.cloud_project_id} if row.cloud_project_id else auth
        try:
            out = push(db, project_id=row.local_project_id, cloud_url=base, headers=headers)
            _store_result(row, "ok", None)
            results.append({"project_id": row.local_project_id, "status": "done",
                            "nodes": out.get("pushed", 0), "edges": out.get("edges", 0),
                            "at": row.last_push_at})
        except ConsoleRefused as e:
            db.rollback()
            reason = _link_refusal(e, auth)
            if reason is not None:
                for r in rows:
                    _store_result(r, "refused", reason)
                db.commit()
                return [{"project_id": r.local_project_id, "status": "refused",
                         "reason": reason, "console_reason": e.reason, "at": r.last_push_at}
                        for r in rows]
            _store_result(row, "refused", e.reason)
            db.commit()
            results.append({"project_id": row.local_project_id, "status": "refused",
                            "reason": e.reason, "at": row.last_push_at})
        except ConsoleUnknown as e:
            db.rollback()
            _store_result(row, "unknown", e.reason)
            db.commit()
            results.append({"project_id": row.local_project_id, "status": "unknown",
                            "reason": e.reason, "at": row.last_push_at})
        else:
            db.commit()
    if any(r["status"] == "done" for r in results):
        refresh_missing_tags(db)
    # The stack report goes after the other per-project pushes, once per mapped project, on
    # every sync (GRPH-P155 S2). Its outcome rides that project's result; it never changes
    # the project's own status.
    stack = {s["project_id"]: s for s in _send_stack_on_sync(db, base, auth, rows)}
    for r in results:
        if r["project_id"] in stack:
            r["stack"] = stack[r["project_id"]]
    return results


def refresh_missing_tags(db: Session) -> None:
    """Fill the tag of every mapping that has none from one projects read (GRPH-1568).

    A mapping made by the old-key migration or by `graphban link --project` can start with
    no tag, and only the reachable-projects read stores one; a box that only ever pushes
    would sit at `☁ ?` for good. One GET, only when a tag is missing; a refused or
    unreachable answer leaves every tag as it was (the push result is already stored)."""
    if not any(not m.cloud_project_tag for m in link_device.mappings(db).values()):
        return
    try:
        console_projects(db)
    except NotLinked:
        pass


# ---- org overview (GRPH-1223): the Organization window ----------------------------------

_ORG_TTL = 30.0          # seconds a fetched overview is served without asking the cloud again
_ORG_TIMEOUT = 3.0       # the window must not hang on a cloud that is down
_ORG_GITOPS_COLUMNS = (
    "gitops_base_branch", "gitops_no_push_to_base", "gitops_branch_name_pattern",
    "gitops_pr_title_pattern", "gitops_reviewer_bar", "gitops_version_scheme",
    "gitops_release_defined_in", "gitops_merge_method", "gitops_model",
)

# Process-local, keyed on the link it was fetched through so a re-link never serves the old
# org. `last` survives a failed fetch: it is the "last known identity" the window keeps
# showing while `unreachable_since` says how long it has been stale.
_org_lock = threading.Lock()
_org_cache: dict = {}


def _reset_org_cache() -> None:
    with _org_lock:
        _org_cache.clear()


def cloud_org_overview(db: Session, key: ApiKey) -> dict | None:
    """CLOUD side: the org a sync credential pushes into, as the linked box's window shows it.

    The org is resolved from the credential's project, never from the request (the same
    tenant-safety as ingest). None when the credential's project belongs to no org — a
    cloud that is itself a self-host has nothing to show. Deployments group sync keys by
    name, because one key is one deployment and its name is the only identity stored."""
    from app.services import galaxy as galaxy_svc  # galaxy imports items → avoid a cycle

    targets = authz.key_sync_ids(db, key)
    project = db.get(Project, targets[0]) if targets else None
    org = db.get(Organization, project.org_id) if project is not None and project.org_id else None
    if org is None:
        return None

    from app.services import rules_org  # rules_org imports rule_toggles → keep lazy

    published = rules_org.published_decisions(db, org.id)
    groups: dict[str, dict] = {}
    for d in galaxy_svc.deployments(db, org.id):
        if d["revoked"]:
            continue
        g = groups.setdefault(d["label"], {"name": d["label"], "projects": set(),
                                           "here": False, "last_sync_at": None,
                                           "rules": None})
        if g["rules"] is None:
            g["rules"] = rules_org.box_rule_state(db, d["credential_id"], published)
        g["projects"].add(d["project_id"])
        g["here"] = g["here"] or d["credential_id"] == key.id
        if d["last_push_at"] and (g["last_sync_at"] is None or d["last_push_at"] > g["last_sync_at"]):
            g["last_sync_at"] = d["last_push_at"]
    deployments = [{**g, "projects": len(g["projects"])} for g in groups.values()]

    count = lambda model: db.scalar(  # noqa: E731
        select(func.count()).select_from(model).where(model.org_id == org.id)) or 0
    return {
        "org": {"name": org.name, "host": org.public_host, "plan": org.plan},
        "role": authz.org_role(db, key.user_id, org.id),
        "counts": {
            "members": count(OrgMembership),
            "teams": count(Team),
            "policy_rules": sum(getattr(org, c) is not None for c in _ORG_GITOPS_COLUMNS),
            "deployments": len(deployments),
        },
        "deployments": deployments,
    }


def fetch_org_overview(url: str, key: str) -> dict:
    """GET {cloud}/api/sync/org-overview. Raises `ConsoleRefused` (a definite 4xx, with the
    console's reason) or `ConsoleUnknown` (network error, timeout, 408/425/429, 5xx,
    unreadable answer; see `_classify`);
    a failure is no longer one undifferentiated None (GRPH-1518). `org_overview` is the
    caller that decides what an unreachable cloud looks like."""
    resp = _send("GET", f"{url.rstrip('/')}/api/sync/org-overview", {"X-API-Key": key},
                 timeout=_ORG_TIMEOUT)
    try:
        body = resp.json() if resp.status_code == 200 else None
    except ValueError:
        body = None
    if not (isinstance(body, dict) and isinstance(body.get("org"), dict)):
        raise ConsoleUnknown(f"the console answered {resp.status_code} without an overview")
    return body


def _local_last_sync(db: Session) -> datetime | None:
    return db.scalar(select(func.max(CodeSyncState.last_synced_at)))


def org_overview(db: Session) -> dict:
    """BOX side: the Organization window. Unlinked is `{"linked": False}` and nothing else.

    Fetched from the linked tenant and cached `_ORG_TTL` seconds. On a failed fetch:
    `reachable: False`, `unreachable_since` (the first failure, held until a fetch succeeds),
    the last known identity and role, and **null counts** — the last numbers are not
    presented as current. Deployments keep their last known names with null figures, except
    this one's `last_sync_at`, which is read from this box's own sync state."""
    status = link_status(db)
    if not status["linked"]:
        return {"linked": False}
    creds = cloud_credentials(db)
    if creds is None:  # a web link whose key could not be decrypted
        return {"linked": False}
    url, key = creds
    ident = (url, str(status.get("linked_at") or ""))
    now = utcnow()

    with _org_lock:
        cached = dict(_org_cache) if _org_cache.get("ident") == ident else {}
    fresh = (cached.get("ok") and cached.get("fetched_at")
             and (now - cached["fetched_at"]).total_seconds() < _ORG_TTL)
    if fresh:
        body = cached["last"]
    else:
        try:
            body = fetch_org_overview(url, key)
        except (ConsoleRefused, ConsoleUnknown):
            body = None
        with _org_lock:
            if _org_cache.get("ident") != ident:
                _org_cache.clear()
                _org_cache["ident"] = ident
            if body is not None:
                _org_cache.update(ok=True, last=body, fetched_at=now, unreachable_since=None)
            else:
                _org_cache["ok"] = False
                _org_cache["unreachable_since"] = _org_cache.get("unreachable_since") or now
            cached = dict(_org_cache)

    if body is not None:
        return {"linked": True, "reachable": True, "unreachable_since": None,
                "fetched_at": cached.get("fetched_at"), "org": body.get("org"),
                "role": body.get("role"), "counts": body.get("counts"),
                "deployments": body.get("deployments") or []}

    last = cached.get("last") or {}
    here_sync = _local_last_sync(db)
    deployments = [
        {"name": d.get("name") or "", "projects": None, "here": bool(d.get("here")),
         "last_sync_at": here_sync if d.get("here") else None}
        for d in (last.get("deployments") or [])
    ]
    return {"linked": True, "reachable": False,
            "unreachable_since": cached.get("unreachable_since"),
            "fetched_at": cached.get("fetched_at"),
            "org": last.get("org") or {"name": status.get("org") or "", "host": None, "plan": None},
            "role": last.get("role"), "counts": None, "deployments": deployments}


# ---- pulling the org's rule decisions (GRPH-1297) ----------------------------------------

def _push_box_on_sync(db: Session, url: str, key: str) -> dict:
    """The org-view push rides this same sync, once, after the graph batches. A refusal or a
    network error is reported here and retried on the next sync; neither fails the graph push."""
    from app.services import box_push

    try:
        return box_push.push_box_view(db, cloud_url=url, api_key=key)
    except Exception as e:  # noqa: BLE001 — the graph push already landed; never undo it
        db.rollback()
        return {"pushed": False, "error": f"{type(e).__name__}: {e}"}


def _push_work_summary_on_sync(db: Session) -> dict | None:
    """The weekly work summary rides the sync right after the box push, whose receipt says
    whether the console takes it (GRPH-P121). Never fatal; None when nothing is sent."""
    from app.services import box_push

    try:
        return box_push.push_work_summary(db)
    except Exception as e:  # noqa: BLE001 — the graph push already landed; never undo it
        db.rollback()
        return {"sent": [], "error": f"{type(e).__name__}: {e}"}


def _publish_digests_on_sync(db: Session, url: str, key: str) -> dict | None:
    """Team-triage digests ride the sync too (GRPH-1678). Never fatal to the graph push.
    None when the console does not serve digests: the sync result is then unchanged."""
    from app.services import digest_publish

    try:
        return digest_publish.publish_digests(db, cloud_url=url, api_key=key)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        return {"published": [], "error": f"{type(e).__name__}: {e}"}


def _pull_triage_on_sync(db: Session, url: str, key: str) -> dict | None:
    """Console team-triage decisions (GRPH-1679). Never fatal to the graph push."""
    from app.services import triage

    try:
        out = triage.pull_decisions(db, cloud_url=url, api_key=key)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        return {"pulled": False, "error": f"{type(e).__name__}: {e}"}
    return None if out.get("pulled") is False else out


def _push_people_on_sync(db: Session, url: str, key: str) -> dict | None:
    """Assignable people for the console's `assign` (GRPH-1722). Never fatal to the graph push.
    None when the console does not serve the route: the sync result is then unchanged."""
    from app.services import triage

    try:
        return triage.push_assignable_people(db, cloud_url=url, api_key=key)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        return {"pushed": [], "error": f"{type(e).__name__}: {e}"}


def _publish_specs_on_sync(db: Session, url: str, key: str) -> dict | None:
    """Specs (PRDs) publish on the same sync (GRPH-1676). Never fatal to the graph push.
    None when the console does not serve specs: the sync result is then unchanged."""
    from app.services import spec_publish

    try:
        return spec_publish.publish_specs(db, cloud_url=url, api_key=key)
    except Exception as e:  # noqa: BLE001 — the graph push already landed; never undo it
        db.rollback()
        return {"published": [], "purged": [], "error": f"{type(e).__name__}: {e}"}


def _pull_specs_on_sync(db: Session, url: str, key: str) -> dict | None:
    """Other deployments' specs and console revisions are read on the same sync (GRPH-1677).
    Never fatal to the graph push. None when the console does not serve specs."""
    from app.services import spec_pull

    try:
        return spec_pull.pull_specs(db, cloud_url=url, api_key=key)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        return {"remote": [], "applied": [], "conflicts": [], "error": f"{type(e).__name__}: {e}"}


def _sync_choice_on_sync(db: Session) -> dict | None:
    """GBC-P23: read each project's console `sync`/`home`, then report the effective level
    wherever it moved (GRPH-1978). Before the digests and the people push, so a holder field
    rides only a level the console has stored. Never fatal; None on a box with no deployment
    credential, where there is no console choice to read."""
    from app.services import project_sync_lifecycle

    try:
        read = console_projects(db)
        if read.get("status") != "ok":
            return {"read": read.get("status"), "reason": read.get("reason")}
        return {"read": "ok", "reported": project_sync_lifecycle.report_all(db)}
    except NotLinked:
        return None
    except Exception as e:  # noqa: BLE001 — the graph push already landed; never undo it
        db.rollback()
        return {"read": "error", "error": f"{type(e).__name__}: {e}"}


def _send_stack_on_sync(db: Session, base: str, auth: dict, rows: list) -> list[dict]:
    """Each mapped project's stack report (GRPH-P155 S2). Never fatal to the sync: a failure
    is named in the result and the next sync sends again."""
    from app.services import stack_publish

    try:
        return stack_publish.send_reports(db, base, auth, rows)
    except Exception as e:  # noqa: BLE001 — the other pushes already landed; never undo them
        db.rollback()
        return [{"project_id": r.local_project_id, "status": "error",
                 "reason": f"{type(e).__name__}: {e}"} for r in rows]


def _stack_rows_for_key(db: Session, project_id: str | None) -> list:
    """The projects a sync-key box reports for: its mapped projects, else the one it is
    syncing (a key is pinned to its console project, so it needs no project header)."""
    rows = list(link_device.mappings(db).values())
    if rows or not project_id:
        return rows
    from types import SimpleNamespace

    return [SimpleNamespace(local_project_id=project_id, cloud_project_id=None)]


def _sync_tail(db: Session, url: str, key: str, *, project_id: str | None = None) -> dict:
    """Rule decisions, the org-view push, specs, then the digests. All run after any graph
    batches; the stack report goes after the other per-project pushes."""
    out = {
        "rules": _pull_rules_on_sync(db, url, key),
        "box": _push_box_on_sync(db, url, key),
    }
    summary = _push_work_summary_on_sync(db)
    if summary is not None:
        out["work_summary"] = summary
    specs = _publish_specs_on_sync(db, url, key)
    if specs is not None:
        out["specs"] = specs
    pulled = _pull_specs_on_sync(db, url, key)
    if pulled is not None:
        out["specs_pull"] = pulled
    choice = _sync_choice_on_sync(db)
    if choice is not None:
        out["project_sync"] = choice
    digests = _publish_digests_on_sync(db, url, key)
    if digests is not None:
        out["digests"] = digests
    # Before the decisions: an `assign` is checked against the list the console last received.
    people = _push_people_on_sync(db, url, key)
    if people is not None:
        out["assignable_people"] = people
    decisions = _pull_triage_on_sync(db, url, key)
    if decisions is not None:
        out["triage_decisions"] = decisions
    out["destination"] = _pull_destination_on_sync(db, url, key)
    out["stack"] = _send_stack_on_sync(db, url, {"X-API-Key": key},
                                       _stack_rows_for_key(db, project_id))
    # One push for this sync, including a rule version pulled above. The pull itself
    # does not push when it runs from here (`from_sync`), so a sync commits at most once.
    from app.services import sync_storage
    out["publication"] = sync_storage.publish_if_on(db, rules_outcome=out.get("rules"))
    return out


def _pull_destination_on_sync(db: Session, url: str, key: str) -> dict:
    """The box's sync cadence also pulls the org destination (GRPH-1761). Never fatal."""
    from app.services import sync_storage

    try:
        return sync_storage.pull_destination(db, cloud_url=url, api_key=key)
    except Exception as e:  # noqa: BLE001 — the graph push already landed; never undo it
        db.rollback()
        return {"error": f"{type(e).__name__}: {e}"}


def _pull_rules_on_sync(db: Session, url: str, key: str) -> dict:
    """Every sync (`graphban sync`, `POST /api/sync/push`) also pulls the org's rule decisions —
    that is the box's sync cadence. Never fatal to the push: a failure is reported in the
    result and the next sync tries again."""
    try:
        return pull_rule_decisions(db, cloud_url=url, api_key=key, from_sync=True)
    except Exception as e:  # noqa: BLE001 — the graph push already landed; never undo it
        db.rollback()
        return {"pulled": False, "error": f"{type(e).__name__}: {e}"}


def pull_rule_decisions(db: Session, *, cloud_url: str = "", api_key: str = "",
                        from_sync: bool = False) -> dict:
    """BOX: pull the org's published rule decisions, apply them, then report the version
    applied. The box initiates both calls; the cloud never reaches in. The report is retried
    on the next pull if it failed, so the cloud never shows a version the box did not apply."""
    from app.models import RuleDecisionPull
    from app.services import rules_org

    def _done(out: dict, *, changed: bool = False) -> dict:
        # The sync tail pushes once for the whole sync. A direct pull pushes only when
        # the applied version moved. Either way the outcome is remembered first.
        if not from_sync:
            from app.services import sync_storage
            sync_storage.note_rule_pull(db, out)
            if changed:
                sync_storage.publish_if_on(db)
        return out

    url, key = _target(db, cloud_url, api_key)
    base, headers = url.rstrip("/"), {"X-API-Key": key}
    resp = httpx.get(f"{base}/api/sync/rule-decisions", headers=headers, timeout=_TIMEOUT)
    if resp.status_code == 404:
        return _done({"pulled": False, "reason": "no organization for this credential"})
    resp.raise_for_status()
    record = resp.json()
    # Contract v2 (per-project profile applies): ask for it only when the console advertises it,
    # so a console without v2 is pulled exactly as before.
    if _advertises_v2(record):
        resp = httpx.get(f"{base}/api/sync/rule-decisions", params={"contract": 2},
                         headers=headers, timeout=_TIMEOUT)
        resp.raise_for_status()
        record = resp.json()
    # Nothing published yet: version is null, not "0". Do not apply and do not report.
    if not isinstance(record, dict) or record.get("version") is None:
        return _done({"pulled": False, "reason": "nothing published"})
    pull = db.get(RuleDecisionPull, "instance")
    changed = pull is None or pull.applied_version != record.get("version")
    if changed:
        pull = rules_org.apply_decisions(db, record)
    per_project = None
    if isinstance(record.get("project_profiles"), list) and (changed or not pull.reported):
        # A version applied earlier whose report failed: rebuild its per-project report
        # without re-applying, so the retried report is the one the first would have been.
        per_project = rules_org.apply_project_profiles(
            db, record["project_profiles"], report_only=not changed)
    body = {"org_id": pull.org_id, "version": pull.applied_version}
    if per_project is not None:
        body["project_profiles_applied"] = per_project["applied"]
        body["not_on_box"] = per_project["not_on_box"]
    try:
        httpx.post(f"{base}/api/sync/rule-decisions/applied", headers=headers, timeout=_TIMEOUT,
                   json=body).raise_for_status()
        pull.reported = True
        db.commit()
    except (httpx.HTTPError, OSError):
        pass  # reported stays False; the next pull reports it
    out = {"pulled": True, "version": pull.applied_version, "changed": changed,
           "reported": pull.reported}
    if per_project is not None:
        out.update(project_profiles_applied=per_project["applied"],
                   not_on_box=per_project["not_on_box"],
                   project_profiles_refused=per_project["refused"])
    return _done(out, changed=changed)


def _advertises_v2(record: object) -> bool:
    """The console names the rule-decision contracts it serves; absent means v1 only."""
    if not isinstance(record, dict):
        return False
    c = record.get("contracts", record.get("contract"))
    return 2 in c if isinstance(c, list) else c == 2
