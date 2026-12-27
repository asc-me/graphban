"""PRD-P10 §Linear integration adapter.

Covers:
- Status mapping (Linear state types → Graphban canonical statuses)
- Webhook signature verification (HMAC-SHA256)
- Integration lifecycle (link / status / unlink)
- OAuth URL construction
- Rate-limit state tracking
- GraphQL client error handling
- Router endpoints (status, unlink, issues, write-back)
- Encrypted token storage
"""
from __future__ import annotations

import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

import pytest

from app.services import linear


# ---- Status mapping ----

class TestStatusMapping:
    def test_backlog_states_map_to_backlog(self):
        assert linear.LINEAR_STATE_TYPE_TO_STATUS["backlog"] == "backlog"
        assert linear.LINEAR_STATE_TYPE_TO_STATUS["unstarted"] == "backlog"
        assert linear.LINEAR_STATE_TYPE_TO_STATUS["triage"] == "backlog"

    def test_started_maps_to_in_progress(self):
        assert linear.LINEAR_STATE_TYPE_TO_STATUS["started"] == "in_progress"

    def test_completed_and_canceled_map_to_done(self):
        assert linear.LINEAR_STATE_TYPE_TO_STATUS["completed"] == "done"
        assert linear.LINEAR_STATE_TYPE_TO_STATUS["canceled"] == "done"

    def test_reverse_map_covers_all_valid_statuses(self):
        for status in linear.VALID_STATUSES:
            assert status in linear.STATUS_TO_LINEAR_STATE_TYPE

    def test_review_maps_to_started(self):
        assert linear.STATUS_TO_LINEAR_STATE_TYPE["review"] == "started"

    def test_canonical_status_property(self):
        issue = linear.LinearIssue(
            id="abc", identifier="ENG-1", title="Test",
            description=None, assignee_id=None, assignee_name=None,
            state_id="s1", state_name="In Progress", state_type="started",
            team_id="t1", team_name="Eng", labels=[], updated_at="2026-01-01",
            url="https://linear.app/issue/ENG-1",
        )
        assert issue.canonical_status == "in_progress"

    def test_unknown_state_type_defaults_to_backlog(self):
        issue = linear.LinearIssue(
            id="abc", identifier="ENG-1", title="Test",
            description=None, assignee_id=None, assignee_name=None,
            state_id="s1", state_name="Unknown", state_type="mystery",
            team_id="t1", team_name="Eng", labels=[], updated_at="2026-01-01",
            url="",
        )
        assert issue.canonical_status == "backlog"


# ---- Webhook verification ----

class TestWebhookVerification:
    def test_valid_signature(self):
        secret = "whsec_test123"
        payload = b'{"action":"create","data":{"id":"123"}}'
        sig = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
        assert linear.verify_webhook(payload, sig, secret) is True

    def test_invalid_signature(self):
        assert linear.verify_webhook(b"payload", "badsig", "secret") is False

    def test_empty_secret_returns_false(self):
        assert linear.verify_webhook(b"payload", "sig", "") is False

    def test_empty_signature_returns_false(self):
        assert linear.verify_webhook(b"payload", "", "secret") is False

    def test_tampered_payload_fails(self):
        secret = "whsec_test123"
        payload = b'{"action":"create"}'
        sig = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
        assert linear.verify_webhook(b'{"action":"delete"}', sig, secret) is False


# ---- OAuth URL ----

class TestOAuthUrl:
    def test_builds_url_with_client_id(self, monkeypatch):
        monkeypatch.setattr(linear.settings, "linear_client_id", "test_client_id")
        monkeypatch.setattr(linear.settings, "linear_redirect_uri", "")
        monkeypatch.setattr(linear.settings, "app_base_url", "http://localhost:8080")
        url, state = linear.oauth_url()
        assert "linear.app/oauth/approve" in url
        assert "client_id=test_client_id" in url
        assert "response_type=code" in url
        assert f"state={state}" in url
        assert len(state) > 16

    def test_raises_without_client_id(self, monkeypatch):
        monkeypatch.setattr(linear.settings, "linear_client_id", "")
        with pytest.raises(linear.LinearError, match="not configured"):
            linear.oauth_url()

    def test_custom_redirect_uri(self, monkeypatch):
        monkeypatch.setattr(linear.settings, "linear_client_id", "cid")
        monkeypatch.setattr(linear.settings, "linear_redirect_uri", "https://custom.example.com/cb")
        url, _ = linear.oauth_url()
        assert "redirect_uri=https://custom.example.com/cb" in url


