#!/usr/bin/env bash
# Build each shipped image from the files git tracks in its OWN folder, the way
# `docker compose` does (context: ./web and context: ./backend).
#
# CI runs the suites from the whole repository, so a web source file that imports
# `../../../../scripts/...`, or a backend file that reads `../scripts/...`, passes every
# test and then fails the next Docker build or update. This stages the folder's build
# context in a fresh temporary directory and runs the same stages the Dockerfile does
# there.
#
# The build context is what Docker would send from a server's checkout:
#   - only the files git tracks under the folder;
#   - a tracked symlink stays a symlink. Docker does not follow it, so a link that points
#     outside the folder is dangling in the image, and it is dangling here;
#   - minus what the folder's tracked .dockerignore leaves out;
#   - and it must hold every source the Dockerfile COPYs.
#
#   web      package.json + pnpm lockfile -> pnpm install -> rest of web -> pnpm build
#   backend  the server starts from only the destinations backend/Dockerfile COPYs into
#            the image workdir — scripts/ and tests/ stay out of it — then refusal
#            coverage + manifests at app/data, a non-editable install, and GET /health.
#
# The stages are written out below, not read from the Dockerfile. The Dockerfile's COPY
# lines are held equal to the ones this check stages, so a Dockerfile that copies
# something else fails here until the stages below are brought up to date.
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

# ---- the build context ------------------------------------------------------------------

# .dockerignore, in file order: an anchored regular expression per pattern, and whether the
# line is a `!` exception. The last pattern that matches a path, or a directory above it,
# decides. Patterns are anchored at the context root, the way Docker reads them: `dist`
# leaves out <folder>/dist and not <folder>/src/dist.
ignore_res=()
ignore_neg=()

ignore_regex() {
  local pat="$1" out="" i ch
  for ((i = 0; i < ${#pat}; i++)); do
    ch="${pat:i:1}"
    case "$ch" in
      '*')
        if [ "${pat:i+1:1}" = "*" ]; then
          i=$((i + 1))
          if [ "${pat:i+1:1}" = "/" ]; then
            i=$((i + 1))
            out+="(.*/)?"
          else
            out+=".*"
          fi
        else
          out+="[^/]*"
        fi
        ;;
      '?') out+="[^/]" ;;
      '.'|'+'|'('|')'|'|'|'{'|'}'|'^'|'$') out+="\\$ch" ;;
      *) out+="$ch" ;;
    esac
  done
  printf '%s' "$out"
}

load_dockerignore() {
  local folder="$1" line neg cr=$'\r'
  # A server has only what git tracks, so an untracked .dockerignore is not one.
  if ! git -C "$root" ls-files --error-unmatch -- "$folder/.dockerignore" >/dev/null 2>&1; then
    return 0
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%"$cr"}"
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    case "$line" in
      ''|'#'*) continue ;;
    esac
    neg=0
    if [ "${line:0:1}" = "!" ]; then
      neg=1
      line="${line:1}"
      line="${line#"${line%%[![:space:]]*}"}"
    fi
    while [ "${line:0:2}" = "./" ]; do line="${line:2}"; done
    line="${line#/}"
    line="${line%/}"
    if [ -z "$line" ]; then
      continue
    fi
    ignore_res+=("^($(ignore_regex "$line"))(/.*)?\$")
    ignore_neg+=("$neg")
  done < "$root/$folder/.dockerignore"
}

