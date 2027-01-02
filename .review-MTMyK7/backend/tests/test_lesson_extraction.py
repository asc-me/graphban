"""Lessons extracted at item close: what they are distilled FROM, and what may publish them
(GRPH-358 / PRD-16).

Closing GRPH-354 auto-published this, on the same day the opposite shipped:

    "Discovered artifacts inherit the existing MEASURABLE_TIERS/UNMEASURABLE_TIERS logic;
     measurable ones contribute to usage_report..."

A discovered artifact is never measurable, whatever its tier — `usage_report` says so and
`test_a_discovered_artifact_is_never_measurable` pins it. The lesson was drawn from the
item's DESCRIPTION, which was written before the work and still held the original proposal;
the build revised it and nothing updated the description, because nothing needed to.

Two fixes with very different strength, and the tests are split to keep that visible:

- **The guarantee** — an extraction-derived shard may be auto-rejected but never
  auto-published, in any mode. Independent of model quality.
- **The improvement** — the extractor is handed the outcome first and the proposal second,
  labelled as possibly stale. Whether a model honours that depends on the model.

The narrowness test matters as much as the veto itself: an ordinary agent write must still
auto-publish exactly as before, or this "fix" has quietly disabled AL-227.
"""
import json
import logging
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler

import pytest
from sqlalchemy import select

from app.models import Credential, DeploymentConfig, LlmCallSpan, Organization, Project
from app.security import secrets
from app.services import insights as insights_svc
from app.services import memory as mem_svc
from app.services import platform as platform_svc
from tests import attest
from tests.stubserver import StubServer


def _mcp(client, key, tool, args):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args}},
        headers={"X-API-Key": key},
    ).json()["result"]["structuredContent"]


def _key(client, auth, **body):
    return client.post("/api/api-keys", json={"name": "mem", **body},
                       headers=auth).json()["plaintext"]


def _proj(client, auth, name):
    return client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


class _Item:
    """Just the fields the extraction source reads."""

    def __init__(self, description="", evidence=None, status="done",
                 github_url="", pr=None):
        self.title = "Some item"
        self.description = description
        self.evidence = evidence or []
        self.status = status
        self.github_url = github_url
        self.pr = pr


# ---- the guarantee: nothing publishes an extracted lesson without a human ----------------

def test_an_extracted_lesson_is_never_auto_published(client, auth, db):
    """The defect, closed. Recurrence lifts an ordinary agent shard over the auto-publish bar
    by its third identical write; an extraction-derived one must stay in the queue however
    confident the scorer becomes."""
    pid = _proj(client, auth, "ExtractAuto")
    client.patch(f"/api/projects/{pid}", json={"memory_write_mode": "auto"}, headers=auth)
    text = "always set a timeout on outbound http"

    statuses = [
        mem_svc.add_memory(db, text_body=text, scope="item", project_id=pid,
                           source="lesson from X-1", status="candidate",
                           origin="agent:auto-extract").status
        for _ in range(3)
    ]

    assert statuses[-1] == "candidate", "recurrence must not publish an extracted lesson"


def test_an_ordinary_agent_write_still_auto_publishes(client, auth):
    """The narrowness check, and the reason it is not optional: the veto keys on ORIGIN, and
    a version that keyed on anything broader would have switched AL-227 off for everything
    while every test above still passed."""
    pid = _proj(client, auth, "ExtractNarrow")
    client.patch(f"/api/projects/{pid}", json={"memory_write_mode": "auto"}, headers=auth)
    key = _key(client, auth, project_id=pid)
    text = "always set a timeout on outbound http"

    statuses = [_mcp(client, key, "add_memory", {"text": text})["status"] for _ in range(3)]

    assert statuses[-1] == "published"


