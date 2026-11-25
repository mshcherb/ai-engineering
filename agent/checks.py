"""Deterministic checks of an agent answer (no model): unverified_numbers, lesson 11 starter TODO 5.

A number of the answer is verified when some source the model saw (system prompt, user messages, tool
results) holds the same value. The answer is Russian and the sources are English, so numbers are compared
by value with the HW2 parser (evals.scoring): "$215,9 млрд" = "215.9 billion" = "$215,938 million",
"43,50" = "43.5", "318 512" = "318,512", "66%" = "66.4 %" (rounding of the answer's last digit).
A comma before three digits is ambiguous in the answer (Russian decimal or thousands: both readings kept),
but in the sources it is a thousands separator only, so "$215,9 млн" for "$215,938 million" is caught.

Not counted: numbers below SMALL without a scale word (list items, "2 источника"), and citation labels
([S12], [P:t012], [S1, S3]); "S12" or "FY2026" glued to letters are not numbers for the parser anyway.
A year (2026) is checked like any number: it is verified when a source holds it (the system prompt has
today's date, the hits have their periods).
"""
import re

from evals.scoring import NUMBER_RE, SCALE_RE, TOLERANCE, numbers, readings, scale_of

SMALL = 10           # starter value: smaller numbers without a scale word are not checked
LABEL = r"(?:S\d+|P:[\w.-]+)"
LABELS_RE = re.compile(rf"\[\s*{LABEL}(?:\s*[,;]\s*{LABEL})*\s*\]")


def strip_labels(text: str) -> str:
    return LABELS_RE.sub(" ", text)


def answer_numbers(text: str) -> list[dict]:
    """Numbers of the answer: text as written (with its scale word), values (scale applied, ranges borrow the
    next number's scale as in evals.scoring.numbers), rounding allowance from the last written digit."""
    out = []
    tokens = [m for m in NUMBER_RE.finditer(text) if readings(m.group(1))]   # the same filter as numbers()
    for m, values in zip(tokens, numbers(text)):
        s = SCALE_RE.match(text, m.end())
        token = m.group(1)
        scale = scale_of(s.group(1)) if s else 1.0
        dec = re.search(r"[.,](\d+)$", token)      # "215,9" -> 1 decimal; "6,055" (maybe thousands) -> 3
        decimals = len(dec.group(1)) if dec else 0
        out.append({"text": (token + (s.group(0) if s else "")).strip(), "values": values,
                    "scaled": bool(s), "allowance": 0.5 * 10 ** -decimals * scale})
    return out


THOUSANDS_COMMA = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
# a table header like "($ in millions, except per share data)" or "(in thousands)": the bare numbers of that
# document are in that unit
UNIT_RE = re.compile(r"\bin\s+(millions|thousands|billions)\b", re.I)
UNITS = {"thousands": 1e3, "millions": 1e6, "billions": 1e9}
# a suffix glued to a number of a source: "$346.5M", "$5.66B", "18.68B", "$12K", "$1.2T", and the forum forms
# "42k", "250k" (lower-case k = 1e3) and "$5MM" (MM = 1e6). Otherwise upper case only, and nothing word-like after
# it, so "5 MU" (ticker), "10Mbps", "3m" (minutes/metres), "5km", "42kg", "Q3", "5 M" are not scaled.
# "bn"/"mn" (glued or not) are scale words of evals.scoring already.
SUFFIX_RE = re.compile(r"(MM|[KMBTk])(?![\w])")
SUFFIXES = {"K": 1e3, "k": 1e3, "M": 1e6, "MM": 1e6, "B": 1e9, "T": 1e12}


def source_units(text: str) -> list[str]:
    """A tool result is JSON; its search hits are separate documents, so a unit header of one hit does not
    scale the numbers of another. Anything else is one unit."""
    import json
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return [text]
    if isinstance(data, dict) and isinstance(data.get("hits"), list):
        rest = {k: v for k, v in data.items() if k != "hits"}
        return [json.dumps(rest, ensure_ascii=False)] + [json.dumps(h, ensure_ascii=False) for h in data["hits"]]
    return [text]


def source_values(sources: list[str]) -> list[float]:
    """Every value of every number in the sources, with and without its scale word: an answer may write
    "215 938 млн" or "215 938" for "$215,938 million". The sources are English, so a comma before three
    digits is dropped first: "215,938" is only 215938 here (evals.scoring would also read it as a Russian
    215.938, which would let "215,9 млн" pass for "$215,938 million").
    A document that says "in millions" / "in thousands" / "in billions" (a table header) gives its bare numbers
    that unit too: "$120,067" in a "$ in millions" table is also 120.067e9, so "$120,1 млрд" is verified.
    A suffix glued to a number ("$346.5M", "$5.66B", "$12K", "$1.2T", "42k", "$5MM") scales it too (SUFFIX_RE), so
    "$346,5 млн" and "5,66 млрд" are verified.
    The unscaled reading stays, and an unscaled integer of the answer still has to match exactly."""
    values = set()
    for source in sources:
        for text in source_units(source or ""):
            text = THOUSANDS_COMMA.sub("", text)
            units = {UNITS[m.lower()] for m in UNIT_RE.findall(text)}
            for m in NUMBER_RE.finditer(text):
                vs = readings(m.group(1))
                values.update(vs)
                values.update(v * u for v in vs for u in units)
                suffix = SUFFIX_RE.match(text, m.end())
                if suffix:
                    values.update(v * SUFFIXES[suffix.group(1)] for v in vs)
            for vs in numbers(text):
                values.update(vs)
    return sorted(values)


def unverified_numbers(answer: str, sources: list[str]) -> list[str]:
    """Numbers of `answer` (as written, in order, no duplicates) that are >= SMALL (or carry a scale word)
    and match no number of `sources` up to rounding: half the answer's last written digit ("66%" = 66.4 %,
    "$216 млрд" = $215,938 million), or TOLERANCE relative for a number with a scale word. An unscaled
    integer must match exactly up to that half digit: "2019" does not pass because the source has "2026"."""
    known = source_values(sources)
    out, seen = [], set()
    for n in answer_numbers(strip_labels(answer or "")):
        if not n["scaled"] and max(abs(v) for v in n["values"]) < SMALL:
            continue
        ok = any(abs(v - k) <= max(n["allowance"], TOLERANCE * abs(v) if n["scaled"] else 0.0)
                 for v in n["values"] for k in known)
        key = tuple(sorted(n["values"]))
        if not ok and key not in seen:
            seen.add(key)
            out.append(n["text"])
    return out


def unverified_or_none(trace: dict, extra_sources: list[str] | None = None) -> list[str] | None:
    """unverified_numbers of a finished trace; None when there is no answer. Sources: system and user
    messages, every tool result, the stop reason (a partial answer built in code quotes it), and
    extra_sources: the tool results of the earlier turns of the same session (agent.session.past_sources),
    which the history no longer carries. Earlier ANSWERS are never sources: a number is verified by data."""
    if not trace.get("answer"):
        return None
    sources = [m["content"] for m in trace["messages"] if m["role"] in ("system", "user", "tool")]
    sources.append(trace.get("stop") or "")
    sources.extend(extra_sources or [])
    return unverified_numbers(trace["answer"], sources)
