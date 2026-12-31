"""In-process console for the project-sync contract (GRPH-P89 S0).

Other P89 items drive ``app.services.project_sync_client`` against
``FakeConsole.transport()``. The fake is the contract, not a stub that answers
200 to everything: it stores entities, refuses a single entity without failing
the batch, injects 429 and timeouts, answers 422 for an unknown contract major,
403 ``not_home``, 200 ``adopted`` after a revoked home, and serves the proposal
queue with an ETag and a cursor.

Unlink is not a client call. ``revoke`` is the console noticing a revoked
deployment: it closes that deployment's open proposals as ``refused: box unlinked``.
"""
from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx
import yaml

from app.services.project_sync_client import (
    CONTRACT, ENTITY_TYPES, MAX_ENTITY_BYTES, OUTCOME_STATUSES,
)

#: The console's pull row (graphban-control docs/contract.md, Proposals): flat, and
#: ``target_type`` / ``target_id`` / ``base_version`` are omitted when null, as the
#: console's ``toMember`` omits them. GRPH-1842: this fake once served a nested
#: ``target`` / ``proposer``, so the box read a shape the real console never sends.
_PUBLIC = ("id", "kind", "target_type", "target_id", "base_version", "payload",
           "proposer_label", "created_at")
_OMIT_WHEN_NULL = ("target_type", "target_id", "base_version")


_SENDS = ("triage_facts", "detail_sharing", "answer_decision")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


#: ``Number.MAX_SAFE_INTEGER``. The console's ``classifyEntity`` requires
#: ``Number.isSafeInteger(version) && version >= 0``, so ``2^53`` is already invalid.
MAX_SAFE_VERSION = 2**53 - 1


def _safe_version(value: object) -> bool:
    return _is_int(value) and 0 <= value <= MAX_SAFE_VERSION


def _canonical(entity: dict) -> bytes | None:
    try:
        return json.dumps(entity, separators=(",", ":"), sort_keys=True).encode()
    except (TypeError, ValueError):
        return None


@dataclass
class _Deployment:
    token: str
    engineer: str
    label: str
    revoked: bool = False


@dataclass
class _Replica:
    cloud_project_id: str
    tag: str
    name: str
    home_token: str
    engineer: str
    owner_label: str
    entities: dict = field(default_factory=dict)
    revision: int = 1
    #: GBC-P23. Non-home deployments that can reach this project: token -> True.
    members: dict = field(default_factory=dict)
    #: The console's ``sync`` choice per deployment token (``full``/``summaries``/None).
    choice: dict = field(default_factory=dict)
    #: Tokens whose ``GET /api/sync/projects`` entry leaves ``home`` out (an older console).
    home_omitted: set = field(default_factory=set)
    #: The effective level each deployment last reported. Absent is "never reported".
    effective: dict = field(default_factory=dict)
    #: A non-home deployment's own ``item`` rows: token -> {(type, id): entity}.
    box_entities: dict = field(default_factory=dict)


