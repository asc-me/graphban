"""GRPH-3414 — box-wide settings routes answer only the box admin."""
from app.routers import admin, https, oauth, settings as settings_router

# Routes on these routers that are deliberately not box-admin gated, with why.
EXEMPT = {
    ("GET", "/https/ca.crt"): "public CA download",
    ("GET", "/https/ask"): "Caddy's internal on-demand TLS check",
    ("GET", "/https/redirect-check"): "internal reach probe",
    ("GET", "/settings/arbiter"): "any signed-in person reads the server arbiter setting",
    ("PUT", "/settings/arbiter"): "gated inline: person-only and box admin (refuse_unless_box_admin rules)",
    ("GET", "/settings/arbiter/status"): "gated inline: person-only; machines, server totals and the last failure only for the box admin, others get the rows of projects they can read (GRPH-3433)",
    ("POST", "/settings/arbiter/keys"): "gated inline: person-only and box admin (settings.arbiter_key_* rules)",
    ("GET", "/settings/arbiter/keys"): "gated inline: person-only and box admin (settings.arbiter_key_* rules)",
    ("DELETE", "/settings/arbiter/keys/{key_id}"): "gated inline: person-only and box admin (settings.arbiter_key_* rules)",
    ("GET", "/settings/key-idle"): "any person reads how long their own keys live",
    ("GET", "/settings/github-app/callback"): "top-level redirect from GitHub, carries a state",
    ("GET", "/https"): "gated inline: box admin on a self-host, any signed-in person when hosted",
    # The MCP sign-in flow itself is the person's own; only metadata-documents is box-wide.
    ("GET", "/.well-known/oauth-protected-resource"): "MCP OAuth discovery",
    ("GET", "/.well-known/oauth-protected-resource/api/mcp"): "MCP OAuth discovery",
    ("GET", "/.well-known/oauth-authorization-server"): "MCP OAuth discovery",
    ("GET", "/.well-known/openid-configuration"): "MCP OAuth discovery",
    ("POST", "/api/oauth/register"): "person's own MCP client registration",
    ("POST", "/api/oauth/token"): "person's own MCP token exchange",
    ("GET", "/api/oauth/authorize"): "person's own MCP authorization redirect",
    ("POST", "/api/oauth/authorize/request"): "person's own MCP authorization details",
    ("POST", "/api/oauth/authorize"): "person's own MCP authorization approval",
    ("POST", "/api/oauth/authorize/deny"): "person's own MCP authorization denial",
    ("GET", "/api/oauth/connections"): "person's own MCP connections",
    ("DELETE", "/api/oauth/connections/{connection_id}"): "person's own MCP connection revoke",
}


def _routers():
    return [https.router, settings_router.router, oauth.router, admin.box_router]


def _gated(route) -> bool:
    gates = {https._operator, settings_router._operator, oauth._operator}

    def walk(dep):
        if dep.call in gates:
            return True
        return any(walk(d) for d in dep.dependencies)

    return walk(route.dependant) or any(
        d.dependency in gates for d in getattr(route, "dependencies", []))


def test_every_route_on_the_box_routers_is_gated_or_listed():
    """A new route on these routers without the box-admin gate fails here."""
    missing = []
    for router in _routers():
        for route in router.routes:
            for method in route.methods - {"HEAD", "OPTIONS"}:
                if (method, route.path) in EXEMPT:
                    continue
                if not _gated(route):
                    missing.append((method, route.path))
    assert not missing, f"routes without the box-admin gate: {missing}"


def _member_headers(client):
    r = client.post("/api/auth/register", json={
        "name": "Member", "email": "member@example.com", "handle": "member",
        "password": "s3cure-pass", "accept_license": True})
    assert r.status_code == 201, r.text
    token = client.post("/api/auth/login", json={
        "email": "member@example.com", "password": "s3cure-pass"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_a_non_admin_is_refused_on_every_gated_route(client, auth):
    member = _member_headers(client)
    seen = 0
    for router in _routers():
        for route in router.routes:
            if not _gated(route):
                continue
            path = route.path.replace("{name}", "x.example").replace("{installation_id}", "x")
            if "{" in path:
                path = path.replace("{", "").replace("}", "")
            for method in route.methods - {"HEAD", "OPTIONS"}:
                r = client.request(method, path if path.startswith("/api") else "/api" + path, headers=member, json={})
                assert r.status_code == 403, (method, path, r.status_code, r.text)
                seen += 1
    assert seen > 20


def test_the_box_admin_still_reaches_the_reads(client, auth):
    assert client.get("/api/https", headers=auth).status_code == 200
    assert client.get("/api/settings/log-export", headers=auth).status_code == 200
    assert client.get("/api/settings/installations", headers=auth).status_code == 200


def test_a_non_admin_cannot_read_the_https_status(client, auth):
    assert client.get("/api/https", headers=_member_headers(client)).status_code == 403
