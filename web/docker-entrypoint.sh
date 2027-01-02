#!/bin/sh
# Front-end entrypoint (GRPH-1635): choose the snippets, then run Caddy with a watcher that
# reloads it, through the admin API and without a restart, when the box certificate changes.
set -eu

CONF=/etc/caddy
export HTTPS_SNIPPET="${CONF}/https.on.caddy"
case "$(printf %s "${HOSTED_MODE:-}" | tr 'A-Z' 'a-z')" in
  1|true|yes|on) export HTTPS_SNIPPET="${CONF}/https.off.caddy" ;;
esac
export REDIRECT_CHECK_URI="${REDIRECT_CHECK_URI-/api/https/redirect-check}"
if [ -n "${REDIRECT_CHECK_URI:-}" ] && [ "${HTTPS_SNIPPET}" = "${CONF}/https.on.caddy" ]; then
  export REDIRECT_SNIPPET="${CONF}/redirect.on.caddy"
else
  export REDIRECT_SNIPPET="${CONF}/redirect.off.caddy"
fi

# proxy-timeout:begin
# One model call may take LLM_TIMEOUT_SECONDS, and a call that times out is asked once more, so
# one request waits for a model up to LLM_ATTEMPTS times that. The proxy must wait longer, or
# the answer becomes the proxy's 504 while the API is still working (GRPH-3791). 30s past that
# worst case, never under the 120s a parked claim_cluster needs. A value that is not a number
# keeps the default. LLM_ATTEMPTS is CHAT_ATTEMPTS in backend/app/services/prds.py; a test
# holds the two equal.
LLM_ATTEMPTS=2
LLM_SECONDS=$(printf %s "${LLM_TIMEOUT_SECONDS:-90}" | awk '/^[0-9]+(\.[0-9]+)?$/ {print int($1 + 0.999); next} {print 90}')
PROXY_SECONDS=$((LLM_SECONDS * LLM_ATTEMPTS + 30))
[ "${PROXY_SECONDS}" -lt 120 ] && PROXY_SECONDS=120
export PROXY_TIMEOUT="${PROXY_SECONDS}s"
# proxy-timeout:end

TLS_DIR=/etc/graphban/tls
mkdir -p "${TLS_DIR}"
# Caddy refuses to start an https site whose certificate files are absent, and a fresh box has
# none until the API's CA writes them. Serve HTTP only until they exist.
if [ "${HTTPS_SNIPPET}" = "${CONF}/https.on.caddy" ] && { [ ! -s "${TLS_DIR}/box.crt" ] || [ ! -s "${TLS_DIR}/box.key" ]; }; then
  export HTTPS_SNIPPET="${CONF}/https.off.caddy"
  WAIT_FOR_CERT=1
fi

caddy run --config "${CONF}/Caddyfile" --adapter caddyfile &
CADDY=$!
trap 'kill $CADDY 2>/dev/null' TERM INT

stamp() { cat "${TLS_DIR}/box.crt" "${TLS_DIR}/box.key" "${TLS_DIR}"/acme/*.caddy 2>/dev/null | cksum; }

if [ "${HOSTED_MODE:-}" != "" ] && [ "${HTTPS_SNIPPET}" = "${CONF}/https.off.caddy" ] && [ -z "${WAIT_FOR_CERT:-}" ]; then
  wait $CADDY
  exit $?
fi

(
  last=$(stamp)
  while kill -0 $CADDY 2>/dev/null; do
    sleep 5
    now=$(stamp)
    if [ "$now" != "$last" ] && [ -s "${TLS_DIR}/box.crt" ] && [ -s "${TLS_DIR}/box.key" ]; then
      # A reload re-reads the Caddyfile: with the files present the https site is now in it.
      export HTTPS_SNIPPET="${CONF}/https.on.caddy"
      case "$(printf %s "${HOSTED_MODE:-}" | tr 'A-Z' 'a-z')" in 1|true|yes|on) export HTTPS_SNIPPET="${CONF}/https.off.caddy" ;; esac
      if caddy reload --config "${CONF}/Caddyfile" --adapter caddyfile --address localhost:2019 --force; then
        last=$now
      fi
    fi
  done
) &

wait $CADDY
