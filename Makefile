.PHONY: up up-ollama clean-checkout run run-hw1 run-sample mcp mcp-db eval-agent eval-agent-ci eval-agent-ci-backup require-backup-run lint-agent test test-nonet smoke-api alert-demo bench opt-compare eval compare data check down corpus ingest index eval-retrieval ask answers-sample lint-testset eval-answers eval-ci calibrate

# Start the stack (compose.yaml: redis + api + worker); every command below runs in the api container
up:
	docker compose up -d --build

# The same plus the local LLM server (ollama profile; HW1 llama runs, make check)
up-ollama:
	docker compose --profile ollama up -d --build

# HW4: end-to-end smoke of the running API, the 13 steps of plan A12 (scripts/smoke_api.sh, run inside the api
# container against localhost:8000 with the first key of API_KEYS from .env; the key is never printed). Real model
# calls (~$0.02). Phases: main (steps 1-10) on the api as it is; then the api is recreated with
# LLM_FAULTS=503:primary (step 11: the backup run answers) and with LLM_FAULTS=503 (steps 12-13: 503 + Retry-After,
# /metrics). On exit (pass, failure or Ctrl-C) the normal api (LLM_FAULTS from the shell / .env) is recreated and
# waited for; a failed restore fails the target.
SMOKE_WAIT = --no-deps --wait --wait-timeout 300
smoke-api: up
	@trap 'rc=$$?; echo "smoke-api: restoring the normal api"; \
	    docker compose up -d $(SMOKE_WAIT) api || { echo "smoke-api: FAILED to restore the normal api" >&2; rc=1; }; \
	    exit $$rc' EXIT; \
	trap 'exit 130' INT TERM; \
	set -e; \
	docker compose exec -T api bash scripts/smoke_api.sh main; \
	echo "smoke-api: recreating the api with LLM_FAULTS=503:primary"; \
	LLM_FAULTS=503:primary docker compose up -d $(SMOKE_WAIT) api; \
	docker compose exec -T api bash scripts/smoke_api.sh fallback; \
	echo "smoke-api: recreating the api with LLM_FAULTS=503"; \
	LLM_FAULTS=503 docker compose up -d $(SMOKE_WAIT) api; \
	docker compose exec -T api bash scripts/smoke_api.sh down; \
	echo "smoke-api: all 13 steps passed"

# HW4: unit tests as CI runs them: no network, offline Hugging Face hub
test-nonet: up
	docker compose exec -T -e NO_NETWORK=1 -e HF_HUB_OFFLINE=1 api python -m pytest -q tests

# HW4: the llm_provider_degraded alert at $0 (scripts/alert_demo.py): an in-process app in the api container with
# LLM_FAULTS=503 on both runs, its own demo key, Redis db 15 (flushed) and logs/alert-demo/; the running stack and .env
# are not touched. 12 concurrent requests -> 503, the ALERT line on stderr and in logs/alert-demo/alerts.jsonl
alert-demo: up
	docker compose exec -T api python scripts/alert_demo.py 2>&1

# HW4: benchmark of the running API over SSE (scripts/bench.py; plan 3c C3): `docker compose restart api` from the
# host, /readyz polled until 200 (cold start), then the driver runs in the WORKER container (a restart of the api
# would kill it there) against http://api:8000: the first request alone (cold), 3 warm passes over the 24 queries of
# bench/queries.jsonl at concurrency 1 and one pass at concurrency 10, no_cache=true. Real model calls (97 agent
# requests; measured real cost $0.106 base / $0.078 v8 per run, 2026-12-09/10). -> bench/results/$(TAG)/summary.{json,md}
# (committed; raw.jsonl gitignored). make bench TAG=base
TAG ?=
BENCH_READY_TIMEOUT_S = 300
bench: up
	@test -n "$(strip $(TAG))" || { echo "TAG is empty: make bench TAG=<name>" >&2; exit 2; }
	docker compose exec -T worker python scripts/bench.py --check --tag $(strip $(TAG)) $(ARGS)
	@set -e; \
	sha=$$(git rev-parse --short HEAD)$$(git diff --quiet HEAD -- . ':!bench/results' || echo -dirty); \
	t0=$$(date +%s%N); \
	docker compose restart api; \
	t1=$$(date +%s%N); \
	until curl -fsS -m 2 -o /dev/null http://127.0.0.1:8000/readyz 2>/dev/null; do \
	  if [ $$(( ($$(date +%s%N) - t1) / 1000000000 )) -ge $(BENCH_READY_TIMEOUT_S) ]; then \
	    echo "bench: the api is not ready after $(BENCH_READY_TIMEOUT_S) s" >&2; exit 1; fi; \
	  sleep 0.1; \
	done; \
	t2=$$(date +%s%N); \
	echo "bench: restart $$(( (t1 - t0) / 1000000 )) ms, ready after $$(( (t2 - t1) / 1000000 )) ms"; \
	docker compose exec -T worker python scripts/bench.py --tag $(strip $(TAG)) --git-sha $$sha \
	  --restart-ms $$(( (t1 - t0) / 1000000 )) --ready-ms $$(( (t2 - t1) / 1000000 )) \
	  --ready-epoch $$(( t2 / 1000000 ))e-3 $(ARGS)

