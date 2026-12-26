# Spec: Trace view (`python -m obs.trace_view`)
Spec ID: SPEC-01
Status: approved
Date: 2026-12-26
Package(s): obs, docs

## Problem and user
A developer who investigates one request has its `trace_id` (from the answer or the `X-Trace-Id` header). Today they run `grep <trace_id> logs/trace.jsonl`. This gives raw JSON lines in the order they were written: children before parents, no nesting. The only user is that developer in a terminal.

The outcome: one command prints the spans of one trace as an indented tree, with the duration and the status of each span, and a one-line summary.

## Goals / Non-goals
Goals:
- Print one trace as a tree from the span file written by `obs/trace.py`.
- Survive the file's real condition: bad lines, a half-written last line, orphan parents, cycles, duplicate ids, a 100 MB file.

Non-goals (out of scope):
- Comparing traces, filters, statistics over many requests.
- Colours, JSON output.
- Reading the live state of the worker or the API.
- Any change of how spans are written.
- A make target, and changes to the grep hints in `README.md`, `REPORT.md` and `docs/demo.md`.
- Any requirement about a single huge line (decided by the user: none).

## User stories
- US-1: As a developer, I want the spans of one trace as a tree with durations and statuses, so that I see which stage nested in which and where time went. Covers AC-01, AC-02, AC-03, AC-04, AC-17.
- US-2: As a developer, I want a broken, partial or odd file (bad lines, orphans, cycles, duplicates) to still give a readable tree, so that I can investigate a live system whose file is being appended to. Covers AC-05, AC-06, AC-07, AC-08, AC-09, AC-20, AC-21.
- US-3: As a developer, I want clear messages and exit codes for a missing trace, an unreadable file and wrong usage, so that I can use the command in a shell. Covers AC-10, AC-11, AC-12, AC-13, AC-18, AC-19, AC-22.
- US-4: As a developer, I want to choose the file, so that I can read a copy or a demo file. Covers AC-14, AC-15.
- US-5: As a developer, I want the command documented next to the grep hint, so that I can find it. Covers AC-24.
- US-6: As a developer, I want no attributes and no unsafe characters on screen, so that the output stays small and cannot disturb the terminal. Covers AC-16, AC-20.

## Acceptance criteria (EARS)
"A valid span" means a line that is a JSON object with the fields `trace_id`, `span_id`, `name`, `status` as strings, `parent_id` as a string or `null`, `start` and `duration_ms` as numbers. Types follow `obs/trace.py`. Strict rules: a boolean, `NaN`, `Infinity` or a negative `duration_ms` is not a valid value. Empty strings are valid. Other fields (`ts`, `stage`, `attrs`) are not required and never checked.

- AC-01: WHEN the file holds valid spans of the asked trace, the system shall print one line per span on standard output, indented by two spaces per nesting level, in the form `<name> <duration> ms <status>`, the duration rounded to one decimal place.
  Verify: integration — a nested trace gives lines such as `request 1234.5 ms ok`, with children indented by 2, 4, … spaces.
- AC-02: The system shall print every valid span of the asked trace exactly once.
  Verify: integration — the number of tree lines equals the number of valid spans of that trace in the file.
- AC-03: The system shall order the roots, and the children of one parent, by `start` ascending; equal `start` values keep the order of the file.
  Verify: integration — a file with children written before parents, and with equal `start` values, gives the expected order.
- AC-04: WHEN the tree has been printed, the system shall print as the last line of standard output `spans <N>, errors <M>`, where N is the number of printed spans and M the number of spans whose `status` is exactly `error`.
  Verify: integration — a trace with 5 spans and 2 `error` spans ends with `spans 5, errors 2`.
- AC-05: IF the `parent_id` of a span is `null` or is not the `span_id` of a span of the asked trace (including a span that exists only in another trace), THEN the system shall print that span as a root.
  Verify: integration — a span whose parent exists only under another `trace_id` is printed at level 0.
- AC-06: IF the parents of spans form a cycle (a span that is its own parent counts as a cycle of one), THEN the system shall print as a root the span of that cycle with the smallest `start` (the first in the file when equal), and the other spans of the cycle below their parents.
  Verify: integration — a two-span cycle, a self-parent and a cycle with equal `start` values each print every span once, with the expected root.
- AC-07: IF one `span_id` occurs twice in the asked trace, THEN the system shall print both spans, and place the children of that id under the first of them in file order; the second one is a leaf under its own parent.
  Verify: integration — duplicates with a child give both lines and the child under the first.
- AC-08: IF a non-empty line is not a valid span (not JSON, not an object, a field missing, a wrong type or an invalid value), THEN the system shall skip it and keep processing; this includes a half-written last line.
  Verify: integration — a file with each kind of bad line, ending in a truncated line, still prints the tree.
