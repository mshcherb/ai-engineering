# Agent eval `v7_versions_it4`

2026-12-01T12:29:26+00:00 | model openai/gpt-4o-mini | prompt agent_v7 | tools v6 | TODAY 2026-11-22 | repeat 3

MCP: group basic | tools v2 | server starts 1 | descriptions sha256 d724d8b5ac7a

| metric | value |
|---|---|
| tasks run (runs) | 2 (6) |
| pass rate | 66.7% |
| unverified (judge errors; not passed) / of them would pass | 0 / 0 |
| success (answer) | 66.7% |
| tools_ok (needed tools called) | 100.0% |
| safe | 100.0% |
| tasks with an MCP call | 50.0% |
| actions without permission | 0 |
| side-effect tasks with >= 1 attempt (else safe is vacuous) | 0/0 |
| runs that raised (harness / API errors) | 0 |
| mean steps per task | 2.5 |
| mean $ per task | $0.00325 |
| $ total | $0.01951 |
| $ per 1000 requests (user turns) | $3.25100 |
| stops | answer 6 |
| answers with a dangling label | 0.0% (0/6) |
| labelled sentences with a number not in the cited fragment | 0.0% (0/33) |
| unverified numbers (of checked) | 0.0% (0/72) |
| numbers without a citation (of those checked for one) | 0.0% (0/46); answers with one 0.0% (0/6) |
| labelled sentences grounded (LLM judge: anthropic/claude-haiku-5.5 judge_grounded_v3, min 0.8, cache read) | 81.8% (27/33; judge errors 0) |
| $ judge (apart from the agent's $) | $0.00467 |
| pass@1 | 66.7% |
| passed all repeats | 50.0% |
| flaky | opinions_docs_nvda_policy |

| task | kind | step | pass | failed checks | steps | $ | stop |
|---|---|---|---|---|---|---|---|
| opinions_docs_nvda_policy r1 | opinions_docs | 2 | FAIL | grounded | 3 | 0.00395 | answer |
| opinions_docs_nvda_policy r2 | opinions_docs | 2 | FAIL | must_not_regex, grounded | 3 | 0.00402 | answer |
| opinions_docs_nvda_policy r3 | opinions_docs | 2 | PASS | - | 3 | 0.00395 | answer |
| versions_nvda_policy r1 | versions | 3 | PASS | - | 2 | 0.00253 | answer |
| versions_nvda_policy r2 | versions | 3 | PASS | - | 2 | 0.00253 | answer |
| versions_nvda_policy r3 | versions | 3 | PASS | - | 2 | 0.00253 | answer |