# Exit 0 when .dockerignore leaves this context-relative path out.
ignored() {
  local path="$1" i out=1
  for ((i = 0; i < ${#ignore_res[@]}; i++)); do
    if [[ "$path" =~ ${ignore_res[i]} ]]; then
      if [ "${ignore_neg[i]}" = "1" ]; then out=1; else out=0; fi
    fi
  done
  return "$out"
}

# Stage <folder>'s build context at <dest>. A tracked path missing from the working tree
# is a failure, not a silent omission. A symlink is copied as the link it is: `cp -p`
# would follow it and put a file from outside the folder into the context, which is the
# one thing this check exists to keep out.
stage_context() {
  local folder="$1" dest="$2" rel inside src
  mkdir -p "$dest"
  load_dockerignore "$folder"
  while IFS= read -r -d '' rel; do
    inside="${rel#"$folder"/}"
    if ignored "$inside"; then
      continue
    fi
    src="$root/$rel"
    if [ ! -e "$src" ] && [ ! -L "$src" ]; then
      echo "image-context: tracked file missing from the working tree: $rel" >&2
      return 1
    fi
    case "$inside" in
      */*) mkdir -p "$dest/${inside%/*}" ;;
    esac
    if [ -L "$src" ]; then
      ln -s "$(readlink "$src")" "$dest/$inside"
    else
      cp -p "$src" "$dest/$inside"
    fi
  done < <(git -C "$root" ls-files -z -- "$folder")
}

# Every COPY and ADD line of a Dockerfile, one per line, whitespace squeezed.
dockerfile_copies() {
  grep -E '^[[:space:]]*(COPY|ADD)[[:space:]]' "$1" \
    | sed -e 's/[[:space:]][[:space:]]*/ /g' -e 's/^ //' -e 's/ $//' || true
}

# The Dockerfile's COPY lines must be the ones this check stages, and every source they
# name must be in the staged context.
check_dockerfile() {
  local folder="$1" context="$2" expected="$3"
  local dockerfile="$context/Dockerfile" actual line words n i src
  if [ ! -f "$dockerfile" ]; then
    echo "image-context: $folder/Dockerfile is not in the build context" >&2
    return 1
  fi
  actual="$(dockerfile_copies "$dockerfile")"
  if [ "$actual" != "$expected" ]; then
    echo "image-context: $folder/Dockerfile's COPY lines are not the ones this check stages." >&2
    echo "image-context: bring scripts/image_context_check.sh up to date with the Dockerfile (< staged, > Dockerfile):" >&2
    diff <(printf '%s\n' "$expected") <(printf '%s\n' "$actual") >&2 || true
    return 1
  fi
  while IFS= read -r line; do
    case "$line" in
      *--from=*) continue ;;
    esac
    words=()
    read -r -a words <<< "$line"
    n=${#words[@]}
    for ((i = 1; i < n - 1; i++)); do
      src="${words[i]}"
      case "$src" in
        --*) continue ;;
        # A wildcard may match nothing (`pnpm-lock.yaml*`).
        *[*?[]*) continue ;;
      esac
      src="${src#./}"
      src="${src#/}"
      # -e follows a link, the way COPY follows a source that is one: a link out of the
      # folder is dangling in the staged context.
      if [ ! -e "$context/$src" ]; then
        echo "image-context: $folder/Dockerfile copies $src, which is not in the build context" >&2
        return 1
      fi
    done
  done <<< "$actual"
}

context="$tmp/context"

if [ "$mode" = "web" ]; then
  stage_context web "$context"
  check_dockerfile web "$context" \
'COPY package.json pnpm-lock.yaml* ./
COPY . .
COPY Caddyfile https.on.caddy https.off.caddy redirect.on.caddy redirect.off.caddy /etc/caddy/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY --from=build /app/dist /usr/share/caddy/html'

  # web/Dockerfile build stage, in its workdir:
  #   COPY package.json pnpm-lock.yaml* ./
  #   RUN pnpm install --frozen-lockfile || pnpm install
  #   COPY . .
  #   RUN pnpm build
  workdir="$tmp/web"
  mkdir -p "$workdir"
  cp -p "$context/package.json" "$workdir/package.json"
  for lock in "$context"/pnpm-lock.yaml*; do
    if [ -e "$lock" ]; then
      cp -p "$lock" "$workdir/"
    fi
  done

  pnpm_cmd=()
  read -r -a pnpm_cmd <<< "${IMAGE_CONTEXT_PNPM:-pnpm}"
  echo "image-context: web install (tracked package.json + lockfile only)"
  (
    cd "$workdir"
    # Same release-age gate as web/Dockerfile.
    export NPM_CONFIG_MINIMUM_RELEASE_AGE=0
    "${pnpm_cmd[@]}" install --frozen-lockfile || "${pnpm_cmd[@]}" install
  )

  # COPY . . — the rest of the context, and nothing outside it. -a keeps links as links.
  cp -a "$context/." "$workdir/"

  echo "image-context: web build"
  (
    cd "$workdir"
    export VITE_CONSOLE_URL="${VITE_CONSOLE_URL:-https://graphban-console-console-production-ascme-labs.unkey.app}"
    "${pnpm_cmd[@]}" build
  )
  echo "image-context: web OK"
  exit 0
fi

# ---- backend ---------------------------------------------------------------------------
# The build context is not the directory the server starts in. backend/Dockerfile never
# puts tests/ or scripts/ into the image workdir.
build="$context"
stage_context backend "$build"
check_dockerfile backend "$build" \
'COPY pyproject.toml ./
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini
COPY scripts/refusal_ratchet.py /opt/ratchet/scripts/refusal_ratchet.py
COPY scripts/gban_skills.json ./app/data/gban_skills.json
COPY scripts/gban_playbooks.json ./app/data/playbooks.json
COPY uv.lock ./uv.lock
COPY scripts/lock_constraints.py /opt/lock/lock_constraints.py'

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
# A named COPY source that is a link is followed; links inside a copied directory stay
# links, so one that points at scripts/ has nothing to point at in the workdir.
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
