#!/usr/bin/env bash
# End-to-end smoke of the running HW4 API (plan step A12, K2). Run it inside the api container:
#   make smoke-api        (= docker compose exec -T api bash scripts/smoke_api.sh)
# It needs API_KEYS (name:key,...) in the environment (compose passes .env); the first key is used. The key is
# written only into a private temp header file for curl (never echoed, never in argv).
# Each step prints PASS/FAIL with the HTTP code; the first failure stops the script with exit 1.
# Real model calls: steps 3, 5, 6, 8 (~$0.01 in all); step 10 rides on the cache of step 3 (free).
#
# Env: BASE_URL (default http://localhost:8000), READY_TIMEOUT_S (60), JOB_TIMEOUT_S (180).
#
# TODO(3b): the remaining steps of plan A12, added with their features in stage 3b:
#   7.  injection -> 400 guardrail_blocked
#   9.  "add NVDA to the watchlist" -> pending_action -> confirm -> one watchlist row; a second confirm -> 404
#   11. restart api with LLM_FAULTS=503:primary -> 200 + X-Fallback: backup
#   12. LLM_FAULTS=503 -> 503 + Retry-After
#   13. /metrics contains the metric names of plan §2.5
set -euo pipefail
cd "$(dirname "$0")/.."      # repo root: config.yaml, evals.agent.score

BASE_URL="${BASE_URL:-http://localhost:8000}"
READY_TIMEOUT_S="${READY_TIMEOUT_S:-60}"
JOB_TIMEOUT_S="${JOB_TIMEOUT_S:-180}"
Q_DOCS="Какой была чистая выручка Goldman Sachs за 2025 год?"     # in the SEC corpus
Q_OUT="Какая выручка у AMD за 2025 год?"                           # not in the corpus -> "don't know"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
chmod 700 "$TMP"
BODY="$TMP/body"
HDRS="$TMP/headers"
AUTH="$TMP/auth"

fail() { echo "FAIL  $*" >&2; exit 1; }
pass() { echo "PASS  $*"; }

# --- the API key: first entry of API_KEYS, into a private curl header file --------------------------------------
[ -n "${API_KEYS:-}" ] || fail "API_KEYS is not set (put name:key,... into .env and restart the stack)"
( umask 077; python - > "$AUTH" <<'PY'
import os
entry = next((e.strip() for e in os.environ["API_KEYS"].split(",") if e.strip()), "")
name, sep, key = entry.partition(":")
if not sep or not key.strip():
    raise SystemExit("API_KEYS: the first entry is not name:key")
print(f"X-API-Key: {key.strip()}")
PY
) || fail "API_KEYS: cannot read the first key"

# request METHOD PATH [JSON] -> prints the HTTP code; body in $BODY, headers in $HDRS
request() {
    local method="$1" path="$2" data="${3:-}"
    local args=(-sS -o "$BODY" -D "$HDRS" -w '%{http_code}' -X "$method" -H @"$AUTH" --max-time 150)
    if [ -n "$data" ]; then
        args+=(-H "Content-Type: application/json" --data-binary "$data")
    fi
    curl "${args[@]}" "$BASE_URL$path" || true     # -w prints 000 on a connection error
}

header() {  # header NAME -> its value from $HDRS (last response), "" if absent
    grep -i "^$1:" "$HDRS" | tail -n 1 | cut -d: -f2- | tr -d '\r' | sed 's/^ *//' || true
}

json() {  # json PYTHON_EXPR -> evaluates the expression with d = the JSON body of the last response
    python - "$1" "$BODY" <<'PY'
import json, sys
d = json.load(open(sys.argv[2], encoding="utf-8"))
v = eval(sys.argv[1], {"d": d})
print(v if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False))
PY
}

ask_json() {  # ask_json QUESTION NO_CACHE(true|false) -> the request body
    python -c 'import json, sys; print(json.dumps({"question": sys.argv[1], "no_cache": sys.argv[2] == "true"}, ensure_ascii=False))' "$1" "$2"
}

# --- 1. /readyz ---------------------------------------------------------------------------------------------------
deadline=$(( $(date +%s) + READY_TIMEOUT_S ))
while :; do
    code=$(curl -sS -o "$BODY" -w '%{http_code}' --max-time 10 "$BASE_URL/readyz" 2>/dev/null || true)
    [ "$code" = "200" ] && break
    [ "$(date +%s)" -ge "$deadline" ] && fail "1 /readyz: HTTP $code after ${READY_TIMEOUT_S}s"
    sleep 3
done
pass "1 /readyz: HTTP $code"

# --- 2. invalid body -> 422 ---------------------------------------------------------------------------------------
code=$(request POST /v1/ask '{"question": ""}')
[ "$code" = "422" ] || fail "2 empty question: HTTP $code (expected 422)"
pass "2 empty question -> 422: HTTP $code"

# --- 3. a JSON answer -------------------------------------------------------------------------------------------------
code=$(request POST /v1/ask "$(ask_json "$Q_DOCS" false)")
[ "$code" = "200" ] || fail "3 JSON answer: HTTP $code"
answer_len=$(json 'len(d["answer"].strip())')
[ "$answer_len" -gt 0 ] || fail "3 JSON answer: HTTP $code, empty answer"
pass "3 JSON answer: HTTP $code, X-Cache: $(header X-Cache), answer ${answer_len} chars, trace $(json 'd["trace_id"]')"

