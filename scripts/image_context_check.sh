#!/usr/bin/env bash
# Build each shipped image from the files git tracks in its OWN folder, the way
# `docker compose` does (context: ./web and context: ./backend).
#
# CI runs the suites from the whole repository, so a web source file that imports
# `../../../../scripts/...`, or a backend file that reads `../scripts/...`, passes every
# test and then fails the next Docker build or update. This copies only the tracked files
# under the folder into a fresh temporary directory and runs the same stages the
# Dockerfile does there:
#
#   web      package.json + pnpm lockfile -> pnpm install -> rest of web -> pnpm build
#   backend  tracked backend/ files -> refusal coverage + manifests -> install/start ->
#            GET /health answers
#
# Usage: scripts/image_context_check.sh {web|backend} [repo-root]
#
# Environment overrides (used by the tests and by CI):
#   IMAGE_CONTEXT_PNPM    command for pnpm (default: pnpm)
#   IMAGE_CONTEXT_UV      command for uv (default: uv)
#   IMAGE_CONTEXT_PYTHON  interpreter already having the backend dependencies; when set,
#                         the backend check skips creating a temporary venv and installing
set -euo pipefail

usage() {
  echo "usage: $0 {web|backend} [repo-root]" >&2
  exit 2
}

mode="${1:-}"
case "$mode" in
  web|backend) ;;
  *) usage ;;
esac

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="${2:-$(cd "$script_dir/.." && pwd)}"
if ! git -C "$root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "image-context: $root is not a git work tree" >&2
  exit 2
fi
root="$(cd "$root" && pwd)"

tmp="$(mktemp -d "${TMPDIR:-/tmp}/image-context-${mode}.XXXXXX")"
server_pid=""
cleanup() {
  if [ -n "$server_pid" ] && kill -0 "$server_pid" 2>/dev/null; then
    kill "$server_pid" 2>/dev/null || true
    wait "$server_pid" 2>/dev/null || true
  fi
  rm -rf "$tmp"
}
trap cleanup EXIT

# Copy one git-tracked file from the repository into the isolated context. A tracked path
# missing from the working tree is a failure, not a silent omission.
copy_one() {
  local rel="$1" dest_root="$2" rel_in_context="$3"
  local src="$root/$rel"
  if [ ! -e "$src" ] && [ ! -L "$src" ]; then
    echo "image-context: tracked file missing from the working tree: $rel" >&2
    return 1
  fi
  mkdir -p "$dest_root/$(dirname "$rel_in_context")"
  cp -p "$src" "$dest_root/$rel_in_context"
}

if [ "$mode" = "web" ]; then
  ctx="$tmp/web"
  mkdir -p "$ctx"

  # web/Dockerfile build stage:
  #   COPY package.json pnpm-lock.yaml* ./
  #   RUN pnpm install --frozen-lockfile || pnpm install
  #   COPY . .
  #   RUN pnpm build
  while IFS= read -r -d '' rel; do
    case "$rel" in
      web/package.json|web/pnpm-lock.yaml|web/pnpm-lock.yaml.*)
        copy_one "$rel" "$ctx" "${rel#web/}" ;;
    esac
  done < <(git -C "$root" ls-files -z -- web)

  if [ ! -f "$ctx/package.json" ]; then
    echo "image-context: web/package.json is not tracked by git" >&2
    exit 1
  fi

  pnpm_cmd=()
  read -r -a pnpm_cmd <<< "${IMAGE_CONTEXT_PNPM:-pnpm}"
  echo "image-context: web install (tracked package.json + lockfile only)"
  (
    cd "$ctx"
    # Same release-age gate as web/Dockerfile.
    export NPM_CONFIG_MINIMUM_RELEASE_AGE=0
    "${pnpm_cmd[@]}" install --frozen-lockfile || "${pnpm_cmd[@]}" install
  )

  # COPY . . — the rest of the tracked files under web/, and nothing outside it.
  while IFS= read -r -d '' rel; do
    case "$rel" in
      web/package.json|web/pnpm-lock.yaml|web/pnpm-lock.yaml.*) ;;
      *) copy_one "$rel" "$ctx" "${rel#web/}" ;;
    esac
  done < <(git -C "$root" ls-files -z -- web)

  echo "image-context: web build"
  (
    cd "$ctx"
    export VITE_CONSOLE_URL="${VITE_CONSOLE_URL:-https://graphban-console-console-production-ascme-labs.unkey.app}"
    "${pnpm_cmd[@]}" build
  )
  echo "image-context: web OK"
  exit 0
fi

# ---- backend ---------------------------------------------------------------------------
ctx="$tmp/app"
mkdir -p "$ctx"

# Build context is backend/ alone: copy every tracked file under it, preserving paths.
while IFS= read -r -d '' rel; do
  copy_one "$rel" "$ctx" "${rel#backend/}"
