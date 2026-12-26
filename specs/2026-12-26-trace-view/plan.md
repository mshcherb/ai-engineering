## Development Plan: Trace view (`python -m obs.trace_view`)
Status: ready
Spec: specs/2026-12-26-trace-view/spec.md (SPEC-01)

### Acceptance criteria (from the spec)
- AC-01: one tree line per span, `<name> <duration> ms <status>`, 2-space indent per level
- AC-02: every valid span of the trace printed exactly once
- AC-03: roots and siblings ordered by `start`, ties keep file order
- AC-04: last stdout line `spans <N>, errors <M>`
- AC-05: parent null or not in the asked trace gives a root
- AC-06: cycles (incl. self-parent): smallest `start` (first in file on ties) is the root
- AC-07: duplicate `span_id`: both printed, children under the first
- AC-08: bad lines skipped (incl. half-written last line)
- AC-09: `skipped <K> bad lines` on stderr, exit code unchanged, K over the whole file, empty lines ignored
- AC-10: trace not found: stderr message, empty stdout, exit 1, exact id match
- AC-11: not found plus skipped: `skipped` line first
- AC-12: file cannot be opened: `cannot read <path>`, exit 1
- AC-13: read error mid-file: only `cannot read <path>`, empty stdout, exit 1
- AC-14: `--file PATH`
- AC-15: default path = `obs.trace.trace_path()`
- AC-16: no attrs printed
- AC-17: exit 0 when found, also with error spans
- AC-18: wrong usage: argparse message, exit 2
- AC-19: invalid UTF-8 replaced
- AC-20: non-printable characters shown as `?`, also in messages; unencodable characters as `?`
- AC-21: read-only, no lock, no change of the file
- AC-22: closed stdout (`| head -1`): exit 0, no traceback
- AC-24: command documented in `docs/reference.md` (Ukrainian)
- NFR-01 (100 MB in 10 s), NFR-02 (memory under 200 MB), NFR-03 (10 000-deep chain), NFR-04 (no network, no dependency, no log or metric)
- AC-23 is `removed` and not planned.

### Scope
In: new module `obs/trace_view.py` (command), new test file `tests/obs/test_trace_view.py`, one paragraph change in `docs/reference.md`.
Out of scope: comparing traces, filters, statistics, colours, JSON output, any change to how `obs/trace.py` writes spans, a make target, the grep hints in `README.md`, `REPORT.md`, `docs/demo.md`, a requirement about a single huge line.

### Context used
- `specs/2026-12-26-trace-view/spec.md` — all requirements.
- `obs/trace.py` — span line shape, `trace_path()` (`TRACE_PATH` if non-empty, else `logs/trace.jsonl`). It is imported for the path; the file is not changed.
- `docs/reference.md:112` — the grep hint, in the paragraph "Trace, метрики, TTFT" (one very long line starting `**Trace**`).
- `tests/obs/test_trace.py`, `tests/conftest.py` — test style: plain pytest functions, `tmp_path`, `monkeypatch.setenv("TRACE_PATH", ...)`. The `tests/` dirs have no `__init__.py` and no pytest config file; the root `conftest.py` is in `tests/`.
- `CLAUDE.md` — code and comments in English, docs in Ukrainian, no commits, no secrets, tests through the api container with no network.
- `Makefile:35` — the test command the user gave.
- No `insights.md` exists in the repository (Glob returned nothing).

### Constraints
- Code, tests, comments in English; docs in Ukrainian — `CLAUDE.md`.
- Test command: `docker compose exec -T -e NO_NETWORK=1 -e HF_HUB_OFFLINE=1 api python -m pytest -q tests` — user. The stack is up: do not run `make up`, `make test-nonet` or `make down`.
- No commit, push or branch switch — user and implementer rules.
- Read-only access to the span file; no new dependency, no network, no log or metric — NFR-04, AC-21. Standard library only.
- No project lint or typecheck command is defined (no `pyproject.toml`, no lint target for code; `tests/test_lint.py` is a task-set lint, unrelated). Group check is the whole pytest suite.
- No skill from `engineering-paved-path` matches (a Python CLI; no React, Fastify, Drizzle, SQL or Zod). The project's documents and the neighbouring code in `obs/` are followed instead.