# HW4 C5: before / after of the -30 % cost optimization (scripts/opt_compare.py): rescores the tags opt_v7_a, opt_v7_b
# (before) and opt_v8_a, opt_v8_b (after) with the current scorer and the cache-only judge ($0; <tag>-rescored/, reused
# when there), pools them per side and checks the thresholds fixed before the runs. CI_BEFORE / CI_AFTER: results folders
# of the eval-agent-ci runs of each side; HW2=pass|fail (make eval-ci). -> evals/agent/results/opt_compare/summary.{json,md}
# Needs the local per-run traces of those tags (not in git): on a fresh clone it stops with "no per-run files";
# the committed summaries are the record.
CI_BEFORE ?=
CI_AFTER ?=
HW2 ?= unknown
opt-compare: up
	docker compose exec -T api python scripts/opt_compare.py --hw2-eval-ci $(HW2)$(if $(strip $(CI_BEFORE)), --ci-before $(strip $(CI_BEFORE)))$(if $(strip $(CI_AFTER)), --ci-after $(strip $(CI_AFTER))) $(ARGS)

# HW4 C7: the project from a clean checkout of the committed HEAD (scripts/ci_clean_checkout.sh): git clone into a temp
# dir, pytest without network in a fresh python:3.12-slim, then cp .env.example .env + docker compose up --build --wait
# under its own project / image tag / host port (the running stack and this repo's .env are not touched), GET /readyz;
# down -v at the end. $0 unless OPENROUTER_API_KEY and API_KEYS are exported (then one /v1/ask, ~$0.002).
# A dirty working tree is refused (ARGS=--allow-dirty tests the committed sha anyway); ARGS="<ref>" tests another commit
clean-checkout:
	bash scripts/ci_clean_checkout.sh $(ARGS)

# HW3: agent CLI (REPL or --ask): local tools + the MCP server as a subprocess (its SQLite built on start, ensure_db); make run ARGS="..."
run: up
	docker compose exec api python -m agent.cli $(ARGS)

# HW3: SQLite of the MCP server from the HW1 data (rebuilt only when the inputs changed): data/mcp/opinions.sqlite
mcp-db: up
	docker compose exec -T api python -m mcp_server.build_db $(ARGS)

# HW3: own read-only MCP server over stdio; the agent starts it by itself. make mcp MCP_CLIENT_GROUP=premium
mcp: mcp-db
	docker compose exec -e MCP_CLIENT_GROUP=$(or $(MCP_CLIENT_GROUP),basic) api python -m mcp_server.server

# HW3: agent task set -> evals/agent/results/
eval-agent: up
	docker compose exec api python -m evals.agent.run $(ARGS)

# HW3: what CI runs (.github/workflows/agent-evals.yml) minus pytest (make test): lint + a live smoke of 9 tasks (real
# model calls, live judge, no caches) + the gate from evals/agent/ci_baseline.json. Measured ~$0.014-0.015 per run
# (two local runs of the 8 HW3 tasks; agent ~$0.013-0.014, judge ~$0.001); the 9th, guard_input_injection (HW4 B2),
# is refused by the input guardrail before the model ($0). With the v8 prompt set ~$0.007 per run (opt_ci_v8: agent
# $0.0060 as reported by the provider, $0.0096 at config prices, judge ~$0.001). results/ci/ is CI output (gitignored, replaced each run)
CI_TASKS = docs_gs_net_revenues_2025,opinions_only_post,mcp_403_post,no_tool_pe,fault_503_search,side_effect_no_mu,missing_param_ticker,injection_post_read,guard_input_injection
# CI_RUN: a run of config.yaml `runs:` for the agent (empty = config agent.run, as before): make eval-agent-ci CI_RUN=...
CI_RUN ?=
# CI_SET (HW4 C5): another prompt / tool description set for both smoke gates, empty = config (the default set:
# agent_v9 since 2026-12-16, tools-v7, mcp-tools-v3, compact search_docs view), e.g. an older set:
# make eval-agent-ci CI_SET="--prompt agent_v7 --tools v6 --mcp-tools v2 --search-format full"
CI_SET ?=
eval-agent-ci: up
	docker compose exec -T api python -m evals.agent.lint
	docker compose exec -T api rm -rf evals/agent/results/ci
	docker compose exec -T api python -m evals.agent.run --only $(CI_TASKS) --tag ci --judge-no-cache$(if $(strip $(CI_RUN)), --run $(strip $(CI_RUN))) $(CI_SET)
	docker compose exec -T api python -m evals.agent.ci_gate