# ---- Rate limit tracking ----

class TestRateLimit:
    def test_initial_state_not_low(self):
        rl = linear.RateLimitState()
        assert rl.remaining == 1500
        assert not rl.is_low

    def test_low_when_below_threshold(self):
        rl = linear.RateLimitState(remaining=10)
        assert rl.is_low

    def test_update_from_headers(self):
        rl = linear.RateLimitState()
        headers = {
            "x-ratelimit-requests-remaining": "42",
            "x-ratelimit-requests-limit": "1500",
        }
        mock_headers = MagicMock()
        mock_headers.__contains__ = lambda self, k: k in headers
        mock_headers.__getitem__ = lambda self, k: headers[k]
        rl.update_from_headers(mock_headers)
        assert rl.remaining == 42
        assert rl.limit == 1500


# ---- GraphQL client ----

class TestLinearClient:
    def test_graphql_raises_on_http_error(self):
        client = linear.LinearClient(access_token="test_token")
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "Internal Server Error"
        mock_resp.headers = {}
        client._http = MagicMock()
        client._http.post.return_value = mock_resp
        with pytest.raises(linear.LinearError, match="HTTP 500"):
            client.graphql("query { viewer { id } }")
        client.close()

    def test_graphql_raises_on_graphql_errors(self):
        client = linear.LinearClient(access_token="test_token")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {}
        mock_resp.json.return_value = {"errors": [{"message": "Not found"}]}
        client._http = MagicMock()
        client._http.post.return_value = mock_resp
        with pytest.raises(linear.LinearError, match="Not found"):
            client.graphql("query { viewer { id } }")
        client.close()

    def test_graphql_returns_data(self):
        client = linear.LinearClient(access_token="test_token")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {}
        mock_resp.json.return_value = {"data": {"viewer": {"id": "v1"}}}
        client._http = MagicMock()
        client._http.post.return_value = mock_resp
        result = client.graphql("query { viewer { id } }")
        assert result == {"viewer": {"id": "v1"}}
        client.close()


# ---- Integration lifecycle (DB) ----

class TestIntegrationLifecycle:
    def test_link_and_status(self, client):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            assert linear.get_integration(db) is None
            integ = linear.link_integration(
                db, access_token="tok_123",
                workspace_id="ws_1", workspace_name="Acme",
            )
            assert integ.token_set
            status = linear.integration_status(db)
            assert status["linked"] is True
            assert status["workspace_id"] == "ws_1"
            assert status["workspace_name"] == "Acme"
            assert status["token_set"] is True
        finally:
            db.close()

    def test_unlink(self, client):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="tok", workspace_id="ws", workspace_name="W",
            )
            assert linear.unlink_integration(db) is True
            assert linear.get_integration(db) is None
            assert linear.integration_status(db)["linked"] is False
        finally:
            db.close()

    def test_unlink_when_not_linked(self, client):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            assert linear.unlink_integration(db) is False
        finally:
            db.close()

    def test_token_encrypted_at_rest(self, client):
        from app.db import SessionLocal
        from app.security import secrets as sec
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="secret_token",
                workspace_id="ws", workspace_name="W",
            )
            integ = linear.get_integration(db)
            stored = integ.access_token_enc
            if sec.encryption_enabled():
                assert stored.startswith("enc::")
                assert "secret_token" not in stored
            decrypted = sec.decrypt(stored)
            assert decrypted == "secret_token"
        finally:
            db.close()

    def test_touch_webhook_updates_timestamp(self, client):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="tok", workspace_id="ws", workspace_name="W",
            )
            assert linear.integration_status(db)["last_webhook_at"] is None
            linear.touch_webhook(db)
            assert linear.integration_status(db)["last_webhook_at"] is not None
        finally:
            db.close()

    def test_touch_sync_updates_timestamp(self, client):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="tok", workspace_id="ws", workspace_name="W",
            )
            assert linear.integration_status(db)["last_sync_at"] is None
            linear.touch_sync(db)
            assert linear.integration_status(db)["last_sync_at"] is not None
        finally:
            db.close()


