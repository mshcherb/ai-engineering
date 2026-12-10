# Benchmark `v8`

Date (UTC): 2026-12-10 06:15; git 00d741e; runs: {'run': 'gpt4o_mini_t0', 'fallback_run': 'gpt41_mini_t0_azure'}; prompt agent_v8, tools v7, mcp tools v3, search format compact.
Endpoint `POST /v1/ask/stream`, `no_cache=true`, a new session per request; queries 24 ({'sec': 10, 'mcp': 6, 'no_tool': 4, 'out_of_corpus': 4}); warm passes 3 at concurrency 1, one pass at concurrency 10.
Percentiles: nearest-rank; p99 = max when n <= 100, so n and max are given with every p99. Times in ms, measured by the client (in the worker container).

## Cold start

| what | ms |
|---|---|
| `docker compose restart api` (stop + start) | 10413 |
| restart returned -> `/readyz` 200 | 8149 |
| ready -> first request sent | 1594 |
| first request: ttft_event_ms | 35 |
| first request: ttft_token_ms | 4476 |
| first request: e2e_ms | 4477 |

## Latency per bucket

| bucket | metric | n | p50 | p99 | max | mean |
|---|---|---|---|---|---|---|
| cold | ttft_event | 1 | 35 | 35 | 35 | 35 |
| cold | ttft_token | 1 | 4476 | 4476 | 4476 | 4476 |
| cold | e2e | 1 | 4477 | 4477 | 4477 | 4477 |
| cold | server | 1 | 4458 | 4458 | 4458 | 4458 |
| warm_c1 | ttft_event | 72 | 14 | 20 | 20 | 14 |
| warm_c1 | ttft_token | 72 | 3513 | 6966 | 6966 | 3566 |
| warm_c1 | e2e | 72 | 3514 | 6966 | 6966 | 3567 |
| warm_c1 | server | 72 | 3507 | 6963 | 6963 | 3561 |
| c10 | ttft_event | 24 | 50 | 176 | 176 | 58 |
| c10 | ttft_token | 24 | 4748 | 16032 | 16032 | 6528 |
| c10 | e2e | 24 | 4748 | 16033 | 16033 | 6529 |
| c10 | server | 24 | 4720 | 16015 | 16015 | 6515 |

## Per kind (e2e and ttft_token)

| bucket | kind | n | e2e p50 | e2e p99 | e2e max | ttft_token p50 | ttft_token max |
|---|---|---|---|---|---|---|---|
| warm_c1 | sec | 30 | 4026 | 6966 | 6966 | 4025 | 6966 |
| warm_c1 | mcp | 18 | 2919 | 3450 | 3450 | 2917 | 3448 |
| warm_c1 | no_tool | 12 | 1569 | 2163 | 2163 | 1568 | 2161 |
| warm_c1 | out_of_corpus | 12 | 4523 | 5086 | 5086 | 4523 | 5085 |
| c10 | sec | 10 | 9191 | 16033 | 16033 | 9190 | 16032 |
| c10 | mcp | 6 | 2956 | 3341 | 3341 | 2955 | 3338 |
| c10 | no_tool | 4 | 1671 | 1831 | 1831 | 1670 | 1830 |
| c10 | out_of_corpus | 4 | 6774 | 8258 | 8258 | 6773 | 8258 |

## Stages (warm_c1)

Per-request total of each stage over the ok requests; `n` = requests with the stage. Stages nest (`search.*` and `guardrail.document` run inside `tool`), so the shares do not add up to 100 %.

