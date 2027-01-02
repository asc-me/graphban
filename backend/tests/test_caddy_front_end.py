"""The Caddy front end keeps what the nginx one was paid for (GRPH-523, GRPH-1635).

Reads `web/Caddyfile` and the snippets it imports. The behaviour itself is proven against the
real image by `web/verify-upstream-reresolution.sh`; these pin the lines whose loss is silent.
"""
from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "web"
CADDYFILE = (WEB / "Caddyfile").read_text()


def _code() -> str:
    return "\n".join(ln for ln in CADDYFILE.splitlines() if not ln.strip().startswith("#"))


def test_proxied_paths_are_not_rewritten():
    """A `rewrite`/`uri` directive or a path on the upstream address would change the path the
    API sees while still following a redeploy, so the re-resolution harness stays green."""
    assert not re.search(r"^\s*(rewrite|uri|handle_path)\b", _code(), re.M)
    passes = re.findall(r"reverse_proxy\s+(\S+)", _code())
    assert len(passes) == 4, passes  # org subdomains, /api/*, OAuth discovery, /health
    assert all(p == "{$API_SCHEME}://{$API_UPSTREAM}" for p in passes), passes


def test_oauth_discovery_reaches_the_api_not_the_spa():
    """GRPH-3068: RFC 9728 / RFC 8414 documents live at the root `/.well-known/`, which the SPA
    fallback would otherwise answer with index.html."""
    m = re.search(r"@oauth_discovery path ([^\n]+)", _code())
    assert m, "no @oauth_discovery matcher"
    paths = m.group(1).split()
    for p in ("/.well-known/oauth-protected-resource/*", "/.well-known/oauth-authorization-server",
              "/.well-known/openid-configuration"):
        assert p in paths
    assert "handle @oauth_discovery {" in _code()


def test_spa_is_the_fallback_and_history_routes_resolve_to_index():
    assert "try_files {path} {path}/ /index.html" in CADDYFILE


def test_cloud_apex_is_exempt_from_the_org_wildcard():
    assert "host *.graphban.dev" in CADDYFILE
    assert "not host cloud.graphban.dev" in CADDYFILE


def test_xff_is_appended_not_overwritten():
    """The API reads TRUSTED_HOPS hops from the right; appending keeps a spoofed prefix to the
    left of the real client."""
    assert "trusted_proxies static 0.0.0.0/0 ::/0" in CADDYFILE


def test_admin_api_is_loopback_only():
    assert re.search(r"^\s*admin localhost:2019\s*$", CADDYFILE, re.M)
    assert "0.0.0.0:2019" not in CADDYFILE


def test_access_log_drops_the_query_string_and_headers():
    """The share link's credential travels as `?token=`; it must not reach the log store."""
    log = CADDYFILE.split("(access_log)")[1].split("(proxy_headers)")[0]
    assert r"request>uri regexp \?.*$" in log
    assert "request>headers delete" in log


def test_on_demand_tls_asks_the_api():
    assert "ask {$ASK_URL}" in CADDYFILE


def test_https_listener_is_on_its_own_port_and_loads_the_box_certificate():
    snippet = (WEB / "https.on.caddy").read_text()
    assert "https://:{$HTTPS_PORT}" in snippet
    assert "/etc/graphban/tls/box.crt /etc/graphban/tls/box.key" in snippet
    assert "{$HTTPS_PORT}" not in (WEB / "https.off.caddy").read_text()


def test_hosted_mode_removes_the_https_listener():
    entry = (WEB / "docker-entrypoint.sh").read_text()
    assert 'HOSTED_MODE' in entry and "https.off.caddy" in entry


def test_proxy_timeouts_outlive_a_park_and_an_llm_call():
    from app.config import settings
    from app.services import failover
    from app.services.fleet import MAX_WAIT_SECONDS
    from app.services.prds import CHAT_ATTEMPTS

    m = re.search(r"response_header_timeout\s+\{\$PROXY_TIMEOUT:(\d+)s\}", CADDYFILE)
    assert m, "no response_header_timeout — the default would sever a full park"
    assert int(m.group(1)) > MAX_WAIT_SECONDS
    assert int(m.group(1)) > failover.budget_seconds(CHAT_ATTEMPTS, settings.llm_timeout_seconds)


def test_security_headers_are_set_on_every_response():
    block = CADDYFILE.split("(security_headers)")[1].split("(access_log)")[0]
    for name in ("X-Content-Type-Options", "Referrer-Policy", "Strict-Transport-Security",
                 "Content-Security-Policy"):
        assert name in block


def test_assets_cache_hard_and_the_shell_revalidates():
    assets = CADDYFILE.split("handle /assets/*")[1].split("handle {")[0]
    shell = CADDYFILE.split("handle {\n")[1]
    assert "immutable" in assets and "no-cache" not in assets
    assert "no-cache" in shell


def _proxy_timeout_for(llm: str | None) -> str:
    """Run the entrypoint's own derivation block in sh and return PROXY_TIMEOUT."""
    import subprocess
    script = (WEB / "docker-entrypoint.sh").read_text()
    block = script.split("# proxy-timeout:begin")[1].split("# proxy-timeout:end")[0]
    env = {"PATH": "/usr/bin:/bin"}
    if llm is not None:
        env["LLM_TIMEOUT_SECONDS"] = llm
    out = subprocess.run(["sh", "-c", block + '\nprintf %s "$PROXY_TIMEOUT"'],
                         env=env, capture_output=True, text=True, check=True)
    return out.stdout


def test_proxy_waits_longer_than_the_ai_limit_for_90_and_180():
    """GRPH-3791: one setting. At 180 a call hitting the limit is answered by the API (its own
    message) before the proxy's wait ends, for /api/* and for an organization's own address.

    "Longer than the AI limit" is not enough: a call that times out is asked once more, so
    the wait to outlast is the whole budget `chat_with_retry` runs under, not one call."""
    from app.services import failover
    from app.services.prds import CHAT_ATTEMPTS

    for llm in ("90", "180", "90.0", "180.5", "600"):
        wait = int(_proxy_timeout_for(llm).rstrip("s"))
        assert wait > failover.budget_seconds(CHAT_ATTEMPTS, float(llm)), (llm, wait)
    assert _proxy_timeout_for(None) == "210s"
    assert _proxy_timeout_for("90") == "210s"
    assert _proxy_timeout_for("180") == "390s"
    assert _proxy_timeout_for("junk") == "210s"
    assert _proxy_timeout_for("30") == "120s", "never under what a parked claim_cluster needs"
    # Both the org block and /api/* read the derived value, not a literal.
    assert len(re.findall(r"response_header_timeout \{\$PROXY_TIMEOUT:210s\}", CADDYFILE)) == 2
    assert len(re.findall(r"write_timeout \{\$PROXY_TIMEOUT:210s\}", CADDYFILE)) == 2
    assert not re.search(r"(response_header|write)_timeout\s+\d", _code())


def test_the_entrypoint_counts_the_attempts_the_api_makes():
    """The shell cannot import `CHAT_ATTEMPTS`, so it carries a copy. Raising one without the
    other puts the proxy's wait back under the API's, which is GRPH-3791 again."""
    from app.services import failover
    from app.services.prds import CHAT_ATTEMPTS

    script = (WEB / "docker-entrypoint.sh").read_text()
    m = re.search(r"^LLM_ATTEMPTS=(\d+)$", script, re.M)
    assert m, "the entrypoint no longer says how many attempts it sized the wait for"
    assert int(m.group(1)) == CHAT_ATTEMPTS == failover.MODEL_WAITS