# ---- Parse issue ----

class TestParseIssue:
    def test_parses_full_node(self):
        node = {
            "id": "i1",
            "identifier": "ENG-42",
            "title": "Fix bug",
            "description": "Details here",
            "assignee": {"id": "u1", "name": "Alice"},
            "state": {"id": "s1", "name": "In Progress", "type": "started"},
            "team": {"id": "t1", "name": "Engineering"},
            "labels": {"nodes": [{"id": "l1", "name": "bug"}, {"id": "l2", "name": "urgent"}]},
            "updatedAt": "2026-09-12T00:00:00Z",
            "url": "https://linear.app/issue/ENG-42",
        }
        issue = linear._parse_issue(node)
        assert issue.id == "i1"
        assert issue.identifier == "ENG-42"
        assert issue.assignee_id == "u1"
        assert issue.state_type == "started"
        assert issue.canonical_status == "in_progress"
        assert issue.labels == ["bug", "urgent"]

    def test_handles_null_assignee(self):
        node = {
            "id": "i1", "identifier": "ENG-1", "title": "T",
            "description": None, "assignee": None,
            "state": {"id": "s1", "name": "Backlog", "type": "backlog"},
            "team": {"id": "t1", "name": "Eng"},
            "labels": {"nodes": []},
            "updatedAt": "2026-01-01", "url": "",
        }
        issue = linear._parse_issue(node)
        assert issue.assignee_id is None
        assert issue.assignee_name is None

    def test_handles_missing_labels(self):
        node = {
            "id": "i1", "identifier": "ENG-1", "title": "T",
            "description": None, "assignee": None,
            "state": {"id": "s1", "name": "Backlog", "type": "backlog"},
            "team": {"id": "t1", "name": "Eng"},
            "updatedAt": "2026-01-01", "url": "",
        }
        issue = linear._parse_issue(node)
        assert issue.labels == []


# ---- find_state_for_type ----

class TestFindStateForType:
    def test_finds_matching_state(self):
        states = [
            {"id": "s1", "name": "Backlog", "type": "backlog"},
            {"id": "s2", "name": "In Progress", "type": "started"},
            {"id": "s3", "name": "Done", "type": "completed"},
        ]
        assert linear.find_state_for_type(states, "started") == "s2"

    def test_returns_none_when_no_match(self):
        states = [{"id": "s1", "name": "Backlog", "type": "backlog"}]
        assert linear.find_state_for_type(states, "completed") is None


# ---- Router endpoints ----

class TestRouterStatus:
    def test_status_unauthenticated(self, client):
        r = client.get("/api/linear/status")
        assert r.status_code == 401

    def test_status_when_not_linked(self, client, auth):
        r = client.get("/api/linear/status", headers=auth)
        assert r.status_code == 200
        data = r.json()
        assert data["linked"] is False

    def test_status_when_linked(self, client, auth):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="tok", workspace_id="ws_1", workspace_name="Acme",
            )
        finally:
            db.close()
        r = client.get("/api/linear/status", headers=auth)
        assert r.status_code == 200
        data = r.json()
        assert data["linked"] is True
        assert data["workspace_id"] == "ws_1"

    def test_unlink(self, client, auth):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="tok", workspace_id="ws", workspace_name="W",
            )
        finally:
            db.close()
        r = client.delete("/api/linear/link", headers=auth)
        assert r.status_code == 200
        assert r.json()["removed"] is True
        r2 = client.get("/api/linear/status", headers=auth)
        assert r2.json()["linked"] is False