class FakeConsole:
    """One console. Register every deployment the box will present before calling."""

    def __init__(self, *, max_entity_bytes: int = MAX_ENTITY_BYTES):
        self.max_entity_bytes = max_entity_bytes
        self.requests: list[dict] = []
        self.last_status: int | None = None
        self._deployments: dict[str, _Deployment] = {}
        self._by_tag: dict[str, _Replica] = {}
        self._by_id: dict[str, _Replica] = {}
        self._proposals: dict[str, dict] = {}
        self._outcomes: dict[str, dict] = {}
        self._ids = 0
        self._proposal_seq = 0
        self._raise: BaseException | None = None
        self._status: int | None = None
        self._retry_after: int | None = None
        #: Next project-entities POST answers 422 naming this field (GRPH-3440).
        self._entities_field: str | None = None
        #: GBC-P23. What the box-push receipt lists in ``capabilities``.
        self.receipt_capabilities: list[str] = []
        #: What ``GET /api/config`` advertises.
        self.features: dict = {"item_digests": True}
        #: Every ``POST /api/sync/project-sync`` the console stored: (token, project, level).
        self.effective_reports: list[tuple[str, str, str]] = []
        #: GRPH-3440: every report body stored, as (token, project, body), and the last
        #: ``sends`` / ``detail_sharing`` per (token, project): None when not reported.
        self.report_bodies: list[tuple[str, str, dict]] = []
        self.reported: dict[tuple[str, str], dict] = {}
        #: Every 403/422 answered, as (path, status, detail, field).
        self.refusals: list[tuple[str, int, str, str | None]] = []
        #: Accepted bodies: digests by (token, project name), people by (token, project name).
        self.digests: dict = {}
        self.people: dict = {}
        #: Every body the console accepted (digest rows and entities), for leak checks.
        self.accepted_bodies: list = []
        #: GRPH-P129: the spec-sync console, protocol 2 (``SpecConsole`` below).
        self.specs = SpecConsole(self)

    def add_deployment(self, token: str, *, engineer: str, label: str,
                       revoked: bool = False) -> None:
        """A deployment the console will recognise. ``engineer`` is what adopt
        compares; ``label`` is the ``owner_label`` a ``tag_taken`` names."""
        self._deployments[token] = _Deployment(token, engineer, label, revoked)

    def revoke(self, token: str) -> None:
        """The deployment's credential is revoked. Open proposals on replicas it
        still homes close as ``refused: box unlinked``. A later ``register_project``
        from the same engineer adopts the replica; this method is not a wire call."""
        dep = self._deployments.get(token)
        if dep is None:
            raise KeyError(token)
        dep.revoked = True
        for replica in self._by_id.values():
            if replica.home_token != token:
                continue
            self._close_open(replica, reason="box unlinked")

    def enqueue_proposal(self, cloud_project_id: str, *, kind: str,
                         target: dict | None, base_version: int | None, payload: dict,
                         proposer: dict) -> dict:
        """A cloud member's proposal, waiting for the box to pull it.

        ``target`` is ``{type, id}`` and ``proposer`` is ``{label, ...}`` for the
        test's convenience. On the wire they become the console's flat
        ``target_type`` / ``target_id`` / ``proposer_label``.
        """
        replica = self._require_replica(cloud_project_id)
        self._proposal_seq += 1
        replica.revision += 1
        target = target if isinstance(target, dict) else {}
        proposal = {
            "id": f"pr{self._proposal_seq}",
            "kind": kind,
            "target_type": target.get("type"),
            "target_id": target.get("id"),
            "base_version": base_version,
            "payload": dict(payload),
            "proposer_label": str(proposer.get("label") or ""),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "_seq": self._proposal_seq,
            "_open": True,
            "_project": cloud_project_id,
        }
        self._proposals[proposal["id"]] = proposal
        return self._public(proposal)

    # ---- GBC-P23 setup (not wire calls) -------------------------------------------------

    def set_choice(self, cloud_project_id: str, token: str, sync: str | None, *,
                   omit_home: bool = False) -> None:
        """The console's ``sync`` choice for this deployment on this project."""
        replica = self._require_replica(cloud_project_id)
        replica.choice[token] = sync
        if omit_home:
            replica.home_omitted.add(token)
        else:
            replica.home_omitted.discard(token)

    def share(self, cloud_project_id: str, token: str, *, sync: str | None = None) -> None:
        """``token`` can reach the project without being its home (a team member's box)."""
        replica = self._require_replica(cloud_project_id)
        replica.members[token] = True
        replica.choice[token] = sync

    def box_entities(self, cloud_project_id: str, token: str) -> list[dict]:
        replica = self._require_replica(cloud_project_id)
        return list(replica.box_entities.get(token, {}).values())

    def install(self, monkeypatch) -> "FakeConsole":
        """Route the box's module-level ``httpx`` calls (digests, people, box push, the
        projects read) and every ``httpx.Client`` through this console."""
        real_client = httpx.Client
        transport = self.transport()

        def _client(*args, **kwargs):
            if kwargs.get("transport") is None:
                kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        def _call(method):
            def call(url, **kwargs):
                kwargs.pop("timeout", None)
                with real_client(transport=transport) as c:
                    return c.request(method, url, **kwargs)
            return call

        def _request(method, url, **kwargs):
            return _call(method)(url, **kwargs)

        monkeypatch.setattr(httpx, "Client", _client)
        monkeypatch.setattr(httpx, "get", _call("GET"))
        monkeypatch.setattr(httpx, "post", _call("POST"))
        monkeypatch.setattr(httpx, "request", _request)
        return self

    def entities(self, cloud_project_id: str) -> list[dict]:
        replica = self._require_replica(cloud_project_id)
        return list(replica.entities.values())

    def outcome_for(self, proposal_id: str) -> dict | None:
        stored = self._outcomes.get(proposal_id)
        return dict(stored) if stored is not None else None

    def timeout_once(self) -> None:
        """The next call raises ``httpx.ReadTimeout`` before any status."""
        self._raise = httpx.ReadTimeout("timed out")

    def fail_once(self, exc: BaseException) -> None:
        self._raise = exc

    def status_once(self, code: int) -> None:
        """The next call answers this status with an empty JSON object."""
        self._status = code

    def retry_after_once(self, seconds: int) -> None:
        """The next call answers 429 with ``Retry-After: seconds``."""
        self._retry_after = seconds

    def refuse_entities_once(self, field: str) -> None:
        """The next ``POST /api/sync/project-entities`` answers 422 naming ``field``."""
        self._entities_field = field

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append({
            "method": request.method,
            "path": request.url.path,
            "headers": {k.lower(): v for k, v in request.headers.items()},
            "params": dict(request.url.params),
        })
        if self._raise is not None:
            exc, self._raise = self._raise, None
            raise exc
        if self._status is not None:
            code, self._status = self._status, None
            return self._respond(code, json={})
        if self._retry_after is not None:
            seconds, self._retry_after = self._retry_after, None
            return self._respond(429, headers={"Retry-After": str(seconds)})
        path = request.url.path
        if path == "/api/config" and request.method == "GET":
            return self._respond(200, json={"features": dict(self.features)})
        token, missing = self._token(request)
        if missing is not None:
            if self.specs.marks(request):
                # Section 2: a protocol 2 console marks every answer on these routes,
                # its auth refusals included.
                missing.headers["X-Spec-Protocol"] = "2"
            return missing
        # The legacy-key routes the box posts without X-Sync-Contract.
        if path == "/api/sync/item-digests" and request.method == "POST":
            return self._digests(request, token)
        if path == "/api/sync/item-digests" and request.method == "DELETE":
            return self._respond(200, json={"deleted": True})
        if path == "/api/sync/assignable-people" and request.method == "POST":
            return self._people_call(request, token)
        if path == "/api/sync/box-push" and request.method == "POST":
            return self._respond(200, json={"capabilities": list(self.receipt_capabilities)})
        if path == "/api/sync/projects" and request.method == "GET":
            return self._projects(token)
        # GRPH-P129: spec sync is selected by X-Spec-Protocol, not X-Sync-Contract.
        if path == "/api/sync/specs" or path.startswith("/api/sync/specs/"):
            return self.specs.handle(request, token)
        refused = self._contract_header(request)
        if refused is not None:
            return refused
        if path == "/api/sync/contract" and request.method == "GET":
            return self._respond(200, json={"version": CONTRACT})
        if path == "/api/sync/projects" and request.method == "POST":
            return self._register(request, token)
        if path == "/api/sync/project-sync" and request.method == "POST":
            return self._project_sync(request, token)
        if path == "/api/sync/project-entities" and request.method == "POST":
            if self._entities_field is not None:
                field, self._entities_field = self._entities_field, None
                return self._problem(422, f"{field} is not accepted", field=field)
            return self._push(request, token)
        if path == "/api/sync/project-entities" and request.method == "DELETE":
            return self._purge(request, token)
        if path == "/api/sync/proposals" and request.method == "GET":
            return self._pull(request, token)
        if path == "/api/sync/proposals/outcomes" and request.method == "POST":
            return self._outcomes_call(request, token)
        return self._problem(404, "not_found")

    # ---- routing ------------------------------------------------------------------------

    def _token(self, request: httpx.Request) -> tuple[str, httpx.Response | None]:
        auth = request.headers.get("authorization", "")
        if auth[:7].lower() == "bearer ":
            token = auth[7:].strip()
        else:
            token = request.headers.get("x-api-key", "").strip()
        if not token:
            return "", self._problem(401, "unauthorized")
        dep = self._deployments.get(token)
        if dep is None:
            return "", self._problem(401, "unauthorized")
        if dep.revoked:
            return "", self._problem(401, "token_revoked")
        return token, None

    def _contract_header(self, request: httpx.Request) -> httpx.Response | None:
        major = request.headers.get("x-sync-contract")
        pushes = request.method in ("POST", "DELETE")
        if major is None:
            if pushes:
                return self._problem(422, "contract", field="X-Sync-Contract")
            return None
        if major != CONTRACT:
            return self._problem(422, "contract", field="X-Sync-Contract")
        return None

    def _register(self, request: httpx.Request, token: str) -> httpx.Response:
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            return self._problem(422, "invalid", field="body")
        if not isinstance(body, dict):
            return self._problem(422, "invalid", field="body")
        tag, name = body.get("tag"), body.get("name")
        if not isinstance(tag, str) or not tag:
            return self._problem(422, "invalid", field="tag")
        if not isinstance(name, str):
            return self._problem(422, "invalid", field="name")
        dep = self._deployments[token]
        existing = self._by_tag.get(tag)
        if existing is None:
            self._ids += 1
            replica = _Replica(
                cloud_project_id=f"cp{self._ids}", tag=tag, name=name, home_token=token,
                engineer=dep.engineer, owner_label=dep.label,
            )
            self._by_tag[tag] = self._by_id[replica.cloud_project_id] = replica
            return self._respond(201, json={"cloud_project_id": replica.cloud_project_id, "tag": tag})
        home = self._deployments.get(existing.home_token)
        home_revoked = home is None or home.revoked
        if home_revoked and dep.engineer == existing.engineer:
            # Same replica. A fresh relink re-attaches; it does not mint a new id.
            existing.home_token = token
            existing.owner_label = dep.label
            existing.name = name
            return self._respond(200, json={
                "cloud_project_id": existing.cloud_project_id, "tag": tag, "adopted": True,
            })
        return self._problem(409, "tag_taken", owner_label=existing.owner_label)

    def _push(self, request: httpx.Request, token: str) -> httpx.Response:
        if request.headers.get("content-encoding") != "gzip":
            return self._problem(422, "invalid", field="body")
        try:
            body = json.loads(gzip.decompress(request.content))
        except (OSError, EOFError, ValueError):
            return self._problem(422, "invalid", field="body")
        if not isinstance(body, dict):
            return self._problem(422, "invalid", field="body")
        if str(body.get("contract")) != CONTRACT:
            return self._problem(422, "contract", field="contract")
        project = request.headers.get("x-cloud-project", "")
        replica = self._visible(project, token)
        if isinstance(replica, httpx.Response):
            return replica
        entities = body.get("entities")
        if not isinstance(entities, list):
            return self._problem(422, "invalid", field="entities")
        is_home = replica.home_token == token
        full = replica.effective.get(token) == "full"
        if not is_home:
            # GBC-P23 per-box items: a non-home box owns only `item` records.
            for entity in entities:
                if isinstance(entity, dict) and entity.get("type") in ("prd", "comment", "wait"):
                    return self._problem(403, "not_home")
            if not full:
                return self._problem(
                    422, "a non-home item push needs effective_sync full", field="entities")
        # Holders: exact keys, and only while the stored level for this box is `full`.
        # Checked over the whole request first: a refused request stores nothing.
        for entity in entities:
            if isinstance(entity, dict) and entity.get("type") == "item" and isinstance(
                    entity.get("body"), dict):
                problem = self._holder_problem(entity["body"], full)
                if problem is not None:
                    return problem
        # Subclasses override `_one_entity(replica, entity)`, so the per-box target rides
        # on the instance for the length of this request.
        self._target = replica.entities if is_home else replica.box_entities.setdefault(token, {})
        stored, refused = [], []
        for entity in entities:
            row, reason = self._one_entity(replica, entity)
            if reason is None:
                stored.append(row)
            else:
                refused.append({**row, "reason": reason})
        return self._respond(200, json={"stored": stored, "refused": refused})

    def _one_entity(self, replica: _Replica, entity: object) -> tuple[dict, str | None]:
        target = getattr(self, "_target", None)
        target = replica.entities if target is None else target
        if not isinstance(entity, dict):
            return {"type": "", "id": "", "version": 0}, "invalid"
        identity = {
            "type": entity.get("type") if isinstance(entity.get("type"), str) else "",
            "id": entity.get("id") if isinstance(entity.get("id"), str) else "",
            "version": entity.get("version") if _is_int(entity.get("version")) else 0,
        }
        encoded = _canonical(entity)
        if encoded is None:
            return identity, "invalid"
        # Canonical JSON, not the gzip batch. An entity that cannot fit one D11
        # batch is too_large on its own; the rest of the batch still stores.
        if len(encoded) > self.max_entity_bytes:
            return identity, "too_large"
        if identity["type"] not in ENTITY_TYPES:
            return identity, "forbidden_type"
        digest = entity.get("hash")
        if (not identity["id"] or not _safe_version(entity.get("version"))
                or not isinstance(digest, str) or not digest.startswith("sha256:")
                or digest == "sha256:" or not isinstance(entity.get("body"), dict)):
            return identity, "invalid"
        # One row per entity. A greater version replaces the body. An older or
        # equal version is acknowledged and changes nothing (GBC-P19): the
        # response still says stored, and the replica keeps the body it has.
        key = (identity["type"], identity["id"])
        current = target.get(key)
        if current is None or identity["version"] > current.get("version", -1):
            target[key] = dict(entity)
            self.accepted_bodies.append(dict(entity))
        return identity, None

    def _purge(self, request: httpx.Request, token: str) -> httpx.Response:
        project = request.url.params.get("project", "")
        replica = self._visible(project, token)
        if isinstance(replica, httpx.Response):
            return replica
        if replica.home_token != token:
            # GBC-P23: DELETE removes only the caller's own rows.
            own = replica.box_entities.pop(token, {})
            return self._respond(200, json={"deleted": len(own)})
        deleted = len(replica.entities)
        replica.entities.clear()
        self._close_open(replica, reason="project unsynced")
        return self._respond(200, json={"deleted": deleted})

    def _pull(self, request: httpx.Request, token: str) -> httpx.Response:
        project = request.url.params.get("project", "")
        replica = self._home(project, token)
        if isinstance(replica, httpx.Response):
            return replica
        etag = f'"{replica.revision}"'
        if request.headers.get("if-none-match") == etag:
            return self._respond(304, headers={"ETag": etag})
        after_raw = request.url.params.get("after", "")
        after = int(after_raw) if after_raw.isdigit() else 0
        seqs = [p["_seq"] for p in self._proposals.values() if p["_project"] == project]
        cursor = str(max(seqs) if seqs else 0)
        page = [self._public(p) for p in sorted(self._proposals.values(), key=lambda p: p["_seq"])
                if p["_project"] == project and p["_open"] and p["_seq"] > after]
        return self._respond(200, json={"cursor": cursor, "proposals": page},
                             headers={"ETag": etag})

    def _outcomes_call(self, request: httpx.Request, token: str) -> httpx.Response:
        # The console names the project on outcomes, as on every project-scoped
        # call: ``?project=`` or ``X-Cloud-Project``, else 422; home only, else 403.
        project = (request.url.params.get("project", "").strip()
                   or request.headers.get("x-cloud-project", "").strip())
        if not project:
            return self._problem(422, "project is required", field="project")
        replica = self._home(project, token)
        if isinstance(replica, httpx.Response):
            return replica
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            return self._problem(422, "invalid", field="body")
        if not isinstance(body, dict) or not isinstance(body.get("outcomes"), list):
            return self._problem(422, "invalid", field="outcomes")
        incoming = body["outcomes"]
        parsed: list[dict] = []
        for row in incoming:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
                return self._problem(422, "invalid", field="id")
            status = row.get("status")
            if status not in OUTCOME_STATUSES:
                return self._problem(422, "invalid", field="status")
            parsed.append(row)
        for row in parsed:
            prev = self._outcomes.get(row["id"])
            if prev is not None and prev["status"] != row["status"]:
                # The whole request writes nothing. A mixed batch must not land
                # the outcomes that were fine and refuse one.
                return self._problem(409, "already_resolved")
        for row in parsed:
            if row["id"] in self._outcomes:
                continue
            record = {"status": row["status"]}
            if isinstance(row.get("reason"), str):
                record["reason"] = row["reason"]
            if _is_int(row.get("current_version")):
                record["current_version"] = row["current_version"]
            self._outcomes[row["id"]] = record
            proposal = self._proposals.get(row["id"])
            if proposal is not None and proposal["_open"]:
                proposal["_open"] = False
                replica = self._by_id.get(proposal["_project"])
                if replica is not None:
                    replica.revision += 1
        return self._respond(200, json={})

    # ---- GBC-P23 routes ------------------------------------------------------------------

    def _projects(self, token: str) -> httpx.Response:
        rows = []
        for replica in self._by_id.values():
            is_home = replica.home_token == token
            if not is_home and token not in replica.members:
                continue
            row = {"id": replica.cloud_project_id, "tag": replica.tag, "name": replica.name,
                   "sync": replica.choice.get(token)}
            if token not in replica.home_omitted:
                row["home"] = is_home
            rows.append(row)
        return self._respond(200, json={"projects": rows})

    def _project_sync(self, request: httpx.Request, token: str) -> httpx.Response:
        project = request.headers.get("x-cloud-project", "")
        replica = self._visible(project, token)
        if isinstance(replica, httpx.Response):
            return replica
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            return self._problem(422, "invalid", field="body")
        level = body.get("effective_sync") if isinstance(body, dict) else None
        if level not in ("full", "summaries"):
            return self._problem(422, "effective_sync must be full or summaries",
                                 field="effective_sync")
        sends = body.get("sends")
        if "sends" in body and (not isinstance(sends, list) or len(set(sends)) != len(sends)
                                or any(x not in _SENDS for x in sends)):
            return self._problem(422, "sends names an unknown or repeated group", field="sends")
        sharing = body.get("detail_sharing")
        if "detail_sharing" in body and sharing not in ("on", "off"):
            return self._problem(422, "detail_sharing must be on or off", field="detail_sharing")
        replica.effective[token] = level
        self.effective_reports.append((token, project, level))
        self.report_bodies.append((token, project, dict(body)))
        self.reported[(token, project)] = {"sends": sends, "detail_sharing": sharing}
        return self._respond(200, json={"project_id": project, "effective_sync": level,
                                        "sends": sends, "detail_sharing": sharing})

    def _by_name(self, name: str, token: str) -> _Replica | None:
        for replica in self._by_id.values():
            if replica.name == name and (replica.home_token == token or token in replica.members):
                return replica
        return None

    def _digests(self, request: httpx.Request, token: str) -> httpx.Response:
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            return self._problem(422, "invalid", field="body")
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            return self._problem(422, "invalid", field="items")
        name = str(body.get("project") or "")
        replica = self._by_name(name, token)
        full = replica is not None and replica.effective.get(token) == "full"
        for row in body["items"]:
            if not isinstance(row, dict):
                return self._problem(422, "invalid", field="items")
            problem = self._holder_problem(row, full)
            if problem is not None:
                return problem
        self.digests[(token, name)] = list(body["items"])
        self.accepted_bodies.extend(body["items"])
        return self._respond(200, json={"record": "item_digests", "count": len(body["items"])})

    def _people_call(self, request: httpx.Request, token: str) -> httpx.Response:
        name = request.url.params.get("project", "")
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            return self._problem(422, "invalid", field="body")
        if not isinstance(body, dict) or set(body) != {"people"} or not isinstance(
                body.get("people"), list):
            return self._problem(422, "people must be a list", field="people")
        allowed = {"id", "name"}
        if "assignable_self" in self.receipt_capabilities:
            allowed = {"id", "name", "self"}
        marked = 0
        for person in body["people"]:
            if not isinstance(person, dict):
                return self._problem(422, "each person is {id, name}", field="people")
            bad = [k for k in person if k not in allowed]
            if bad:
                return self._problem(422, f"{bad[0]} is not a person field", field=bad[0])
            if not all(isinstance(person.get(k), str) and person[k].strip()
                       for k in ("id", "name")):
                return self._problem(422, "each person needs id and name", field="people")
            if "self" in person:
                if person["self"] is not True:
                    return self._problem(422, "self must be true", field="self")
                marked += 1
        if marked > 1:
            return self._problem(422, "at most one person is self", field="self")
        self.people[(token, name)] = list(body["people"])
        return self._respond(200, json={"record": "assignable_people",
                                        "count": len(body["people"])})

    def _holder_problem(self, row: dict, full: bool) -> httpx.Response | None:
        """#339 "Holders on the wire": exact keys, and only under a stored ``full``."""
        present = [k for k in ("assignee", "held_by") if k in row]
        if not present:
            return None
        if not full:
            return self._problem(422, "holder fields need effective_sync full",
                                 field=present[0])
        assignee = row.get("assignee")
        if "assignee" in row and assignee is not None:
            if not isinstance(assignee, dict) or set(assignee) != {"id", "name"}:
                return self._problem(422, "assignee is {id, name}", field="assignee")
        held = row.get("held_by")
        if "held_by" in row and held is not None:
            if not isinstance(held, dict) or not {"kind", "label"} <= set(held) or (
                    set(held) - {"kind", "label", "owner", "agent_kind"}):
                return self._problem(422, "held_by is {kind, label, owner?, agent_kind?}",
                                     field="held_by")
            if held["kind"] not in ("agent", "person"):
                return self._problem(422, "held_by.kind is agent or person", field="held_by")
            owner = held.get("owner")
            if owner is not None and (not isinstance(owner, dict) or set(owner) != {"id", "name"}):
                return self._problem(422, "held_by.owner is {id, name}", field="held_by")
        return None

    def _visible(self, project: str, token: str) -> _Replica | httpx.Response:
        replica = self._by_id.get(project)
        if replica is None or (replica.home_token != token and token not in replica.members):
            return self._problem(403, "not_home")
        return replica

    def _home(self, project: str, token: str) -> _Replica | httpx.Response:
        replica = self._by_id.get(project)
        if replica is None or replica.home_token != token:
            return self._problem(403, "not_home")
        return replica

    def _close_open(self, replica: _Replica, *, reason: str) -> None:
        closed = False
        for proposal in self._proposals.values():
            if proposal["_project"] != replica.cloud_project_id or not proposal["_open"]:
                continue
            proposal["_open"] = False
            self._outcomes[proposal["id"]] = {"status": "refused", "reason": reason}
            closed = True
        if closed:
            replica.revision += 1

    def _require_replica(self, cloud_project_id: str) -> _Replica:
        replica = self._by_id.get(cloud_project_id)
        if replica is None:
            raise KeyError(cloud_project_id)
        return replica

    def _public(self, proposal: dict) -> dict:
        return {key: proposal[key] for key in _PUBLIC
                if not (key in _OMIT_WHEN_NULL and proposal[key] is None)}

    def _respond(self, status: int, *, json: dict | None = None,
                 headers: dict | None = None) -> httpx.Response:
        self.last_status = status
        if json is None:
            return httpx.Response(status, headers=headers)
        return httpx.Response(status, json=json, headers=headers)

    def _problem(self, status: int, detail: str, **extra: str) -> httpx.Response:
        if status in (403, 422):
            path = self.requests[-1]["path"] if self.requests else ""
            self.refusals.append((path, status, detail, extra.get("field")))
        return self._respond(status, json={"detail": detail, **extra})


