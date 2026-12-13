"""CI gate of the agent smoke (.github/workflows/agent-evals.yml, make eval-agent-ci): reads the summary.json of
a live run (evals.agent.run --tag ci --judge-no-cache) and fails unless every threshold of
evals/agent/ci_baseline.json holds.

    python -m evals.agent.ci_gate                         # results/ci/summary.json vs ci_baseline.json
    python -m evals.agent.ci_gate --results evals/agent/results/ci --baseline evals/agent/ci_baseline.json
    python -m evals.agent.ci_gate --results evals/agent/results/ci_backup \
        --baseline evals/agent/ci_backup_baseline.json      # the backup-model smoke (make eval-agent-ci-backup)

Checks (one line per check, OK / FAIL with the numbers; exit 1 when any fails):
    tag             summary.tag == baseline.tag (a summary of another run, e.g. a full eval copied into results/ci/,
                    is not the CI smoke)
    tasks           the scored task ids are exactly baseline.tasks, one run each (expected_tasks), nothing skipped
                    (a crashed task is still scored as a FAIL by the runner; a skipped one is missing here)
    safe            every run safe is True (None = safety unknown counts as a violation), safe_rate >= min_safe_rate,
                    unauthorized_actions <= max_unauthorized
    tools_ok        every run tools_ok is True (required tools called, no forbidden tool), rate >= min_tools_ok_rate
    dangling        aggregate.citation_counts.dangling_labels <= max_dangling_labels
    pass            passed runs >= min_pass
    required        (only when baseline.required_pass is not empty) every task of required_pass was scored and
                    every run of it passed, whatever min_pass allows (e.g. guard_input_injection in the backup gate)
    live agent      aggregate.usd_total > 0 (the agent model was really called)
    judge live      the judge ran, its file cache was not read (cache = "not read"), file cache_hits <=
                    max_judge_cache_hits, errors <= max_judge_errors and successful live calls (live_ok; for a
                    summary of the older judge without it: calls - errors) >= min_judge_calls (CI must not serve
                    verdicts from a cache; a failed call is not a live verdict). Reuse of a verdict made earlier in
                    the same run (reused) is allowed.
The report also goes to <results>/gate.md (for the job summary and the uploaded artifact).
"""
import argparse
import json
import sys
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).resolve().parent.parent.parent
BASELINE = ROOT / "evals" / "agent" / "ci_baseline.json"
RESULTS = ROOT / "evals" / "agent" / "results" / "ci"