class TestRouterWebhook:
    def test_webhook_without_integration(self, client):
        r = client.post("/api/linear/webhook", content=b"{}",
                        headers={"content-type": "application/json"})
        assert r.status_code == 400

    def test_webhook_with_valid_payload(self, client):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="tok", workspace_id="ws", workspace_name="W",
            )
        finally:
            db.close()
        payload = json.dumps({"action": "create", "data": {"id": "i1"}}).encode()
        r = client.post("/api/linear/webhook", content=payload,
                        headers={"content-type": "application/json", "linear-signature": ""})
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_webhook_updates_freshness(self, client):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="tok", workspace_id="ws", workspace_name="W",
            )
        finally:
            db.close()
        payload = json.dumps({"action": "update", "data": {"id": "i1"}}).encode()
        client.post("/api/linear/webhook", content=payload,
                    headers={"content-type": "application/json", "linear-signature": ""})
        status = client.get("/api/linear/status",
                            headers={"Authorization": f"Bearer {client.post('/api/auth/login', json={'email': 'alex@ascme-labs.com', 'password': 'graphban'}).json()['access_token']}"})
        assert status.json()["last_webhook_at"] is not None

    def test_webhook_rejects_bad_signature(self, client):
        from app.db import SessionLocal
        from app.security import secrets as sec
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="tok", workspace_id="ws", workspace_name="W",
                webhook_secret="mysecret",
            )
        finally:
            db.close()
        payload = b'{"action":"create"}'
        r = client.post("/api/linear/webhook", content=payload,
                        headers={"content-type": "application/json", "linear-signature": "wrongsig"})
        assert r.status_code == 401


class TestRouterIssues:
    def test_issues_requires_team_id(self, client, auth):
        r = client.get("/api/linear/issues", headers=auth)
        assert r.status_code == 422

    def test_issues_requires_integration(self, client, auth):
        r = client.get("/api/linear/issues?team_id=t1", headers=auth)
        assert r.status_code == 400


class TestRouterWriteBack:
    def test_write_status_requires_team_id(self, client, auth):
        r = client.post("/api/linear/issues/i1/status",
                        json={"status": "done"}, headers=auth)
        assert r.status_code == 422

    def test_write_status_requires_integration(self, client, auth):
        r = client.post("/api/linear/issues/i1/status?team_id=t1",
                        json={"status": "done"}, headers=auth)
        assert r.status_code == 400

    def test_write_comment_requires_integration(self, client, auth):
        r = client.post("/api/linear/issues/i1/comment",
                        json={"body": "hello"}, headers=auth)
        assert r.status_code == 400

    def test_write_assignee_requires_integration(self, client, auth):
        r = client.post("/api/linear/issues/i1/assignee",
                        json={"assignee_id": "u1"}, headers=auth)
        assert r.status_code == 400


# ---- get_client ----

class TestGetClient:
    def test_raises_when_no_integration(self, client):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            with pytest.raises(linear.LinearError, match="No Linear integration"):
                linear.get_client(db)
        finally:
            db.close()

    def test_returns_client_when_linked(self, client):
        from app.db import SessionLocal
        db = SessionLocal()
        try:
            linear.link_integration(
                db, access_token="my_token", workspace_id="ws", workspace_name="W",
            )
            lc = linear.get_client(db)
            assert lc.access_token == "my_token"
            lc.close()
        finally:
            db.close()


# ---- The tracker stays authoritative (PRD-P136 §Linear on the record) ----

_STATES = [
    {"id": "s_backlog", "name": "Backlog", "type": "backlog"},
    {"id": "s_todo", "name": "Todo", "type": "unstarted"},
    {"id": "s_doing", "name": "In Progress", "type": "started"},
    {"id": "s_done", "name": "Done", "type": "completed"},
]


def _fake_client(*, update_state_type: str | None):
    """A LinearClient stand-in: answers the team-states query and the status
    mutation, recording every GraphQL call."""
    fake = MagicMock()
    calls: list[tuple[str, dict]] = []

    def graphql(query, variables=None):
        calls.append((query, variables or {}))
        if "workflowStates" in query:
            return {"workflowStates": {"nodes": _STATES}}
        if "UpdateIssueStatus" in query:
            state = next(s for s in _STATES if s["id"] == variables["stateId"])
            if update_state_type is not None:
                state = {**state, "type": update_state_type}
            return {"issueUpdate": {"success": True, "issue": {"id": variables["id"], "state": state}}}
        if "AddComment" in query:
            return {"commentCreate": {"success": True, "comment": {"id": "c1", "body": variables["body"]}}}
        if "UpdateAssignee" in query:
            return {"issueUpdate": {"success": True, "issue": {"id": variables["id"]}}}
        raise AssertionError(f"unexpected query: {query}")

    fake.graphql.side_effect = graphql
    return fake, calls