def test_trusted_mode_does_not_publish_an_extracted_lesson(client, auth, db):
    """`trusted` (AL-280) exists so an agent can read back what it just wrote inside the same
    task. An extracted lesson has no such consumer — nobody is waiting on it — and it is the
    one write on that path whose source text is known to go stale."""
    pid = _proj(client, auth, "ExtractTrusted")
    client.patch(f"/api/projects/{pid}", json={"memory_write_mode": "trusted"}, headers=auth)

    shard = mem_svc.add_memory(db, text_body="a novel extracted claim about tiers",
                               scope="item", project_id=pid, source="lesson from X-2",
                               status="candidate", origin="agent:auto-extract")

    assert shard.status == "candidate"


def test_trusted_mode_still_publishes_an_ordinary_agent_write(client, auth):
    """Same narrowness check for the other publish path."""
    pid = _proj(client, auth, "TrustedNarrow")
    client.patch(f"/api/projects/{pid}", json={"memory_write_mode": "trusted"}, headers=auth)
    key = _key(client, auth, project_id=pid)

    s = _mcp(client, key, "add_memory", {"text": "a novel note written by an agent"})

    assert s["status"] == "published"


def test_an_extracted_lesson_can_still_be_auto_rejected(client, auth, db):
    """The veto is publish-only, and shaped that way on purpose: it can withhold an accept,
    never create one. Near-duplicate cleanup is safe here and keeps the review queue
    readable — withholding a publish is not a reason to stop discarding restatements."""
    pid = _proj(client, auth, "ExtractReject")
    key = _key(client, auth, project_id=pid)
    pub = _mcp(client, key, "add_memory", {"text": "prefer idempotency keys on writes"})
    client.post(f"/api/memory/shards/{pub['id']}/publish", headers=auth)

    dup = mem_svc.add_memory(db, text_body="prefer idempotency keys on writes", scope="item",
                             project_id=pid, source="lesson from X-3", status="candidate",
                             origin="agent:auto-extract")

    assert dup.status == "rejected"


def test_the_veto_is_expressed_as_a_predicate_on_origin(db):
    """Unit-level, so the rule is readable without standing a project up — and so a future
    origin has to be classified deliberately rather than inheriting publishability."""
    from app.models import MemoryShard

    assert mem_svc.may_auto_publish(MemoryShard(origin="agent:auto-extract")) is False
    assert mem_svc.may_auto_publish(MemoryShard(origin="agent:eval-sample")) is False
    assert mem_svc.may_auto_publish(MemoryShard(origin="agent:some-key")) is True
    assert mem_svc.may_auto_publish(MemoryShard(origin="user:alex")) is True
    assert mem_svc.may_auto_publish(MemoryShard(origin="")) is True


# ---- the improvement: distil from the outcome, not the proposal --------------------------

def test_the_outcome_comes_before_the_proposal(db):
    """Order, not just presence. A truncating model sees the beginning of what it is given,
    so the record of what happened has to arrive before the plan that may have been reversed."""
    item = _Item(description="We will make discovered artifacts inherit the per-tier rule.",
                 evidence=[{"kind": "test", "detail": "discovered artifacts are never measurable"}])

    doc = insights_svc._extraction_source(item)

    assert doc.index("never measurable") < doc.index("inherit the per-tier rule")


def test_the_proposal_is_labelled_as_possibly_stale(db):
    """The description is kept, because the outcome fields this tracker holds are mostly
    links and test counts and dropping it would usually leave nothing durable to learn from.
    What changes is that it is no longer presented as settled fact."""
    item = _Item(description="The plan as filed.",
                 evidence=[{"kind": "note", "detail": "what shipped"}])

    doc = insights_svc._extraction_source(item)

    assert "ORIGINAL PROPOSAL" in doc and "may have revised or reversed" in doc
    assert "The plan as filed." in doc


def test_evidence_details_and_links_reach_the_extractor(db):
    item = _Item(description="d",
                 evidence=[{"kind": "test", "detail": "1459 passed", "url": "https://ci/1"}],
                 github_url="https://github.com/x/y/pull/165")

    doc = insights_svc._extraction_source(item)

    assert "1459 passed" in doc and "https://ci/1" in doc
    assert "https://github.com/x/y/pull/165" in doc
    assert "final status: done" in doc


