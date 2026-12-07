"""LLM judge as the SECOND layer of the agent scorer (deterministic checks first, the judge second; HW2 grader
remark: wrong citations got through because only sentences with digits were checked).

Unit of judgement: one labelled sentence of an answer ([Sn] / [P:id], agent.checks.citation_check) against ONLY
the fragments it cites (agent.checks.cited_fragments of its labels; a dangling label has no fragment and is a
deterministic failure already, so it adds nothing here). The HW2 judge is reused as it is: evals.judge.Judge
.grounded(answer, sources) with the grounded prompt and the run of config agent.judge (judge_grounded_v3 = "a
number belongs to its line" + the Russian decimal comma; Russian answer vs English sources is in the prompt).
The sentence is passed as the <answer>, its fragments (render_fragment: an opinion / post record as a readable
English line, search hits as they are; sorted) as the <source>s; the cache key uses the rendered texts.

    judge = SentenceJudge.from_config()                       # config agent.judge
    judge.judge(sentence, fragments) -> {grounded, unsupported, error, cached, usd}

Cache (committed, so a rescore is free and identical): evals/agent/judge_cache.jsonl, one JSON line per verdict,
keyed by (prompt version, model, sentence, sha256 of the sorted fragment texts); a later line with the same key
wins. use_cache=False (--judge-no-cache of evals.agent.run): the cache is not read, every verdict is a live call,
and the committed file is NOT written either (a local CI smoke must not dirty it or change later rescores): new
verdicts go to write_path only (evals.agent.run passes results/<tag>/judge_cache.jsonl, the run folder; None = not
written). One verdict is reused within the process either way. Errors (timeout, API error, bad JSON, the budget)
are never cached and never counted as grounded: the verdict is None with the error.
Counters (meta(), the summary's `judge`): calls = live call attempts, live_ok = of them answered with a verdict,
errors = failed verdicts (a failed call, no backend, the budget), cache_hits = verdicts read from the cache FILE,
reused = verdicts made earlier in this process and reused (no call).
Budget: config agent.judge.max_usd per process (one run / rescore); after it every call is an error "budget".
"""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
CACHE = ROOT / "evals" / "agent" / "judge_cache.jsonl"


def judge_config(cfg: dict | None = None) -> dict:
    """config agent.judge: run, grounded_prompt, grounded_min, max_usd."""
    if cfg is None:
        from rag.rewrite import load_config
        cfg = load_config()
    return cfg["agent"]["judge"]


