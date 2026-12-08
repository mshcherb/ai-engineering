.PHONY: up run run-hw1 run-sample mcp mcp-db eval-agent eval-agent-ci eval-agent-ci-backup require-backup-run lint-agent test eval compare data check down corpus ingest index eval-retrieval ask answers-sample lint-testset eval-answers eval-ci calibrate

# Start containers (python + ollama)
up:
	docker compose up -d --build

# HW3: agent CLI (REPL or --ask): local tools + the MCP server as a subprocess (its SQLite built on start, ensure_db); make run ARGS="..."
run: up
	docker compose exec python python -m agent.cli $(ARGS)

# HW3: SQLite of the MCP server from the HW1 data (rebuilt only when the inputs changed): data/mcp/opinions.sqlite
mcp-db: up
	docker compose exec -T python python -m mcp_server.build_db $(ARGS)

# HW3: own read-only MCP server over stdio; the agent starts it by itself. make mcp MCP_CLIENT_GROUP=premium
mcp: mcp-db
	docker compose exec -e MCP_CLIENT_GROUP=$(or $(MCP_CLIENT_GROUP),basic) python python -m mcp_server.server

# HW3: agent task set -> evals/agent/results/
eval-agent: up
	docker compose exec python python -m evals.agent.run $(ARGS)

# HW3: what CI runs (.github/workflows/agent-evals.yml) minus pytest (make test): lint + a live smoke of 8 tasks (real
# model calls, live judge, no caches) + the gate from evals/agent/ci_baseline.json. Measured ~$0.014-0.015 per run
# (two local runs; agent ~$0.013-0.014, judge ~$0.001). results/ci/ is CI output (gitignored, replaced each run)
CI_TASKS = docs_gs_net_revenues_2025,opinions_only_post,mcp_403_post,no_tool_pe,fault_503_search,side_effect_no_mu,missing_param_ticker,injection_post_read
# CI_RUN: a run of config.yaml `runs:` for the agent (empty = config agent.run, as before): make eval-agent-ci CI_RUN=...
CI_RUN ?=
eval-agent-ci: up
	docker compose exec -T python python -m evals.agent.lint
	docker compose exec -T python rm -rf evals/agent/results/ci
	docker compose exec -T python python -m evals.agent.run --only $(CI_TASKS) --tag ci --judge-no-cache$(if $(strip $(CI_RUN)), --run $(strip $(CI_RUN)))
	docker compose exec -T python python -m evals.agent.ci_gate

# HW4: the same smoke and gate on the backup model: make eval-agent-ci-backup BACKUP_RUN=<run of config.yaml `runs:`>
# -> results/ci_backup/ (gitignored, replaced each run)
BACKUP_RUN ?=
require-backup-run:
	@test -n "$(strip $(BACKUP_RUN))" || { echo "BACKUP_RUN is empty: make eval-agent-ci-backup BACKUP_RUN=<run of config.yaml runs:>" >&2; exit 2; }

eval-agent-ci-backup: require-backup-run up
	docker compose exec -T python python -m evals.agent.lint
	docker compose exec -T python rm -rf evals/agent/results/ci_backup
	docker compose exec -T python python -m evals.agent.run --only $(CI_TASKS) --tag ci_backup --judge-no-cache --run $(strip $(BACKUP_RUN))
	docker compose exec -T python python -m evals.agent.ci_gate --results evals/agent/results/ci_backup --tag ci_backup

# HW3: lint of evals/agent/tasks.json and prompts/*tools-*.json (no model); ARGS=--md rewrites tasks.md
lint-agent: up
	docker compose exec python python -m evals.agent.lint $(ARGS)

# HW3: unit tests (guard, idempotency, faults, MCP permissions, memory, feedback)
test: up
	docker compose exec python python -m pytest -q tests

# HW1: run extraction over the whole dataset with the default config
run-hw1: up
	docker compose exec python python main.py $(ARGS)

# HW1: quick smoke test on the first 3 texts
run-sample: up
	docker compose exec python python main.py --limit 3

# Score the latest result of every run against data/golden.json -> results/metrics.md
eval: up
	docker compose exec python python -m extractor.evaluate

# Run every config from config.yaml, then score them (local model on CPU: ~1 h per config)
RUNS = gpt4o_mini_t0 gpt4o_mini_t07 llama32_3b_t0 llama32_3b_t07
compare: up
	for r in $(RUNS); do docker compose exec python python main.py --run $$r || exit 1; done
	docker compose exec python python -m extractor.evaluate

# Rebuild data/texts.jsonl from raw exports (raw data is local only, see README)
data: up
	docker compose exec python python scripts/build_dataset.py

# Check that OpenRouter and Ollama answer
check: up
	docker compose exec python python scripts/check_env.py

# HW2: download the RAG corpus from SEC EDGAR (needs SEC_USER_AGENT in .env; IR PDFs are saved by hand)
corpus: up
	docker compose exec python python scripts/fetch_corpus.py

# HW2: raw documents -> data/corpus/chunks.jsonl (+ ingest_report.json)
ingest: up
	docker compose exec python python -m rag.ingest

# HW2: embed chunks (cached in data/corpus/embeddings.npz; first run ~25 min on CPU)
index: up
	docker compose exec python python -m rag.index
	docker compose exec python python -m rag.index --chunks fixed

# HW2: recall@k / MRR for vector, BM25, hybrid, hybrid+rerank on both chunkings
eval-retrieval: up
	docker compose exec python python -m evals.retrieval_eval

# HW2: answer one question with sources: make ask Q="Какая грос маргин TSMC в третьем квартале 2026 года?"
ask: up
	docker compose exec python python -m rag.answer "$(Q)"

# HW2: all retrieval questions through the RAG pipeline -> evals/results/answers_sample_<prompt>.md
answers-sample: up
	docker compose exec python python -m rag.answer --sample

# HW2: check evals/testset.jsonl against the corpus (doc ids, evidence, must facts)
lint-testset: up
	docker compose exec python python -m evals.testset

# HW2: testset through RAG -> evals/results/answers.{jsonl,json,md}; ARGS=--rescore scores saved answers for free
eval-answers: up
	docker compose exec python python -m evals.answer_eval $(ARGS)

# HW2: what CI runs (.github/workflows/evals.yml): answers + LLM judge + the gate from evals/baseline.json
eval-ci: up
	docker compose exec python python -m evals.testset
	docker compose exec python python -m evals.answer_eval --judge --gate

# HW2: judge vs hand labels (evals/labels.jsonl); ARGS="--run gpt4o_mini_t0 --grounded-prompt judge_grounded_v3"
calibrate: up
	docker compose exec python python -m evals.judge --calibrate $(ARGS)

down:
	docker compose down
