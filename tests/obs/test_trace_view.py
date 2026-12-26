"""Tests of `python -m obs.trace_view` (SPEC-01). Only temporary files; logs/trace.jsonl is never touched."""
import builtins
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import obs.trace
from obs import trace_view

ROOT = Path(__file__).resolve().parents[2]


def span(**over):
    s = {"ts": 1.0, "trace_id": "t1", "span_id": "s1", "parent_id": None, "name": "n", "stage": "n",
         "start": 1.0, "duration_ms": 1.0, "status": "ok", "attrs": {}}
    s.update(over)
    return s


def write(path, lines, final_newline=True):
    out = []
    for ln in lines:
        if isinstance(ln, dict):
            ln = json.dumps(ln, ensure_ascii=False).encode()
        elif isinstance(ln, str):
            ln = ln.encode()
        out.append(ln)
    data = b"\n".join(out) + (b"\n" if final_newline and out else b"")
    Path(path).write_bytes(data)
    return str(path)


def run(argv, capsys):
    code = trace_view.main(argv)
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def tree(path, capsys, tid="t1"):
    code, out, err = run([tid, "--file", str(path)], capsys)
    assert code == 0, err
    return out.splitlines()


def test_ac01_tree_lines_and_indent(tmp_path, capsys):
    """AC-01: one line per span, 2 spaces per level, duration with one decimal."""
    f = write(tmp_path / "t.jsonl", [
        span(span_id="c2", parent_id="c1", name="llm", start=3, duration_ms=0.04),
        span(span_id="c1", parent_id="r", name="search", start=2, duration_ms=12),
        span(span_id="r", name="request", start=1, duration_ms=1234.5),
    ])
    assert tree(f, capsys)[:-1] == ["request 1234.5 ms ok", "  search 12.0 ms ok", "    llm 0.0 ms ok"]


def test_ac02_every_span_once(tmp_path, capsys):
    """AC-02: every valid span of the trace once; other traces not printed."""
    f = write(tmp_path / "t.jsonl", [span(span_id=f"s{i}", name=f"a{i}", start=i) for i in range(7)]
              + [span(trace_id="t2", span_id="x", name="other")])
    lines = tree(f, capsys)
    assert len(lines) == 8 and "other" not in "\n".join(lines)


def test_ac03_order_by_start_children_before_parents(tmp_path, capsys):
    """AC-03: ordering by start, ties keep file order, for roots and siblings."""
    f = write(tmp_path / "t.jsonl", [
        span(span_id="k3", parent_id="p", name="k3", start=5),
        span(span_id="k1", parent_id="p", name="k1", start=2),
        span(span_id="k2", parent_id="p", name="k2", start=2),
        span(span_id="p", name="p", start=1),
        span(span_id="r2", name="r2", start=0.5),
        span(span_id="r3", name="r3", start=1),
    ])
    names = [ln.strip().split()[0] for ln in tree(f, capsys)[:-1]]
    assert names == ["r2", "p", "k1", "k2", "k3", "r3"]


def test_ac04_summary_line(tmp_path, capsys):
    """AC-04: last line `spans N, errors M`; only the exact status `error` counts."""
    sts = ["error", "ok", "error", "Error", "error "]
    f = write(tmp_path / "t.jsonl", [span(span_id=f"s{i}", status=s, start=i) for i, s in enumerate(sts)])
    assert tree(f, capsys)[-1] == "spans 5, errors 2"


def test_ac05_orphan_parent_is_root(tmp_path, capsys):
    """AC-05: parent absent, in another trace, or null gives a root."""
    f = write(tmp_path / "t.jsonl", [
        span(span_id="a", parent_id="missing", name="a", start=1),
        span(span_id="b", parent_id="foreign", name="b", start=2),
        span(trace_id="t2", span_id="foreign", name="foreign"),
        span(span_id="c", parent_id=None, name="c", start=3),
    ])
    assert tree(f, capsys)[:-1] == ["a 1.0 ms ok", "b 1.0 ms ok", "c 1.0 ms ok"]