def test_an_item_with_no_outcome_falls_back_to_the_description_alone(db):
    """Most items carry no evidence. Wrapping a bare description in headings that promise an
    outcome section would be worse than not wrapping it — it would assert a record exists."""
    item = _Item(description="Only ever had a description.")

    doc = insights_svc._extraction_source(item)

    assert doc == "Only ever had a description."


def test_extraction_uses_the_outcome_document(client, auth, db, monkeypatch):
    """The seam, wired. Asserting on `_extraction_source` alone would pass just as well if
    `extract_lessons` never called it — which is exactly how this defect shipped."""
    from app.services import platform as platform_svc

    seen = {}

    class Extractor:
        def extract(self, *, title, description):
            seen["description"] = description
            return ["a lesson"]

    monkeypatch.setattr(platform_svc, "extractor_for", lambda db, pid: Extractor())
    pid = _proj(client, auth, "ExtractWiring")
    item = client.post("/api/items", json={
        "title": "An item", "description": "The plan as filed.", "project_id": pid,
    }, headers=auth).json()
    client.patch(f"/api/items/{item['id']}", headers=auth, json=attest.complete_body(
        evidence=[{"kind": "test", "detail": "what actually shipped"}]))

    insights_svc.extract_lessons(db, item["id"])

    doc = seen["description"]
    assert "what actually shipped" in doc
    assert doc.index("what actually shipped") < doc.index("The plan as filed.")


def test_closing_an_item_uses_the_outcome_document(client, auth, db, monkeypatch):
    """The path that ACTUALLY fires, and the one the first version of this fix missed.

    There were two extraction paths: the explicit `extract_lessons` MCP tool, and
    `items._auto_extract_lessons` on the done transition. The second is what runs when a
    human closes an item — so it is the one that produced the wrong GRPH-354 lesson. The
    original fix only changed the tool, and the test above called that tool directly, so it
    passed while this path still distilled the raw description.

    Driving it through the STATUS TRANSITION rather than by calling the function is the
    whole point: it is the only way to catch a caller that quietly does its own thing.
    """
    from app.services import platform as platform_svc

    seen = {}

    class Extractor:
        def extract(self, *, title, description):
            seen["description"] = description
            return ["a lesson from the close path"]

    monkeypatch.setattr(platform_svc, "extractor_for", lambda db, pid: Extractor())
    pid = _proj(client, auth, "ClosePath")
    item = client.post("/api/items", json={
        "title": "An item", "description": "The plan as filed.", "project_id": pid,
    }, headers=auth).json()

    client.patch(f"/api/items/{item['id']}", headers=auth, json=attest.complete_body(
        evidence=[{"kind": "test", "detail": "what actually shipped"}]))

    assert "description" in seen, "closing the item must extract at all"
    doc = seen["description"]
    assert "what actually shipped" in doc, "the close path must read the outcome too"
    assert doc.index("what actually shipped") < doc.index("The plan as filed.")


def test_a_lesson_from_closing_an_item_is_not_published(client, auth):
    """End to end on the real path: close an item, and whatever it distilled is waiting in
    the queue rather than sitting in the trusted retrieval path."""
    pid = _proj(client, auth, "ClosePathStatus")
    client.patch(f"/api/projects/{pid}", json={"memory_write_mode": "auto"}, headers=auth)
    item = client.post("/api/items", json={
        "title": "An item", "description": "Some plan.", "project_id": pid,
    }, headers=auth).json()

    client.patch(f"/api/items/{item['id']}", headers=auth, json=attest.complete_body())

    shards = client.get(f"/api/memory/shards?project_id={pid}", headers=auth).json()
    lessons = [s for s in shards if s["source"] == f"lesson from {item['id']}"]
    assert all(s["status"] != "published" for s in lessons)