done < <(git -C "$root" ls-files -z -- backend)

# The paths backend/Dockerfile COPYs must all be in the build context.
for f in pyproject.toml alembic.ini uv.lock \
         scripts/refusal_ratchet.py scripts/lock_constraints.py \
         scripts/gban_skills.json scripts/gban_playbooks.json; do
  if [ ! -s "$ctx/$f" ]; then
    echo "image-context: backend/Dockerfile needs backend/$f, but the context has no non-empty file" >&2
    exit 1
  fi
done
for d in app alembic; do
  if [ ! -d "$ctx/$d" ]; then
    echo "image-context: backend/Dockerfile needs backend/$d/, but the context has no such directory" >&2
    exit 1
  fi
done

if [ -n "${IMAGE_CONTEXT_PYTHON:-}" ]; then
  py="$IMAGE_CONTEXT_PYTHON"
else
  uv_cmd=()
  read -r -a uv_cmd <<< "${IMAGE_CONTEXT_UV:-uv}"
  echo "image-context: backend install (non-editable, held to uv.lock)"
  "${uv_cmd[@]}" venv --python 3.12 "$tmp/venv"
  py="$tmp/venv/bin/python"
  "$py" "$ctx/scripts/lock_constraints.py" write "$ctx/uv.lock" "$tmp/constraints.txt"
  "${uv_cmd[@]}" pip install --python "$py" "$ctx" -c "$tmp/constraints.txt"
  "$py" "$ctx/scripts/lock_constraints.py" check "$ctx/uv.lock" --strict
fi

# backend/Dockerfile's build-time steps, in order: refusal coverage, then the two manifests
# copied into app/data and asserted non-empty.
ratchet="$tmp/ratchet"
mkdir -p "$ratchet/scripts"
cp "$ctx/scripts/refusal_ratchet.py" "$ratchet/scripts/refusal_ratchet.py"
ln -s "$ctx" "$ratchet/backend"
"$py" "$ratchet/scripts/refusal_ratchet.py" publish \
  "$ctx/app/data/refusal_coverage.json" "${GIT_SHA:-unknown}"
test -s "$ctx/app/data/refusal_coverage.json"
mkdir -p "$ctx/app/data"
cp "$ctx/scripts/gban_skills.json" "$ctx/app/data/gban_skills.json"
cp "$ctx/scripts/gban_playbooks.json" "$ctx/app/data/playbooks.json"
test -s "$ctx/app/data/gban_skills.json"
test -s "$ctx/app/data/playbooks.json"

port="$("$py" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
log="$tmp/server.log"
echo "image-context: backend start on 127.0.0.1:$port"
pushd "$ctx" >/dev/null
env \
  DATABASE_URL="sqlite:///$tmp/context.db" \
  HOST=127.0.0.1 \
  PORT="$port" \
  WEB_CONCURRENCY=1 \
  SEED_ON_START="${SEED_ON_START:-false}" \
  JWT_SECRET="${JWT_SECRET:-image-context-check-secret-0123456789abcdef}" \
  BIND_ADDRESS=127.0.0.1 \
  CREDENTIAL_RETRY_SECONDS=0 \
  MEMORY_JUDGE_REFRESH_SECONDS=0 \
  PLAN_GRANT_CHECK_SECONDS=0 \
  LOG_EXPORT_SECONDS=0 \
  AUTO_UPDATE_TICK_SECONDS=0 \
  QUESTION_SWEEP_SECONDS=0 \
  TLS_SYNC_SECONDS=0 \
  SYNC_FLUSH_SECONDS=0 \
  PROPOSAL_POLL_SECONDS=0 \
  CI_PULL_SECONDS=0 \
  REPO_VISIBILITY_SECONDS=0 \
  REGISTRATION_SEND_SECONDS=0 \
  PYTHONPATH="$ctx${PYTHONPATH:+:$PYTHONPATH}" \
  "$py" -m app.serve >"$log" 2>&1 &
server_pid=$!
popd >/dev/null

healthy=0
for _ in $(seq 1 300); do
  if ! kill -0 "$server_pid" 2>/dev/null; then
    break
  fi
  if "$py" - "$port" <<'PY' >/dev/null 2>&1
import sys
import urllib.request

with urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/health", timeout=2) as response:
    body = response.read().decode("utf-8")
    if response.status != 200 or "status" not in body:
        raise SystemExit(f"unexpected health response: {response.status} {body!r}")
PY
  then
    healthy=1
    break
  fi
  sleep 0.2
done

if [ "$healthy" != "1" ]; then
  echo "image-context: backend did not answer /health" >&2
  if [ -f "$log" ]; then
    cat "$log" >&2
  fi
  exit 1
fi

echo "image-context: backend health answered on 127.0.0.1:$port"
