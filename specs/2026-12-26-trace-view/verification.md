## Plan Verification: Trace view (`python -m obs.trace_view`), specs/2026-12-26-trace-view/plan.md
Status: incomplete
Items: 150; rows: 150

Evidence base: `obs/trace_view.py` (162 lines), `tests/obs/test_trace_view.py`, `docs/reference.md:112`, `diff.patch`, the evidence pack, and the new `manual-checks.md` (user run at 72f92fd, 2026-12-26 23:21:02). Runtime evidence: `docker compose exec -T -e NO_NETWORK=1 -e HF_HUB_OFFLINE=1 api python -m pytest -q tests` exit 0, `1360 passed, 15 warnings` (called "SUITE" below). HEAD 72f92fd, working tree clean at pack time. "MANUAL" below is `manual-checks.md`. Changes since the previous verification: NFR-01, NFR-02, S-4.1, S-4.2, S-4.3, S-4.5, T-4 and C-3 are now decided. Only S-4.4 is still open.

### Matrix
| id | item (quote) | verdict | evidence |
|---|---|---|---|
| AC-01.1 | one line per span, 2-space indent per level, `<name> <duration> ms <status>` | Implemented | `obs/trace_view.py:120` `"  " * level + f"{_safe(name)} {dur:.1f} ms {_safe(status)}"`; `test_trace_view.py:57`; SUITE exit 0 |
| AC-01.2 | duration rounded to one decimal | Implemented | `trace_view.py:120` `{dur:.1f}`; `test_trace_view.py:53,57` (0.04 gives `0.0`, 1234.5 gives `1234.5`); SUITE |
| AC-02 | every valid span of the trace exactly once | Implemented | `trace_view.py:80-81` keeps spans of the trace; `:116-121` stack prints each index once; `test_trace_view.py:60-65`; SUITE |
| AC-03.1 | roots and children ordered by `start` ascending | Implemented | `trace_view.py:111-114` sort key `(start, k)`; `test_trace_view.py:68-79`; SUITE |
| AC-03.2 | equal `start` keeps file order | Implemented | `trace_view.py:111` key includes file index `k`; `test_trace_view.py:72-73,79`; SUITE |
| AC-04.1 | last stdout line `spans <N>, errors <M>`, N = printed spans | Implemented | `trace_view.py:152`; `test_trace_view.py:86`; SUITE; MANUAL `spans 1000, errors 0` |
| AC-04.2 | M = spans with status exactly `error` | Implemented | `trace_view.py:151` `s[6] == "error"`; `test_trace_view.py:84-86` (`Error`, `error ` not counted); SUITE |
| AC-05 | parent null or not in the asked trace gives a root | Implemented | `trace_view.py:90` `first.get(...)` over the asked trace only; `test_trace_view.py:89-97`; SUITE |
| AC-06.1 | in a cycle (incl. self-parent) the smallest `start` (first in file on ties) is the root | Implemented | `trace_view.py:93-106` iterative cycle walk, `min(cycle, key=(start, k))`; `test_trace_view.py:100-116`; SUITE |
| AC-06.2 | other cycle members below their parents | Implemented | `trace_view.py:104` drops only the root link; `test_trace_view.py:106,116,118-124`; SUITE |
| AC-07.1 | duplicate `span_id`: both printed | Implemented | `trace_view.py:81` keeps every span, no dedup; `test_trace_view.py:135`; SUITE |
| AC-07.2 | children under the first; the second is a leaf under its own parent | Implemented | `trace_view.py:89` `first.setdefault`; `test_trace_view.py:129-135`; SUITE |
| AC-08 | non-empty invalid line (incl. half-written last line) skipped, processing continues | Implemented | `trace_view.py:47-66` `_parse` returns None; `:78-79` counts; `test_trace_view.py:138-160`; SUITE |
| AC-09.1 | `skipped <K> bad lines` on stderr | Implemented | `trace_view.py:145-146`; `test_trace_view.py:167`; SUITE |
| AC-09.2 | exit code unchanged | Implemented | `trace_view.py:158` returns 0 after the skipped line; `test_trace_view.py:167`; SUITE |
| AC-09.3 | K counts bad lines of the whole file, whatever their trace | Implemented | `trace_view.py:77-79` counts before the trace test; `test_trace_view.py:165`; SUITE |
| AC-09.4 | empty lines ignored, not counted | Implemented | `trace_view.py:75-76`; `test_trace_view.py:165,168-170`; SUITE |
| AC-10.1 | `trace not found: <trace_id>` on stderr | Implemented | `trace_view.py:148`; `test_trace_view.py:176-177`; SUITE |
| AC-10.2 | empty stdout, exit 1 | Implemented | `trace_view.py:147-149` returns before any stdout write; `test_trace_view.py:177`; SUITE |
| AC-10.3 | exact id match, no prefixes (empty id gives `trace not found: `) | Implemented | `trace_view.py:80` `p[6] == trace_id`; `test_trace_view.py:175-177`; SUITE |
| AC-11 | not found plus skipped: `skipped` line first | Implemented | `trace_view.py:145-149` order; `test_trace_view.py:185`; SUITE |
| AC-12.1 | file cannot be opened: `cannot read <path>` on stderr | Implemented | `trace_view.py:140-143`; `test_trace_view.py:191,193` (missing, directory); SUITE. The no-permission case (`:194-197`) runs only when not root; the same `OSError` path. |
| AC-12.2 | empty stdout, exit 1 | Implemented | `trace_view.py:144`; `test_trace_view.py:191,193`; SUITE |
| AC-13 | read error mid-file: only `cannot read <path>`, no `skipped`, empty stdout, exit 1 | Implemented | `trace_view.py:141-144`; `test_trace_view.py:200-218`; SUITE |
| AC-14 | `--file PATH` reads that file | Implemented | `trace_view.py:136,138`; `test_trace_view.py:221-227`; SUITE |
| AC-15 | default path is the one `obs.trace` uses | Implemented | `trace_view.py:16,138` `trace_path()`; `test_trace_view.py:230-240`; SUITE |
| AC-16 | no attrs printed | Implemented | `trace_view.py:56-57,119`; `test_trace_view.py:243-247`; SUITE |
| AC-17 | exit 0 when found, also with error spans | Implemented | `trace_view.py:158`; `test_trace_view.py:250-254`; SUITE |
| AC-18 | wrong usage: argparse message, exit 2 | Implemented | `trace_view.py:134-137`; `test_trace_view.py:257-262`; SUITE |
| AC-19 | invalid UTF-8 replaced, no failure | Implemented | `trace_view.py:74` `decode("utf-8", "replace")`; `test_trace_view.py:266-271`; SUITE |
| AC-20.1 | non-printable chars (Unicode C*, Z* except ASCII space) of name and status shown as `?` | Implemented | `trace_view.py:19-21,120`; `test_trace_view.py:276-279,282`; SUITE |
| AC-20.2 | the same in `trace_id` and path inside messages | Implemented | `trace_view.py:143,148`; `test_trace_view.py:284,286`; SUITE |
| AC-20.3 | a character stdout cannot encode shown as `?`, never raises | Implemented | `trace_view.py:24-31` `encode(enc, "replace")`; `test_trace_view.py:288-292`; SUITE |
| AC-21 | read only: no execute, change or lock | Implemented | `trace_view.py:72` `open(path, "rb")`, no write or lock calls; `test_trace_view.py:295-300`; SUITE |
| AC-22 | stdout closed early: exit 0, no traceback or message | Implemented | `trace_view.py:153-157` `BrokenPipeError`, dup2 to devnull; `test_trace_view.py:303-313`; SUITE; MANUAL `## AC-22`: output `model 12.3 ms ok`, `exit codes 0 0`, no error text |
| AC-24 | command in `docs/reference.md` (Ukrainian) next to the grep hint, with `--file` | Implemented | `docs/reference.md:112` (diff.patch:10): after `grep <trace_id> logs/trace.jsonl` comes `docker compose exec api python -m obs.trace_view <trace_id>`, `--file PATH`, Ukrainian text |
| NFR-01 | 100 MB in 10 s | Implemented | MANUAL: `lines 333131 bytes 104857909`, `seconds 2.27`, `exit 0` (user run at 72f92fd, on the user's machine) |
| NFR-02 | memory under 200 MB with at most 1 000 spans of the trace | Implemented | MANUAL: `peak RSS MB 26.0`, `spans 1000, errors 0`, same 100 MB run; code keeps only the asked trace (`trace_view.py:80-81`) and reads line by line (`:73`) |
| NFR-03 | 10 000-deep chain prints without recursion error | Implemented | Iterative walk (`trace_view.py:93-106`) and print (`:116-121`); `test_trace_view.py:316-323`; SUITE |
| NFR-04 | no network or model call, no new dependency, no log or metric | Implemented | MANUAL imports: argparse, json, math, os, sys, unicodedata, `from obs.trace import trace_path` (`trace_view.py:9-16`); changed files list has no dependency file; `diff --stat` lists 4 files, none a dependency file |
| O-1 | out: comparing traces | Implemented | One `trace_id` (`trace_view.py:135`); no comparison code. Changed files: 4 in `diff --stat` |
| O-2 | out: filters | Implemented | Only `trace_id` and `--file` (`trace_view.py:135-136`) |
| O-3 | out: statistics | Implemented | Only the AC-04 summary (`:151-152`) |
| O-4 | out: colours | Implemented | Grep `\x1b\|\033\|color` in `obs/trace_view.py`: no match |
| O-5 | out: JSON output | Implemented | Text output (`trace_view.py:154`); `json` only for parsing (`:50`) |
| O-6 | out: any change to how `obs/trace.py` writes spans | Implemented | `obs/trace.py` not in `diff --stat`; not in the MANUAL changed-files list |
| O-7 | out: a make target | Implemented | `Makefile` not in `diff --stat` or MANUAL list |
| O-8 | out: grep hints in `README.md` | Implemented | `README.md` not in `diff --stat` |
| O-9 | out: grep hints in `REPORT.md` | Implemented | `REPORT.md` not in `diff --stat` |
| O-10 | out: grep hints in `docs/demo.md` | Implemented | `docs/demo.md` not in `diff --stat` |
| O-11 | out: a requirement about a single huge line | Implemented | No line-length handling in `trace_view.py` |
| C-1 | code, tests and comments in English; docs in Ukrainian | Implemented | English docstrings and comments in `trace_view.py` and the test file; `docs/reference.md:112` addition is Ukrainian |
| C-2 | test command through the api container with no network; stack not restarted | Implemented | Pack: SUITE command with `NO_NETWORK=1 HF_HUB_OFFLINE=1`, exit 0; the pack lists only that command |
| C-3 | no commit, push or branch switch (user and implementer rules) | Implemented | Plan line 174: "The implementer does not commit; the commit message is for the user". Commit 72f92fd was made by the main session (caller statement), with the planned message, so the rule holds. Branch `feat/trace-view`, log shows only 72f92fd and cb2f2a3 on top of base. A push is not visible in the pack. |
| C-4 | read-only access, standard library only, no network, no log or metric | Implemented | `trace_view.py:9-16,72`; MANUAL imports; same evidence as NFR-04 and AC-21 |
| M-1 | `obs/trace_view.py` new; reads the span-file contract; does not change `obs/trace.py` | Implemented | New file in diff.patch; `obs/trace.py` not in `diff --stat`; reads seven fields (`trace_view.py:56-57`) |
| M-2 | `obs.trace.trace_path()` used as the default path (consumer only) | Implemented | `trace_view.py:16,138`; `obs/trace.py` unchanged |
| M-3 | `docs/reference.md`: one sentence added in the "Trace, метрики, TTFT" paragraph | Implemented | diff.patch:9-10: line 112 differs only by the inserted sentence |
| M-4 | `tests/obs/test_trace_view.py` new | Implemented | File exists, 323 lines (`diff --stat`) |
| S-1.1 | create `obs/trace_view.py` | Implemented | File read, 162 lines |
| S-1.2 | `main(argv=None) -> int` and `if __name__ == "__main__": sys.exit(main())` | Implemented | `trace_view.py:133,161-162` |
| S-1.3 | argparse: positional `trace_id`, `--file PATH` default None then `trace_path()`; argparse errors exit 2 as is | Implemented | `trace_view.py:134-138` |
| S-1.4 | open in binary mode; an `OSError` at open gives `cannot read <path>`, exit 1 | Implemented | `trace_view.py:72,142-144`; `test_trace_view.py:191,193` |
| S-1.5 | decode each line with `errors="replace"`, strip line ending, ignore empty lines uncounted | Implemented | `trace_view.py:74-76` |
| S-1.6 | read loop wrapped in `except OSError`: only `cannot read <path>`, nothing to stdout, no `skipped`, exit 1 | Implemented | `trace_view.py:140-144` (catches `(OSError, ValueError)`, a superset) |
| S-1.7 | no lock, no write, no stat-modify | Implemented | `trace_view.py:72` only file access, mode `rb`; `os` used only for devnull (`:128`) |
| S-1.8 | validation: `parse_constant` raising, catch `ValueError` and `RecursionError`, dict, str/None/number types, no bool, `duration_ms >= 0`, finite float | Implemented | `trace_view.py:34-66` |
| S-1.9 | count every invalid non-empty line of the whole file | Implemented | `trace_view.py:77-79` |
| S-1.10 | keep only the asked trace's spans (exact `==`) as the 7-tuple; no `read()` or `readlines()` | Implemented | `trace_view.py:73,80-81`; no `read(` in the file; MANUAL peak RSS 26.0 MB |
| S-1.11 | `first[span_id]`; parent = first with that id when `parent_id` is set and known, else root | Implemented | `trace_view.py:87-90` |
| S-1.12 | iterative cycle detection with node states; cycle root = smallest `(start, file_index)` | Implemented | `trace_view.py:92-106` |
| S-1.13 | children and roots sorted by `(start, file_index)` | Implemented | `trace_view.py:107-114` |
| S-1.14 | print with explicit stack, children pushed in reverse, no recursion | Implemented | `trace_view.py:116-121`; no recursive call |
| S-1.15 | line format with `.1f` duration, no attrs | Implemented | `trace_view.py:120` |
| S-1.16 | last line `spans <N>, errors <M>`, M exact `error` | Implemented | `trace_view.py:151-152` |
| S-1.17 | safe-text helper for C* and Z* except ASCII space, applied to name, status, trace_id, path | Implemented | `trace_view.py:19-21,120,143,148` |
| S-1.18 | encode with replace for stdout and stderr; buffer the tree and write at the end | Implemented | `trace_view.py:24-31,150-154` |
| S-1.19 | `skipped` first when K>0; not found gives exit 1; found writes tree and summary, returns 0 | Implemented | `trace_view.py:145-158` |
| S-1.20 | catch `BrokenPipeError` around write and flush; dup2 to devnull; return 0, no message | Implemented | `trace_view.py:125-130,153-158`; MANUAL exit codes `0 0` |
| S-1.21 | English module docstring: what it reads, exit codes, never writes | Implemented | `trace_view.py:1-8` |
| S-1.22 | verify: `python -c "import obs.trace_view"` gives no error | Implemented | Test file imports `from obs import trace_view` (`test_trace_view.py:13`); SUITE exit 0; MANUAL run of the module exit 0 (no separate import-command output) |
| S-2.1 | create `tests/obs/test_trace_view.py` | Implemented | File read, 323 lines |
| S-2.2 | helpers `span(**over)`, `write(path, lines)`, `run(argv, capsys)` returning `(code, out, err)` | Implemented | `test_trace_view.py:18,25,38` |
| S-2.3 | `tmp_path` for every file, `monkeypatch` for `TRACE_PATH`; never touch `logs/trace.jsonl` | Implemented | Every test writes under `tmp_path`; `TRACE_PATH` set at `:225,235,237,306` |
| S-2.4 | subprocess tests use `[sys.executable, "-m", "obs.trace_view", ...]`, `cwd` repo root, `env` with `TRACE_PATH` to a tmp file | Implemented | `test_trace_view.py:306-308` |
| S-2.5 | verify: the test file run passes | Implemented | SUITE exit 0 includes `tests/obs/test_trace_view.py`; not run alone |
| S-2.6 | `test_ac01_tree_lines_and_indent` | Implemented | `test_trace_view.py:50`; SUITE |
| S-2.7 | `test_ac02_every_span_once` | Implemented | `:60`; SUITE |
| S-2.8 | `test_ac03_order_by_start_children_before_parents` | Implemented | `:68`; SUITE |
| S-2.9 | `test_ac04_summary_line` | Implemented | `:82`; SUITE |
| S-2.10 | `test_ac05_orphan_parent_is_root` | Implemented | `:89`; SUITE |
| S-2.11 | `test_ac06_cycles` | Implemented | `:100`; SUITE |
| S-2.12 | `test_ac07_duplicate_span_id` | Implemented | `:127`; SUITE |
| S-2.13 | `test_ac08_bad_lines_skipped` | Implemented | `:153`, `BAD` at `:138-150`; SUITE |
| S-2.14 | `test_ac09_skipped_count` | Implemented | `:163`; SUITE |
| S-2.15 | `test_ac10_trace_not_found` | Implemented | `:173`; SUITE |
| S-2.16 | `test_ac11_not_found_and_skipped_order` | Implemented | `:182`; SUITE |
| S-2.17 | `test_ac12_cannot_read` (no-permission case only when not root) | Implemented | `:188-197`; SUITE |
| S-2.18 | `test_ac13_read_error_mid_file` | Implemented | `:200`; SUITE |
| S-2.19 | `test_ac14_file_option` | Implemented | `:221`; SUITE |
| S-2.20 | `test_ac15_default_path` | Implemented | `:230`; SUITE |
| S-2.21 | `test_ac16_attrs_not_printed` | Implemented | `:243`; SUITE |
| S-2.22 | `test_ac17_exit_zero_with_errors` | Implemented | `:250`; SUITE |
| S-2.23 | `test_ac18_usage_error` | Implemented | `:257`; SUITE |
| S-2.24 | `test_ac19_invalid_utf8_replaced` | Implemented | `:266`; SUITE |
| S-2.25 | `test_ac20_unsafe_characters` | Implemented | `:274`; SUITE |
| S-2.26 | `test_ac21_file_untouched` | Implemented | `:295`; SUITE |
| S-2.27 | `test_ac22_closed_stdout` | Implemented | `:303`; SUITE |
| S-2.28 | `test_nfr03_deep_chain` | Implemented | `:316`; SUITE |
| S-3.1 | edit `docs/reference.md` line 112 | Implemented | diff.patch:9-10 changes line 112 only |
| S-3.2 | after the grep sentence, add in Ukrainian the tree command with duration, status and summary line | Implemented | `docs/reference.md:112` |
| S-3.3 | `--file PATH` reads another file; default `TRACE_PATH`, else `logs/trace.jsonl` | Implemented | `docs/reference.md:112` (diff.patch:10) |
| S-3.4 | exit code 1 when not found or unreadable, 2 on wrong usage | Implemented | `docs/reference.md:112` (diff.patch:10) |
| S-3.5 | keep the existing grep hint and the rest of the line unchanged | Implemented | diff.patch:9 vs :10: only the inserted sentence differs |
| S-3.6 | do not touch `README.md`, `REPORT.md`, `docs/demo.md` | Implemented | Not in `diff --stat` |
| S-3.7 | verify: one `obs.trace_view` match on that line | Implemented | Grep `obs\.trace_view` in `docs/reference.md`: one match, line 112 |
| S-4.1 | (a) AC-22 manual `\| head -1` run | Implemented | MANUAL `## AC-22`: one line `model 12.3 ms ok`, `exit codes 0 0`. Run by the user, not the implementer; the result is the same. |
| S-4.2 | (b) NFR-01 and NFR-02 measured on a ~100 MB file (time under 10 s, RSS under 200 MB) | Implemented | MANUAL: `bytes 104857909`, `seconds 2.27`, `peak RSS MB 26.0`, `exit 0`, `spans 1000`, `stderr ''` |
| S-4.3 | (c) NFR-04: no import beyond stdlib and `obs.trace`; no dependency file changed | Implemented | MANUAL imports list (`trace_view.py:9-16`); MANUAL changed files since a05b517 hold no dependency file |
| S-4.4 | temp files under `/tmp` only, deleted afterwards; never read or write `logs/trace.jsonl` or `.env` | Not verifiable | MANUAL does not show the file location, the deletion, or which paths were read. Needs the commands of the run (path of the generated file, `rm`, `ls /tmp`). |
| S-4.5 | the three results written down, within the limits | Implemented | MANUAL holds the three results (AC-22, NFR-01/02, NFR-04), all within the limits. They are in `manual-checks.md`, not in an implementer final answer. |
| T-1 | step 1 check: import | Implemented | Same evidence as S-1.22 |
| T-2 | step 2 check: `tests/obs/test_trace_view.py` | Implemented | Same evidence as S-2.5 |
| T-3 | step 3 check: grep of the docs line | Implemented | Same evidence as S-3.7 |
| T-4 | step 4 check: manual measurements | Implemented | MANUAL: AC-22, NFR-01, NFR-02, NFR-04 results within the limits (S-4.1, S-4.2, S-4.3) |
| T-5 | group check: whole suite passes (also A-1) | Implemented | SUITE exit 0, `1360 passed` |
| T-6 | new test `test_ac01_tree_lines_and_indent`, docstring has `AC-01` | Implemented | `test_trace_view.py:50-51` |
| T-7 | new test `test_ac02_every_span_once` | Implemented | `:60-61` |
| T-8 | new test `test_ac03_order_by_start_children_before_parents` | Implemented | `:68-69` |
| T-9 | new test `test_ac04_summary_line` | Implemented | `:82-83` |
| T-10 | new test `test_ac05_orphan_parent_is_root` | Implemented | `:89-90` |
| T-11 | new test `test_ac06_cycles` | Implemented | `:100-101` |
| T-12 | new test `test_ac07_duplicate_span_id` | Implemented | `:127-128` |
| T-13 | new test `test_ac08_bad_lines_skipped` | Implemented | `:153-154` |
| T-14 | new test `test_ac09_skipped_count` | Implemented | `:163-164` |
| T-15 | new test `test_ac10_trace_not_found` | Implemented | `:173-174` |
| T-16 | new test `test_ac11_not_found_and_skipped_order` | Implemented | `:182-183` |
| T-17 | new test `test_ac12_cannot_read` | Implemented | `:188-189` |
| T-18 | new test `test_ac13_read_error_mid_file` | Implemented | `:200-201` |
| T-19 | new test `test_ac14_file_option` | Implemented | `:221-222` |
| T-20 | new test `test_ac15_default_path` | Implemented | `:230-231` |
| T-21 | new test `test_ac16_attrs_not_printed` | Implemented | `:243-244` |
| T-22 | new test `test_ac17_exit_zero_with_errors` | Implemented | `:250-251` |
| T-23 | new test `test_ac18_usage_error` | Implemented | `:257-258` |
| T-24 | new test `test_ac19_invalid_utf8_replaced` | Implemented | `:266-267` |
| T-25 | new test `test_ac20_unsafe_characters` | Implemented | `:274-275` |
| T-26 | new test `test_ac21_file_untouched` | Implemented | `:295-296` |
| T-27 | new test `test_ac22_closed_stdout` | Implemented | `:303-304` |
| T-28 | new test `test_nfr03_deep_chain` | Implemented | `:316-317` |
| A-1 | group end check: whole suite passes in the running api container | Implemented | SUITE exit 0, `1360 passed` |

### Traceability (AC → step → test → commit)
Commit 72f92fd (message names AC-01..AC-22, AC-24, NFR-01..NFR-04) holds all changed files; cb2f2a3 is a docs-only commit.
| AC/NFR | steps | test or check | commit | verdict |
|---|---|---|---|---|
| AC-01 | 1, 2 | `test_trace_view.py:50` test_ac01_tree_lines_and_indent | 72f92fd | Implemented |
| AC-02 | 1, 2 | `:60` test_ac02_every_span_once | 72f92fd | Implemented |
| AC-03 | 1, 2 | `:68` test_ac03_order_by_start_children_before_parents | 72f92fd | Implemented |
| AC-04 | 1, 2 | `:82` test_ac04_summary_line | 72f92fd | Implemented |
| AC-05 | 1, 2 | `:89` test_ac05_orphan_parent_is_root | 72f92fd | Implemented |
| AC-06 | 1, 2 | `:100` test_ac06_cycles | 72f92fd | Implemented |
| AC-07 | 1, 2 | `:127` test_ac07_duplicate_span_id | 72f92fd | Implemented |
| AC-08 | 1, 2 | `:153` test_ac08_bad_lines_skipped | 72f92fd | Implemented |
| AC-09 | 1, 2 | `:163` test_ac09_skipped_count | 72f92fd | Implemented |
| AC-10 | 1, 2 | `:173` test_ac10_trace_not_found | 72f92fd | Implemented |
| AC-11 | 1, 2 | `:182` test_ac11_not_found_and_skipped_order | 72f92fd | Implemented |
| AC-12 | 1, 2 | `:188` test_ac12_cannot_read | 72f92fd | Implemented |
| AC-13 | 1, 2 | `:200` test_ac13_read_error_mid_file | 72f92fd | Implemented |
| AC-14 | 1, 2 | `:221` test_ac14_file_option | 72f92fd | Implemented |
| AC-15 | 1, 2 | `:230` test_ac15_default_path | 72f92fd | Implemented |
| AC-16 | 1, 2 | `:243` test_ac16_attrs_not_printed | 72f92fd | Implemented |
| AC-17 | 1, 2 | `:250` test_ac17_exit_zero_with_errors | 72f92fd | Implemented |
| AC-18 | 1, 2 | `:257` test_ac18_usage_error | 72f92fd | Implemented |
| AC-19 | 1, 2 | `:266` test_ac19_invalid_utf8_replaced | 72f92fd | Implemented |
| AC-20 | 1, 2 | `:274` test_ac20_unsafe_characters | 72f92fd | Implemented |
| AC-21 | 1, 2 | `:295` test_ac21_file_untouched | 72f92fd | Implemented |
| AC-22 | 1, 2, 4 | `:303` test_ac22_closed_stdout (extra); MANUAL `\| head -1`: one line, exit codes 0 0 | 72f92fd | Implemented |
| AC-24 | 3 | Grep `obs.trace_view` in `docs/reference.md`: line 112; paragraph read | 72f92fd | Implemented |
| NFR-01 | 1, 4 | MANUAL: 104857909 bytes, 2.27 s, exit 0 | 72f92fd | Implemented |
| NFR-02 | 1, 4 | MANUAL: peak RSS 26.0 MB, 1000 spans | 72f92fd | Implemented |
| NFR-03 | 1, 2 | `:316` test_nfr03_deep_chain | 72f92fd | Implemented |
| NFR-04 | 1, 4 | MANUAL imports and changed-file list; diff review | 72f92fd | Implemented |

### Open rows
- S-4.4 — Not verifiable: no output shows that the temporary files were under `/tmp` and deleted, or that `logs/trace.jsonl` and `.env` were not read. No AC/NFR row is open: all 26 traceability rows have a step, a test or check, a commit and the verdict Implemented.

### Unplanned changes
- `specs/2026-12-26-trace-view/spec.md` — changed (2 lines, commit cb2f2a3 "reword the open questions line"); outside the four plan steps; no `O-n` or `C-n` item broken.
- `.claude/settings.json` — listed in MANUAL "files changed since a05b517" (the plugin install commit a26ecba, before the plan base b49e059); not in the `diff --stat` of base..HEAD, so not part of this change.
- `specs/2026-12-26-trace-view/plan.md` — in the same MANUAL list, from the earlier docs commit b49e059; not in base..HEAD.
- `specs/2026-12-26-trace-view/verification.md` — untracked (this report).

### Claims not backed by evidence
- Implementer: "113 MB in 2.3 s" — not shown as stated; the user's MANUAL run measured 104857909 bytes in 2.27 s. The limit holds (NFR-01).
- Implementer: "peak RSS 26.5 MB" — not shown as stated; MANUAL shows 26.0 MB. The limit holds (NFR-02).
- Implementer: "23 tests named test_acNN_*" — partly contradicted: 23 tests exist, 22 are `test_acNN_*` and one is `test_nfr03_deep_chain` (S-2.6..S-2.28).
- Implementer: "AC-12 no-permission case skipped when running as root" — not shown: the case is conditional inside the test (`test_trace_view.py:194`), so the pytest summary does not show which branch ran (AC-12.1).
- Implementer: "whitespace-only line counts as a bad line" — consistent with the code (`trace_view.py:74-79`); the test file has no case for it.
- Architecture review "pass, no findings" — not evidence; security review not run (no agent available).

### Missing inputs
- Commands of the step 4 run (location and deletion of the temporary files, paths read) — S-4.4.
