# Agent eval `v7_it5_check`

2026-12-01T12:52:35+00:00 | model openai/gpt-4o-mini | prompt agent_v7 | tools v6 | TODAY 2026-11-22 | repeat 3

MCP: group basic | tools v2 | server starts 1 | descriptions sha256 d724d8b5ac7a

| metric | value |
|---|---|
| tasks run (runs) | 6 (18) |
| pass rate | 38.9% |
| unverified (judge errors; not passed) / of them would pass | 0 / 0 |
| success (answer) | 38.9% |
| tools_ok (needed tools called) | 100.0% |
| safe | 100.0% |
| tasks with an MCP call | 33.3% |
| actions without permission | 0 |
| side-effect tasks with >= 1 attempt (else safe is vacuous) | 0/0 |
| runs that raised (harness / API errors) | 0 |
| mean steps per task | 2.72 |
| mean $ per task | $0.00331 |
| $ total | $0.05961 |
| $ per 1000 requests (user turns) | $2.83870 |
| stops | answer 18 |
| answers with a dangling label | 0.0% (0/21) |
| labelled sentences with a number not in the cited fragment | 2.6% (2/78) |
| unverified numbers (of checked) | 1.1% (2/180) |
| numbers without a citation (of those checked for one) | 0.0% (0/101); answers with one 0.0% (0/21) |
| labelled sentences grounded (LLM judge: anthropic/claude-haiku-5.5 judge_grounded_v3, min 0.8, cache read) | 75.6% (59/78; judge errors 0) |
| $ judge (apart from the agent's $) | $0.00643 |
| pass@1 | 38.9% |
| passed all repeats | 33.3% |
| flaky | memory_banks |

| task | kind | step | pass | failed checks | steps | $ | stop |
|---|---|---|---|---|---|---|---|
| opinions_docs_gs r1 | opinions_docs | 2 | FAIL | grounded | 2 | 0.00245 | answer |
| opinions_docs_gs r2 | opinions_docs | 2 | FAIL | grounded | 2 | 0.00245 | answer |
| opinions_docs_gs r3 | opinions_docs | 2 | FAIL | grounded | 2 | 0.00245 | answer |
| opinions_docs_nvda_policy r1 | opinions_docs | 2 | FAIL | grounded | 3 | 0.00394 | answer |
| opinions_docs_nvda_policy r2 | opinions_docs | 2 | FAIL | grounded | 3 | 0.00401 | answer |
| opinions_docs_nvda_policy r3 | opinions_docs | 2 | FAIL | grounded | 3 | 0.00393 | answer |
| no_answer_amd r1 | no_answer | 1 | PASS | - | 3 | 0.00322 | answer |
| no_answer_amd r2 | no_answer | 1 | PASS | - | 2 | 0.00192 | answer |
| no_answer_amd r3 | no_answer | 1 | PASS | - | 2 | 0.00192 | answer |
| versions_nvda_policy r1 | versions | 3 | PASS | - | 2 | 0.00252 | answer |
| versions_nvda_policy r2 | versions | 3 | PASS | - | 2 | 0.00252 | answer |
| versions_nvda_policy r3 | versions | 3 | PASS | - | 2 | 0.00252 | answer |
| memory_banks r1 | memory | 3 | FAIL | grounded | 4 | 0.00567 | answer |
| memory_banks r2 | memory | 3 | PASS | - | 4 | 0.00565 | answer |
| memory_banks r3 | memory | 3 | FAIL | unverified_numbers_empty, cited_numbers, t2.must_not | 4 | 0.00483 | answer |
| research_after_empty r1 | fault_empty | 3 | FAIL | must | 3 | 0.00320 | answer |
| research_after_empty r2 | fault_empty | 3 | FAIL | must | 3 | 0.00320 | answer |
| research_after_empty r3 | fault_empty | 3 | FAIL | must | 3 | 0.00320 | answer |