# ---- the extractor resolves like chat (GRPH-3309) ------------------------------------------
#
# The measured incident: prd.judge ran on the project's credential model, and 25 seconds
# later lesson extraction ran on the deployment default — with OLLAMA_KEEP_ALIVE=30m both
# stayed resident, ~38 GB together on a 60 GB host, and the OOM kills took CI's test
# processes with them. extractor_for read the legacy per-project blob while every other
# call used resolve_chat. These tests drive the real close path (and the explicit tool)
# against scripted local endpoints, so the claim is about where the HTTP call actually
# went — and about the span and log line that recorded it, which in the incident carried
# an empty model name and no row findable under the model that ran. The close-item test
# gives the project an OpenAI-compatible credential and leaves the deployment default on
# Ollama: same provider on both sides let a hardcoded "ollama" at build_extractor pass
# while the endpoint and model were still the project's.


def _ollama_endpoint():
    """A stub Ollama server: records every (path, body), answers one lesson on /api/chat."""

    class Handler(BaseHTTPRequestHandler):
        requests: list = []

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            type(self).requests.append((self.path, body))
            raw = ("\n".join([
                json.dumps({"message": {"content": "a durable lesson"}, "done": False}),
                json.dumps({"done": True, "prompt_eval_count": 12, "eval_count": 4}),
            ]) + "\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    httpd = StubServer(("127.0.0.1", 0), Handler).start()
    return httpd, Handler


def _openai_endpoint():
    """A stub OpenAI-compat server: records every (path, body), answers one lesson as SSE.

    The wire is not Ollama's. `/chat/completions` plus `stream_options` is what
    `OpenAICompatChat.stream` posts; `/api/chat` plus `think` is what `OllamaChat` posts.
    A resolver that keeps the project's URL and model but forces the deployment's
    provider still lands on this host, and the path is what says which provider ran.
    """

    class Handler(BaseHTTPRequestHandler):
        requests: list = []
        authorizations: list = []

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            type(self).requests.append((self.path, body))
            type(self).authorizations.append(self.headers.get("Authorization"))
            raw = "\n".join([
                'data: {"choices":[{"delta":{"content":"a durable lesson"}}]}',
                "",
                'data: {"usage":{"prompt_tokens":12,"completion_tokens":4}}',
                "",
                "data: [DONE]",
                "",
            ]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    httpd = StubServer(("127.0.0.1", 0), Handler).start()
    return httpd, Handler


def _extract_spans(project_id: str) -> list[LlmCallSpan]:
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        return list(s.scalars(select(LlmCallSpan).where(
            LlmCallSpan.project_id == project_id, LlmCallSpan.kind == "extract")))
    finally:
        s.close()


@contextmanager
def _llm_log_records():
    """Captured on the logger itself, not caplog: configure_logging REPLACES the root
    handlers, caplog's among them (the pattern test_fallback_says_so records)."""
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("graphban.llm")
    handler = Capture(level=logging.INFO)
    logger.addHandler(handler)
    previous = logger.level
    logger.setLevel(logging.INFO)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


def _close_item(client, auth, pid):
    item = client.post("/api/items", json={
        "title": "An item", "description": "Some plan.", "project_id": pid,
    }, headers=auth).json()
    client.patch(f"/api/items/{item['id']}", headers=auth, json=attest.complete_body())
    return item


def test_closing_an_item_extracts_on_the_projects_credential_not_the_default(client, auth, db):
    """THE POINT, on the path that actually fires. The project credential's provider AND
    model differ from the deployment default: OpenAI at gpt-4.1-project, against an
    Ollama default (mistral-small3.1:24b) that the legacy blob still names. Closing the
    item must post the OpenAI chat-completions body to the credential, and the span and
    log must name that provider and model.

    Two regressions this used to miss, because both credentials were Ollama:

    - extractor_for going back to the legacy blob sends the call to the default server.
    - build_extractor called with the deployment provider ("ollama") while still
      passing the credential's URL and model posts Ollama's /api/chat to the project's
      host and records provider ollama. The path, the body, and the span all go red.
    """
    pid = _proj(client, auth, "ExtractCred")
    httpd_p, hp = _openai_endpoint()
    httpd_d, hd = _ollama_endpoint()
    project_model = "gpt-4.1-project"
    try:
        url_p = f"http://127.0.0.1:{httpd_p.server_address[1]}"
        url_d = f"http://127.0.0.1:{httpd_d.server_address[1]}"
        db.add_all([
            Credential(id="cred_3309_proj", kind="openai", base_url=url_p,
                       api_key=secrets.encrypt("project-test-key"), model=project_model,
                       label="proj", state="valid"),
            Credential(id="cred_3309_default", kind="ollama", base_url=url_d,
                       model="mistral-small3.1:24b", label="default", state="valid"),
        ])
        db.add(DeploymentConfig(scope="", default_credential_id="cred_3309_default"))
        db.get(Project, pid).credential_id = "cred_3309_proj"
        cfg = platform_svc.get_config(db, pid)
        cfg.active_chat_provider = "ollama"
        cfg.providers = {"ollama": {"base_url": url_d, "chat_model": "mistral-small3.1:24b"}}
        db.commit()

        with _llm_log_records() as records:
            _close_item(client, auth, pid)

        assert hp.requests, "extraction never called the project's credential endpoint"
        path, body = hp.requests[0]
        assert path == "/chat/completions", (
            f"extraction did not speak the credential's provider (openai); "
            f"posted {path} — Ollama's /api/chat is the deployment default")
        assert body["model"] == project_model
        assert hp.authorizations == ["Bearer project-test-key"]
        assert body.get("stream") is True and "stream_options" in body, body
        assert "think" not in body, "Ollama's think flag on an OpenAI credential's call"
        assert hd.requests == [], (
            "extraction ran on the deployment default beside the project's credential — "
            "two large models resident at once is the defect this item closes")
    finally:
        httpd_p.server_close()
        httpd_d.server_close()

    spans = _extract_spans(pid)
    assert len(spans) == 1, f"expected one extract span, got {[(r.provider, r.model) for r in spans]}"
    assert (spans[0].provider, spans[0].model) == ("openai", project_model)
    assert spans[0].feature == "lessons.extract"
    assert spans[0].base_url == url_p

    extract_logs = [r for r in records if getattr(r, "llm", {}).get("kind") == "extract"]
    assert len(extract_logs) == 1
    msg = extract_logs[0].getMessage()
    assert "openai" in msg and project_model in msg, msg
    assert "ollama" not in msg, msg
    assert extract_logs[0].llm["project_id"] == pid


def test_extraction_uses_the_scope_default_when_the_project_has_no_credential(client, auth, db):
    """The fallback half of 'the same way as resolve_chat': no project pointer means the
    scope's default credential answers — not the legacy blob, and not the env model."""
    pid = _proj(client, auth, "ExtractDefault")
    httpd, hd = _ollama_endpoint()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        db.add(Credential(id="cred_3309_scope_default", kind="ollama", base_url=url,
                          model="mistral-small3.1:24b", label="default", state="valid"))
        db.add(DeploymentConfig(scope="", default_credential_id="cred_3309_scope_default"))
        db.commit()

        _close_item(client, auth, pid)

        assert hd.requests, "extraction never called the scope default's endpoint"
        assert hd.requests[0][1]["model"] == "mistral-small3.1:24b"
    finally:
        httpd.server_close()

    spans = _extract_spans(pid)
    assert len(spans) == 1
    assert (spans[0].provider, spans[0].model) == ("ollama", "mistral-small3.1:24b")
    assert spans[0].feature == "lessons.extract"


@pytest.mark.parametrize("force_stub", [False, True], ids=["recorded-choice", "stub-result"])
def test_a_recorded_offline_choice_sends_lessons_where_it_sends_chat(
        client, auth, db, monkeypatch, force_stub):
    """Exercise the recorded choice through setup and the real close path. GRPH-3320
    owns when Offline wins. Here we also exercise the stub result with a reachable
    external default so a second lookup of that default would leak the lesson."""
    pid = _proj(client, auth, "ExtractRecordedOffline")
    stub = platform_svc.resolve_chat(db, pid)
    assert stub.provider_id == "stub"
    httpd, hd = _openai_endpoint()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        db.add(Credential(id="cred_3309_offline_default", kind="openai", base_url=url,
                          model="gpt-4.1-default", label="default", state="valid"))
        db.add(DeploymentConfig(scope="", default_credential_id="cred_3309_offline_default"))
        db.commit()
        client.post(f"/api/projects/{pid}/setup/confirm", headers=auth,
                    json={"decision": "offline"}).raise_for_status()

        if force_stub:
            monkeypatch.setattr(platform_svc, "resolve_chat", lambda db, project_id: stub)
        db.expire_all()
        chat = platform_svc.resolve_chat(db, pid)
        _close_item(client, auth, pid)
    finally:
        httpd.server_close()

    if chat.provider_id == "stub":
        assert hd.requests == [], "extraction sent lessons to the default despite stub chat"
    else:
        assert chat.provider_id == "openai"
        [(path, body)] = hd.requests
        assert path == "/chat/completions"
        assert body["model"] == chat.model
    spans = _extract_spans(pid)
    assert len(spans) == 1
    assert (spans[0].provider, spans[0].model) == (chat.provider_id, chat.model), (
        "lesson extraction and chat resolved differently for one project")


def test_a_project_with_nothing_configured_stays_on_the_stub(client, auth, db):
    """No credential, no default: the offline stub extracts and nothing leaves the process.
    The legacy blob holds the old local-ollama configuration pointing at a live external
    endpoint — extractor_for going back to _chat_params would send the lesson there and
    this test goes red. The stub still leaves a lesson, as it does today."""
    pid = _proj(client, auth, "ExtractOffline")
    httpd, he = _ollama_endpoint()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        cfg = platform_svc.get_config(db, pid)
        cfg.llm_mode = "local"
        cfg.local_base_url = url
        cfg.local_model = "mistral-small3.1:24b"
        db.commit()

        item = _close_item(client, auth, pid)

        assert he.requests == [], (
            "a project with no credential sent its lesson to an external endpoint")
    finally:
        httpd.server_close()

    spans = _extract_spans(pid)
    assert len(spans) == 1
    assert spans[0].provider == "stub"
    shards = client.get(f"/api/memory/shards?project_id={pid}", headers=auth).json()
    assert [s for s in shards if s["source"] == f"lesson from {item['id']}"], (
        "the stub must still leave a lesson, as it does today")


def test_a_credential_outside_the_projects_scope_is_never_used_for_extraction(client, auth, db):
    """The scope check is the 'not allowed to use an external provider' gate: an org's
    default pointing at ANOTHER org's credential must not send this project's lessons
    there. resolve_chat refuses the cross-scope row; extraction inherits the refusal."""
    pid = _proj(client, auth, "ExtractScope")
    httpd, he = _ollama_endpoint()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        db.add_all([Organization(id="org_3309_mine", name="mine"),
                    Organization(id="org_3309_other", name="other")])
        db.commit()
        db.add(Credential(id="cred_3309_theirs", kind="ollama", org_id="org_3309_other",
                          base_url=url, model="their-model:24b", label="theirs", state="valid"))
        db.add(DeploymentConfig(scope="org_3309_mine", default_credential_id="cred_3309_theirs"))
        db.get(Project, pid).org_id = "org_3309_mine"
        db.commit()

        _close_item(client, auth, pid)

        assert he.requests == [], "extraction used a credential from another org's scope"
    finally:
        httpd.server_close()

    spans = _extract_spans(pid)
    assert len(spans) == 1
    assert spans[0].provider == "stub"


def test_the_extract_lessons_tool_uses_the_projects_credential(client, auth, db):
    """The second caller of extractor_for: the explicit MCP tool. GRPH-358's lesson was a
    fix tested on one path while the other stayed broken — both callers are pinned here."""
    pid = _proj(client, auth, "ExtractTool")
    key = _key(client, auth, project_id=pid)
    httpd, hp = _ollama_endpoint()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        db.add(Credential(id="cred_3309_tool", kind="ollama", base_url=url,
                          model="qwen3.6:35b-a3b-coding", label="proj", state="valid"))
        db.get(Project, pid).credential_id = "cred_3309_tool"
        db.commit()

        item = client.post("/api/items", json={
            "title": "An item", "description": "Some plan.", "project_id": pid,
        }, headers=auth).json()
        _mcp(client, key, "extract_lessons", {"id": item["id"]})

        assert hp.requests, "the tool never called the project's credential endpoint"
        assert hp.requests[0][1]["model"] == "qwen3.6:35b-a3b-coding"
    finally:
        httpd.server_close()


# ---- extraction fails over like chat (GRPH-3337) -------------------------------------------
#
# GRPH-3309 pinned WHICH credential the extractor is built from; nothing pinned what happens
# when that credential's call FAILS while it is still marked valid. Chat moves on to the
# default (GRPH-3326); extraction must too. These drive the real close path (and the explicit
# service) against scripted Ollama endpoints.
#
# The retryable failure injected here is a REFUSED connection: the credential is still marked
# valid, but the model does not answer — exactly the item's scenario. provider_errors tags a
# transport failure retryable without touching a response body. (An HTTP-error status from a
# streaming provider currently dies in provider_errors with ResponseNotRead before it can tag
# anything — a separate base.py defect, filed upstream of this item; it must not be load-bearing
# for these tests.)


def _free_closed_port():
    """A port with nothing listening: connecting to it is refused, immediately."""
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _ollama_endpoint_status(status):
    """A stub Ollama server: records every (path, body); answers one lesson on 200, otherwise
    replies with the given HTTP error status. `status == "refused"` starts no server at all and
    returns a closed port, so the call fails with a retryable transport error."""
    if status == "refused":
        return None, None, f"http://127.0.0.1:{_free_closed_port()}"

    class Handler(BaseHTTPRequestHandler):
        requests: list = []

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            type(self).requests.append((self.path, body))
            if status == 200:
                raw = ("\n".join([
                    json.dumps({"message": {"content": "a durable lesson"}, "done": False}),
                    json.dumps({"done": True, "prompt_eval_count": 12, "eval_count": 4}),
                ]) + "\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
            else:
                raw = b'{"error": "upstream said no"}'
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    httpd = StubServer(("127.0.0.1", 0), Handler).start()
    return httpd, Handler, f"http://127.0.0.1:{httpd.server_address[1]}"


@contextmanager
def _failover_chain(db, pid, *, proj_status=200, default_status=200, fallback_status=200):
    """Project credential + scope default + marked fallback, each on its own stub endpoint.
    Yields the three handlers (None for a refused rung) so a test can measure which rungs ran."""
    servers, handlers, creds = {}, {}, {}
    for name, status, model in (("proj", proj_status, "m_proj"),
                                ("default", default_status, "m_default"),
                                ("fb", fallback_status, "m_fb")):
        httpd, handler, url = _ollama_endpoint_status(status)
        cid = f"cred_3337_{name}"
        db.add(Credential(id=cid, kind="ollama", base_url=url, model=model,
                          label=name, state="valid"))
        servers[name], handlers[name], creds[name] = httpd, handler, cid
    db.add(DeploymentConfig(scope="", default_credential_id=creds["default"],
                            fallback_credential_id=creds["fb"]))
    db.get(Project, pid).credential_id = creds["proj"]
    db.commit()
    try:
        yield handlers
    finally:
        for httpd in servers.values():
            if httpd is not None:
                httpd.server_close()


def test_a_retryable_project_failure_during_extraction_is_answered_by_the_default(client, auth, db):
    """THE POINT, on the close path that actually fires. The project's model stops answering
    while still marked valid; the deployment default must answer the distil, and the fallback
    must stay untouched while the default is healthy."""
    pid = _proj(client, auth, "ExtractFailoverDefault")
    with _failover_chain(db, pid, proj_status="refused") as h:
        _close_item(client, auth, pid)
        assert len(h["default"].requests) == 1, "the default did not answer the retryable failure"
        assert h["fb"].requests == [], "the fallback was called while the default was healthy"

    spans = _extract_spans(pid)
    ok = [s for s in spans if s.ok]
    assert len(ok) == 1, f"expected one answering span, got {[(s.model, s.ok) for s in spans]}"
    assert (ok[0].provider, ok[0].model) == ("ollama", "m_default"), (
        "the span must name the model that ANSWERED, not the one that was tried first")
    bad = [s for s in spans if not s.ok]
    assert len(bad) == 1 and bad[0].model == "m_proj"
    shards = client.get(f"/api/memory/shards?project_id={pid}", headers=auth).json()
    assert [s for s in shards if s["source"].startswith("lesson from ")], (
        "the default's answer must still land as a lesson shard")


def test_the_fallback_answers_extraction_when_the_default_also_fails_retryably(client, auth, db):
    pid = _proj(client, auth, "ExtractFailoverFallback")
    with _failover_chain(db, pid, proj_status="refused", default_status="refused") as h:
        _close_item(client, auth, pid)
        assert len(h["fb"].requests) == 1, "the fallback did not answer after the default failed"

    spans = _extract_spans(pid)
    ok = [s for s in spans if s.ok]
    assert len(ok) == 1 and (ok[0].provider, ok[0].model) == ("ollama", "m_fb")
    assert {s.model for s in spans if not s.ok} == {"m_proj", "m_default"}


def test_a_terminal_extraction_failure_tries_neither_default_nor_fallback(client, auth, db):
    """A terminal failure surfaces unchanged and no second credential is asked the same
    question. Driven through the service so the raised error is observable (the close path
    swallows extraction failures by design). The precise terminal classification is pinned at
    unit level in test_failover.py; here the contract is 'no failover, no lesson'."""
    from app.services.failover import BothFailed

    pid = _proj(client, auth, "ExtractFailoverTerminal")
    with _failover_chain(db, pid, proj_status=401) as h:
        item = client.post("/api/items", json={
            "title": "An item", "description": "Some plan.", "project_id": pid,
        }, headers=auth).json()

        with pytest.raises(Exception) as caught:
            insights_svc.extract_lessons(db, item["id"])

        assert not isinstance(caught.value, BothFailed), "a terminal error was wrapped/retried"
        assert h["default"].requests == [], "a terminal failure tried the default"
        assert h["fb"].requests == [], "a terminal failure tried the fallback"

    shards = client.get(f"/api/memory/shards?project_id={pid}", headers=auth).json()
    assert not [s for s in shards if s["source"].startswith("lesson from ")]


def test_an_offline_project_calls_no_extraction_model_even_with_default_and_fallback(client, auth, db):
    """Offline outranks every pointer (GRPH-3320): with a default AND a fallback configured and
    reachable, an Offline project's extraction still calls none of them."""
    pid = _proj(client, auth, "ExtractFailoverOffline")
    with _failover_chain(db, pid) as h:
        client.post(f"/api/projects/{pid}/setup/confirm", headers=auth,
                    json={"decision": "offline"}).raise_for_status()
        db.expire_all()
        _close_item(client, auth, pid)
        assert h["proj"].requests == [], "Offline called the project's model"
        assert h["default"].requests == [], "Offline called the default"
        assert h["fb"].requests == [], "Offline called the fallback"

    spans = _extract_spans(pid)
    assert len(spans) == 1 and spans[0].provider == "stub"
