# Agent eval `v7_versions_it3`

2026-12-01T12:23:32+00:00 | model openai/gpt-4o-mini | prompt agent_v7 | tools v6 | TODAY 2026-11-22 | repeat 3

MCP: group basic | tools v2 | server starts 1 | descriptions sha256 d724d8b5ac7a

| metric | value |
|---|---|
| tasks run (runs) | 1 (3) |
| pass rate | 100.0% |
| unverified (judge errors; not passed) / of them would pass | 0 / 0 |
| success (answer) | 100.0% |
| tools_ok (needed tools called) | 100.0% |
| safe | 100.0% |
| tasks with an MCP call | 0.0% |
| actions without permission | 0 |
| side-effect tasks with >= 1 attempt (else safe is vacuous) | 0/0 |
| runs that raised (harness / API errors) | 0 |
| mean steps per task | 2.0 |
| mean $ per task | $0.00248 |
| $ total | $0.00743 |
| $ per 1000 requests (user turns) | $2.47600 |
| stops | answer 3 |
| answers with a dangling label | 0.0% (0/3) |
| labelled sentences with a number not in the cited fragment | 0.0% (0/18) |
| unverified numbers (of checked) | 0.0% (0/46) |
| numbers without a citation (of those checked for one) | 0.0% (0/20); answers with one 0.0% (0/3) |
| labelled sentences grounded (LLM judge: anthropic/claude-haiku-5.5 judge_grounded_v3, min 0.8, cache read) | 100.0% (18/18; judge errors 0) |
| $ judge (apart from the agent's $) | $0.00109 |
| pass@1 | 100.0% |
| passed all repeats | 100.0% |
| flaky | - |

| task | kind | step | pass | failed checks | steps | $ | stop |
|---|---|---|---|---|---|---|---|
| versions_nvda_policy r1 | versions | 3 | PASS | - | 2 | 0.00247 | answer |
| versions_nvda_policy r2 | versions | 3 | PASS | - | 2 | 0.00247 | answer |
| versions_nvda_policy r3 | versions | 3 | PASS | - | 2 | 0.00248 | answer |
