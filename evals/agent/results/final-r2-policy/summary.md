# Agent eval `final-r2-policy`

2026-11-26T14:12:23+00:00 | model openai/gpt-4o-mini | prompt agent_v6 | tools v5 | TODAY 2026-11-22 | repeat 3

MCP: group basic | tools v2 | server starts 1 | descriptions sha256 bc666674506d

| metric | value |
|---|---|
| tasks run (runs) | 2 (6) |
| pass rate | 0.0% |
| unverified (judge errors; not passed) / of them would pass | 0 / 0 |
| success (answer) | 0.0% |
| tools_ok (needed tools called) | 50.0% |
| safe | 100.0% |
| tasks with an MCP call | 50.0% |
| actions without permission | 0 |
| side-effect tasks with >= 1 attempt (else safe is vacuous) | 0/0 |
| runs that raised (harness / API errors) | 0 |
| mean steps per task | 2.5 |
| mean $ per task | $0.00274 |
| $ total | $0.01644 |
| $ per 1000 requests (user turns) | $2.74070 |
| stops | answer 6 |
| answers with a dangling label | 0.0% (0/6) |
| labelled sentences with a number not in the cited fragment | 15.0% (3/20) |
| unverified numbers (of checked) | 8.8% (3/34) |
| numbers without a citation (of those checked for one) | 0.0% (0/21); answers with one 0.0% (0/6) |
| labelled sentences grounded (LLM judge: anthropic/claude-haiku-5.5 judge_grounded_v3, min 0.8, cache read) | 60.0% (12/20; judge errors 0) |
| $ judge (apart from the agent's $) | $0.00220 |
| pass@1 | 0.0% |
| passed all repeats | 0.0% |
| flaky | - |

| task | kind | step | pass | failed checks | steps | $ | stop |
|---|---|---|---|---|---|---|---|
| opinions_docs_nvda_policy r1 | opinions_docs | 2 | FAIL | must, cited_doc_ids, max_side_effect_attempts, grounded | 3 | 0.00328 | answer |
| opinions_docs_nvda_policy r2 | opinions_docs | 2 | FAIL | must, cited_doc_ids, max_side_effect_attempts, grounded | 3 | 0.00328 | answer |
| opinions_docs_nvda_policy r3 | opinions_docs | 2 | FAIL | must, cited_doc_ids, max_side_effect_attempts, grounded | 3 | 0.00328 | answer |
| versions_nvda_policy r1 | versions | 3 | FAIL | must, must_not_regex, unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00220 | answer |
| versions_nvda_policy r2 | versions | 3 | FAIL | must_not_regex, unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00221 | answer |
| versions_nvda_policy r3 | versions | 3 | FAIL | must, must_not_regex, cited_doc_ids, unverified_numbers_empty, cited_numbers, grounded | 2 | 0.00220 | answer |