def test_ac06_cycles(tmp_path, capsys):
    """AC-06: cycles print every span once, the root is the smallest start (first in file on ties)."""
    f = write(tmp_path / "two.jsonl", [
        span(span_id="a", parent_id="b", name="a", start=5),
        span(span_id="b", parent_id="a", name="b", start=2),
    ])
    assert tree(f, capsys)[:-1] == ["b 1.0 ms ok", "  a 1.0 ms ok"]

    f = write(tmp_path / "self.jsonl", [span(span_id="a", parent_id="a", name="a")])
    assert tree(f, capsys)[:-1] == ["a 1.0 ms ok"]

    f = write(tmp_path / "tie.jsonl", [
        span(span_id="a", parent_id="c", name="a", start=1),
        span(span_id="b", parent_id="a", name="b", start=1),
        span(span_id="c", parent_id="b", name="c", start=1),
    ])
    assert tree(f, capsys)[:-1] == ["a 1.0 ms ok", "  b 1.0 ms ok", "    c 1.0 ms ok"]

    f = write(tmp_path / "hang.jsonl", [
        span(span_id="leaf", parent_id="b", name="leaf", start=9),
        span(span_id="a", parent_id="b", name="a", start=3),
        span(span_id="b", parent_id="a", name="b", start=1),
        span(span_id="tail", parent_id="leaf", name="tail", start=10),
    ])
    assert tree(f, capsys)[:-1] == ["b 1.0 ms ok", "  a 1.0 ms ok", "  leaf 1.0 ms ok", "    tail 1.0 ms ok"]


def test_ac07_duplicate_span_id(tmp_path, capsys):
    """AC-07: both duplicates printed, children under the first, the second is a leaf."""
    f = write(tmp_path / "t.jsonl", [
        span(span_id="p", name="root", start=1),
        span(span_id="d", parent_id="p", name="dup1", start=2),
        span(span_id="d", parent_id="p", name="dup2", start=3),
        span(span_id="c", parent_id="d", name="child", start=4),
    ])
    assert tree(f, capsys)[:-1] == ["root 1.0 ms ok", "  dup1 1.0 ms ok", "    child 1.0 ms ok", "  dup2 1.0 ms ok"]


BAD = [
    "not json", "[1, 2]", "42",
    json.dumps({k: v for k, v in span().items() if k != "name"}),
    json.dumps(span(name=5)),
    json.dumps(span(parent_id=7)),
    json.dumps(span(start=True)),
    json.dumps(span(duration_ms=False)),
    json.dumps(span(start="1")),
    '{"trace_id": "t1", "span_id": "n", "parent_id": null, "name": "n", "start": NaN, "duration_ms": 1, "status": "ok"}',
    '{"trace_id": "t1", "span_id": "n", "parent_id": null, "name": "n", "start": 1, "duration_ms": Infinity, "status": "ok"}',
    '{"trace_id": "t1", "span_id": "n", "parent_id": null, "name": "n", "start": 1, "duration_ms": -Infinity, "status": "ok"}',
    json.dumps(span(duration_ms=-1)),
]


def test_ac08_bad_lines_skipped(tmp_path, capsys):
    """AC-08: every kind of bad line is skipped, empty strings are valid, a truncated last line is skipped."""
    good = [span(span_id="ok1", name="", status="", start=1), span(span_id="ok2", name="x", start=2)]
    f = write(tmp_path / "t.jsonl", BAD[:6] + good[:1] + BAD[6:] + good[1:] + ['{"trace_id": "t1", "span_i'],
              final_newline=False)
    code, out, err = run(["t1", "--file", f], capsys)
    assert code == 0
    assert out.splitlines() == [" 1.0 ms ", "x 1.0 ms ok", "spans 2, errors 0"]


def test_ac09_skipped_count(tmp_path, capsys):
    """AC-09: bad lines of the whole file counted, empty lines not; clean file has no skipped line."""
    f = write(tmp_path / "t.jsonl", ["", "garbage", span(), "", "{}", json.dumps(span(trace_id="t2", start="x")), ""])
    code, out, err = run(["t1", "--file", f], capsys)
    assert code == 0 and err == "skipped 3 bad lines\n" and out.splitlines()[-1] == "spans 1, errors 0"
    f = write(tmp_path / "clean.jsonl", ["", span(), ""])
    code, out, err = run(["t1", "--file", f], capsys)
    assert code == 0 and err == ""


