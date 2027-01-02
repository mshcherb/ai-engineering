"""Print one trace of the span file as an indented tree (`python -m obs.trace_view <trace_id> [--file PATH]`).

Reads the span file that obs.trace writes (default: obs.trace.trace_path(), i.e. TRACE_PATH, else logs/trace.jsonl),
line by line, and prints the spans of the asked trace as `<name> <duration> ms <status>` (2 spaces per level, ordered
by `start`), then `spans <N>, errors <M>`. Bad lines are skipped and counted: `skipped <K> bad lines` on stderr.
Exit codes: 0 trace found (also with error spans, also when stdout is closed early); 1 trace not found or the file
cannot be read; 2 wrong usage (argparse). The file is only opened for reading: never written, locked or changed.
"""
import argparse
import json
import math
import os
import sys
import unicodedata

from obs.trace import trace_path


def _safe(text: str) -> str:
    """Every character of the Unicode categories C* and Z* except the ASCII space becomes `?`."""
    return "".join("?" if c != " " and unicodedata.category(c)[0] in "CZ" else c for c in text)


def _write(stream, text: str) -> None:
    """Write text so that characters the stream cannot encode show as `?` and nothing raises."""
    enc = getattr(stream, "encoding", None) or "utf-8"
    try:
        text = text.encode(enc, "replace").decode(enc, "replace")
    except LookupError:
        pass
    stream.write(text)


def _bad_constant(name: str):
    raise ValueError(name)


def _is_num(x) -> bool:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(float(x))
    except OverflowError:
        return False


def _parse(line: str):
    """-> (span_id, parent_id, name, start, duration_ms, status, trace_id) or None for a bad line."""
    try:
        d = json.loads(line, parse_constant=_bad_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(d, dict):
        return None
    try:
        tid, sid, name, status = d["trace_id"], d["span_id"], d["name"], d["status"]
        pid, start, dur = d["parent_id"], d["start"], d["duration_ms"]
    except KeyError:
        return None
    if not all(isinstance(v, str) for v in (tid, sid, name, status)):
        return None
    if pid is not None and not isinstance(pid, str):
        return None
    if not (_is_num(start) and _is_num(dur)) or dur < 0:
        return None
    return sid, pid, name, start, dur, status, tid


def _read(path: str, trace_id: str):
    """-> (spans of the trace, number of bad lines). Raises OSError."""
    spans, bad = [], 0
    with open(path, "rb") as f:
        for raw in f:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                continue
            p = _parse(line)
            if p is None:
                bad += 1
            elif p[6] == trace_id:
                spans.append((len(spans),) + p[:6])     # (index, span_id, parent_id, name, start, dur, status)
    return spans, bad


def _render(spans: list) -> list[str]:
    n = len(spans)
    first: dict[str, int] = {}
    for i, s in enumerate(spans):
        first.setdefault(s[1], i)
    parent = [first.get(s[2], -1) if s[2] is not None else -1 for s in spans]
    # Each span has at most one parent: break every cycle at its member with the smallest (start, file index).
    state = [0] * n         # 0 unvisited, 1 in the current walk, 2 done
    for i in range(n):
        if state[i]:
            continue
        path, cur = [], i
        while cur != -1 and state[cur] == 0:
            state[cur] = 1
            path.append(cur)
            cur = parent[cur]
        if cur != -1 and state[cur] == 1:
            cycle = path[path.index(cur):]
            root = min(cycle, key=lambda k: (spans[k][4], k))
            parent[root] = -1
        for k in path:
            state[k] = 2
    children: list[list[int]] = [[] for _ in range(n)]
    roots = []
    for i in range(n):
        (roots if parent[i] == -1 else children[parent[i]]).append(i)
    key = lambda k: (spans[k][4], k)    # noqa: E731
    roots.sort(key=key)
    for c in children:
        c.sort(key=key)
    lines = []
    stack = [(r, 0) for r in reversed(roots)]
    while stack:
        i, level = stack.pop()
        _, _, _, name, _, dur, status = spans[i]
        lines.append("  " * level + f"{_safe(name)} {dur:.1f} ms {_safe(status)}")
        stack.extend((c, level + 1) for c in reversed(children[i]))
    return lines


def _closed_stdout() -> None:
    """Make the interpreter's exit flush of stdout silent after a broken pipe."""
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (OSError, ValueError, AttributeError):
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m obs.trace_view", description="Print one trace as a tree.")
    ap.add_argument("trace_id")
    ap.add_argument("--file", default=None, metavar="PATH", help="span file (default: TRACE_PATH or logs/trace.jsonl)")
    args = ap.parse_args(argv)
    path = args.file if args.file is not None else str(trace_path())

    try:
        spans, bad = _read(path, args.trace_id)
    except (OSError, ValueError):
        _write(sys.stderr, f"cannot read {_safe(path)}\n")
        return 1
    if bad:
        _write(sys.stderr, f"skipped {bad} bad lines\n")
    if not spans:
        _write(sys.stderr, f"trace not found: {_safe(args.trace_id)}\n")
        return 1
    lines = _render(spans)
    errors = sum(1 for s in spans if s[6] == "error")
    lines.append(f"spans {len(spans)}, errors {errors}")
    try:
        _write(sys.stdout, "\n".join(lines) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        _closed_stdout()
    return 0


if __name__ == "__main__":
    sys.exit(main())