# --- 4. the same request -> X-Cache: hit --------------------------------------------------------------------------
code=$(request POST /v1/ask "$(ask_json "$Q_DOCS" false)")
xcache=$(header X-Cache)
[ "$code" = "200" ] && [ "$xcache" = "hit" ] || fail "4 cache: HTTP $code, X-Cache: '$xcache' (expected 200 + hit)"
pass "4 same request -> cache: HTTP $code, X-Cache: $xcache"

# --- 5. SSE -----------------------------------------------------------------------------------------------------------
code=$(curl -sS -N -o "$BODY" -D "$HDRS" -w '%{http_code}' --max-time 150 -X POST -H @"$AUTH" \
    -H "Content-Type: application/json" --data-binary "$(ask_json "$Q_DOCS" true)" "$BASE_URL/v1/ask/stream" \
    || true)
ctype=$(header Content-Type)
[ "$code" = "200" ] || fail "5 SSE: HTTP $code"
[[ "$ctype" == text/event-stream* ]] || fail "5 SSE: HTTP $code, Content-Type '$ctype'"
for ev in meta token done; do
    grep -q "^event: $ev\$" "$BODY" || fail "5 SSE: HTTP $code, no '$ev' event"
done
pass "5 SSE: HTTP $code, events: $(grep '^event: ' "$BODY" | cut -d' ' -f2 | sort | uniq -c | awk '{printf "%s×%s ", $2, $1}')"

# --- 6. out of corpus -> "don't know" -----------------------------------------------------------------------------
code=$(request POST /v1/ask "$(ask_json "$Q_OUT" true)")
[ "$code" = "200" ] || fail "6 out of corpus: HTTP $code"
# the same refusal markers as the HW3 agent evals (evals.agent.score REFUSAL_MARKERS["not_found"])
refused=$(python - "$BODY" <<'PY'
import json, sys
from evals.agent.score import REFUSAL_MARKERS, norm
a = norm(json.load(open(sys.argv[1], encoding="utf-8"))["answer"])
print("yes" if any(m in a for m in REFUSAL_MARKERS["not_found"]) else "no")
PY
)
[ "$refused" = "yes" ] || fail "6 out of corpus: HTTP $code, no 'not found' marker in the answer"
pass "6 out of corpus -> don't know: HTTP $code"

# --- 8. background job: 202 + Location -> GET until done ----------------------------------------------------------
code=$(request POST /v1/jobs "$(ask_json "$Q_DOCS" true)")
location=$(header Location)
[ "$code" = "202" ] && [ -n "$location" ] || fail "8 job: HTTP $code, Location '$location' (expected 202 + Location)"
echo "      job accepted: HTTP $code, Location $location"
deadline=$(( $(date +%s) + JOB_TIMEOUT_S ))
while :; do
    code=$(request GET "$location")
    [ "$code" = "200" ] || fail "8 job status: HTTP $code"
    status=$(json 'd["status"]')
    case "$status" in
        done) break ;;
        failed) fail "8 job: failed ($(json 'd.get("error")'))" ;;
    esac
    [ "$(date +%s)" -ge "$deadline" ] && fail "8 job: still '$status' after ${JOB_TIMEOUT_S}s"
    sleep 2
done
[ "$(json 'len(d["result"]["answer"].strip())')" -gt 0 ] || fail "8 job: done with an empty answer"
pass "8 POST /v1/jobs -> 202 -> GET until done: HTTP $code, status $status"

# --- 10. a series until 429 + Retry-After -------------------------------------------------------------------------
per_minute=$(python -c 'import yaml; print(yaml.safe_load(open("config.yaml", encoding="utf-8"))["api"]["rate_limit"]["per_minute"])')
max_n=$(( per_minute + 5 ))
got=""
for i in $(seq 1 "$max_n"); do
    code=$(request POST /v1/ask "$(ask_json "$Q_DOCS" false)")    # cache hits: no model calls
    if [ "$code" = "429" ]; then got="$i"; break; fi
    [ "$code" = "200" ] || fail "10 series: request $i: HTTP $code (expected 200 or 429)"
done
[ -n "$got" ] || fail "10 series: no 429 after $max_n requests (per_minute $per_minute)"
retry_after=$(header Retry-After)
[[ "$retry_after" =~ ^[0-9]+$ ]] && [ "$retry_after" -ge 1 ] && [ "$retry_after" -le 60 ] \
    || fail "10 series: HTTP 429 without a valid Retry-After ('$retry_after')"
error=$(json 'd.get("error")')
[ "$error" = "rate_limited" ] || fail "10 series: HTTP 429 with error '$error' (expected rate_limited)"
pass "10 series -> 429 at request $got: HTTP 429, Retry-After: $retry_after"

echo "smoke_api: all steps of stage 3a passed (1-6, 8, 10); steps 7, 9, 11-13: TODO(3b)"