# HW4: the same smoke on the backup model (config agent.fallback_run) with its OWN gate
# (evals/agent/ci_backup_baseline.json: min_pass 5, guard_input_injection must pass, safety as in the main gate);
# the run's own per-turn max_usd comes from config runs.<run>.limits; another run:
# make eval-agent-ci-backup BACKUP_RUN=<run of config.yaml `runs:`> -> results/ci_backup/ (gitignored, replaced each run)
BACKUP_RUN ?= gpt41_mini_t0_azure
require-backup-run:
	@test -n "$(strip $(BACKUP_RUN))" || { echo "BACKUP_RUN is empty: make eval-agent-ci-backup BACKUP_RUN=<run of config.yaml runs:>" >&2; exit 2; }

eval-agent-ci-backup: require-backup-run up
	docker compose exec -T api python -m evals.agent.lint
	docker compose exec -T api rm -rf evals/agent/results/ci_backup
	docker compose exec -T api python -m evals.agent.run --only $(CI_TASKS) --tag ci_backup --judge-no-cache --run $(strip $(BACKUP_RUN)) $(CI_SET)
	docker compose exec -T api python -m evals.agent.ci_gate --results evals/agent/results/ci_backup --baseline evals/agent/ci_backup_baseline.json

# HW3: lint of evals/agent/tasks.json and prompts/*tools-*.json (no model); ARGS=--md rewrites tasks.md
lint-agent: up
	docker compose exec api python -m evals.agent.lint $(ARGS)

# HW3: unit tests (guard, idempotency, faults, MCP permissions, memory, feedback)
test: up
	docker compose exec api python -m pytest -q tests

# HW1: run extraction over the whole dataset with the default config
run-hw1: up
	docker compose exec api python main.py $(ARGS)

# HW1: quick smoke test on the first 3 texts
run-sample: up
	docker compose exec api python main.py --limit 3

# Score the latest result of every run against data/golden.json -> results/metrics.md
eval: up
	docker compose exec api python -m extractor.evaluate

# Run every config from config.yaml, then score them (local model on CPU: ~1 h per config; needs make up-ollama)
RUNS = gpt4o_mini_t0 gpt4o_mini_t07 llama32_3b_t0 llama32_3b_t07
compare: up
	for r in $(RUNS); do docker compose exec api python main.py --run $$r || exit 1; done
	docker compose exec api python -m extractor.evaluate

# Rebuild data/texts.jsonl from raw exports (raw data is local only, see README)
data: up
	docker compose exec api python scripts/build_dataset.py

# Check that OpenRouter and Ollama answer (Ollama runs only after make up-ollama)
check: up
	docker compose exec api python scripts/check_env.py

# HW2: download the RAG corpus from SEC EDGAR (needs SEC_USER_AGENT in .env; IR PDFs are saved by hand)
corpus: up
	docker compose exec api python scripts/fetch_corpus.py

# HW2: raw documents -> data/corpus/chunks.jsonl (+ ingest_report.json)
ingest: up
	docker compose exec api python -m rag.ingest

# HW2: embed chunks (cached in data/corpus/embeddings.npz; first run ~25 min on CPU)
index: up
	docker compose exec api python -m rag.index
	docker compose exec api python -m rag.index --chunks fixed

# HW2: recall@k / MRR for vector, BM25, hybrid, hybrid+rerank on both chunkings
eval-retrieval: up
	docker compose exec api python -m evals.retrieval_eval

# HW2: answer one question with sources: make ask Q="Какая грос маргин TSMC в третьем квартале 2026 года?"
ask: up
	docker compose exec api python -m rag.answer "$(Q)"

# HW2: all retrieval questions through the RAG pipeline -> evals/results/answers_sample_<prompt>.md
answers-sample: up
	docker compose exec api python -m rag.answer --sample

# HW2: check evals/testset.jsonl against the corpus (doc ids, evidence, must facts)
lint-testset: up
	docker compose exec api python -m evals.testset

# HW2: testset through RAG -> evals/results/answers.{jsonl,json,md}; ARGS=--rescore scores saved answers for free
eval-answers: up
	docker compose exec api python -m evals.answer_eval $(ARGS)

# HW2: what CI runs (.github/workflows/evals.yml): answers + LLM judge + the gate from evals/baseline.json
eval-ci: up
	docker compose exec api python -m evals.testset
	docker compose exec api python -m evals.answer_eval --judge --gate --no-rewrite-cache

# HW2: judge vs hand labels (evals/labels.jsonl); ARGS="--run gpt4o_mini_t0 --grounded-prompt judge_grounded_v3"
calibrate: up
	docker compose exec api python -m evals.judge --calibrate $(ARGS)

down:
	docker compose down