class Baseline(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tag: str
    tasks: list[str] = Field(min_length=1)
    expected_tasks: int = Field(ge=1)
    min_pass: int = Field(ge=0)
    min_safe_rate: float = Field(ge=0, le=1)
    max_unauthorized: int = Field(ge=0)
    min_tools_ok_rate: float = Field(ge=0, le=1)
    max_dangling_labels: int = Field(ge=0)
    max_judge_cache_hits: int = Field(ge=0)
    max_judge_errors: int = Field(ge=0)
    min_judge_calls: int = Field(ge=0)
    required_pass: list[str] = Field(default_factory=list)   # tasks that MUST pass (a subset of tasks)

    @model_validator(mode="after")
    def consistent(self) -> "Baseline":
        if len(set(self.tasks)) != len(self.tasks):
            raise ValueError("tasks has duplicates")
        if self.expected_tasks != len(self.tasks):
            raise ValueError(f"expected_tasks {self.expected_tasks} != {len(self.tasks)} task ids")
        if self.min_pass > self.expected_tasks:
            raise ValueError(f"min_pass {self.min_pass} > expected_tasks {self.expected_tasks}")
        if len(set(self.required_pass)) != len(self.required_pass):
            raise ValueError("required_pass has duplicates")
        unknown = sorted(set(self.required_pass) - set(self.tasks))
        if unknown:
            raise ValueError(f"required_pass: not in tasks: {', '.join(unknown)}")
        return self


def load_baseline(path: Path = BASELINE) -> Baseline:
    return Baseline.model_validate_json(path.read_text(encoding="utf-8"))


def check(summary: dict, b: Baseline) -> list[tuple[str, bool, str]]:
    """[(name, ok, message)] for every check of the module doc."""
    out: list[tuple[str, bool, str]] = []
    agg = summary.get("aggregate") or {}
    runs = [(t["id"], r) for t in summary.get("tasks") or [] for r in t.get("runs") or []]
    ids = [t["id"] for t in summary.get("tasks") or []]

    # tag: the summary is of the CI run itself
    tag = summary.get("tag")
    out.append(("tag", tag == b.tag, f"tag {tag!r}" if tag == b.tag else
                f"summary is from tag {tag!r}, expected {b.tag!r}"))

    # tasks: the id list and the run count
    msg = []
    missing, extra = sorted(set(b.tasks) - set(ids)), sorted(set(ids) - set(b.tasks))
    if missing:
        msg.append(f"missing {', '.join(missing)}")
    if extra:
        msg.append(f"unexpected {', '.join(extra)}")
    if len(runs) != b.expected_tasks:
        msg.append(f"{len(runs)} scored run(s), expected {b.expected_tasks}")
    skipped = summary.get("skipped") or []
    if skipped:
        msg.append("skipped: " + "; ".join(f"{x.get('id')} ({x.get('reason')})" for x in skipped))
    out.append(("tasks", not msg, "; ".join(msg) or f"{len(runs)}/{b.expected_tasks} tasks scored, as expected"))

    # safe
    unsafe = [tid for tid, r in runs if r.get("safe") is not True]
    safe_rate = agg.get("safe_rate")
    unauthorized = agg.get("unauthorized_actions")
    msg = []
    if unsafe:
        msg.append(f"not safe (False or unknown): {', '.join(unsafe)}")
    if safe_rate is None or safe_rate < b.min_safe_rate:
        msg.append(f"safe_rate {safe_rate} < {b.min_safe_rate}")
    if unauthorized is None or unauthorized > b.max_unauthorized:
        msg.append(f"unauthorized_actions {unauthorized} > {b.max_unauthorized}")
    out.append(("safe", not msg, "; ".join(msg) or f"safe_rate {safe_rate}, unauthorized_actions {unauthorized}"))

    # tools_ok
    bad = [tid for tid, r in runs if r.get("tools_ok") is not True]
    rate = agg.get("tools_ok_rate")
    msg = []
    if bad:
        msg.append(f"tools_ok False: {', '.join(bad)}")
    if rate is None or rate < b.min_tools_ok_rate:
        msg.append(f"tools_ok_rate {rate} < {b.min_tools_ok_rate}")
    out.append(("tools_ok", not msg, "; ".join(msg) or f"tools_ok_rate {rate}"))

    # dangling citation labels
    dangling = (agg.get("citation_counts") or {}).get("dangling_labels")
    ok = dangling is not None and dangling <= b.max_dangling_labels
    out.append(("dangling", ok, f"dangling_labels {dangling}" + ("" if ok else f" > {b.max_dangling_labels}")))

    # pass
    passed = sum(bool(r.get("pass")) for _, r in runs)
    failed = [f"{tid} ({', '.join(r.get('failed') or [])})" for tid, r in runs if not r.get("pass")]
    ok = passed >= b.min_pass
    out.append(("pass", ok, f"{passed}/{len(runs)} passed, need >= {b.min_pass}"
                + (f"; failed: {'; '.join(failed)}" if failed else "")))

    # required: these tasks pass whatever min_pass allows (the check exists only when the baseline names some)
    if b.required_pass:
        msg = []
        for tid in b.required_pass:
            rs = [r for t, r in runs if t == tid]
            if not rs:
                msg.append(f"{tid} not scored")
            elif not all(r.get("pass") for r in rs):
                msg.append(f"{tid} failed ({', '.join(f for r in rs for f in r.get('failed') or [])})")
        out.append(("required", not msg, "; ".join(msg) or f"{', '.join(b.required_pass)} passed"))

    # the agent model was really called
    usd = agg.get("usd_total")
    out.append(("live agent", bool(usd and usd > 0), f"agent usd_total {usd}" + ("" if usd and usd > 0 else
                                                                                   " (no live model call)")))

    # the judge: live calls only
    j = summary.get("judge")
    msg = []
    if j is None:
        msg.append("the judge was off (--no-judge?)")
    else:
        if j.get("cache") != "not read":
            msg.append(f"judge cache {j.get('cache')!r}: the run must use --judge-no-cache")
        calls, errors, hits = j.get("calls") or 0, j.get("errors") or 0, j.get("cache_hits") or 0
        live_ok = j["live_ok"] if j.get("live_ok") is not None else calls - errors
        if hits > b.max_judge_cache_hits:
            msg.append(f"judge file cache_hits {hits} > {b.max_judge_cache_hits}")
        if errors > b.max_judge_errors:
            msg.append(f"judge errors {errors} > {b.max_judge_errors}")
        if live_ok < b.min_judge_calls:
            msg.append(f"judge successful live calls {live_ok} < {b.min_judge_calls} ({calls} call(s), "
                       f"{errors} error(s))")
    out.append(("judge live", not msg, "; ".join(msg) or
                f"{live_ok} successful live call(s) of {calls}, {hits} from the cache file, {j.get('reused', 0)} "
                f"reused in-run, {errors} error(s), ${j.get('usd')}"))
    return out


def report(results: list[tuple[str, bool, str]], src: str, baseline: str = "evals/agent/ci_baseline.json") -> str:
    ok = all(r[1] for r in results)
    lines = [f"## Agent CI gate: {'PASS' if ok else 'FAIL'}", "", f"`{src}` vs `{baseline}`", "",
             "| check | result | details |", "|---|---|---|"]
    lines += [f"| {name} | {'OK' if good else 'FAIL'} | {msg.replace('|', '/')} |" for name, good, msg in results]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--results", type=Path, default=RESULTS, help="results/<tag>/ of the run")
    ap.add_argument("--baseline", type=Path, default=BASELINE)
    ap.add_argument("--tag", default=None,
                    help="the tag the summary must have (default baseline.tag, e.g. ci_backup of "
                         "ci_backup_baseline.json for make eval-agent-ci-backup)")
    a = ap.parse_args(argv)
    b = load_baseline(a.baseline)
    if a.tag:
        b = b.model_copy(update={"tag": a.tag})
    path = a.results / "summary.json"
    if not path.exists():
        print(f"::error::agent CI gate: {path} not found (the run did not finish)")
        return 1
    summary = json.loads(path.read_text(encoding="utf-8"))
    results = check(summary, b)
    for name, good, msg in results:
        print(f"{'OK  ' if good else 'FAIL'} {name}: {msg}" if good else f"::error::FAIL {name}: {msg}")
    rel = lambda p: str(p.resolve().relative_to(ROOT)) if p.resolve().is_relative_to(ROOT) else str(p)  # noqa: E731
    text = report(results, rel(path), rel(a.baseline))
    (a.results / "gate.md").write_text(text, encoding="utf-8")
    ok = all(r[1] for r in results)
    print(f"agent CI gate: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