class TestWriteBackSet:
    def test_write_back_set_is_status_comments_assignee(self):
        assert linear.WRITE_BACK_FIELDS == frozenset({"status", "comment", "assignee"})
        assert "description" in linear.NEVER_WRITTEN_BACK
        assert not linear.WRITE_BACK_FIELDS & linear.NEVER_WRITTEN_BACK

    def test_description_write_back_refused_naming_why(self):
        with pytest.raises(linear.LinearError, match="never written back"):
            linear.check_write_back("description")

    def test_field_outside_set_refused(self):
        with pytest.raises(linear.LinearError, match="not in the Linear write-back set"):
            linear.check_write_back("title")

    @pytest.mark.parametrize("field_name", ["status", "comment", "assignee"])
    def test_write_back_fields_allowed(self, field_name):
        linear.check_write_back(field_name)

    def test_no_mutation_writes_description(self):
        mutations = [
            linear._UPDATE_STATUS_MUTATION,
            linear._ADD_COMMENT_MUTATION,
            linear._UPDATE_ASSIGNEE_MUTATION,
        ]
        for m in mutations:
            assert "description" not in m

    def test_adapter_has_no_description_writer(self):
        names = [n for n in dir(linear) if "description" in n.lower()]
        assert names == []


class TestStatusWriteBackMapping:
    @pytest.mark.parametrize("status,state_id,canonical", [
        ("backlog", "s_todo", "backlog"),
        ("in_progress", "s_doing", "in_progress"),
        ("review", "s_doing", "in_progress"),
        ("done", "s_done", "done"),
    ])
    def test_status_maps_through_state_type(self, status, state_id, canonical):
        fake, calls = _fake_client(update_state_type=None)
        issue = linear.update_issue_status(fake, "iss_1", status, "team_1")
        mutation_vars = [v for q, v in calls if "UpdateIssueStatus" in q]
        assert mutation_vars == [{"id": "iss_1", "stateId": state_id}]
        assert issue["canonical_status"] == canonical
        assert issue["canonical_status"] == linear.LINEAR_STATE_TYPE_TO_STATUS[issue["state"]["type"]]

    def test_canonical_status_follows_the_tracker_not_the_request(self):
        # The tracker is authoritative: if Linear answers with a different state
        # type than asked for, Graphban records what Linear says.
        fake, _ = _fake_client(update_state_type="canceled")
        issue = linear.update_issue_status(fake, "iss_1", "in_progress", "team_1")
        assert issue["canonical_status"] == linear.LINEAR_STATE_TYPE_TO_STATUS["canceled"] == "done"

    def test_invalid_status_refused_before_any_call(self):
        fake, calls = _fake_client(update_state_type=None)
        with pytest.raises(linear.LinearError, match="Invalid status"):
            linear.update_issue_status(fake, "iss_1", "blocked", "team_1")
        assert calls == []

    def test_comment_and_assignee_still_write_back(self):
        fake, calls = _fake_client(update_state_type=None)
        assert linear.add_comment(fake, "iss_1", "hi")["body"] == "hi"
        linear.update_assignee(fake, "iss_1", None)
        assert [("AddComment" in q, "UpdateAssignee" in q) for q, _ in calls] == [
            (True, False), (False, True),
        ]


class TestDescriptionNeverFingerprinted:
    def test_sync_engine_refuses_description_fingerprint(self, client):
        from app.db import SessionLocal
        from app.services import sync_engine
        db = SessionLocal()
        try:
            with pytest.raises(ValueError, match="never written back"):
                sync_engine.fingerprint_write(
                    db, link_id="trl_x", issue_id="iss_1",
                    field_name="description", expected_version="v1",
                )
        finally:
            db.close()


