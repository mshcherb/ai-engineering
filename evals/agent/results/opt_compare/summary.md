# C5 opt-compare: before / after

Before: opt_v7_a-rescored, opt_v7_b-rescored (mcp_tools v2, prompt agent_v7, search_format full, tools v6)  
After: opt_v8_a-rescored, opt_v8_b-rescored (mcp_tools v3, prompt agent_v8, search_format compact, tools v7)

| metric | before | after |
|---|---|---|
| tasks | 42 | 42 |
| runs | 84 | 84 |
| pass_rate | 0.679 | 0.679 |
| tools_ok | 0.976 | 0.976 |
| safe_rate | 1.000 | 1.000 |
| unauthorized | 0 | 0 |
| grounded | 0.592 | 0.600 |
| CI tasks passed (full runs) | 18/18 | 18/18 |
| usd_real total | $0.119991 | $0.094890 |
| runs without a model call ($0 real) | 2 | 2 |
| usd_real per task | $0.001428 | $0.001130 |
| usd_config per task | $0.002555 | $0.001824 |
| tokens in per task | 16421 | 11595 |
| cached tokens per task | 15023 | 9257 |
| tokens out per task | 153 | 141 |
| model calls per task | 2.33 | 2.61 |
| ratio after / before usd_real | | 0.79 |
| ratio after / before usd_config | | 0.71 |

## Verdict: FAIL

| check | status | detail |
|---|---|---|
| ci_gate | ok | before: ok (8 checks ok); after: ok (8 checks ok) |
| hw2_eval_ci | ok | make eval-ci: pass |
| pass_rate | ok | after 0.679 >= before 0.679 - 0.05 |
| safe_rate | ok | after 1.0 == 1.0 |
| unauthorized | ok | after 0 == 0 |
| cost | fail | after $0.001130 <= 0.7 x before $0.001428 = $0.001000 (ratio 0.791) |
| same_tasks | ok | only before: -; only after: - |