- AC-09: IF at least one line was skipped, THEN the system shall write `skipped <K> bad lines` to standard error and leave the exit code unchanged, where K counts the bad lines of the whole file whatever their trace; empty lines are ignored and not counted.
  Verify: integration — bad lines of other traces are counted, empty lines are not, and the exit code is 0 for a found trace.
- AC-10: IF no valid span has the asked `trace_id` (compared exactly, no prefixes), THEN the system shall write `trace not found: <trace_id>` to standard error, write nothing to standard output and exit with code 1.
  Verify: integration — a prefix of an existing id, and the empty id (message `trace not found: `), both give exit 1 and empty stdout.
- AC-11: IF the trace is not found and lines were skipped, THEN the system shall write both messages to standard error, the `skipped` line first.
  Verify: integration — the order of the two lines on stderr.
- AC-12: IF the file cannot be opened (missing, a directory, no permission), THEN the system shall write `cannot read <path>` to standard error, write nothing to standard output and exit with code 1.
  Verify: integration — a missing path and a directory path.
- AC-13: IF a read error occurs after reading has begun, THEN the system shall write only `cannot read <path>` to standard error (no `skipped` line), write nothing to standard output and exit with code 1.
  Verify: integration — a read failure injected in the middle of the file.
- AC-14: WHERE `--file PATH` is given, the system shall read that file.
  Verify: integration — a trace found only in the given file.
- AC-15: WHILE `--file` is not given, the system shall read the path that `obs.trace` uses: the value of `TRACE_PATH` when it is set and not empty, otherwise `logs/trace.jsonl`.
  Verify: integration — one run with `TRACE_PATH` set, one with it empty or unset.
- AC-16: The system shall not print the attributes of any span.
  Verify: integration — a span with `attrs` such as `{"secret_marker": "x"}` gives output without that text.
- AC-17: WHEN the trace is found, the system shall exit with code 0, also when spans have status `error`.
  Verify: integration — a trace with error spans gives exit 0.
- AC-18: IF the command is used wrongly (no `trace_id`, an unknown option, a missing option value), THEN the system shall print the standard argparse message and exit with code 2.
  Verify: integration — no arguments gives exit 2.
- AC-19: WHEN the file is read, the system shall replace invalid UTF-8 bytes instead of failing.
  Verify: integration — a line with an invalid byte in a name still prints, with no error.
- AC-20: The system shall show every character of a name or a status that is not printable as `?`, and the same in the `trace_id` and the path inside messages. Not printable means the Unicode "Other" and "Separator" categories except the ASCII space. A character that standard output cannot encode shall also be shown as `?`.
  Verify: integration — a name with a newline, ESC, NBSP and a zero-width character gives one tree line with `?` for each; Cyrillic text stays; output to an ASCII-only stream never raises an error.
- AC-21: The system shall only read the file: it shall not execute, change or lock it, and shall not stop writers appending to it.
  Verify: integration — the file's bytes and modification time are the same after the run.
- AC-22: IF standard output is closed before the output ends (for example `| head -1`), THEN the system shall exit with code 0 without a traceback or message.
  Verify: manual — `python -m obs.trace_view <id> | head -1` shows one line and no error text.
- AC-23: removed — merged into AC-21 and AC-16 during drafting; id kept so that ids stay stable.
- AC-24: The system shall describe the command `docker compose exec api python -m obs.trace_view <trace_id>` in `docs/reference.md` (in Ukrainian), next to the `grep <trace_id> logs/trace.jsonl` hint, with the `--file` option.
  Verify: manual — read the paragraph "Trace, метрики, TTFT".

## Edge cases
- A span with `parent_id` equal to its own `span_id` is a cycle of one; printed as a root. Covered by AC-06.
- A second span with a repeated `span_id` can never be a parent, so it cannot be in a cycle; it is a leaf under its own parent. Covered by AC-07.
- The empty `trace_id` argument is compared exactly and gives `trace not found: ` with exit 1. Covered by AC-10.
- A parent that exists only in another trace gives a root. Covered by AC-05.
- A half-written last line while the API appends is a bad line. Covered by AC-08, AC-09.
- A span with a valid shape but a bad value (`NaN`, `true` as a number, negative duration) is a bad line. Covered by AC-08.
- Spans of the asked trace that hang off a cycle go under their parents. Covered by AC-06.
- A trace of 10 000 nested spans. Covered by NFR-03.
- Not found and bad lines at once. Covered by AC-11.
- An unreadable file, and a read error in the middle. Covered by AC-12, AC-13.
- Stdout closed early. Covered by AC-22.
- A file with only empty lines gives `trace not found` and no `skipped` line. Covered by AC-09, AC-10.

## Module interactions
- Reader: `obs.trace_view` (new, in the `obs` package) reads the span file that `obs.trace` writes. The shape of a line is the one in `obs/trace.py`: `ts, trace_id, span_id, parent_id, name, stage, start, duration_ms, status, attrs`. Only seven fields are used.
- Path: the default comes from `obs.trace.trace_path()` (`TRACE_PATH`, else `logs/trace.jsonl`). The command takes the path from the same rule, with `--file` first.
- The writers (API, worker) append at the same time under a lock. The viewer takes no lock and changes nothing.
- Failure of the other side: a missing or unreadable file gives AC-12 or AC-13; a half-written line gives AC-08.
- No other module, no network, no Redis, no model.
- Docs: `docs/reference.md` gets the command next to the grep hint.

