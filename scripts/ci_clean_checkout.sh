#!/usr/bin/env bash
# HW4 C7: the project from a clean checkout of a COMMITTED revision, the way a new user gets it (README "Запуск за
# 10 хвилин"), without touching the running stack of this repo or its .env:
#   1. git clone of <ref> (default HEAD) into a temp dir; a dirty working tree is refused (--allow-dirty: test the
#      committed sha anyway, with a warning: uncommitted changes are NOT part of the test);
#   2. unit tests as CI runs them, in a fresh python:3.12-slim container: pip install -r requirements.txt and the
#      tokenizers prefetch (install phase, network allowed), then NO_NETWORK=1 HF_HUB_OFFLINE=1 pytest -q tests;
#      the clone is mounted read-only and copied inside, pip's cache is the docker volume aieng-cc-pip-cache;
#   3. cp .env.example .env in the clone (+ OPENROUTER_API_KEY / API_KEYS only from the caller's environment),
#      docker compose up -d --build --wait under its own project name, image tag and host port (an override file
#      outside the clone; the main stack's ai-engineering-app image and 127.0.0.1:8000 are never used), then
#      GET /readyz = 200 and, only when both keys were given, one POST /v1/ask (a real model call, ~$0.002);
#   cleanup on every exit: docker compose down -v of the test project, its image, the temp dir.
# Exit codes: 0 all checks passed, 1 a check failed, 2 usage / precondition (dirty tree, unknown ref, no docker).
# Usage: scripts/ci_clean_checkout.sh [--allow-dirty] [--dry-run] [<ref>]
#   CLEAN_CHECKOUT_PORT: first host port to try for the api (default 18000; the first free one from there is used).
set -euo pipefail

usage() { sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; }

DRY_RUN=0
ALLOW_DIRTY=0
REF=HEAD
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
    *) REF="$1" ;;
  esac
  shift
done

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
git rev-parse --git-dir >/dev/null 2>&1 || { echo "not a git checkout: $REPO" >&2; exit 2; }
SHA="$(git rev-parse --verify --quiet "${REF}^{commit}")" || { echo "unknown ref: $REF" >&2; exit 2; }

if [ -n "$(git status --porcelain)" ]; then
  if [ "$ALLOW_DIRTY" = 1 ]; then
    echo "WARNING: the working tree is dirty; testing the committed $SHA, uncommitted changes are NOT tested" >&2
  else
    echo "the working tree is dirty (git status --porcelain is not empty): commit first, or pass --allow-dirty" \
         "to test the committed $SHA anyway" >&2
    exit 2
  fi
fi

# a free host port from CLEAN_CHECKOUT_PORT on (bash /dev/tcp: a successful connect = taken); never 8000
port_taken() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
PORT="${CLEAN_CHECKOUT_PORT:-18000}"
while [ "$PORT" = 8000 ] || port_taken "$PORT"; do PORT=$((PORT + 1)); done

RUN_ID="$(date +%Y%m%d%H%M%S)-$$-$RANDOM"
PROJECT="aieng-cc-$RUN_ID"            # compose project: own containers, network and volumes
IMAGE="aieng-cc-app:$RUN_ID"          # own image tag (the main stack's is ai-engineering-app)
PIP_VOLUME="aieng-cc-pip-cache"       # pip download cache of step 2, kept across runs (docker volume rm to drop)

echo "sha=$SHA"
echo "ref=$REF"
echo "project=$PROJECT"
echo "image=$IMAGE"
echo "port=$PORT"
[ "$DRY_RUN" = 1 ] && exit 0

for tool in docker curl; do
  command -v "$tool" >/dev/null || { echo "$tool is required" >&2; exit 2; }
done