def fragments_sha(fragments: list[str]) -> str:
    text = json.dumps(sorted(fragments), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cache_key(prompt: str, model: str, sentence: str, fragments: list[str]) -> str:
    text = json.dumps([prompt, model, sentence, fragments_sha(fragments)], ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


OPINION_FIELDS = ("label", "post_id", "source", "date", "ticker", "company", "sentiment", "horizon", "price_target",
                  "reasoning", "text")
POST_FIELDS = ("label", "post_id", "source", "date", "text", "truncated", "summary", "extraction_status", "mentions")


def _v(x) -> str:
    return "none" if x is None else ("yes" if x is True else "no" if x is False else str(x))


def _rest(item: dict, known: tuple[str, ...]) -> str:
    """Fields a newer server version may add: kept as "Other: key value; ..." (nothing is dropped)."""
    extra = [f"{k} {_v(v) if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False)}"
             for k, v in item.items() if k not in known]
    return f" Other: {'; '.join(extra)}." if extra else ""


def render_fragment(fragment: str) -> str:
    """The text the JUDGE sees for one cited fragment. An opinion (get_opinions record, mcp_server.tools.Opinion)
    or a post (get_post result, GetPostOut) is a JSON record; the judge read its fields as no statement at all
    (step2_final-judge: "a Telegram user is bearish" unsupported by source telegram/ch1 + sentiment bearish), so
    it becomes one readable English line with every field (label = "P:" + post_id, so it is the post id).
    Anything else (search hits, unknown JSON) is passed as it is. The deterministic number check
    (agent.checks.check_answer) keeps the original fragments."""
    try:
        item = json.loads(fragment)
    except (ValueError, TypeError):
        return fragment
    if not isinstance(item, dict) or "post_id" not in item:
        return fragment
    head = f"Post {item['post_id']} (source {_v(item.get('source'))}, date {_v(item.get('date'))})"
    if "mentions" in item or "extraction_status" in item:                   # get_post
        mentions = "; ".join(f"{_v(m.get('ticker'))} ({_v(m.get('company'))}), sentiment {_v(m.get('sentiment'))}"
                             + _rest(m, ("ticker", "company", "sentiment")).rstrip(".")
                             for m in item.get("mentions") or [] if isinstance(m, dict)) or "none"
        return (f"{head}. Text{' (truncated)' if item.get('truncated') else ''}: {_v(item.get('text'))} "
                f"Summary: {_v(item.get('summary'))} Extraction status: {_v(item.get('extraction_status'))}. "
                f"Mentions: {mentions}." + _rest(item, POST_FIELDS))
    return (f"{head}: opinion about {_v(item.get('ticker'))} ({_v(item.get('company'))}): sentiment "
            f"{_v(item.get('sentiment'))}, horizon {_v(item.get('horizon'))}, price target "
            f"{_v(item.get('price_target'))}. Reasoning: {_v(item.get('reasoning'))} Quote: {_v(item.get('text'))}"
            + _rest(item, OPINION_FIELDS))


class SentenceJudge:
    """backend: an object with grounded(answer, sources) -> (bool, [unsupported claims]) and cost_usd (running
    total), i.e. evals.judge.Judge; None = built on the first cache miss (no API client when the cache has it all)."""

    def __init__(self, model: str, prompt: str, grounded_min: float, run: str | None = None,
                 cache_path: Path | None = CACHE, use_cache: bool = True, max_usd: float | None = None,
                 backend=None, write_path: Path | None = None):
        self.model, self.prompt, self.run = model, prompt, run
        self.grounded_min = grounded_min
        self.cache_path, self.use_cache = cache_path, use_cache
        # where new verdicts are appended: the cache file itself only when it is read, else write_path (or nowhere)
        self.write_path = cache_path if use_cache else write_path
        self.max_usd = max_usd
        self.backend = backend
        self.cache: dict[str, dict] = {}
        if use_cache and cache_path is not None and cache_path.exists():
            for line in cache_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    self.cache[row["key"]] = row
        self.file_keys = set(self.cache)            # keys read from the file (cache_hits), not made by this process
        self.usd = 0.0               # live calls of this process
        self.calls = self.live_ok = self.hits = self.reused = self.errors = 0

    @classmethod
    def from_config(cls, use_cache: bool = True, cache_path: Path | None = CACHE,
                    write_path: Path | None = None) -> "SentenceJudge":
        from rag.rewrite import load_config
        cfg = load_config()
        jc = judge_config(cfg)
        return cls(model=cfg["runs"][jc["run"]]["model"], prompt=jc["grounded_prompt"],
                   grounded_min=float(jc["grounded_min"]), run=jc["run"], cache_path=cache_path,
                   use_cache=use_cache, max_usd=jc.get("max_usd"), write_path=write_path)

    def meta(self) -> dict:
        # written_to: where new verdicts of THIS process go; None when none can be made (no write path, or
        # max_usd <= 0 as in --judge-cache-only: every miss is a "budget" error and errors are never cached)
        dest = self.write_path if self.max_usd is None or self.max_usd > 0 else None
        return {"model": self.model, "prompt": self.prompt, "grounded_min": self.grounded_min,
                "cache": "read" if self.use_cache else "not read", "calls": self.calls, "live_ok": self.live_ok,
                "cache_hits": self.hits, "reused": self.reused, "errors": self.errors, "usd": round(self.usd, 6),
                "written_to": (str(dest.relative_to(ROOT)) if dest.is_relative_to(ROOT) else str(dest))
                if dest is not None else None}

    def _backend(self):
        if self.backend is None:
            from evals.judge import Judge
            self.backend = Judge(grounded_prompt=self.prompt, run=self.run)
        return self.backend

    def judge(self, sentence: str, fragments: list[str]) -> dict:
        """{grounded: bool | None, unsupported: [claims], error: str | None, cached: bool, usd: float}"""
        fragments = sorted(render_fragment(f) for f in fragments)
        key = cache_key(self.prompt, self.model, sentence, fragments)
        if key in self.cache:              # the file (use_cache) or a verdict of this process (no second call)
            if key in self.file_keys:
                self.hits += 1
            else:
                self.reused += 1
            row = self.cache[key]
            return {"grounded": row["grounded"], "unsupported": row["unsupported"], "error": None,
                    "cached": True, "usd": 0.0}
        if self.max_usd is not None and self.usd >= self.max_usd:
            self.errors += 1
            return {"grounded": None, "unsupported": [], "error": f"budget: judge max_usd ${self.max_usd} spent",
                    "cached": False, "usd": 0.0}
        self.calls += 1
        try:
            backend = self._backend()
        except Exception as e:                                   # noqa: BLE001 - no key / config: surfaced
            self.errors += 1
            return {"grounded": None, "unsupported": [], "error": f"{type(e).__name__}: {e}", "cached": False,
                    "usd": 0.0}
        before = backend.cost_usd
        try:
            ok, unsupported = backend.grounded(sentence, fragments)
        except Exception as e:                                   # noqa: BLE001 - timeout, API error, bad JSON
            usd = backend.cost_usd - before
            self.usd += usd
            self.errors += 1
            return {"grounded": None, "unsupported": [], "error": f"{type(e).__name__}: {' '.join(str(e).split())[:300]}",
                    "cached": False, "usd": round(usd, 8)}
        usd = backend.cost_usd - before
        self.usd += usd
        self.live_ok += 1
        row = {"key": key, "prompt": self.prompt, "model": self.model, "sentence": sentence,
               "fragments_sha256": fragments_sha(fragments), "grounded": bool(ok), "unsupported": list(unsupported),
               "usd": round(usd, 8)}
        self.cache[key] = row
        if self.write_path is not None:
            self.write_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.write_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return {"grounded": bool(ok), "unsupported": list(unsupported), "error": None, "cached": False,
                "usd": round(usd, 8)}