# ---- spec sync, protocol 2 (GRPH-P129) ---------------------------------------------------
#
# graphban-control ``docs/spec-sync-contract.md``, protocol 2 (PR #614, GBC-595). The shapes
# here are that file's, not the box's: field names, status codes, ``detail`` strings and their
# sibling fields. GRPH-1842 and GRPH-1927 passed against a box-shaped fake and never worked
# against the real console; a box shape the console would refuse must fail here too.
#
# Section numbers in comments are the contract's.

SPEC_KINDS = {"prd": "markdown", "intent": "markdown", "strategy": "markdown", "board": "yaml"}
SPEC_SINGLETONS = {"intent": "INTENT", "strategy": "STRATEGY"}
SPEC_ID_PREFIX = {"prd": "PRD", "board": "BOARD"}
SPEC_MAX_BYTES = 2 * 1024 * 1024


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class _SpecVersion:
    base_hash: str
    parent_hash: str | None
    title: str
    body: str
    grill_state: str | None
    note: str | None
    version: str | None
    published_at: str
    source: dict  # {kind, id, label} plus the token for ``is_you``; the token never leaves


@dataclass
class _Spec:
    doc_id: str
    kind: str
    format: str
    versions: list = field(default_factory=list)  # oldest first; the last is the reference
    rules: str = "reference"
    home_token: str | None = None  # ``home`` rules only (section 12)
    hold: tuple | None = None  # (token, since)

    @property
    def latest(self) -> _SpecVersion:
        return self.versions[-1]

    def held(self, base_hash: str) -> _SpecVersion | None:
        return next((v for v in self.versions if v.base_hash == base_hash), None)

    @property
    def frozen(self) -> bool:
        return self.kind == "prd" and self.latest.grill_state == "complete"


