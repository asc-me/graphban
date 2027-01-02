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
#   backend  tracked backend/ files are the build context. The server starts from only
#            the destinations backend/Dockerfile COPYs into the image workdir — scripts/
#            and tests/ stay out of it — then refusal coverage + manifests at app/data,
#            a non-editable install, and GET /health.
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
# Build context is backend/ alone: every tracked file, so a missing tracked file fails
# and the Dockerfile's COPY sources are present. This is not the directory the server
# starts in. backend/Dockerfile never puts tests/ or scripts/ into the image workdir.
build="$tmp/context"
mkdir -p "$build"

while IFS= read -r -d '' rel; do
  copy_one "$rel" "$build" "${rel#backend/}"
done < <(git -C "$root" ls-files -z -- backend)

# The paths backend/Dockerfile COPYs must all be in the build context.
for f in pyproject.toml alembic.ini uv.lock \
         scripts/refusal_ratchet.py scripts/lock_constraints.py \
         scripts/gban_skills.json scripts/gban_playbooks.json; do
  if [ ! -s "$build/$f" ]; then
    echo "image-context: backend/Dockerfile needs backend/$f, but the context has no non-empty file" >&2
    exit 1
  fi
done
for d in app alembic; do
  if [ ! -d "$build/$d" ]; then
    echo "image-context: backend/Dockerfile needs backend/$d/, but the context has no such directory" >&2
    exit 1
  fi
done

do_install=0
if [ -n "${IMAGE_CONTEXT_PYTHON:-}" ]; then
  py="$IMAGE_CONTEXT_PYTHON"
else
  do_install=1
  uv_cmd=()
  read -r -a uv_cmd <<< "${IMAGE_CONTEXT_UV:-uv}"
  "${uv_cmd[@]}" venv --python 3.12 "$tmp/venv"
  py="$tmp/venv/bin/python"
fi

# Image workdir (/app): only the COPY destinations that land there.
#   COPY pyproject.toml ./
#   COPY app ./app
#   COPY alembic ./alembic
#   COPY alembic.ini ./alembic.ini
#   COPY uv.lock ./uv.lock
# scripts/gban_skills.json and scripts/gban_playbooks.json are copied to app/data/, not
# left at scripts/. The ratchet and the lock helper go outside this directory, the way
# the Dockerfile copies them under /opt.
runtime="$tmp/app"
mkdir -p "$runtime"
cp -p "$build/pyproject.toml" "$runtime/pyproject.toml"
cp -a "$build/app" "$runtime/app"
cp -a "$build/alembic" "$runtime/alembic"
cp -p "$build/alembic.ini" "$runtime/alembic.ini"
cp -p "$build/uv.lock" "$runtime/uv.lock"

# backend/Dockerfile's build-time steps, in order: refusal coverage, then the two manifests
# copied into app/data and asserted non-empty. The ratchet scans <root>/backend/app, and
# the image symlinks that root's backend at the workdir.
ratchet="$tmp/ratchet"
mkdir -p "$ratchet/scripts"
cp "$build/scripts/refusal_ratchet.py" "$ratchet/scripts/refusal_ratchet.py"
ln -s "$runtime" "$ratchet/backend"
"$py" "$ratchet/scripts/refusal_ratchet.py" publish \
  "$runtime/app/data/refusal_coverage.json" "${GIT_SHA:-unknown}"
test -s "$runtime/app/data/refusal_coverage.json"
mkdir -p "$runtime/app/data"
cp "$build/scripts/gban_skills.json" "$runtime/app/data/gban_skills.json"
cp "$build/scripts/gban_playbooks.json" "$runtime/app/data/playbooks.json"
test -s "$runtime/app/data/gban_skills.json"
test -s "$runtime/app/data/playbooks.json"

if [ "$do_install" = "1" ]; then
  echo "image-context: backend install (non-editable, held to uv.lock)"
  lock="$tmp/lock"
  mkdir -p "$lock"
  cp "$build/scripts/lock_constraints.py" "$lock/lock_constraints.py"
  "$py" "$lock/lock_constraints.py" write "$runtime/uv.lock" "$lock/constraints.txt"
  "${uv_cmd[@]}" pip install --python "$py" "$runtime" -c "$lock/constraints.txt"
  "$py" "$lock/lock_constraints.py" check "$runtime/uv.lock" --strict
fi

port="$("$py" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
log="$tmp/server.log"
echo "image-context: backend start on 127.0.0.1:$port"
pushd "$runtime" >/dev/null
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
  PYTHONPATH="$runtime${PYTHONPATH:+:$PYTHONPATH}" \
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
