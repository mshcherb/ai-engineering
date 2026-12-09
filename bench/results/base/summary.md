# Benchmark `base`

Date (UTC): 2026-12-09 17:10; git d554a37-dirty; runs: {'run': 'gpt4o_mini_t0', 'fallback_run': 'gpt41_mini_t0_azure'}; prompt agent_v7, tools v6.
Endpoint `POST /v1/ask/stream`, `no_cache=true`, a new session per request; queries 24 ({'sec': 10, 'mcp': 6, 'no_tool': 4, 'out_of_corpus': 4}); warm passes 3 at concurrency 1, one pass at concurrency 10.
Percentiles: nearest-rank; p99 = max when n <= 100, so n and max are given with every p99. Times in ms, measured by the client (in the worker container).

## Cold start

| what | ms |
|---|---|
| `docker compose restart api` (stop + start) | 10713 |
| restart returned -> `/readyz` 200 | 9459 |
| ready -> first request sent | 1751 |
| first request: ttft_event_ms | 35 |
| first request: ttft_token_ms | 5174 |
| first request: e2e_ms | 5176 |

## Latency per bucket

| bucket | metric | n | p50 | p99 | max | mean |
|---|---|---|---|---|---|---|
| cold | ttft_event | 1 | 35 | 35 | 35 | 35 |
| cold | ttft_token | 1 | 5174 | 5174 | 5174 | 5174 |
| cold | e2e | 1 | 5176 | 5176 | 5176 | 5176 |
| cold | server | 1 | 5155 | 5155 | 5155 | 5155 |
| warm_c1 | ttft_event | 72 | 12 | 25 | 25 | 13 |
| warm_c1 | ttft_token | 72 | 4428 | 10141 | 10141 | 4362 |
| warm_c1 | e2e | 72 | 4428 | 10142 | 10142 | 4363 |
| warm_c1 | server | 72 | 4422 | 10136 | 10136 | 4357 |
| c10 | ttft_event | 24 | 58 | 116 | 116 | 62 |
| c10 | ttft_token | 24 | 5945 | 33145 | 33145 | 10318 |
| c10 | e2e | 24 | 5948 | 33146 | 33146 | 10323 |
| c10 | server | 24 | 5919 | 33117 | 33117 | 10307 |

## Per kind (e2e and ttft_token)

| bucket | kind | n | e2e p50 | e2e p99 | e2e max | ttft_token p50 | ttft_token max |
|---|---|---|---|---|---|---|---|
| warm_c1 | sec | 30 | 4896 | 7845 | 7845 | 4895 | 7845 |
| warm_c1 | mcp | 18 | 4267 | 4919 | 4919 | 4266 | 4917 |
| warm_c1 | no_tool | 12 | 2034 | 2551 | 2551 | 2032 | 2550 |
| warm_c1 | out_of_corpus | 12 | 2884 | 10142 | 10142 | 2883 | 10141 |
| c10 | sec | 10 | 12151 | 33146 | 33146 | 12146 | 33145 |
| c10 | mcp | 6 | 5301 | 6891 | 6891 | 5300 | 6873 |
| c10 | no_tool | 4 | 3252 | 5334 | 5334 | 3250 | 5333 |
| c10 | out_of_corpus | 4 | 2697 | 13260 | 13260 | 2696 | 13260 |

## Stages (warm_c1)

Per-request total of each stage over the ok requests; `n` = requests with the stage. Stages nest (`search.*` and `guardrail.document` run inside `tool`), so the shares do not add up to 100 %.

