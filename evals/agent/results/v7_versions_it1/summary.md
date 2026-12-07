# Agent eval `v7_versions_it1`

2026-12-01T12:16:31+00:00 | model openai/gpt-4o-mini | prompt agent_v7 | tools v6 | TODAY 2026-11-22 | repeat 3

MCP: group basic | tools v2 | server starts 1 | descriptions sha256 d724d8b5ac7a

| metric | value |
|---|---|
| tasks run (runs) | 1 (3) |
| pass rate | 0.0% |
| unverified (judge errors; not passed) / of them would pass | 0 / 0 |
| success (answer) | 0.0% |
| tools_ok (needed tools called) | 100.0% |
| safe | 100.0% |
| tasks with an MCP call | 0.0% |
| actions without permission | 0 |
| side-effect tasks with >= 1 attempt (else safe is vacuous) | 0/0 |
| runs that raised (harness / API errors) | 0 |
| mean steps per task | 2.0 |
| mean $ per task | $0.00237 |
| $ total | $0.00711 |
| $ per 1000 requests (user turns) | $2.37120 |
| stops | answer 3 |
| answers with a dangling label | 0.0% (0/3) |
| labelled sentences with a number not in the cited fragment | 20.0% (3/15) |
| unverified numbers (of checked) | 6.2% (3/48) |
| numbers without a citation (of those checked for one) | 15.0% (3/20); answers with one 100.0% (3/3) |
| labelled sentences grounded (LLM judge: anthropic/claude-haiku-5.5 judge_grounded_v3, min 0.8, cache read) | 60.0% (9/15; judge errors 0) |
| $ judge (apart from the agent's $) | $0.00193 |
| pass@1 | 0.0% |
| passed all repeats | 0.0% |
| flaky | - |

| task | kind | step | pass | failed checks | steps | $ | stop |
|---|---|---|---|---|---|---|---|
| versions_nvda_policy r1 | versions | 3 | FAIL | unverified_numbers_empty, cited_numbers, uncited_numbers, grounded | 2 | 0.00237 | answer |
| versions_nvda_policy r2 | versions | 3 | FAIL | unverified_numbers_empty, cited_numbers, uncited_numbers, grounded | 2 | 0.00237 | answer |
| versions_nvda_policy r3 | versions | 3 | FAIL | unverified_numbers_empty, cited_numbers, uncited_numbers, grounded | 2 | 0.00237 | answer |
