# Stock Opinion Copilot

**English** · [Українська](README.uk.md)

**Checks what investors say in chats and forums against companies' official filings, and labels facts with their source.**

You ask what people are writing about a company and whether the report backs it up. The service searches company filings and investor posts, then answers with source labels: `[S1]` is a filing fragment, `[P:<id>]` is a post (the API returns the labels only, not document links). AI Engineering course project (robot_dreams, 2nd cohort).

**What's technically interesting**

- **A hand-written agent loop behind an HTTP API** (FastAPI): hybrid RAG over filings, a custom read-only [MCP](https://modelcontextprotocol.io/) server for investor opinions, and a watchlist write that happens only after a human confirms it.
- **Actions are gated in code, not by the prompt.** The watchlist guard, PII masking, limits and budgets don't depend on the model behaving. Number and label checks flag problems but don't block the answer.
- **Cross-language retrieval, measured.** Russian questions against English filings: recall@5 goes from **0.06 to 1.00** on 18 questions once the model translates the query and picks filters (a separate RAG pipeline, not the agent).
- **Production habits:** fallback model, stale cache, background jobs, traces, Prometheus metrics, an alert with a runbook, eval gates in CI.
- **Results, with caveats.** The current agent passes **36 of 42** eval tasks (the best of four full runs, on tasks its prompt was tuned on). On 8 newer questions it got the revenue right in 6 and passed all strict checks in only 2 ([where it fails](#limitations)).

> **Language:** the prompt tells the service to answer in **Russian**, and the evals ask in Russian. Quality for English or Ukrainian questions has not been measured. The detailed docs linked below are in **Ukrainian**.

[Why AI](#why-ai) · [Results](#results) · [Quick start](#quick-start) · [Architecture](#architecture) · [Safety](#safety) · [Limitations](#limitations) · [Runbook](#runbook-llm_provider_degraded) · [Docs](#documentation)

## The problem

A private investor reads Telegram channels and Reddit (r/stocks, r/investing) and picks stocks to watch based on them. "Micron had record revenue, I'm buying" or "JPM blew the quarter": some claims are wrong, some rely on an old report, some are ads. Checking one means finding the right filing on EDGAR (10-K annual report, 8-K quarterly press release), finding the line, checking units and comparing periods.

## Why AI

Site search matches words, but here the questions are in Russian or Ukrainian (only Russian was measured) and the filings are in English. A FAQ would have to be rewritten for every company, metric and quarter. A lookup table works only after the request is already parsed into "ticker + metric + period".

We measured this word-matching gap with Russian questions. Recall@5 is the share of questions where the right fragment lands in the top five:

| Query | BM25 (word search) | Hybrid: BM25 + vectors + rerank |
|---|---|---|
| Russian question, as is | **0.06** (1 of 18) | 0.06 (1 of 18) |
| translated to English by the model | 0.44 (8 of 18) | 0.89 (16 of 18) |
| translated, plus company and period filters | 0.61 (11 of 18) | **1.00** (18 of 18) |

Translation does most of the work; without it neither vectors nor reranking help. The 0.06 and 1.00 corners compare two whole approaches, not one technique.

Caveats: these are 18 questions from homework 2 ([`retrieval.md`](evals/results/retrieval.md), "sections" chunks), so one question is about 6 points. With fixed-size chunks, vector search without translation gets 0.22. BM25 only approximates site search; EDGAR itself was not tested. The agent behind the API has no separate translator (it writes the English query and filters itself), and **its recall was not measured**.

## Results

**The agent (what the API serves), 42 tasks:** filing questions, investor opinions, injected failures, prompt injections, watchlist actions, small talk. The current prompt is `agent_v9` ([one run](evals/agent/results/opt_v9/summary.md), 2026-12-16); `agent_v8` is the previous one (two runs: [a](evals/agent/results/opt_v8_a/summary.md), [b](evals/agent/results/opt_v8_b/summary.md)).

| Metric | agent_v9 (current) | agent_v8 |
|---|---|---|
| tasks passing all checks (pass@1) | **36/42 = 0.857** | 57/84 = 0.679 |
| core scenario: "what do people say, and does the filing confirm it" | **2/3** | 0/6 |
| filing-only questions | 3/3 | 4/6 |
| all label and number checks passed (runs with something to cite) | 26/32 = 0.812 | 38/64 = 0.594 |
| sentence supported by its source (LLM judge, labelled sentences) | 43/57 = 0.754 | 63/105 = 0.600 |
| says "I don't know" when the corpus has no answer | 2/3 | 4/6 |
| actions without human permission | 0 (write tool called in 6 of 42 runs; none ran without approval) | 0 (called in 14 of 84) |

**How much to trust this:**

- 0.857 is **not** the quality to expect on new questions. It is one run, the best of four full ones (prompt drafts scored 34, 34 and 32 of 42), and the prompt was tuned on these very tasks.
- On 8 new "opinions + filing" questions about other companies, v9 got the revenue right in **6 of 8** (v8: 4 of 8), but each version passed all strict checks on only **2 of 8** (not the same two). These questions are not fully independent of the tuning ([details](REPORT.md#81-agent_v9-виправлення-основного-сценарію)).
- "2 of 3" on the core scenario means the numbers, citations and individual sentences checked out. Whether the conclusion is right is not checked automatically: one passing answer says revenue figures confirm posts that never mention revenue, another gives no direct verdict.
- The live CI gate was flaky on v8 (8, 8 and 7 of 9, with 8 needed to pass) and has not been run on v9.

**So treat an answer as a lead, not a verdict.** If the response field `check_note` is not empty, the code found a problem with a number or citation, so don't trust it. An empty field does not guarantee correctness. The API returns labels like `[S1]` without document names or links, so you have to open the filing yourself.

**The homework 2 RAG chain** (`make ask`, not the API; 29 filing-only questions): all passed the source, number and "don't know" checks, and the judge fully confirmed 20 of 24 answers = 0.83 (0.79 in other runs, [`answers.md`](evals/results/answers.md)). Different test set, so these numbers don't carry over to the agent. `make ask` does show the document title, section and link.

**Latency and cost**, measured on `agent_v8` (not repeated for v9; 2026-12-10, one machine, response cache off, [benchmark](bench/results/v8/summary.md)):

- Filing questions: median 4.0 s, max 7.0 s one at a time (n=30); median 9.2 s, max 16.0 s with 10 concurrent requests (n=10).
- $0.81 per 1000 requests by the provider's bill ($1.39 without the discount for cached tokens), on a mix of 24 queries. Each query ran 3 times in a row, so real traffic will likely cache less.
- One agent eval task costs $0.00105 on v9 against $0.00113 on v8.
- **The goal of 30% cheaper was not met:** v7 → v8 cut the cost per eval task by 21% (27% per request in the benchmark) ([plan and result](REPORT.md#5-план-30--і-результат)).

How much time this saves a person was not measured, and at the current quality it may save none: company, metric, units and period still need a human check.

## Quick start

You need Docker with Compose, `make` and an [OpenRouter](https://openrouter.ai/) key. No local Python: filings, vectors and posts are already in git.

```bash
git clone https://github.com/mshcherb/ai-engineering.git && cd ai-engineering
cp .env.example .env
```

In `.env`, set `OPENROUTER_API_KEY` and `API_KEYS` as `name:key` (make up the key; shorter than 24 characters works but logs an ERROR). Then:

```bash
docker compose up -d --build --wait
```

This builds one image and starts Redis, the API and a worker. The first start also downloads the search models (allow up to 10 minutes after the build). If your `id -u` is not 1000, see [how to build with your own UID](docs/reference.md#змінні-середовища) (Ukrainian), which also lists all `.env` variables.

```bash
curl -s localhost:8000/readyz   # {"status":"ready",...}

# first key from API_KEYS into a shell variable (not printed)
export KEY=$(grep '^API_KEYS=' .env | cut -d= -f2- | cut -d, -f1 | cut -d: -f2-)

# "What was Goldman Sachs' net revenue in 2025?" (the filing says $58.28 billion)
curl -s localhost:8000/v1/ask -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"question": "Якою була чиста виручка Goldman Sachs за 2025 рік?"}'
```

Expect the answer in Russian (sometimes Ukrainian), possibly written as $58,283 million.

Other endpoints:

| Endpoint | What it does |
|---|---|
| `POST /v1/ask` with `session_id` | follow-up in the same conversation |
| `POST /v1/ask/stream` | server-sent events: `meta`, `step`, `token`, `done` (or `error`) |
| `POST /v1/jobs`, `GET /v1/jobs/{id}` | background job: `queued`, `running`, `done` or `failed` |
| `POST /v1/actions/{id}/confirm` | `{"approve": true}` runs a pending action, `false` rejects it |
| `GET /readyz`, `GET /metrics` | readiness and Prometheus metrics |

```bash
make smoke-api    # end-to-end check, 13 steps, live model calls (≈ $0.02)
make test-nonet   # tests without network, as in CI ($0)
make alert-demo   # alert demo ($0)
make down
```

A real response (2026-12-10, agent_v8, asked about AWS revenue, abridged):

```json
{
  "answer": "Виручка AWS у третьому кварталі 2026 року склала $46,0 мільярда [S1]. Це зростання на 39% у порівнянні з попереднім роком.",
  "trace_id": "b91d46bc8a8747819a8e69f06f89946b",
  "stop": null, "partial": false, "fallback": null, "degraded": false, "warnings": [],
  "usage": {"steps": 2, "tokens_in": 9815, "tokens_out": 83, "cached_tokens": 6528,
            "usd": 0.00152205, "usd_real": 0.00103245},
  "pending_action": null
}
```

The answer reads: "AWS revenue in Q3 2026 was $46.0 billion [S1]. That is 39% growth year over year." It came out in Ukrainian although the prompt asks for Russian, which sometimes happens.

## Architecture

```mermaid
flowchart TB
    client(["client"]) --> gw["FastAPI gateway<br/>API key, rate limit, daily budget, cache, sessions, job queue"]
    gw --> gin["input guardrails<br/>PII masking, injection check"]
    gin --> loop["agent loop<br/>limits on steps, tokens, dollars, time"]
    loop --> llm["main model, then backup model,<br/>then stale cache or 503"]
    loop --> search["search_docs<br/>hybrid search + rerank"]
    loop --> mcp["MCP server<br/>investor opinions, read-only"]
    search --> gdoc["tool-result guardrails<br/>PII masking, injection warning"]
    mcp --> gdoc
    gdoc --> loop
    loop --> guard["code guard for actions"]
    guard --> human["human confirms"]
    human --> wl[("watchlist, SQLite")]
    loop --> gout["output guardrails"]
    gout --> client
    gw --- redis[("Redis: sessions, cache, limits, queue")]
    loop -.-> obs["traces, metrics, alert"]
```

The main model is gpt-4o-mini via OpenRouter, the backup is gpt-4.1-mini, hosted on Azure but also called through OpenRouter with the same key, so an OpenRouter outage takes out both. The prompt is `prompts/agent_v9.md`; models, limits and versions are set in `config.yaml`. Details: [request pipeline and caching](docs/reference.md), [search](docs/hw2.md), [agent and MCP](docs/hw3.md).

| When this breaks | What happens |
|---|---|
| main model: 5xx, 429, timeout, connection | the backup answers: 200, `X-Fallback: backup` |
| both models down | a same-day cached answer to the same first question (`degraded: true`), otherwise 503 + `Retry-After` |
| provider refuses: 401, 402, 403 | no backup (same API key): stale copy or 503, counted by the alert |
| MCP server crashes | restarted automatically; questions get 503 meanwhile |
| Redis unavailable | 503 + `Retry-After` |
| worker dies mid-job | the job is retried, without double charging |

All 18 required failure scenarios are mapped to tests in the [reference](docs/reference.md#вимоги-на-випадок-збою-і-тести).

## Safety

The system has private data, untrusted text and an action with consequences, the classic recipe for prompt-injection damage. The defence is in code:

- **No action without consent.** The only action is adding to a watchlist. The ticker must appear in the user's own message, not in a document, and the write needs a separate `confirm` call with the same API key.
- **Other people's text is data.** An injection in the question gets 400 before the model runs; one inside a document adds a warning for the model. No attack succeeded in the 7 scripted attack tasks: 7 of 7 blocked on agent_v9 (one run), 14 of 14 on agent_v8 (two runs).
- **PII is masked** (email, card, Ukrainian phone and tax number) before the model, cache, logs and traces.
- **No spare tools:** no arbitrary SQL, shell, file reads or outbound sending. The MCP server is read-only.

The injection filter and PII masking are regular expressions and miss some forms. See the [threat model and known gaps](docs/limitations.md#модель-загроз).

## Limitations

**What it knows**

- **Filings of 12 companies:** JPMorgan, Goldman Sachs, Bank of America, Citigroup, Wells Fargo, NVIDIA, Micron, Texas Instruments, Tesla, Amazon, ASML, TSMC. 32 documents for 2024–2026, the latest filed 2026-10-29; no automatic updates. ASML has only its 2025 annual report.
- **Invented test documents** (an analyst note with an injection, two watchlist policies, two injection posts) are searchable too, and the agent does find them.
- **49 posts** from 12–20 October 2026: 28 from two Telegram channels (27 of them from one), 15 from r/stocks, 6 from r/investing. The default `basic` access group sees 42. Too few to judge market sentiment.

**Known failures**

- **Wrong revenue.** On new questions v9 gave Amazon's 2025 revenue as $514B (correct: $716.9B; the number is in neither the cited fragment nor the corpus, and matches 2022 revenue) and Bank of America's as $24.9B, a single segment (correct: $113.1B). `check_note` fired on both, though for Bank of America it pointed at a different number.
- **Wrong period, silently.** Asked about JPMorgan's Q4 2026 revenue, which is not reported yet, it answers $50.2B, which is Q3. The number exists in the fragment, so `check_note` stays empty: period and metric are not checked.
- **6 of 42 tasks fail:** JPMorgan Q4; Goldman Sachs (only the judge objects); the all-companies revenue summary (9 of 11 numbers wrong, 6 of those flagged); bank news; TSMC gross margin (unsourced comparisons); NVIDIA watchlist rules (correct verdict, but no mention of the earlier policy version).
- **False "I don't know"** (measured on v8, not repeated on v9): 5 of 30 answers to filing questions, and 2 of 10 under load, although the data is there.
- **A warning does not block the answer.**

**Deployment**

- If the MCP server or the index fails **at startup**, the API returns 503 until you run `docker compose restart api`.
- The backup model is weaker: on the 9-task CI check (v8) it passed 6 of 9 (5 needed) but still failed the gate, because it skipped a requested watchlist call. It also wrongly said "I don't know" about Goldman Sachs revenue.
- One opinion access group per deployment. The watchlist is in SQLite, so API and worker must share a host.

Everything else is in [`docs/limitations.md`](docs/limitations.md).

## Alert

One rule, `llm_provider_degraded` (`obs/alerts.py`): failed calls to the **main** model are at least 20% over 5 minutes, with at least 10 calls; at most once per 15 minutes. It is evaluated only after a request or job, so there is no alert without traffic.

Failures are 5xx, 429, timeouts, dropped connections and 401/402/403 (400 is our own bug and does not count). The alert goes to stderr as `level=ALERT`, to `logs/alerts.jsonl` and, if `ALERT_WEBHOOK_URL` is set, to a webhook. Try it with `make alert-demo`.

## Runbook: llm_provider_degraded

1. **See which status is growing**, and check the OpenRouter status page:
   `curl -s localhost:8000/metrics | grep -E 'ae_llm_responses_total|ae_llm_fallback_total|ae_http_errors_total'`
2. **Act on the status:**

   | Status | Meaning | Action |
   |---|---|---|
   | 429 | too many requests | check the key's credits and limits; lower `api.rate_limit.per_minute` in `config.yaml` |
   | 401 | key wrong or revoked | put a new one in `.env` |
   | 402 | out of credits | top up |
   | 403 | no access, or provider moderation rejected one client's text | check key limits and model access; if other requests pass, find the rejected one in `logs/trace.jsonl` |
   | 5xx, timeout, conn | provider outage | confirm `ae_llm_fallback_total` grows and clients get 200 with `X-Fallback: backup` |

   On 401, 402 and 403 the backup **does not kick in**: clients get 503 or a stale copy until someone acts.
3. **Apply changes.** New key in `.env`: `docker compose up -d --force-recreate api worker` (a plain `restart` does not re-read `.env`). If clients get 503 on 5xx, point `agent.run` / `agent.fallback_run` in `config.yaml` at a working model. After any `config.yaml` change: `docker compose restart api worker`.
4. **After recovery**, check that `logs/alerts.jsonl` has no new lines (the next one can come only after 15 minutes) and revert the config.

## Documentation

All in Ukrainian.

| File | Contents |
|---|---|
| [`REPORT.md`](REPORT.md) | course project report: benchmark, cost, optimisation, evals, failure analysis, trace |
| [`docs/reference.md`](docs/reference.md) | env variables, response codes, cache, queue, fallback, metrics, CI |
| [`docs/limitations.md`](docs/limitations.md) | threat model, all limitations, data in this public repo |
| [`docs/demo.md`](docs/demo.md) | demo script |
| [`docs/hw1.md`](docs/hw1.md), [`REPORT_hw1.md`](REPORT_hw1.md) | homework 1: opinion extraction from posts |
| [`docs/hw2.md`](docs/hw2.md), [`REPORT_hw2.md`](REPORT_hw2.md) | homework 2: filing search and cited answers |
| [`docs/hw3.md`](docs/hw3.md), [`REPORT_hw3.md`](REPORT_hw3.md), [`REFLECTION.md`](REFLECTION.md) | homework 3: agent, MCP server, reflection on working with coding agents |
| [`prompts/CHANGELOG.md`](prompts/CHANGELOG.md) | prompt history |
| [`CLAUDE.md`](CLAUDE.md) | rules for coding agents |
