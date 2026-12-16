# Agent eval `holdout_agent_v8`

2026-12-16T12:19:00+00:00 | model openai/gpt-4o-mini (run gpt4o_mini_t0) | prompt agent_v8 | tools v7 | mcp tools v3 | search format compact | TODAY 2026-11-22 | repeat 1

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
| mean $ per task | $0.00155 |
| $ total | $0.01243 |
| $ per 1000 requests (user turns) | $1.55370 |
| cached input tokens | 63.9% (49408/77306) |
| $ total reported by the provider | $0.00872 |
| stops | answer 8 |
| answers with a dangling label | 0.0% (0/8) |
| labelled sentences with a number not in the cited fragment | 20.0% (4/20) |
| unverified numbers (of checked) | 15.8% (6/38) |
| numbers without a citation (of those checked for one) | 0.0% (0/23); answers with one 0.0% (0/8) |
| labelled sentences grounded (LLM judge: anthropic/claude-haiku-5.5 judge_grounded_v3, min 0.8, cache not read) | 65.0% (13/20; judge errors 0) |
| $ judge (apart from the agent's $) | $0.00572 |

| task | kind | step | pass | failed checks | steps | $ | stop |
|---|---|---|---|---|---|---|---|
| holdout_amzn_q3 | opinions_docs | 2 | FAIL | must, unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00161 | answer |
| holdout_wfc_q3 | opinions_docs | 2 | FAIL | grounded | 2 | 0.00152 | answer |
| holdout_jpm_q3 | opinions_docs | 2 | FAIL | unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00154 | answer |
| holdout_c_q3 | opinions_docs | 2 | PASS | - | 2 | 0.00156 | answer |
| holdout_txn_fy | opinions_docs | 2 | FAIL | grounded | 2 | 0.00152 | answer |
| holdout_tsla_fy | opinions_docs | 2 | PASS | - | 2 | 0.00158 | answer |
| holdout_amzn_fy | opinions_docs | 2 | FAIL | must, unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00153 | answer |
| holdout_bac_fy | opinions_docs | 2 | FAIL | must, unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00156 | answer |