TMP="$(mktemp -d "${TMPDIR:-/tmp}/aieng-cc.XXXXXX")"
CLONE="$TMP/repo"
OVERRIDE="$TMP/compose.override.yaml"
STACK=0

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if [ "$STACK" = 1 ]; then
    echo "== cleanup: docker compose down -v ($PROJECT)"
    env -u LLM_FAULTS docker compose --project-directory "$CLONE" -f "$CLONE/compose.yaml" -f "$OVERRIDE" -p "$PROJECT" down -v --remove-orphans >/dev/null 2>&1 \
      || echo "WARNING: docker compose down -v of $PROJECT failed" >&2
    docker image rm -f "$IMAGE" >/dev/null 2>&1 || true
  fi
  rm -rf "$TMP" || echo "WARNING: could not remove $TMP" >&2
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

now() { date +%s; }
FAIL=0

# ---------------------------------------------------------------- 1. clone
echo "== 1. git clone $SHA -> $CLONE"
git clone --quiet --no-local --no-checkout "$REPO" "$CLONE"
git -C "$CLONE" -c advice.detachedHead=false checkout --quiet --detach "$SHA"
echo "clone: $(git -C "$CLONE" rev-parse HEAD), $(git -C "$CLONE" ls-files | wc -l) tracked files"

# ---------------------------------------------------------------- 2. tests without network
echo "== 2. pytest without network in a fresh python:3.12-slim (pip cache volume $PIP_VOLUME)"
t0=$(now)
set +e
docker run --rm --name "$PROJECT-pytest" \
  -v "$CLONE:/repo:ro" -v "$PIP_VOLUME:/root/.cache/pip" \
  -e PIP_ROOT_USER_ACTION=ignore -e PIP_DISABLE_PIP_VERSION_CHECK=1 \
  python:3.12-slim bash -euo pipefail -c '
    # git: as on the CI runner (tests/test_repo_hygiene.py reads git ls-files)
    apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends git >/dev/null
    cp -r /repo /src && cd /src
    pip install -q -r requirements.txt
    export TIKTOKEN_CACHE_DIR=/tmp/tiktoken
    # both tokenizers the code loads at import (agent.synthetic / rag.ingest: cl100k_base, rag.answer: o200k_base)
    python -c "import tiktoken; [tiktoken.get_encoding(e) for e in (\"cl100k_base\", \"o200k_base\")]"
    echo "python $(python -c "import platform; print(platform.python_version())"); pytest without network:"
    NO_NETWORK=1 HF_HUB_OFFLINE=1 python -m pytest -q -p no:cacheprovider tests
  ' 2>&1 | tee "$TMP/pytest.log" | grep -vE '^\.|^[.sxFE]+ +\[ *[0-9]+%\]$'
PYTEST_RC=${PIPESTATUS[0]}
set -e
PYTEST_SECONDS=$(( $(now) - t0 ))
PYTEST_SUMMARY="$(grep -E '[0-9]+ (passed|failed|error)' "$TMP/pytest.log" | tail -1 | tr -d '=' | xargs || true)"
echo "pytest: exit $PYTEST_RC, ${PYTEST_SUMMARY:-no summary}, ${PYTEST_SECONDS} s (install + run)"
[ "$PYTEST_RC" = 0 ] || FAIL=1

# ---------------------------------------------------------------- 3. the stack from the clone
echo "== 3. docker compose up from the clone (project $PROJECT, image $IMAGE, 127.0.0.1:$PORT)"
cp "$CLONE/.env.example" "$CLONE/.env"
# secrets only from the caller's environment (never from the repo's own .env); never printed
for var in OPENROUTER_API_KEY API_KEYS; do
  if [ -n "${!var:-}" ]; then
    sed -i "/^$var=/d" "$CLONE/.env"
    printf '%s=%s\n' "$var" "${!var}" >> "$CLONE/.env"
    echo "$var: from the environment"
  else
    echo "$var: not set (as in .env.example)"
  fi
done

cat > "$OVERRIDE" <<EOF
# generated by scripts/ci_clean_checkout.sh: own image tag and host port, app user = the caller's uid/gid
services:
  api:
    image: $IMAGE
    build:
      context: $CLONE
      args: {UID: "$(id -u)", GID: "$(id -g)"}
    ports: !override
      - "127.0.0.1:$PORT:8000"
  worker:
    image: $IMAGE
    build:
      context: $CLONE
      args: {UID: "$(id -u)", GID: "$(id -g)"}