| stage | n | p50 | max | mean | share of e2e |
|---|---|---|---|---|---|
| model | 72 | 2732 | 4168 | 2570 | 72.0 % |
| tool | 60 | 1513 | 3237 | 1155 | 27.0 % |
| search.rerank | 39 | 1409 | 2825 | 1543 | 23.4 % |
| search.vector | 39 | 172 | 422 | 176 | 2.7 % |
| search.bm25 | 39 | 16 | 37 | 17 | 0.2 % |
| guardrail.document | 54 | 6 | 19 | 6 | 0.1 % |
| search.embed | 39 | 7 | 15 | 8 | 0.1 % |
| limits | 72 | 1 | 3 | 1 | 0.0 % |
| guardrail.input | 72 | 0 | 1 | 0 | 0.0 % |
| guardrail.output | 72 | 0 | 1 | 0 | 0.0 % |
| auth | 72 | 0 | 0 | 0 | 0.0 % |
| cache | 72 | 0 | 0 | 0 | 0.0 % |
| search.rrf | 39 | 0 | 0 | 0 | 0.0 % |
| search.wait | 39 | 0 | 0 | 0 | 0.0 % |
| session | 72 | 0 | 0 | 0 | 0.0 % |

## Stages (c10)

Per-request total of each stage over the ok requests; `n` = requests with the stage. Stages nest (`search.*` and `guardrail.document` run inside `tool`), so the shares do not add up to 100 %.

| stage | n | p50 | max | mean | share of e2e |
|---|---|---|---|---|---|
| tool | 20 | 3636 | 13505 | 4683 | 59.8 % |
| model | 24 | 2399 | 4489 | 2510 | 38.4 % |
| search.wait | 14 | 2993 | 9610 | 3846 | 34.4 % |
| search.rerank | 14 | 2079 | 3973 | 2230 | 19.9 % |
| search.vector | 14 | 245 | 638 | 256 | 2.3 % |
| search.bm25 | 14 | 25 | 59 | 30 | 0.3 % |
| limits | 24 | 12 | 96 | 17 | 0.3 % |
| search.embed | 14 | 14 | 65 | 20 | 0.2 % |
| guardrail.document | 19 | 10 | 49 | 11 | 0.1 % |
| guardrail.output | 24 | 0 | 5 | 1 | 0.0 % |
| search.rrf | 14 | 0 | 6 | 1 | 0.0 % |
| auth | 24 | 0 | 0 | 0 | 0.0 % |
| cache | 24 | 0 | 0 | 0 | 0.0 % |
| guardrail.input | 24 | 0 | 1 | 0 | 0.0 % |
| session | 24 | 0 | 0 | 0 | 0.0 % |

## Cost and tokens

| bucket | requests | usd_real sum | usd_real mean | usd_config sum | usd_config mean | $ real / 1000 | $ config / 1000 | tokens in | out | cached | usd_real missing |
|---|---|---|---|---|---|---|---|---|---|---|---|
| all | 97 | 0.077537 | 0.000799 | 0.134311 | 0.001385 | 0.799 | 1.385 | 863537 | 7968 | 756992 | 0 |
| cold | 1 | 0.001135 | 0.001135 | 0.001413 | 0.001413 | 1.135 | 1.413 | 9184 | 59 | 3712 | 0 |
| warm_c1 | 72 | 0.058387 | 0.000811 | 0.100339 | 0.001394 | 0.811 | 1.394 | 645066 | 5965 | 559360 | 0 |
| c10 | 24 | 0.018015 | 0.000751 | 0.032559 | 0.001357 | 0.751 | 1.357 | 209287 | 1944 | 193920 | 0 |

## Statuses and errors

| bucket | requests | ok | http status | errors | answer kind | stop | fallback |
|---|---|---|---|---|---|---|---|
| cold | 1 | 1 | {'200': 1} | — | {'answer': 1} | {'answer': 1} | 0 |
| warm_c1 | 72 | 72 | {'200': 72} | — | {'answer': 55, 'dont_know': 17} | {'answer': 72} | 0 |
| c10 | 24 | 24 | {'200': 24} | — | {'answer': 18, 'dont_know': 6} | {'answer': 24} | 0 |

Fallback to the backup run: 0 request(s). Requests without trace spans: 0.
Pacing: at most 28 requests per minute (api.rate_limit.per_minute 30); waited 8.1 s in 1 wait(s), always before a request's clock started (no latency added).