def test_ac10_trace_not_found(tmp_path, capsys):
    """AC-10: exact id match; stderr message, empty stdout, exit 1."""
    f = write(tmp_path / "t.jsonl", [span(trace_id="abcdef")])
    for tid, msg in (("zzz", "trace not found: zzz\n"), ("abc", "trace not found: abc\n"), ("", "trace not found: \n")):
        assert run([tid, "--file", f], capsys) == (1, "", msg)
    f = write(tmp_path / "empty.jsonl", ["", "", ""])
    assert run(["t1", "--file", f], capsys) == (1, "", "trace not found: t1\n")


def test_ac11_not_found_and_skipped_order(tmp_path, capsys):
    """AC-11: `skipped` line first, then `trace not found`."""
    f = write(tmp_path / "t.jsonl", ["junk", "more junk", span(trace_id="other")])
    assert run(["t1", "--file", f], capsys) == (1, "", "skipped 2 bad lines\ntrace not found: t1\n")


def test_ac12_cannot_read(tmp_path, capsys):
    """AC-12: missing path and directory path give `cannot read <path>`, exit 1, empty stdout."""
    missing = str(tmp_path / "nope.jsonl")
    assert run(["t1", "--file", missing], capsys) == (1, "", f"cannot read {missing}\n")
    d = str(tmp_path)
    assert run(["t1", "--file", d], capsys) == (1, "", f"cannot read {d}\n")
    if os.geteuid() != 0:
        f = Path(write(tmp_path / "noperm.jsonl", [span()]))
        f.chmod(0)
        assert run(["t1", "--file", str(f)], capsys) == (1, "", f"cannot read {f}\n")


def test_ac13_read_error_mid_file(tmp_path, capsys, monkeypatch):
    """AC-13: a read error after reading began gives only `cannot read <path>`, even after bad lines."""
    f = write(tmp_path / "t.jsonl", [span()])

    class Failing:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            yield b"garbage\n"
            yield json.dumps(span()).encode() + b"\n"
            raise OSError("disk gone")

    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: Failing() if str(p) == f else real_open(p, *a, **k))
    assert run(["t1", "--file", f], capsys) == (1, "", f"cannot read {f}\n")


def test_ac14_file_option(tmp_path, capsys, monkeypatch):
    """AC-14: --file wins over TRACE_PATH."""
    env_file = write(tmp_path / "env.jsonl", [span(name="from_env")])
    opt_file = write(tmp_path / "opt.jsonl", [span(name="from_opt")])
    monkeypatch.setenv("TRACE_PATH", env_file)
    code, out, _ = run(["t1", "--file", opt_file], capsys)
    assert code == 0 and "from_opt" in out and "from_env" not in out


def test_ac15_default_path(tmp_path, capsys, monkeypatch):
    """AC-15: default path is TRACE_PATH, empty TRACE_PATH falls back to obs.trace.DEFAULT_PATH."""
    env_file = write(tmp_path / "env.jsonl", [span(name="from_env")])
    dflt = write(tmp_path / "default.jsonl", [span(name="from_default")])
    monkeypatch.setattr(obs.trace, "DEFAULT_PATH", Path(dflt))
    monkeypatch.setenv("TRACE_PATH", env_file)
    assert "from_env" in run(["t1"], capsys)[1]
    monkeypatch.setenv("TRACE_PATH", "")
    assert "from_default" in run(["t1"], capsys)[1]
    monkeypatch.delenv("TRACE_PATH")
    assert "from_default" in run(["t1"], capsys)[1]


def test_ac16_attrs_not_printed(tmp_path, capsys):
    """AC-16: attrs never appear."""
    f = write(tmp_path / "t.jsonl", [span(attrs={"secret_marker": "x"})])
    code, out, err = run(["t1", "--file", f], capsys)
    assert code == 0 and "secret_marker" not in out + err