EOF
# LLM_FAULTS of the caller's shell must not leak into the test stack
dc() { env -u LLM_FAULTS docker compose --project-directory "$CLONE" -f "$CLONE/compose.yaml" -f "$OVERRIDE" -p "$PROJECT" "$@"; }

STACK=1
t0=$(now)
# api and worker share one image tag: build it ONCE (two parallel builds of one tag race: "already exists"),
# then up --no-build
if ! dc --progress plain build api > "$TMP/build.log" 2>&1; then
  tail -40 "$TMP/build.log"
  echo "build: FAILED" >&2
  echo "== summary: sha=$SHA pytest_exit=$PYTEST_RC pytest=\"${PYTEST_SUMMARY:-}\" build=FAILED result=FAIL"
  exit 1
fi
BUILD_SECONDS=$(( $(now) - t0 ))
echo "build: ${BUILD_SECONDS} s"

t0=$(now)
if dc up -d --no-build --wait --wait-timeout 900 > "$TMP/up.log" 2>&1; then
  HEALTHY_SECONDS=$(( $(now) - t0 ))
  echo "up --wait: all services healthy after ${HEALTHY_SECONDS} s"
else
  HEALTHY_SECONDS=$(( $(now) - t0 ))
  cat "$TMP/up.log"; dc ps; dc logs --tail 60 api worker
  echo "up --wait: NOT healthy after ${HEALTHY_SECONDS} s" >&2
  FAIL=1
fi
dc ps --format 'table {{.Service}}\t{{.Status}}'

# the model download + index warm-up of the api (first start: .models is empty in a clone)
api_id="$(dc ps -q api)"
if [ -n "$api_id" ]; then
  started="$(docker inspect -f '{{.State.StartedAt}}' "$api_id")"
  warmed="$(dc logs --timestamps --no-log-prefix api 2>/dev/null | grep -m1 'search index warmed up' | cut -d' ' -f1 || true)"
  if [ -n "$warmed" ]; then
    echo "api: started $started, search index warmed up $warmed ($(( $(date -d "$warmed" +%s) - $(date -d "$started" +%s) )) s, models downloaded in that span)"
  fi
  echo "models cache in the clone: $(du -sh "$CLONE/.models" 2>/dev/null | cut -f1 || echo none)"
fi

t0=$(date +%s%N)
READYZ="$(curl -sS -m 10 -o "$TMP/readyz.json" -w '%{http_code}' "http://127.0.0.1:$PORT/readyz" || echo 000)"
echo "GET /readyz: $READYZ in $(( ($(date +%s%N) - t0) / 1000000 )) ms: $(head -c 200 "$TMP/readyz.json" 2>/dev/null || true)"
[ "$READYZ" = 200 ] || FAIL=1

ASK=skipped
if [ -n "${OPENROUTER_API_KEY:-}" ] && [ -n "${API_KEYS:-}" ]; then
  first="${API_KEYS%%,*}"
  key="${first#*:}"
  ASK="$(curl -sS -m 120 -o "$TMP/ask.json" -w '%{http_code}' "http://127.0.0.1:$PORT/v1/ask" \
          -H @<(printf 'X-API-Key: %s\n' "$key") -H 'Content-Type: application/json' \
          -d '{"question": "Якою була чиста виручка Goldman Sachs за 2025 рік?"}' || echo 000)"
  unset key first
  echo "POST /v1/ask: $ASK: $(head -c 300 "$TMP/ask.json" 2>/dev/null || true)"
  [ "$ASK" = 200 ] || FAIL=1
else
  echo "POST /v1/ask: skipped (needs OPENROUTER_API_KEY and API_KEYS in the environment)"
fi

echo "== summary: sha=$SHA pytest_exit=$PYTEST_RC pytest=\"${PYTEST_SUMMARY:-}\" build_s=${BUILD_SECONDS}" \
     "healthy_s=${HEALTHY_SECONDS} readyz=$READYZ ask=$ASK result=$([ "$FAIL" = 0 ] && echo PASS || echo FAIL)"
exit "$FAIL"