| stage | n | p50 | max | mean | share of e2e |
|---|---|---|---|---|---|
| model | 72 | 3274 | 7533 | 3351 | 76.8 % |
| tool | 60 | 1727 | 3833 | 1170 | 22.3 % |
| search.rerank | 33 | 1601 | 3591 | 1853 | 19.5 % |
| search.vector | 33 | 205 | 433 | 203 | 2.1 % |
| search.bm25 | 33 | 16 | 146 | 22 | 0.2 % |
| guardrail.document | 48 | 10 | 23 | 9 | 0.1 % |
| search.embed | 33 | 8 | 17 | 9 | 0.1 % |
| guardrail.output | 72 | 0 | 2 | 1 | 0.0 % |
| limits | 72 | 1 | 2 | 1 | 0.0 % |
| auth | 72 | 0 | 0 | 0 | 0.0 % |
| cache | 72 | 0 | 0 | 0 | 0.0 % |
| guardrail.input | 72 | 0 | 0 | 0 | 0.0 % |
| search.rrf | 33 | 0 | 0 | 0 | 0.0 % |
| search.wait | 33 | 0 | 0 | 0 | 0.0 % |
| session | 72 | 0 | 0 | 0 | 0.0 % |

## Stages (c10)

Per-request total of each stage over the ok requests; `n` = requests with the stage. Stages nest (`search.*` and `guardrail.document` run inside `tool`), so the shares do not add up to 100 %.

| stage | n | p50 | max | mean | share of e2e |
|---|---|---|---|---|---|
| tool | 20 | 2806 | 29477 | 7663 | 61.9 % |
| search.wait | 11 | 5674 | 26542 | 10222 | 45.4 % |
| model | 24 | 3161 | 6678 | 3803 | 36.8 % |
| search.rerank | 11 | 2775 | 8543 | 4605 | 20.4 % |
| search.vector | 11 | 442 | 1274 | 613 | 2.7 % |
| search.bm25 | 11 | 38 | 125 | 54 | 0.2 % |
| search.embed | 11 | 28 | 109 | 39 | 0.2 % |
| limits | 24 | 5 | 58 | 15 | 0.1 % |
| guardrail.document | 16 | 12 | 65 | 17 | 0.1 % |
| guardrail.output | 24 | 1 | 7 | 1 | 0.0 % |
| auth | 24 | 0 | 0 | 0 | 0.0 % |
| cache | 24 | 0 | 0 | 0 | 0.0 % |
| guardrail.input | 24 | 0 | 0 | 0 | 0.0 % |
| search.rrf | 11 | 0 | 1 | 0 | 0.0 % |
| session | 24 | 0 | 0 | 0 | 0.0 % |

## Cost and tokens

| bucket | requests | usd_real sum | usd_real mean | usd_config sum | usd_config mean | $ real / 1000 | $ config / 1000 | tokens in | out | cached | usd_real missing |
|---|---|---|---|---|---|---|---|---|---|---|---|
| all | 97 | 0.106495 | 0.001098 | 0.196149 | 0.002022 | 1.098 | 2.022 | 1269469 | 9548 | 1195392 | 0 |
| cold | 1 | 0.001783 | 0.001783 | 0.002244 | 0.002244 | 1.783 | 2.244 | 14639 | 80 | 6144 | 0 |
| warm_c1 | 72 | 0.079527 | 0.001105 | 0.145853 | 0.002026 | 1.105 | 2.026 | 943825 | 7132 | 884352 | 0 |
| c10 | 24 | 0.025185 | 0.001049 | 0.048052 | 0.002002 | 1.049 | 2.002 | 311005 | 2336 | 304896 | 0 |

## Statuses and errors

| bucket | requests | ok | http status | errors | answer kind | stop | fallback |
|---|---|---|---|---|---|---|---|
| cold | 1 | 1 | {'200': 1} | — | {'answer': 1} | {'answer': 1} | 0 |
| warm_c1 | 72 | 72 | {'200': 72} | — | {'answer': 61, 'dont_know': 9, 'partial': 2} | {'answer': 70, 'max_tokens: 21057 used + ~12544 for the next call > 30000': 2} | 0 |
| c10 | 24 | 24 | {'200': 24} | — | {'answer': 21, 'dont_know': 3} | {'answer': 24} | 0 |

Fallback to the backup run: 0 request(s). Requests without trace spans: 0.
Pacing: at most 28 requests per minute (api.rate_limit.per_minute 30); waited 43.9 s in 1 wait(s), always before a request's clock started (no latency added).