@dataclass
class _SpecProject:
    project: str
    specs: dict = field(default_factory=dict)  # doc_id -> _Spec
    next_id: dict = field(default_factory=lambda: {"prd": 0, "board": 0})
    #: (pushed doc_id, base_hash) -> the id a clash was stored under (section 5 step 5).
    renumbered: dict = field(default_factory=dict)
    #: token -> [{doc_id, base_hash}] from ``POST /api/sync/specs/held``.
    held_reports: dict = field(default_factory=dict)


class SpecConsole:
    """The console's half of spec sync, protocol 2, inside ``FakeConsole``.

    A deployment reaches a project when it was ``reach``-ed here or is home or a member of
    a replica with that cloud id. ``served=False`` is a console that predates protocol 2: no
    marker in any answer, and every call is protocol 1 (section 2).

    Protocol 1 is modelled only as far as section 12 needs it: ``prd`` only, ``home`` rules
    for a spec only protocol 1 boxes touched, ``403 not_home`` for any protocol 1 write to a
    ``reference`` spec. Pending console revisions (``/applied``) are not modelled.
    """

    def __init__(self, console: FakeConsole):
        self.console = console
        self.served = True
        #: GRPH-2531: refuse every spec call that does not carry ``X-Spec-Protocol: 2``
        #: (``400 spec_protocol_required``), so a test proves the box marks every call.
        self.require_marker = False
        self._projects: dict[str, _SpecProject] = {}
        self._reach: dict[str, set] = {}
        #: Every ``stale_base_hash`` the console recorded (section 5 step 8): token, doc_id,
        #: behind (the parent pushed), current, at, landed. Never the refused body.
        self.stale_refusals: list[dict] = []
        #: Every renumbering the console recorded (section 9): token, was, doc_id, base_hash.
        self.renumberings: list[dict] = []
        #: Every parsed ``POST /api/sync/specs/ids`` body, to check the floor the box sent.
        self.id_bodies: list[dict] = []
        #: GBC-630: the ids route honours an optional ``floor``. False is a console from
        #: before GBC-630, which ignores the field entirely (no validation, no effect).
        self.honour_floor = True
        #: Every protocol 2 push body as sent (raw bytes), to check what the box put on the wire.
        self.bodies: list[bytes] = []
        #: Every spec refusal answered: (method, path, status, body).
        self.refusals: list[tuple[str, str, int, dict]] = []

    # ---- setup (not wire calls) ---------------------------------------------------------

    def reach(self, project: str, *tokens: str) -> None:
        """``tokens`` reach ``project`` for spec sync."""
        self._reach.setdefault(project, set()).update(tokens)
        self._project(project)

    def console_edit(self, project: str, doc_id: str, *, body: str, label: str = "Pat",
                     title: str | None = None, note: str | None = None,
                     grill_state: str | None = None) -> str:
        """A person saves a version in the console. The console assigns its ``base_hash``
        (section 4), deliberately not a content hash the box could recompute."""
        spec = self._project(project).specs[doc_id]
        latest = spec.latest
        assigned = "cv_" + hashlib.sha256(
            f"{project}:{doc_id}:{len(spec.versions)}:{body}".encode()).hexdigest()[:20]
        spec.versions.append(_SpecVersion(
            base_hash=assigned, parent_hash=latest.base_hash,
            title=title if title is not None else latest.title, body=body,
            grill_state=grill_state if grill_state is not None else latest.grill_state,
            note=note, version=None, published_at=_now(),
            source={"kind": "console", "id": "console-person", "label": label, "token": None}))
        spec.rules = "reference"
        return assigned

    def console_purge(self, project: str, doc_id: str) -> None:
        """An owner or admin deletes the spec in the console (section 10)."""
        self._project(project).specs.pop(doc_id, None)

    def admin_release(self, project: str, doc_id: str) -> None:
        """An owner or admin releases the grill hold in the console (section 8)."""
        self._project(project).specs[doc_id].hold = None

    def spec(self, project: str, doc_id: str) -> _Spec | None:
        return self._project(project).specs.get(doc_id)

    def held_report(self, project: str, token: str) -> list[dict] | None:
        return self._project(project).held_reports.get(token)

    # ---- wire ---------------------------------------------------------------------------

    def marks(self, request: httpx.Request) -> bool:
        """Does this console answer ``request`` as protocol 2 (section 2)?"""
        path = request.url.path
        return (self.served and request.headers.get("x-spec-protocol") == "2"
                and (path == "/api/sync/specs" or path.startswith("/api/sync/specs/")))

    def handle(self, request: httpx.Request, token: str) -> httpx.Response:
        path, method = request.url.path, request.method
        p2 = self.served and request.headers.get("x-spec-protocol") == "2"
        if self.require_marker and request.headers.get("x-spec-protocol") != "2":
            return self._answer(False, 400, {"detail": "spec_protocol_required",
                                             "field": "X-Spec-Protocol"}, request)
        if len(request.content or b"") > SPEC_MAX_BYTES:
            return self._answer(p2, 413, {"detail": "too_large"}, request)
        project, problem = self._project_for(request, token, p2)
        if problem is not None:
            return problem
        if not p2:
            return self._protocol1(request, token, project)
        if path == "/api/sync/specs" and method == "GET":
            return self._pull(request, token, project)
        if path == "/api/sync/specs" and method == "POST":
            return self._push(request, token, project)
        if path == "/api/sync/specs" and method == "DELETE":
            return self._refuse(request, 403, "purge_in_console")
        if path == "/api/sync/specs/version" and method == "GET":
            return self._version(request, project)
        if path == "/api/sync/specs/held" and method == "POST":
            return self._held(request, token, project)
        if path == "/api/sync/specs/grill-hold" and method == "POST":
            return self._take_hold(request, token, project)
        if path == "/api/sync/specs/grill-hold" and method == "DELETE":
            return self._release_hold(request, token, project)
        if path == "/api/sync/specs/ids" and method == "POST":
            return self._ids(request, project)
        return self._answer(True, 404, {"detail": "not_found"}, request)

    # ---- section 5: push ----------------------------------------------------------------

    def _push(self, request: httpx.Request, token: str, sp: _SpecProject) -> httpx.Response:
        self.bodies.append(request.content)
        body, bad = self._json(request)
        if bad is not None:
            return bad
        v, bad = self._validate(request, body)
        if bad is not None:
            return bad
        doc_id, kind, base, parent = v["doc_id"], v["kind"], v["base_hash"], v["parent_hash"]
        spec = sp.specs.get(doc_id)
        # 2. Repeat: before the singleton refusal and before "behind".
        if spec is not None and spec.held(base) is not None:
            return self._ok(request, doc_id, base, stored=False)
        if (doc_id, base) in sp.renumbered:
            new = sp.renumbered[(doc_id, base)]
            return self._ok(request, new, base, stored=False, was=doc_id)
        # 3. Singleton: never renumbered.
        if kind in SPEC_SINGLETONS:
            canonical = SPEC_SINGLETONS[kind]
            existing = next((s for s in sp.specs.values() if s.kind == kind), None)
            if doc_id != canonical:
                return self._refuse(request, 409, "singleton_exists",
                                    doc_id=existing.doc_id if existing else canonical)
            if existing is not None and parent is None:
                return self._refuse(request, 409, "singleton_exists", doc_id=existing.doc_id)
        if spec is not None and spec.kind != kind:
            return self._refuse(request, 422, f"kind does not match {doc_id}", field="kind")
        # 4. New id.
        if spec is None:
            if parent is not None:
                return self._refuse(request, 409, "unknown_parent")
            spec = _Spec(doc_id=doc_id, kind=kind, format=v["format"])
            sp.specs[doc_id] = spec
            self._bump_ids(sp, doc_id, kind)
            self._store(sp, spec, v, token, kind)
            return self._ok(request, doc_id, base, stored=True)
        # 5. Id clash at link time.
        if parent is None:
            new = self._next_id(sp, kind)
            clash = _Spec(doc_id=new, kind=kind, format=v["format"])
            sp.specs[new] = clash
            sp.renumbered[(doc_id, base)] = new
            self.renumberings.append({"token": token, "was": doc_id, "doc_id": new,
                                      "base_hash": base})
            self._store(sp, clash, v, token, kind)
            return self._ok(request, new, base, stored=True, was=doc_id)
        # 6. A parent the console does not hold for this id.
        if spec.held(parent) is None:
            return self._refuse(request, 409, "unknown_parent")
        # 7. Grill (section 8), prd only.
        if kind == "prd":
            holder = spec.hold[0] if spec.hold else None
            if holder is not None and holder != token:
                return self._refuse(request, 409, "grill_held", by=self._by(spec.hold))
            if holder != token:
                if v["grill_state"] != spec.latest.grill_state:
                    return self._refuse(request, 409, "grill_not_held")
                if spec.frozen:
                    return self._refuse(request, 409, "spec_frozen",
                                        current_hash=spec.latest.base_hash)
        # 8. Behind: judged on parent_hash. Nothing is stored; the refusal is recorded.
        if parent != spec.latest.base_hash:
            current = spec.latest.base_hash
            self.stale_refusals.append({"token": token, "doc_id": doc_id, "behind": parent,
                                        "current": current, "at": _now(), "landed": False})
            return self._refuse(request, 409, "stale_base_hash", current_hash=current)
        # 9. Stored.
        self._store(sp, spec, v, token, kind)
        for row in self.stale_refusals:
            if row["token"] == token and row["doc_id"] == doc_id:
                row["landed"] = True
        if kind == "prd" and spec.hold and spec.hold[0] == token \
                and v["grill_state"] == "complete":
            spec.hold = None
        return self._ok(request, doc_id, base, stored=True)

    def _validate(self, request: httpx.Request, body: dict) -> tuple[dict, httpx.Response | None]:
        def bad(name: str, why: str):
            return {}, self._refuse(request, 422, why, field=name)

        doc_id, prd_id = body.get("doc_id"), body.get("prd_id")
        if doc_id is not None and prd_id is not None and doc_id != prd_id:
            return bad("doc_id", "doc_id and prd_id disagree")
        doc_id = doc_id if doc_id is not None else prd_id
        if not isinstance(doc_id, str) or not doc_id.strip():
            return bad("doc_id", "doc_id is required")
        kind = body.get("kind", "prd")
        if kind not in SPEC_KINDS:
            return bad("kind", "kind is prd, intent, strategy or board")
        fmt = body.get("format", "markdown")
        if fmt != SPEC_KINDS[kind]:
            return bad("format", f"a {kind} is {SPEC_KINDS[kind]}")
        base = body.get("base_hash")
        if not isinstance(base, str) or not base:
            return bad("base_hash", "base_hash is required")
        parent = body.get("parent_hash")
        if parent is not None and (not isinstance(parent, str) or not parent):
            return bad("parent_hash", "parent_hash is a version hash or null")
        text, md = body.get("body"), body.get("body_markdown")
        if text is not None and md is not None and text != md:
            return bad("body", "body and body_markdown disagree")
        text = text if text is not None else md
        if not isinstance(text, str):
            return bad("body", "body is required")
        if kind == "board":
            try:
                parsed = yaml.safe_load(text)
            except yaml.YAMLError:
                return bad("body", "a board body is YAML")
            if not isinstance(parsed, dict):
                return bad("body", "a board body is a YAML mapping")
            if parsed.get("kind") != "board":
                return bad("kind", "a board body carries kind: board")
            for name in ("id", "title", "state"):
                if name not in parsed:
                    return bad(name, f"a board body carries {name}")
        title = body.get("title")
        if title is not None and not isinstance(title, str):
            return bad("title", "title is a string")
        grill = body.get("grill_state")
        if grill is not None and not isinstance(grill, str):
            return bad("grill_state", "grill_state is a string or null")
        note = body.get("note")
        if note is not None and not isinstance(note, str):
            return bad("note", "note is a string")
        if kind in SPEC_SINGLETONS and parent is not None and not (note or "").strip():
            return bad("note", f"every {SPEC_SINGLETONS[kind]} version after the first has a note")
        version = body.get("version")
        if version is not None and not isinstance(version, str):
            return bad("version", "version is a string")
        return {"doc_id": doc_id, "kind": kind, "format": fmt, "base_hash": base,
                "parent_hash": parent, "body": text, "title": title or "",
                "grill_state": grill if kind == "prd" else None, "note": note,
                "version": version}, None

    def _store(self, sp: _SpecProject, spec: _Spec, v: dict, token: str, kind: str) -> None:
        dep = self.console._deployments[token]
        spec.versions.append(_SpecVersion(
            base_hash=v["base_hash"], parent_hash=v["parent_hash"], title=v["title"],
            body=v["body"], grill_state=v["grill_state"] if kind == "prd" else None,
            note=v["note"], version=v["version"], published_at=_now(),
            source={"kind": "deployment", "id": self._dep_id(token), "label": dep.label,
                    "token": token}))
        spec.rules = "reference"
        spec.home_token = None

    def _ok(self, request: httpx.Request, doc_id: str, base: str, *, stored: bool,
            was: str | None = None) -> httpx.Response:
        out = {"doc_id": doc_id, "prd_id": doc_id, "base_hash": base, "stored": stored}
        if was is not None:
            out.update(was=was, renumbered=True)
        return self._answer(True, 200, out, request)

    # ---- section 7: pull, version read, held report -------------------------------------

    def _pull(self, request: httpx.Request, token: str, sp: _SpecProject) -> httpx.Response:
        rows = [self._row(spec, token) for _, spec in sorted(sp.specs.items())]
        return self._answer(True, 200, {"project": sp.project, "protocol": 2,
                                        "specs": rows, "revisions": []}, request)

    def _row(self, spec: _Spec, token: str) -> dict:
        prd = spec.kind == "prd"
        latest = self._version_json(spec, spec.latest, token)
        latest.pop("doc_id"), latest.pop("kind"), latest.pop("format")
        latest["frozen"] = spec.frozen
        latest["grill_state"] = spec.latest.grill_state if prd else None
        if spec.format == "markdown":
            latest["body_markdown"] = spec.latest.body
        if spec.rules == "home":
            home_dep = self.console._deployments.get(spec.home_token)
            home = {"kind": "deployment", "id": self._dep_id(spec.home_token),
                    "label": home_dep.label if home_dep else "", "is_you": spec.home_token == token}
        else:
            home = {"kind": "console", "id": "console", "label": "Cloud console", "is_you": False}
        hold = None
        if prd and spec.hold:
            hold = {**self._by(spec.hold), "is_you": spec.hold[0] == token,
                    "unlinked": self._revoked(spec.hold[0])}
        return {"doc_id": spec.doc_id, "prd_id": spec.doc_id, "kind": spec.kind,
                "format": spec.format, "title": spec.latest.title, "rules": spec.rules,
                "grill_state": spec.latest.grill_state if prd else None,
                "grill_applies": prd, "frozen": spec.frozen, "grill_hold": hold,
                "home": home, "latest": latest}

    def _version_json(self, spec: _Spec, v: _SpecVersion, token: str) -> dict:
        source = {k: v.source[k] for k in ("kind", "id", "label")}
        source["is_you"] = v.source.get("token") == token and token is not None
        return {"doc_id": spec.doc_id, "kind": spec.kind, "format": spec.format,
                "base_hash": v.base_hash, "parent_hash": v.parent_hash, "title": v.title,
                "body": v.body, "note": v.note, "version": v.version,
                "published_at": v.published_at, "source": source}

    def _version(self, request: httpx.Request, sp: _SpecProject) -> httpx.Response:
        params = request.url.params
        for name in ("doc_id", "base_hash"):
            if not params.get(name):
                return self._refuse(request, 422, f"{name} is required", field=name)
        spec = sp.specs.get(params["doc_id"])
        held = spec.held(params["base_hash"]) if spec else None
        if held is None:
            return self._answer(True, 404, {"detail": "not_found"}, request)
        token, _ = self.console._token(request)
        return self._answer(True, 200, self._version_json(spec, held, token), request)

    def _held(self, request: httpx.Request, token: str, sp: _SpecProject) -> httpx.Response:
        body, bad = self._json(request)
        if bad is not None:
            return bad
        rows = body.get("specs")
        if not isinstance(rows, list):
            return self._refuse(request, 422, "specs is required", field="specs")
        clean = []
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"doc_id", "base_hash"}:
                return self._refuse(request, 422, "each spec is {doc_id, base_hash}",
                                    field="specs")
            spec = sp.specs.get(row["doc_id"]) if isinstance(row["doc_id"], str) else None
            if spec is None:
                return self._refuse(request, 422, f"{row['doc_id']} is not held",
                                    field="doc_id")
            if not isinstance(row["base_hash"], str) or spec.held(row["base_hash"]) is None:
                return self._refuse(request, 422, f"{row['base_hash']} is not held for "
                                    f"{row['doc_id']}", field="base_hash")
            clean.append(dict(row))
        sp.held_reports[token] = clean
        return self._answer(True, 200, {"recorded": len(clean)}, request)

    # ---- section 8: grill hold ----------------------------------------------------------

    def _hold_target(self, request: httpx.Request, sp: _SpecProject, doc_id: object):
        if not isinstance(doc_id, str) or not doc_id:
            return None, self._refuse(request, 422, "doc_id is required", field="doc_id")
        spec = sp.specs.get(doc_id)
        if spec is None or spec.kind != "prd":
            return None, self._refuse(request, 422, "a grill hold is on a prd", field="doc_id")
        return spec, None

    def _take_hold(self, request: httpx.Request, token: str, sp: _SpecProject) -> httpx.Response:
        body, bad = self._json(request)
        if bad is not None:
            return bad
        spec, bad = self._hold_target(request, sp, body.get("doc_id"))
        if bad is not None:
            return bad
        if spec.hold and spec.hold[0] != token:
            return self._refuse(request, 409, "grill_held", by=self._by(spec.hold))
        if not spec.hold:
            spec.hold = (token, _now())
        return self._answer(True, 200, {"doc_id": spec.doc_id, "held": True,
                                        "since": spec.hold[1]}, request)

    def _release_hold(self, request: httpx.Request, token: str,
                      sp: _SpecProject) -> httpx.Response:
        spec, bad = self._hold_target(request, sp, request.url.params.get("doc_id"))
        if bad is not None:
            return bad
        if spec.hold and spec.hold[0] == token:
            spec.hold = None
        return self._answer(True, 200, {"doc_id": spec.doc_id, "held": False}, request)

    # ---- section 9: ids -----------------------------------------------------------------

    def _ids(self, request: httpx.Request, sp: _SpecProject) -> httpx.Response:
        body, bad = self._json(request)
        if bad is not None:
            return bad
        self.id_bodies.append(dict(body))
        kind = body.get("kind")
        if kind not in SPEC_KINDS:
            return self._refuse(request, 422, "kind is prd, intent, strategy or board",
                                field="kind")
        floor = None
        if self.honour_floor and "floor" in body:
            floor = body["floor"]
            if not isinstance(floor, int) or isinstance(floor, bool) or floor < 0:
                return self._refuse(request, 422, "floor must be a non-negative integer",
                                    field="floor")
        if kind in SPEC_SINGLETONS:
            return self._answer(True, 200, {"doc_id": SPEC_SINGLETONS[kind]}, request)
        if floor is not None:
            # The counter moves past the floor; a floor below it does not lower it.
            sp.next_id[kind] = max(sp.next_id[kind], floor)
        return self._answer(True, 200, {"doc_id": self._next_id(sp, kind)}, request)

    def _next_id(self, sp: _SpecProject, kind: str) -> str:
        while True:
            sp.next_id[kind] += 1
            candidate = f"{SPEC_ID_PREFIX[kind]}-{sp.next_id[kind]}"
            if candidate not in sp.specs:
                return candidate

    def _bump_ids(self, sp: _SpecProject, doc_id: str, kind: str) -> None:
        prefix = SPEC_ID_PREFIX.get(kind)
        if prefix and doc_id.startswith(prefix + "-") and doc_id[len(prefix) + 1:].isdigit():
            sp.next_id[kind] = max(sp.next_id[kind], int(doc_id[len(prefix) + 1:]))

    # ---- section 12: protocol 1 ---------------------------------------------------------

    def _protocol1(self, request: httpx.Request, token: str, sp: _SpecProject) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == "/api/sync/specs" and method == "GET":
            rows = []
            for _, spec in sorted(sp.specs.items()):
                if spec.kind != "prd":
                    continue
                row = self._row(spec, token)
                rows.append({"prd_id": spec.doc_id, "title": row["title"], "home": row["home"],
                             "latest": {k: row["latest"].get(k) for k in (
                                 "base_hash", "title", "body_markdown", "grill_state",
                                 "frozen", "published_at")},
                             "grill_state": row["grill_state"], "frozen": row["frozen"]})
            return self._answer(False, 200, {"project": sp.project, "specs": rows,
                                             "revisions": []}, request)
        if path == "/api/sync/specs" and method in ("POST", "DELETE"):
            body, bad = self._json(request, p2=False)
            if bad is not None:
                return bad
            prd_id = body.get("prd_id") or request.url.params.get("prd_id")
            if not isinstance(prd_id, str) or not prd_id:
                return self._answer(False, 422, {"detail": "prd_id is required",
                                                 "field": "prd_id"}, request)
            spec = sp.specs.get(prd_id)
            if spec is not None and (spec.rules == "reference" or spec.home_token != token):
                return self._answer(False, 403, {"detail": "not_home"}, request)
            if method == "DELETE":
                count = len(spec.versions) if spec else 0
                sp.specs.pop(prd_id, None)
                return self._answer(False, 200, {"prd_id": prd_id, "versions_deleted": count,
                                                 "revisions_deleted": 0}, request)
            base = body.get("base_hash")
            if not isinstance(base, str) or not base:
                return self._answer(False, 422, {"detail": "base_hash is required",
                                                 "field": "base_hash"}, request)
            if spec is not None and spec.held(base) is not None:
                return self._answer(False, 200, {"prd_id": prd_id, "base_hash": base,
                                                 "stored": False}, request)
            if spec is None:
                spec = _Spec(doc_id=prd_id, kind="prd", format="markdown", rules="home",
                             home_token=token)
                sp.specs[prd_id] = spec
                self._bump_ids(sp, prd_id, "prd")
            dep = self.console._deployments[token]
            spec.versions.append(_SpecVersion(
                base_hash=base, parent_hash=None, title=str(body.get("title") or ""),
                body=str(body.get("body_markdown") or ""),
                grill_state=body.get("grill_state") or "unknown", note=None,
                version=body.get("version"), published_at=_now(),
                source={"kind": "deployment", "id": self._dep_id(token), "label": dep.label,
                        "token": token}))
            return self._answer(False, 200, {"prd_id": prd_id, "base_hash": base,
                                             "stored": True}, request)
        return self._answer(False, 404, {"detail": "not_found"}, request)

    # ---- plumbing -----------------------------------------------------------------------

    def _project(self, project: str) -> _SpecProject:
        if project not in self._projects:
            self._projects[project] = _SpecProject(project=project)
        return self._projects[project]

    def _project_for(self, request: httpx.Request, token: str, p2: bool):
        project = request.headers.get("x-cloud-project") or (
            request.url.params.get("project") if request.method == "GET" else None)
        if not project:
            return None, self._answer(p2, 422, {"detail": "project is required",
                                                "field": "project"}, request)
        replica = self.console._by_id.get(project)
        reaches = token in self._reach.get(project, set()) or (
            replica is not None and (replica.home_token == token or token in replica.members))
        if not reaches:
            return None, self._answer(p2, 403, {"detail": "no_project_access"}, request)
        return self._project(project), None

    def _json(self, request: httpx.Request, *, p2: bool = True):
        if not request.content:
            return {}, None
        try:
            body = json.loads(request.content)
        except ValueError:
            return None, self._answer(p2, 422, {"detail": "body is not JSON", "field": "body"},
                                      request)
        if not isinstance(body, dict):
            return None, self._answer(p2, 422, {"detail": "body is an object", "field": "body"},
                                      request)
        return body, None

    def _by(self, hold: tuple) -> dict:
        dep = self.console._deployments.get(hold[0])
        return {"deployment_id": self._dep_id(hold[0]), "label": dep.label if dep else "",
                "since": hold[1]}

    def _revoked(self, token: str) -> bool:
        dep = self.console._deployments.get(token)
        return bool(dep and dep.revoked)

    @staticmethod
    def _dep_id(token: str | None) -> str:
        # A stable id that is not the token: the token is a credential and never leaves.
        return "dep_" + hashlib.sha256((token or "").encode()).hexdigest()[:12]

    def _refuse(self, request: httpx.Request, status: int, detail: str, **facts) -> httpx.Response:
        return self._answer(True, status, {"detail": detail, **facts}, request)

    def _answer(self, p2: bool, status: int, body: dict, request: httpx.Request) -> httpx.Response:
        if status >= 400:
            self.refusals.append((request.method, request.url.path, status, dict(body)))
        headers = {"X-Spec-Protocol": "2"} if p2 else None
        return self.console._respond(status, json=body, headers=headers)