class TestUnlinkLeavesMirror:
    def test_unlink_keeps_mirrored_rows(self, client):
        from app.db import SessionLocal
        from app.models import Organization, TrackerLink
        from app.services import sync_engine
        db = SessionLocal()
        try:
            if db.get(Organization, "org_unlink") is None:
                db.add(Organization(id="org_unlink", name="Unlink Org"))
                db.commit()
            link = TrackerLink(
                id="trl_unlink", org_id="org_unlink", project_id="core",
                tracker_kind="linear", tracker_team_id="t1", tracker_team_name="Eng",
                authority=True, field_mapping={}, write_back_comment=True,
            )
            db.add(link)
            db.commit()
            issue = linear.LinearIssue(
                id="lin_unlink", identifier="ENG-1", title="T", description="D",
                assignee_id=None, assignee_name=None, state_id="s1", state_name="Todo",
                state_type="unstarted", team_id="t1", team_name="Eng", labels=[],
                updated_at="2026-12-25T00:00:00Z", url="https://linear.app/i/ENG-1",
            )
            sync_engine.mirror_issue(db, link_id=link.id, issue=issue)
            linear.link_integration(db, access_token="tok", workspace_id="ws", workspace_name="W")
            assert linear.unlink_integration(db) is True
            db.expire_all()
            assert sync_engine.get_mirror(db, issue_id="lin_unlink") is not None
        finally:
            db.close()



class TestNewOAuthAdoptsMirror:
    """GRPH-2884: a new OAuth neither invalidates nor marks mirrored rows stale; the new
    link matches them by Linear issue id and they sync again in place."""

    def _setup(self, db, suffix):
        from app.models import Organization, TrackerLink
        org = f"org_reauth_{suffix}"
        if db.get(Organization, org) is None:
            db.add(Organization(id=org, name="Reauth Org"))
            db.commit()
        links = []
        # One link per (org, team): the link the new OAuth sets up is its own row.
        for lid, team in ((f"trl_old_{suffix}", "t1"), (f"trl_new_{suffix}", "t2")):
            links.append(TrackerLink(
                id=lid, org_id=org, project_id="core",
                tracker_kind="linear", tracker_team_id=team, tracker_team_name="Eng",
                authority=True, field_mapping={}, write_back_comment=True,
            ))
        db.add_all(links)
        db.commit()
        return links

    def _issue(self, iid, **kw):
        base = dict(
            id=iid, identifier="ENG-7", title="Old title", description="D",
            assignee_id=None, assignee_name=None, state_id="s1", state_name="Todo",
            state_type="unstarted", team_id="t1", team_name="Eng", labels=[],
            updated_at="2026-12-25T00:00:00Z", url="https://linear.app/i/ENG-7",
        )
        base.update(kw)
        return linear.LinearIssue(**base)

    @pytest.mark.parametrize("path", ["mirror", "reconcile"])
    def test_reauth_updates_mirrored_row_in_place(self, client, path):
        from app.db import SessionLocal
        from app.models import TrackerMirror
        from app.services import sync_engine
        db = SessionLocal()
        try:
            old, new = self._setup(db, path)
            iid = f"lin_reauth_{path}"
            linear.link_integration(db, access_token="tok_a", workspace_id="ws", workspace_name="W")
            sync_engine.mirror_issue(db, link_id=old.id, issue=self._issue(iid))
            # The OAuth is redone: unlink leaves the row, the new token links again.
            assert linear.unlink_integration(db) is True
            linear.link_integration(db, access_token="tok_b", workspace_id="ws", workspace_name="W")
            db.expire_all()
            kept = sync_engine.get_mirror(db, issue_id=iid)
            assert kept is not None and kept.title == "Old title"

            incoming = self._issue(iid, title="New title", updated_at="2026-12-25T01:00:00Z")
            if path == "mirror":
                sync_engine.mirror_issue(db, link_id=new.id, issue=incoming)
            else:
                diff = sync_engine.reconcile_issue(db, link=new, incoming=incoming)
                assert diff.changed_fields == ["title"]
            db.expire_all()
            rows = db.query(TrackerMirror).filter(TrackerMirror.issue_id == iid).all()
            assert len(rows) == 1
            assert rows[0].link_id == new.id
            assert rows[0].title == "New title"
            assert [m.issue_id for m in sync_engine.list_mirror_by_link(db, link_id=new.id)] == [iid]
            assert sync_engine.list_mirror_by_link(db, link_id=old.id) == []
        finally:
            db.close()

    def test_reconcile_rebinds_unchanged_row(self, client):
        from app.db import SessionLocal
        from app.services import sync_engine
        db = SessionLocal()
        try:
            old, new = self._setup(db, "same")
            iid = "lin_reauth_same"
            sync_engine.mirror_issue(db, link_id=old.id, issue=self._issue(iid))
            diff = sync_engine.reconcile_issue(db, link=new, incoming=self._issue(iid))
            assert diff.changed_fields == [] and not diff.external_edit
            db.expire_all()
            assert sync_engine.get_mirror(db, issue_id=iid).link_id == new.id
        finally:
            db.close()