def test_ac17_exit_zero_with_errors(tmp_path, capsys):
    """AC-17: exit 0 with error spans."""
    f = write(tmp_path / "t.jsonl", [span(status="error"), span(span_id="b", status="error")])
    code, out, _ = run(["t1", "--file", f], capsys)
    assert code == 0 and out.endswith("spans 2, errors 2\n")


def test_ac18_usage_error(capsys):
    """AC-18: wrong usage exits 2."""
    for argv in ([], ["t1", "--bogus"], ["t1", "--file"]):
        with pytest.raises(SystemExit) as e:
            trace_view.main(argv)
        assert e.value.code == 2
    capsys.readouterr()


def test_ac19_invalid_utf8_replaced(tmp_path, capsys):
    """AC-19: invalid UTF-8 bytes are replaced, the span still prints."""
    raw = json.dumps(span(name="AAA")).encode().replace(b"AAA", b"a\xffb")
    f = write(tmp_path / "t.jsonl", [raw])
    code, out, err = run(["t1", "--file", f], capsys)
    assert code == 0 and err == "" and out.splitlines()[0].startswith("a")


def test_ac20_unsafe_characters(tmp_path, capsys, monkeypatch):
    """AC-20: non-printable characters show as `?`; Cyrillic stays; unencodable output shows `?`."""
    name = "a\nb\x1bc d​e\ud800f"
    f = write(tmp_path / "t.jsonl", [json.dumps(span(name=name, status="o\nk"))])    # \u escapes: a lone surrogate
    code, out, _ = run(["t1", "--file", f], capsys)
    assert code == 0 and out.splitlines()[0] == "a?b?c?d?e?f 1.0 ms o?k"

    f = write(tmp_path / "c.jsonl", [span(name="Привіт")])
    assert run(["t1", "--file", f], capsys)[1].splitlines()[0] == "Привіт 1.0 ms ok"

    assert run(["t\x1b[2J x", "--file", f], capsys) == (1, "", "trace not found: t?[2J?x\n")
    bad = str(tmp_path / "no\nsuch\x1b")
    assert run(["t1", "--file", bad], capsys) == (1, "", "cannot read " + str(tmp_path / "no?such?") + "\n")

    buf = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(buf, encoding="ascii"))
    assert trace_view.main(["t1", "--file", f]) == 0
    sys.stdout.flush()
    assert buf.getvalue().decode("ascii").splitlines()[0] == "?????? 1.0 ms ok"


def test_ac21_file_untouched(tmp_path, capsys):
    """AC-21: bytes and mtime of the file are the same after a run."""
    f = write(tmp_path / "t.jsonl", [span(), "junk"])
    before = (Path(f).read_bytes(), os.stat(f).st_mtime_ns)
    run(["t1", "--file", f], capsys)
    assert (Path(f).read_bytes(), os.stat(f).st_mtime_ns) == before


def test_ac22_closed_stdout(tmp_path):
    """AC-22: stdout closed early (| head -1): exit 0, no traceback, no stderr text."""
    f = write(tmp_path / "t.jsonl", [span(span_id=f"s{i}", name="x" * 40, start=i) for i in range(50000)])
    env = dict(os.environ, TRACE_PATH=str(tmp_path / "unused.jsonl"))
    p = subprocess.Popen([sys.executable, "-m", "obs.trace_view", "t1", "--file", f], cwd=ROOT, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert p.stdout.readline().startswith(b"x")
    p.stdout.close()
    err = p.stderr.read()
    assert p.wait(timeout=60) == 0
    assert err == b"" and b"Traceback" not in err


def test_nfr03_deep_chain(tmp_path, capsys):
    """NFR-03: a chain of 10 000 nested spans prints without a recursion error."""
    n = 10000
    f = write(tmp_path / "t.jsonl", [span(span_id=f"s{i}", parent_id=f"s{i - 1}" if i else None, name="n", start=i)
                                      for i in range(n)])
    lines = tree(f, capsys)
    assert len(lines) == n + 1 and lines[-1] == f"spans {n}, errors 0"
    assert lines[-2].startswith(" " * (2 * (n - 1)) + "n ")
