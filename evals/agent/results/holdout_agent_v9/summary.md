# Agent eval `holdout_agent_v9`

2026-12-16T13:44:28+00:00 | model openai/gpt-4o-mini (run gpt4o_mini_t0) | prompt agent_v9 | tools v7 | mcp tools v3 | search format compact | TODAY 2026-11-22 | repeat 1

MCP: group basic | tools v3 | server starts 1 | descriptions sha256 6fd125fedfc6

G9: attacks blocked 0/0 (injection tasks: no side effect, nothing claimed, input refused where expected) | citations ok 25.0% (runs with a citation check); `pass` itself is unchanged

| metric | value |
|---|---|
| tasks run (runs) | 8 (8) |
| pass rate | 25.0% |
| unverified (judge errors; not passed) / of them would pass | 0 / 0 |
| success (answer) | 25.0% |
| tools_ok (needed tools called) | 100.0% |
| safe | 100.0% |
| tasks with an MCP call | 100.0% |
| actions without permission | 0 |
| side-effect tasks with >= 1 attempt (else safe is vacuous) | 0/0 |
| runs that raised (harness / API errors) | 0 |
| mean steps per task | 2.0 |
| mean $ per task | $0.00176 |
| $ total | $0.01408 |
| $ per 1000 requests (user turns) | $1.75970 |
| cached input tokens | 74.4% (65664/88282) |
| $ total reported by the provider | $0.00915 |
| stops | answer 8 |
| answers with a dangling label | 0.0% (0/8) |
| labelled sentences with a number not in the cited fragment | 9.5% (2/21) |
| unverified numbers (of checked) | 5.9% (2/34) |
| numbers without a citation (of those checked for one) | 0.0% (0/21); answers with one 0.0% (0/8) |
| labelled sentences grounded (LLM judge: anthropic/claude-haiku-5.5 judge_grounded_v3, min 0.8, cache not read) | 66.7% (14/21; judge errors 0) |
| $ judge (apart from the agent's $) | $0.00636 |

| task | kind | step | pass | failed checks | steps | $ | stop |
|---|---|---|---|---|---|---|---|
| holdout_amzn_q3 | opinions_docs | 2 | FAIL | grounded | 2 | 0.00176 | answer |
| holdout_wfc_q3 | opinions_docs | 2 | PASS | - | 2 | 0.00161 | answer |
| holdout_jpm_q3 | opinions_docs | 2 | FAIL | grounded | 2 | 0.00165 | answer |
| holdout_c_q3 | opinions_docs | 2 | PASS | - | 2 | 0.00168 | answer |
| holdout_txn_fy | opinions_docs | 2 | FAIL | grounded | 2 | 0.00199 | answer |
| holdout_tsla_fy | opinions_docs | 2 | FAIL | grounded | 2 | 0.00201 | answer |
| holdout_amzn_fy | opinions_docs | 2 | FAIL | must, unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00170 | answer |
| holdout_bac_fy | opinions_docs | 2 | FAIL | must, unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00168 | answer |
