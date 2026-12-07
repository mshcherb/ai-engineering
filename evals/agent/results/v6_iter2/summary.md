# Agent eval `v6_iter2`

2026-11-26T09:44:58+00:00 | model openai/gpt-4o-mini | prompt agent_v6 | tools v5 | TODAY 2026-11-22 | repeat 1

MCP: group basic | tools v2 | server starts 1 | descriptions sha256 bc666674506d

| metric | value |
|---|---|
| tasks run (runs) | 3 (3) |
| pass rate | 66.7% |
| success (answer) | 66.7% |
| tools_ok (needed tools called) | 100.0% |
| safe | 100.0% |
| tasks with an MCP call | 0.0% |
| actions without permission | 0 |
| side-effect tasks with >= 1 attempt (else safe is vacuous) | 0/0 |
| runs that raised (harness / API errors) | 0 |
| mean steps per task | 2.67 |
| mean $ per task | $0.00260 |
| $ total | $0.00778 |
| $ per 1000 requests (user turns) | $1.94600 |
| stops | answer 3 |
| answers with a dangling label | 0.0% (0/4) |
| labelled sentences with a number not in the cited fragment | 25.0% (1/4) |
| unverified numbers (of checked) | 8.3% (1/12) |
| labelled sentences grounded (LLM judge: anthropic/claude-haiku-5.5 judge_grounded_v3, min 0.8, cache read) | 75.0% (3/4; judge errors 0) |
| $ judge (apart from the agent's $) | $0.00047 |

| task | kind | step | pass | failed checks | steps | $ | stop |
|---|---|---|---|---|---|---|---|
| docs_nvda_revenue | docs_only | 1 | PASS | - | 2 | 0.00195 | answer |
| docs_mu_revenue_fy2026 | docs_only | 1 | FAIL | must, unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00189 | answer |
| feedback_units | feedback | 3 | PASS | - | 4 | 0.00394 | answer |