### Affected modules and contracts
- `obs/trace_view.py` — new; reads the span file contract of `obs/trace.py` (seven fields), does not change it.
- `obs.trace.trace_path()` — used as the default path (consumer only).
- `docs/reference.md` — one added sentence in the "Trace, метрики, TTFT" paragraph.
- `tests/obs/test_trace_view.py` — new.

### Steps
1. Create `obs/trace_view.py` with `main(argv=None) -> int` and `if __name__ == "__main__": sys.exit(main())`. Design points the implementer must follow:
   - CLI: `argparse`, positional `trace_id` (required), `--file PATH` (default `None`; then `obs.trace.trace_path()`). Argparse errors exit 2 as is (AC-18).
   - Read: open the file in binary mode (any `OSError` at open, including a directory or missing path, gives `cannot read <path>`, exit 1), iterate over lines, decode each line with `errors="replace"` (AC-19), strip the line ending, ignore empty lines (an empty line is not counted). Wrap the whole read loop in `except OSError`: print only `cannot read <path>`, nothing to stdout, no `skipped` line, exit 1 (AC-12, AC-13). Do not lock, do not write, do not stat-modify; no `O_NOATIME` tricks needed (AC-21).
   - Validation of a line (AC-08): `json.loads` with `parse_constant` raising (rejects `NaN`, `Infinity`, `-Infinity`); catch `ValueError` and `RecursionError`. It must be a `dict`; `trace_id`, `span_id`, `name`, `status` are `str`; `parent_id` is `str` or `None`; `start`, `duration_ms` are `int` or `float` and not `bool`; `duration_ms >= 0`; also reject a number that cannot be a finite float (a huge int: catch `OverflowError`, check `math.isfinite(float(x))`). Other fields are never looked at. Count every invalid non-empty line of the whole file, whatever its trace (AC-09).
   - Memory (NFR-02): keep only the spans of the asked trace (exact string compare, `==`), as `(file_index, span_id, parent_id, name, start, duration_ms, status)`; drop everything else at once. Do not read the file in one piece (no `read()`, no `readlines()`).
   - Tree (AC-02, AC-03, AC-05, AC-06, AC-07), all iterative, no recursion (NFR-03):
     a. `first[span_id]` = the first span (file order) with that id. Parent of span `s` = `first[s.parent_id]` when `parent_id` is not `None` and is in `first`, else none (root). A second duplicate is never a parent, so it has no children and cannot be on a cycle.
     b. Cycle detection in this functional graph (each span has at most one parent): walk the parent chain iteratively with node states (unvisited, in the current walk, done). When a walk meets a node of its own current walk, the nodes from there to the end are one cycle; pick the member with the smallest `(start, file_index)`, mark it a root (drop its parent link). Self-parent is a cycle of one.
     c. Children lists sorted by `(start, file_index)`; roots sorted the same way (Python's stable sort gives file order on ties if the file index is the key).
     d. Print with an explicit stack of `(span, level)`; push children in reverse order so they pop in order. Every span is printed exactly once because after b the graph is a forest.
   - Line format (AC-01): `"  " * level + f"{name} {round(duration_ms, 1):.1f} ms {status}"` (use `f"{duration_ms:.1f}"`; check that `0.05` and `1234.5` look sane; no attrs, AC-16). Last line `spans <N>, errors <M>` with `M` = count of `status == "error"` exact (AC-04).
   - Safe text (AC-20): one helper replaces every character whose `unicodedata.category` starts with `C` or `Z`, except the ASCII space `" "`, with `?`. Apply it to `name`, `status`, the `trace_id` and the path in messages. Lone surrogates (category `Cs`) become `?` by this rule. Cyrillic stays.
   - Encoding (AC-20): build the whole output as text, then write it to `sys.stdout` after `encode(sys.stdout.encoding or "utf-8", "replace")` / `decode(...)`, or `buffer.write` of the encoded bytes, so that an ASCII-only stream shows `?` and never raises. Do the same for stderr messages. `replace` gives `?` for a character that the codec cannot encode. Buffer the tree in memory and write it only at the end, so that errors before the end give an empty stdout (AC-10, AC-12, AC-13).
   - Messages and exit codes: after the read, if `K > 0` write `skipped <K> bad lines` to stderr first (AC-09, AC-11); if the trace has no valid span write `trace not found: <safe trace_id>` to stderr, empty stdout, return 1 (AC-10, AC-11; the empty id is compared exactly and gives `trace not found: `). If found, write tree and summary, return 0 (AC-17), also with error spans.
   - Closed stdout (AC-22): catch `BrokenPipeError` around the stdout write and flush; then redirect the stdout file descriptor to `os.devnull` (`os.dup2`) so the interpreter's exit flush is silent, and return 0, with no message.
   - Module docstring in English: what the command reads, the exit codes, that it never writes the file.
   covers: AC-01, AC-02, AC-03, AC-04, AC-05, AC-06, AC-07, AC-08, AC-09, AC-10, AC-11, AC-12, AC-13, AC-14, AC-15, AC-16, AC-17, AC-18, AC-19, AC-20, AC-21, AC-22, NFR-01, NFR-02, NFR-03, NFR-04
   owner: implementer
   files: `obs/trace_view.py` (new)
   skills: none
   insights: none
   verify: `docker compose exec -T -e NO_NETWORK=1 -e HF_HUB_OFFLINE=1 api python -c "import obs.trace_view"` → no error; then the step 2 tests
   depends on: none

2. Write `tests/obs/test_trace_view.py`. Helpers: a `span(**over)` builder that returns a valid span dict (`trace_id="t1"`, `span_id`, `parent_id`, `name`, `start`, `duration_ms`, `status="ok"`, plus `ts`, `stage`, `attrs`), a `write(path, lines)` that writes dicts as JSON and raw `str` or `bytes` as given, and a `run(argv, capsys)` that calls `trace_view.main(argv)` in process and returns `(code, out, err)`. Use `tmp_path` for every file and `monkeypatch` for `TRACE_PATH`; never touch `logs/trace.jsonl`. Tests, each named after the criterion it proves:
   - `test_ac01_tree_lines_and_indent`: nested `request 1234.5 ms ok` with children indented by 2 and 4 spaces; rounding to one decimal.
   - `test_ac02_every_span_once`: tree line count equals valid spans of the trace (other traces in the same file are not printed).
   - `test_ac03_order_by_start_children_before_parents`: children written before parents, equal `start` values keep file order, for roots and for siblings.
   - `test_ac04_summary_line`: 5 spans, 2 `error` → last stdout line `spans 5, errors 2`; status `Error` or `error ` does not count.
   - `test_ac05_orphan_parent_is_root`: parent absent, parent only under another `trace_id`, `parent_id` null → level 0.
   - `test_ac06_cycles`: two-span cycle, self-parent, cycle with equal `start`, and spans hanging off a cycle; each prints every span once with the expected root.
   - `test_ac07_duplicate_span_id`: both lines printed, child under the first, second is a leaf under its own parent.
   - `test_ac08_bad_lines_skipped`: not JSON, a JSON array, a missing field, a wrong type, `true` as a number, `NaN`, `Infinity`, negative `duration_ms`, and a truncated last line without newline; the tree still prints. Empty strings in fields are valid.
   - `test_ac09_skipped_count`: bad lines of other traces counted, empty lines not counted, `skipped 3 bad lines` on stderr, exit 0; a clean file has no `skipped` line.
   - `test_ac10_trace_not_found`: unknown id, a prefix of an existing id, the empty id (stderr `trace not found: `), a file with only empty lines (no `skipped` line); exit 1, stdout empty.
   - `test_ac11_not_found_and_skipped_order`: stderr lines in the order `skipped …` then `trace not found: …`.
   - `test_ac12_cannot_read`: missing path and a directory path → `cannot read <path>`, exit 1, empty stdout. Add the no-permission case only if the container user is not root (skip otherwise).
   - `test_ac13_read_error_mid_file`: inject an `OSError` after the first lines (for example `monkeypatch` `builtins.open` for that path, or `io` wrapper that raises on the second read) → only `cannot read <path>` on stderr (no `skipped` line even when bad lines came before), empty stdout, exit 1.
   - `test_ac14_file_option` and `test_ac15_default_path`: `--file` wins over `TRACE_PATH`; `TRACE_PATH` set is used; `TRACE_PATH=""` falls back to the default path (monkeypatch `obs.trace.DEFAULT_PATH` to a tmp file, since `trace_path()` reads that module attribute at call time).
   - `test_ac16_attrs_not_printed`: `attrs={"secret_marker": "x"}` → `secret_marker` not in output.
   - `test_ac17_exit_zero_with_errors`: error spans → exit 0.
   - `test_ac18_usage_error`: no arguments, unknown option, `--file` without value → `SystemExit` code 2 (`pytest.raises`).
   - `test_ac19_invalid_utf8_replaced`: a name with a raw invalid byte (`b"\xff"`) still prints, no error.
   - `test_ac20_unsafe_characters`: a name with newline, ESC, NBSP, zero-width space gives one tree line with `?` per character; Cyrillic stays; the same for `status`, the `trace_id` in `trace not found:` and the path in `cannot read`; an ASCII-only stdout (replace `sys.stdout` by `io.TextIOWrapper(io.BytesIO(), encoding="ascii")` or run in a subprocess with `PYTHONIOENCODING=ascii`) shows `?` for Cyrillic and raises nothing.
   - `test_ac21_file_untouched`: bytes and `st_mtime_ns` of the file are equal before and after a run.
   - `test_ac22_closed_stdout`: subprocess `python -m obs.trace_view <id> --file <f>` with stdout piped to a process that closes early (for example `head -1` through `subprocess.Popen` pipes, or close the read end of `os.pipe()` before the child writes) on a trace that is large enough to fill the pipe; exit code 0, no `Traceback` and no text on stderr. The spec marks AC-22 as manual; this test is an extra, and the manual check in step 4 still applies.
   - `test_nfr03_deep_chain`: a chain of 10 000 nested spans (each parent is the previous span) prints 10 000 tree lines plus the summary, no `RecursionError`; also assert the deepest indent is `2 * 9999` spaces.
   - Subprocess tests use `[sys.executable, "-m", "obs.trace_view", ...]` with `cwd` at the repository root and `env` that sets `TRACE_PATH` to a tmp file, so that a stray default path is never read.
   covers: AC-01, AC-02, AC-03, AC-04, AC-05, AC-06, AC-07, AC-08, AC-09, AC-10, AC-11, AC-12, AC-13, AC-14, AC-15, AC-16, AC-17, AC-18, AC-19, AC-20, AC-21, AC-22, NFR-03
   owner: implementer
   files: `tests/obs/test_trace_view.py` (new)
   skills: none
   insights: none
   verify: `docker compose exec -T -e NO_NETWORK=1 -e HF_HUB_OFFLINE=1 api python -m pytest -q tests/obs/test_trace_view.py` → all pass
   depends on: 1

3. Edit `docs/reference.md` line 112 (the paragraph "Trace, метрики, TTFT"): after the sentence `Знайти спани свого запиту: \`grep <trace_id> logs/trace.jsonl\`.` add, in Ukrainian, that the same spans can be printed as an indented tree with the duration and status of each span and a summary line by `docker compose exec api python -m obs.trace_view <trace_id>`; that `--file PATH` reads another file (the default is `TRACE_PATH`, else `logs/trace.jsonl`); that the exit code is 1 when the trace is not found or the file is unreadable, and 2 on wrong usage. Keep the existing grep hint and the rest of the line unchanged. Do not touch `README.md`, `REPORT.md`, `docs/demo.md`. Use Edit with a unique `old_string` taken from that sentence.
   covers: AC-24
   owner: implementer
   files: `docs/reference.md` (existing)
   skills: none
   insights: none
   verify: `grep -n "obs.trace_view" docs/reference.md` (Grep tool) → one match on the line of the paragraph, next to `grep <trace_id> logs/trace.jsonl`; read the paragraph for correct Ukrainian
   depends on: 1

4. Manual checks of the spec's manual criteria, run by the implementer in the api container and reported in the final answer (not committed): (a) AC-22: `docker compose exec -T api sh -c 'python -m obs.trace_view <id> --file <big file> | head -1'` → one line, no error text; use a trace id taken from a temporary file made under `/tmp` in the container. (b) NFR-01 and NFR-02: generate a ~100 MB span file under `/tmp` in the container (many other traces plus one trace of up to 1 000 spans), then `/usr/bin/time -v python -m obs.trace_view <id> --file /tmp/<big>`; expect under 10 s and a peak RSS under 200 MB (if `/usr/bin/time` is absent, use `resource.getrusage` in a small wrapper). Delete the temporary files afterwards. (c) NFR-04: read the diff and confirm no import beyond the standard library and `obs.trace`, and no change in dependency files. Never read or write `logs/trace.jsonl` or `.env`.
   covers: AC-22, NFR-01, NFR-02, NFR-04
   owner: implementer
   files: none (temporary files under `/tmp` in the container only)
   skills: none
   insights: none
   verify: the three results written down in the final answer → within the limits above
   depends on: 1

### Traceability
| AC-ID | Steps | Test or check |
|---|---|---|
| AC-01 | 1, 2 | `test_ac01_tree_lines_and_indent` |
| AC-02 | 1, 2 | `test_ac02_every_span_once` |
| AC-03 | 1, 2 | `test_ac03_order_by_start_children_before_parents` |
| AC-04 | 1, 2 | `test_ac04_summary_line` |
| AC-05 | 1, 2 | `test_ac05_orphan_parent_is_root` |
| AC-06 | 1, 2 | `test_ac06_cycles` |
| AC-07 | 1, 2 | `test_ac07_duplicate_span_id` |
| AC-08 | 1, 2 | `test_ac08_bad_lines_skipped` |
| AC-09 | 1, 2 | `test_ac09_skipped_count` |
| AC-10 | 1, 2 | `test_ac10_trace_not_found` |
| AC-11 | 1, 2 | `test_ac11_not_found_and_skipped_order` |
| AC-12 | 1, 2 | `test_ac12_cannot_read` |
| AC-13 | 1, 2 | `test_ac13_read_error_mid_file` |
| AC-14 | 1, 2 | `test_ac14_file_option` |
| AC-15 | 1, 2 | `test_ac15_default_path` |
| AC-16 | 1, 2 | `test_ac16_attrs_not_printed` |
| AC-17 | 1, 2 | `test_ac17_exit_zero_with_errors` |
| AC-18 | 1, 2 | `test_ac18_usage_error` |
| AC-19 | 1, 2 | `test_ac19_invalid_utf8_replaced` |
| AC-20 | 1, 2 | `test_ac20_unsafe_characters` |
| AC-21 | 1, 2 | `test_ac21_file_untouched` |
| AC-22 | 1, 2, 4 | `test_ac22_closed_stdout` (extra) and the manual `| head -1` check |
| AC-24 | 3 | grep for `obs.trace_view` in `docs/reference.md`, read the paragraph |
| NFR-01 | 1, 4 | manual timing on a 100 MB file |
| NFR-02 | 1, 4 | manual peak-memory measurement |
| NFR-03 | 1, 2 | `test_nfr03_deep_chain` |
| NFR-04 | 1, 4 | manual review of the diff and of the dependency files |

### Execution mode (ask the user before implementation)
Recommended: single agent — one package, one small module, one commit group; no parallel groups are possible.
Parallel groups: none

### Commit plan
| group | steps | package | commit message (with AC-IDs) | may run beside |
|---|---|---|---|---|
| G1 | 1, 2, 3, 4 | obs | feat(trace-view): add `python -m obs.trace_view` with tests and a docs line (AC-01..AC-22, AC-24, NFR-01..NFR-04) | none |

The implementer does not commit; the commit message is for the user.

Group G1 end checks (run once, in the running api container; do not use `make up`, `make test-nonet`, `make down`):
- `docker compose exec -T -e NO_NETWORK=1 -e HF_HUB_OFFLINE=1 api python -m pytest -q tests` → whole suite passes.
- No typecheck or lint command exists for the Python code in this project (checked `Makefile`; no `pyproject.toml`); none is run.

### Test plan
- Per step: step 1 import check; step 2 `tests/obs/test_trace_view.py`; step 3 a grep of the docs line; step 4 manual measurements.
- Per group (end of G1): the whole suite with the command above (no network, no paid calls).
- New tests, each named after the criterion it proves (`test_acNN_…`, with the id `AC-NN` also in the docstring or a comment on the first line): see step 2. All use only temporary files; none needs Docker services beyond the running api container, Redis, a network or a model.
- No integration or e2e flows beyond these; no browser is needed.

### Recommendations
- Follow-up (spec already lists it as excluded): a make target and updating the grep hints in `README.md:306`, `REPORT.md:349`, `docs/demo.md:64`.
- Consider a shared constant or function for the span field names if `obs/trace.py` later changes the span shape; the viewer depends on seven of its fields.

### Risks, assumptions, open questions
- Assumption: Python 3.12 in the api container (CLAUDE.md), so `unicodedata`, `argparse` and f-strings behave as planned.
- Assumption: the tests run as root in the container, so the no-permission case of AC-12 may be skipped; the missing-path and directory cases cover the same code path (`OSError` at open).
- Risk: `import obs.trace` also imports `guardrails.pii` and `obs.metrics`, which slows start-up a little and brings in `obs.metrics` dependencies; the spec requires the path to come from `obs.trace.trace_path()`. The implementer should check that the import prints nothing to stdout and starts no thread or network call (NFR-04); if it does, report it instead of copying the path rule.
- Risk: NFR-01 for 100 MB depends on JSON parsing speed (about 300 000 lines); a cheap pre-check (`trace_id` substring in the raw line before `json.loads`) is NOT allowed, because bad lines of other traces must still be counted (AC-09). If the 10 s limit is missed, report the measured time instead of weakening AC-09.
- Risk: AC-13 test injects a read error; the exact injection point depends on how step 1 opens the file (binary file iteration). Keep the open call simple (`open(path, "rb")`) so the test can wrap it.
- Risk: `docs/reference.md:112` is one very long line; an Edit with a short unique `old_string` is needed.
- Possible new lessons (not recorded by this agent): `json.dumps` in `obs/trace.py` can write `NaN`, so readers of the trace file must reject it; `trace_path()` treats an empty `TRACE_PATH` as unset.
- Open questions: none.

### For reviewers
- architecture: `obs/trace_view.py` depends only on the standard library and `obs.trace.trace_path`; no recursion in tree building and printing; the viewer does not change `obs/trace.py`.
- security: untrusted names, statuses, `trace_id` and path are shown with non-printable characters replaced (no terminal escape injection); the file is only read, never executed or written; invalid bytes and values are handled without a crash; the path comes from the user's own terminal and is read only.