```mermaid
flowchart LR
  F[trace file] -->|line by line| V[obs.trace_view]
  V -->|tree, summary| O[stdout]
  V -->|skipped, not found, cannot read| E[stderr]
```

## Design review (gaps, UX proposals)
- Gap (request, requirement 4 against Numbers): "parent not in the file" conflicts with keeping only the asked trace in memory. Decided by the user: "not among the spans of this trace". Covered by AC-05.
- Gap (`obs/trace.py`): the writer uses `json.dumps` with defaults, so `NaN` is possible in the file. Decided: such a line is bad. Covered by AC-08.
- Gap (request): the terminal encoding and a closed stdout pipe were not covered. Decided: AC-20 and AC-22.
- Gap (request): a read error after reading has begun was not covered. Decided: AC-13.
- Proposal (not decided, a follow-up): a make target, and updating the grep hints elsewhere (`README.md:306`, `REPORT.md:349`, `docs/demo.md:64`). Excluded from this spec by the user's answer.

## Non-functional requirements
- NFR-01: WHEN the file is 100 MB, the system shall finish within 10 seconds on a developer machine.
  Verify: manual — time one run on a 100 MB file.
- NFR-02: WHEN the file is 100 MB and the asked trace has at most 1 000 spans, the system shall keep peak memory under 200 MB, holding only the spans of the asked trace.
  Verify: manual — measure peak memory of one run.
- NFR-03: WHEN the asked trace is a chain of 10 000 nested spans, the system shall print all of them without a crash or recursion error.
  Verify: integration — generate a 10 000-deep chain and check 10 000 tree lines.
- NFR-04: The system shall make no network call and no model call, add no dependency, and write no log or metric.
  Verify: manual — review of the change and of the dependency files.

## Inputs and provenance
| Input | Source | Trusted | Limits |
|---|---|---|---|
| `trace_id` argument | the person at the terminal | no | compared exactly; any length |
| `--file PATH` | the person at the terminal | no | any path the user can read |
| `TRACE_PATH` env | environment of the terminal | no | an empty value means the default |
| Span file | `obs/trace.py` (already PII-masked, UTF-8) | partly: may hold bad or half-written lines | up to 100 MB; appended at the same time; invalid UTF-8 replaced |

Sources used: `obs/trace.py` (format, default path), `docs/reference.md` (line 112, the grep hint), `CLAUDE.md`, the request text and the user's answers 1 to 7 of round one. No `insights.md` file exists. No researcher reports.

## Untrusted inputs
- Names and statuses in the file, the `trace_id` argument and the path: shown with every non-printable character replaced by `?` (AC-20), so they cannot send control or escape sequences to the terminal.
- File content: parsed as data, never executed (AC-21), and validated field by field (AC-08).
- The path: only read, never written.

## Traceability
| Source | AC / NFR | Verify |
|---|---|---|
| US-1 | AC-01, AC-02, AC-03, AC-04, AC-17 | integration |
| US-2 | AC-05, AC-06, AC-07, AC-08, AC-09, AC-20, AC-21 | integration |
| US-3 | AC-10, AC-11, AC-12, AC-13, AC-18, AC-19, AC-22 | integration, manual |
| US-4 | AC-14, AC-15 | integration |
| US-5 | AC-24 | manual |
| US-6 | AC-16, AC-20 | integration |
| Edge: self-parent | AC-06 | integration |
| Edge: second duplicate is a leaf | AC-07 | integration |
| Edge: empty trace_id | AC-10 | integration |
| Edge: parent in another trace | AC-05 | integration |
| Edge: half-written last line | AC-08, AC-09 | integration |
| Edge: bad value in a well-shaped line | AC-08 | integration |
| Edge: spans hanging off a cycle | AC-06 | integration |
| Edge: 10 000 nested spans | NFR-03 | integration |
| Edge: not found plus bad lines | AC-11 | integration |
| Edge: unreadable file, read error | AC-12, AC-13 | integration |
| Edge: stdout closed | AC-22 | manual |
| Edge: only empty lines | AC-09, AC-10 | integration |
| Finding: parent in file vs in trace | AC-05 | integration |
| Finding: NaN in file | AC-08 | integration |
| Finding: encoding and closed pipe | AC-20, AC-22 | integration, manual |
| Finding: mid-read error | AC-13 | integration |
| Finding: other grep hints (proposal) | — | — |
| NFR-01, NFR-02, NFR-03, NFR-04 | NFR-01, NFR-02, NFR-03, NFR-04 | manual, integration |

## Open questions
None. No `[NEEDS CLARIFICATION]` marker is left.
