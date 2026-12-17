# CLAUDE.md

Instructions for coding agents working in this repository.

## What this is

AI Engineering course project (robot_dreams): one product built in four homeworks; the course project is the whole system, HW4 brings it to production.

- **HW1 — Structured extraction** (`extractor/`, `main.py`): investor chat/forum posts (`data/texts.jsonl`)
  -> Pydantic `PostCard` via OpenRouter or Ollama; scored against `data/golden.json`. Report: `REPORT_hw1.md`.
- **HW2 — RAG over SEC filings** (`rag/`, `evals/`): ingest -> `data/corpus/chunks.jsonl`, hybrid search +
  rerank (`rag/search.py`), grounded answers with citations (`rag/answer.py`), retrieval/answer evals,
  LLM judge, CI gate (`.github/workflows/evals.yml`, `evals/baseline.json`). Report: `REPORT_hw2.md`.
- **HW3 — Agent system** (done; merged into `main`): `agent/` (tool-calling loop, guard,
  faults, memory, feedback, CLI), `mcp_server/` (own read-only MCP server over HW1 opinions),
  `evals/agent/` (task set, runner, scorer), `tests/` (pytest). Report: `REPORT_hw3.md`.
- **HW4 / course project** — API, guardrails, observability, cost (`api/`, `guardrails/`, `obs/`, `bench/`).
  Report: `REPORT.md`; README sections for HW1–HW3 live in `docs/hw1..hw3.md`,
  the API / cache / fallback / metrics / CI reference in `docs/reference.md`, the threat model and the full list of
  limitations in `docs/limitations.md`. The README stays short (a 10-minute read): put details there.

User-facing docs (README, reports, `docs/`) are in Ukrainian; code, comments and prompts are in English. No Russian in
either, except functional data: posts, eval questions and answers, regexes for Russian input, exact quotes of these.

## Running things

Everything runs in Docker (Python 3.12, `python:3.12-slim`, `compose.yaml`); the repo is mounted at `/workspace`.
Services: `redis` (AOF, noeviction), `api` (uvicorn `api.app:app` on :8000, one process = one MCP subprocess),
`worker` (arq `api.worker.WorkerSettings`); `ollama` only with the `ollama` profile (`make up-ollama`).

```bash
make up                                   # build and start redis + api + worker
docker compose exec api python -m ...     # run any module inside the api container
make down
```

Make targets (all depend on `up`; pass extra flags via `ARGS="..."`):

- HW4: `smoke-api` (scripts/smoke_api.sh, 13 steps; recreates the api with LLM_FAULTS for steps 11-12 and
  restores it; real model calls ~$0.02), `test-nonet` (pytest with NO_NETWORK=1 HF_HUB_OFFLINE=1);
  `alert-demo` ($0, in-process app with LLM_FAULTS=503, prints ALERT); `bench TAG=...` (scripts/bench.py, 97 live requests, measured $0.106 base / $0.078 v8 per run), `opt-compare` ($0, aggregates opt_* eval tags)
- HW3: `run` (agent CLI, `agent.cli`), `mcp` (`mcp_server.server`), `eval-agent` (`evals.agent.run`), `test` (pytest `tests/`)
- HW2: `corpus`, `ingest`, `index`, `eval-retrieval`, `ask Q="..."`, `answers-sample`, `lint-testset`,
  `eval-answers`, `eval-ci` (what CI runs), `calibrate`
- HW1: `run-hw1`, `run-sample`, `eval`, `compare`, `data`, `check`

## Conventions

- Settings (models, sampling, timeouts, retries, prompt versions) live in `config.yaml`. Models are
  referenced by run name (`runs:` section, e.g. `gpt4o_mini_t0`), not hard-coded.
- Secrets only in `.env` (gitignored; template `.env.example`). Never in code, config or logs.
- Prompts are versioned files in `prompts/` (`v3.md`, `answer_v2.md`, `judge_grounded_v3.md`, ...).
  A new version is a new file, never an edit of an old one; every version gets an entry in
  `prompts/CHANGELOG.md` with the reason and the eval result that motivated it.
- LLM calls: temperature 0 for evals, explicit timeouts and retries with exponential backoff.
- Evals must be deterministic and reproducible: deterministic checks first, LLM judge second;
  caches (e.g. `evals/rewrite_cache.jsonl`) are committed so local reruns are free and identical;
  the HW2 CI gate does not use them (`--no-rewrite-cache`): rewrites, answers and the judge run live.
  HW3 evals use a frozen `TODAY` date (TTL, "latest version") and clean SQLite per task.
- Validate data with Pydantic; errors are surfaced, never silently turned into `None`.

## Hard rules for HW3

- **Side effects only behind a code guard** (`agent/guard.py`): human confirmation, re-ask on missing
  params, taint check (the ticker must occur in the user's own messages; tool results and the assistant's
  answers do not count), idempotency key. Never rely on a prompt rule to prevent an action.
- **Tool descriptions live in `prompts/*.json`** (`tools-v1.json`, `mcp-tools-v1.json`, with fields
  `when`, `when_not`, `args`, `returns`), not in code. The MCP server loads them from the file.
- **Pydantic schemas with `extra="forbid"` on tool input AND output**, local and MCP tools alike.
- **MCP server is read-only.** The client access group comes only from env (`MCP_CLIENT_GROUP`),
  never from tool arguments. Restricted sources return 403 in every tool, with no workaround path.
- **No arbitrary SQL, shell or file reads** exposed as tools. Parameterized queries, whitelist
  validation of tickers/dates/ids, SQLite opened with `mode=ro`.
- **Retries only for safe (side-effect-free) tools**; the write tool is retried only because it is idempotent.
- **Keep HW2 artifacts untouched**: `data/corpus/chunks.jsonl`, HW2 metrics, `evals/baseline.json`,
  CI workflow. HW3 synthetic documents go to a separate `data/corpus/synthetic/`. Exception (HW4):
  the `evals/baseline.json` thresholds were recomputed from two live runs and the HW2 CI runs `--no-rewrite-cache`.
- Narrow tools, not a god-tool. Every limit (steps, tokens, $, timeouts, repeats) yields a stop reason in the trace.

## Workflow rules

- Never commit or push without the user's explicit OK. Do not switch branches unless asked.
- `notes/` holds local working notes and is gitignored (only `notes/README.md` is tracked);
  do not reference it from committed docs.
- LLM eval runs: state the estimated cost before running; anything over $1 needs the user's approval.
- The user reviews task sets and reference labels (`evals/agent/tasks.json`, testsets) by hand
  before anything relies on them.
- Do not invent facts or numbers in reports; take them from eval outputs.