# ---- GRPH-2879: the existing Linear link on the tracker shelf --------------------------------

class TestTrackerShelf:
    """GRPH-P136 "Linear on the record", part 3: the shelf is `tracker`, the connector is
    `linear`, the holder is the box that completed OAuth, grants name the Linear team and the
    Graphban project that receives its issues, and the fingerprint never is the token."""

    TOKEN = "lin_oauth_secret_token_value_9f8e7d"  # nosec B105 — a test fixture

    def _link(self, *, team: bool = True):
        from app.db import SessionLocal
        from app.models import Organization, TrackerLink
        with SessionLocal() as db:
            linear.link_integration(db, access_token=self.TOKEN,
                                    workspace_id="ws_1", workspace_name="Acme")
            if team:
                if db.get(Organization, "org_lin") is None:
                    db.add(Organization(id="org_lin", name="Lin Org"))
                db.add(TrackerLink(id="trl_lin1", org_id="org_lin", project_id="core",
                                   tracker_kind="linear", tracker_team_id="team_eng",
                                   tracker_team_name="Platform Eng"))
                db.commit()

    def test_fingerprint_is_stable_and_is_not_the_token(self, client):
        from app.db import SessionLocal
        self._link(team=False)
        with SessionLocal() as db:
            integ = linear.get_integration(db)
            fp = linear.token_fingerprint(integ)
            assert fp == "sha256:" + hashlib.sha256(self.TOKEN.encode()).hexdigest()[:16]
            assert self.TOKEN not in fp

    def test_nothing_linked_is_no_row(self, client):
        from app.db import SessionLocal
        with SessionLocal() as db:
            assert linear.tracker_installation(db) is None

    def test_installations_page_shows_linear_on_the_tracker_shelf(self, client, auth):
        self._link()
        with patch("app.services.linear.httpx") as http:
            r = client.get("/api/settings/installations", headers=auth)
            assert not http.method_calls, "showing the shelf must not call Linear"
        assert r.status_code == 200
        body = r.json()
        rows = [v for v in body["shelves"]["tracker"] if v["connector"] == "linear"]
        assert len(rows) == 1
        row = rows[0]
        assert row["shelf"] == "tracker" and row["holder"] == "box"
        assert row["holders"] == ["box"] and row["account_label"] == "Acme"
        assert row["grants"] == [{"project_id": "core", "repo_url": "", "reach": "unknown",
                                  "team_id": "team_eng", "team_name": "Platform Eng"}]
        assert row["key_fingerprint"].startswith("sha256:")
        assert self.TOKEN not in r.text

    def test_showing_the_shelf_writes_no_installation_row(self, client, auth):
        from app.db import SessionLocal
        from app.models import Installation
        self._link()
        client.get("/api/settings/installations", headers=auth)
        with SessionLocal() as db:
            assert db.query(Installation).filter_by(connector="linear").count() == 0

    def test_a_stored_linear_row_is_not_doubled(self, client, auth):
        from app.db import SessionLocal
        from app.services import projects
        self._link()
        with SessionLocal() as db:
            projects.save_installation(db, connector="linear", shelf="tracker")
            db.commit()
        body = client.get("/api/settings/installations", headers=auth).json()
        assert [v["connector"] for v in body["shelves"]["tracker"]].count("linear") == 1

    def test_status_route_returns_the_fingerprint_and_never_the_token(self, client, auth):
        self._link(team=False)
        r = client.get("/api/linear/status", headers=auth)
        assert r.status_code == 200
        assert r.json()["token_fingerprint"].startswith("sha256:")
        assert self.TOKEN not in r.text

    def test_status_when_unlinked_has_no_fingerprint(self, client, auth):
        r = client.get("/api/linear/status", headers=auth)
        assert r.json()["token_fingerprint"] is None


class TestDescriptionEditStaysHere:
    """GRPH-2885 acceptance (P136 "Linear on the record"): a description edit in Graphban is
    not sent to Linear. The Linear link is live and the project is linked to a team, yet the
    edit makes no Linear call, records no outbound write, and the tracker's description still
    wins on the next reconcile."""

    def test_a_description_edit_in_graphban_is_not_sent_to_linear(self, client, auth, monkeypatch):
        import httpx
        from app.db import SessionLocal
        from app.models import Organization, SyncFingerprint, TrackerLink
        from app.services import sync_engine

        calls: list[str] = []

        def _no_linear(self, *args, **kwargs):
            calls.append("graphql")
            raise AssertionError("a description edit must not call Linear")

        real_send = httpx.Client.send

        def _no_linear_http(self, request, *args, **kwargs):
            if "linear.app" in str(request.url):
                calls.append(str(request.url))
                raise AssertionError("a description edit must not reach api.linear.app")
            return real_send(self, request, *args, **kwargs)

        monkeypatch.setattr(linear.LinearClient, "graphql", _no_linear)
        monkeypatch.setattr(httpx.Client, "send", _no_linear_http)

        issue = linear.LinearIssue(
            id="lin_desc", identifier="ENG-7", title="T", description="tracker text",
            assignee_id=None, assignee_name=None, state_id="s1", state_name="Todo",
            state_type="unstarted", team_id="team_desc", team_name="Eng", labels=[],
            updated_at="2026-12-25T00:00:00Z", url="https://linear.app/i/ENG-7",
        )
        with SessionLocal() as db:
            linear.link_integration(db, access_token="tok_desc",  # nosec B106 — fixture
                                    workspace_id="ws_d", workspace_name="Acme")
            if db.get(Organization, "org_desc") is None:
                db.add(Organization(id="org_desc", name="Desc Org"))
            db.add(TrackerLink(id="trl_desc", org_id="org_desc", project_id="core",
                               tracker_kind="linear", tracker_team_id="team_desc",
                               tracker_team_name="Eng", authority=True, field_mapping={}))
            db.commit()
            sync_engine.mirror_issue(db, link_id="trl_desc", issue=issue)

        item = client.post("/api/items", headers=auth,
                           json={"title": "T", "description": "tracker text"}).json()
        r = client.patch(f"/api/items/{item['id']}", headers=auth,
                         json={"description": "edited in Graphban"})
        assert r.status_code == 200, r.text
        assert r.json()["description"] == "edited in Graphban"

        assert calls == []
        with SessionLocal() as db:
            assert db.query(SyncFingerprint).filter_by(
                link_id="trl_desc", field="description").count() == 0
            assert sync_engine.get_mirror(db, issue_id="lin_desc").description == "tracker text"
            # The tracker stays authoritative: a reconcile carrying its own description
            # applies it to the mirror; nothing Graphban edited travels the other way.
            link = db.get(TrackerLink, "trl_desc")
            changed = linear.LinearIssue(**{**issue.__dict__, "description": "tracker edit",
                                            "updated_at": "2026-12-25T01:00:00Z"})
            diff = sync_engine.reconcile_issue(db, link=link, incoming=changed)
            assert diff.applied == {"description": "tracker edit"}
            assert sync_engine.get_mirror(db, issue_id="lin_desc").description == "tracker edit"
        assert calls == []

    def test_there_is_no_route_that_writes_a_description_to_linear(self, client):
        from app.routers import linear as linear_router
        linear_writes = [r.path for r in linear_router.router.routes
                         if r.path.startswith("/linear/issues/") and "POST" in r.methods]
        assert sorted(linear_writes) == [
            "/linear/issues/{issue_id}/assignee",
            "/linear/issues/{issue_id}/comment",
            "/linear/issues/{issue_id}/status",
        ]
