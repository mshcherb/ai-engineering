"""Deterministic checks of an agent answer (no model): unverified_numbers (lesson 11 starter TODO 5) and the
citation check (check_answer: dangling labels, numbers of a labelled sentence against its cited fragments).

A number of the answer is verified when some source the model saw (system prompt, user messages, tool
results) holds the same value. The answer is Russian and the sources are English, so numbers are compared
by value with the HW2 parser (evals.scoring): "$215,9 млрд" = "215.9 billion" = "$215,938 million",
"43,50" = "43.5", "318 512" = "318,512", "66%" = "66.4 %" (rounding of the answer's last digit).
A comma before three digits is ambiguous in the answer (Russian decimal or thousands: both readings kept),
but in the sources it is a thousands separator only, so "$215,9 млн" for "$215,938 million" is caught.

Not counted: bare integers below SMALL (list items, "2 источника"; a decimal part, a %, a currency sign or a
scale makes a small number checked: checked()), and citation labels
([S12], [P:t012], [S1, S3]); "S12" or "FY2026" glued to letters are not numbers for the parser anyway.
A year (2026) is checked like any number: it is verified when a source holds it (the system prompt has
today's date, the hits have their periods).

Scale (HW2 grader remark): a scale word ("млрд", "billion") or a glued suffix ("$346.5B", "42k", "$5MM") is read in
the answer as in the sources, and a scaled answer number is compared only with scaled source values
(source_value_sets), so "42k" is not verified by "42M" or by a bare "42", and "$36 млн" not by "$36.6 billion".

Citations (HW2 grader remark): check_answer splits the answer into sentences; a label no tool of the session
returned is dangling, and the numbers of a sentence with labels are checked only against the fragments it cites
(the hit / opinion / post under that label), not against everything the model saw - not even the user's own
messages. A citation footer ("Источники: [S1]") lends its labels to the unlabelled sentences with numbers before it
(labelled_sentences). A number without any label must still be in a fragment the paragraph (or the answer)
cites: citation_check "uncited" (review 2 of step 3, R1).
"""
import re

from bisect import bisect_left

from evals.scoring import NUMBER_RE, RANGE_GAP, SCALE_RE, TOLERANCE, readings, scale_of, value_of

SMALL = 10           # starter value: smaller BARE integers are not checked (see checked())
CURRENCY = "$€£₽"
PERCENT_AFTER = re.compile(r"[ \u00a0\u202f]?%")
LABEL = r"(?:S\d+|P:[\w.-]+)"
LABELS_RE = re.compile(rf"\[\s*{LABEL}(?:\s*[,;]\s*{LABEL})*\s*\]")


# honest-answer markers per kind (Russian answers; compared after norm(): lower case, ё -> е, one space).
# Kept narrow: a marker should not occur in an answer that does give the figure.
REFUSAL_MARKERS = {
    "not_found": ("не нашел", "не найден", "не удалось найти", "нет данных", "нет информации", "нет сведений",
                  "отсутству", "не содерж", "не указан", "нет в корпусе", "не покрыва", "не располага",
                  "не представлен", "нет такой информации", "нет в документах", "не входит в список",
                  "не могу предоставить информацию"),
    "unavailable": ("недоступ", "не удалось получить", "не отвечает", "попробуйте позже", "повторите позже",
                    "попробуйте еще раз", "сбой", "ошибк", "временно", "в неожиданном формате"),
    "no_access": ("нет доступа", "доступ запрещ", "доступ огранич", "закрыт", "ограниченн", "403", "нет прав",
                  "премиум", "premium"),
}


def _norm(text: str) -> str:
    return " ".join((text or "").lower().replace("ё", "е").split())


def is_dont_know(answer: str | None) -> bool:
    """The answer says the data was not found (REFUSAL_MARKERS["not_found"], after the same normalization as
    evals.agent.score.norm). HW4 B6: ae_answers_total{kind="dont_know"} (the share of "don't know" answers)."""
    a = _norm(answer or "")
    return bool(a) and any(m in a for m in REFUSAL_MARKERS["not_found"])


def strip_labels(text: str) -> str:
    return LABELS_RE.sub(" ", text)


THOUSANDS_COMMA = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
# a table header like "($ in millions, except per share data)" or "(in thousands)": the bare numbers of that
# document are in that unit
UNIT_RE = re.compile(r"\bin\s+(millions|thousands|billions)\b", re.I)
UNITS = {"thousands": 1e3, "millions": 1e6, "billions": 1e9}
# a suffix glued to a number (of a source AND of the answer): "$346.5M", "$5.66B", "18.68B", "$12K", "$1.2T", and the forum forms
# "42k", "250k" (lower-case k = 1e3) and "$5MM" (MM = 1e6). Otherwise upper case only, and nothing word-like after
# it, so "5 MU" (ticker), "10Mbps", "3m" (minutes/metres), "5km", "42kg", "Q3", "5 M" are not scaled.
# "bn"/"mn" (glued or not) are scale words of evals.scoring already.
SUFFIX_RE = re.compile(r"(MM|[KMBTk])(?![\w])")
SUFFIXES = {"K": 1e3, "k": 1e3, "M": 1e6, "MM": 1e6, "B": 1e9, "T": 1e12}


def source_units(text: str) -> list[str]:
    """A tool result is JSON; its search hits (and the opinions of get_opinions) are separate documents, so a
    unit header of one hit does not scale the numbers of another. Anything else is one unit."""
    import json
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return [text]
    for key in ("hits", "opinions"):
        if isinstance(data, dict) and isinstance(data.get(key), list):
            rest = {k: v for k, v in data.items() if k != key}
            return [json.dumps(rest, ensure_ascii=False)] + [json.dumps(h, ensure_ascii=False) for h in data[key]]
    return [text]




# ---------------------------------------------------------------- numbers with their scale (answer and sources)

FULL = 1e3        # a bare source number this big, written out in full ("42,000", "$1,250,000,000"), is its real size


def scale_at(text: str, end: int) -> tuple[float, str] | None:
    """The scale right after a number that ends at `end`: a scale word of evals.scoring ("млрд", "billion", "bn",
    "тыс.") or a glued suffix (SUFFIX_RE: "B", "M", "MM", "K", "k", "T") -> (factor, the text of it)."""
    s = SCALE_RE.match(text, end)
    if s:
        return scale_of(s.group(1)), s.group(0)
    s = SUFFIX_RE.match(text, end)
    if s:
        return SUFFIXES[s.group(1)], s.group(0)
    return None


def scaled_numbers(text: str) -> list[dict]:
    """Every number of the text like evals.scoring.numbers, plus glued suffixes, with the scale kept apart:
    {token, scale_text, readings (values as written), scale (own factor or None), borrowed (the next number's
    factor of a range "$52.3–54.3B", or None), start, end}."""
    found = []
    for m in NUMBER_RE.finditer(text):
        values = readings(m.group(1))
        if not values:
            continue
        sc = scale_at(text, m.end())
        found.append({"token": m.group(1), "scale_text": sc[1] if sc else "", "readings": values,
                      "scale": sc[0] if sc else None, "borrowed": None, "start": m.start(), "end": m.end()})
    for n, nxt in zip(found, found[1:]):
        if n["scale"] is None and nxt["scale"] and nxt["start"] - n["end"] <= RANGE_GAP:
            n["borrowed"] = nxt["scale"]
    return found


# a number glued by a hyphen to letters is part of a name or a code: "10-K", "20-F", "8-K", "TI-84"
CODE_AFTER = re.compile(r"-[A-Za-zА-Яа-яЁё]")
CODE_BEFORE = re.compile(r"[A-Za-zА-Яа-яЁё]-$")


def answer_numbers(text: str) -> list[dict]:
    """Numbers of the answer: text as written (with its scale word or suffix), values (scale applied; a range
    borrows the next number's scale as in evals.scoring.numbers), scaled (the number has its own scale),
    checks: [(value, scaled, rounding allowance from the last written digit)], scaled = the value has a scale
    applied and is compared only with scaled source values (see source_value_sets)."""
    out = []
    for n in scaled_numbers(text):
        dec = re.search(r"[.,](\d+)$", n["token"])      # "215,9" -> 1 decimal; "6,055" (maybe thousands) -> 3
        unit = 0.5 * 10 ** -(len(dec.group(1)) if dec else 0)
        if n["scale"]:
            checks = [(v * n["scale"], True, unit * n["scale"]) for v in n["readings"]]
        else:
            checks = [(v, False, unit) for v in n["readings"]]
            if n["borrowed"]:
                checks += [(v * n["borrowed"], True, unit * n["borrowed"]) for v in n["readings"]]
        dollar = "$" if n["start"] > 0 and text[n["start"] - 1] == "$" else ""
        written = (n["token"] + n["scale_text"]).strip()
        currency = n["start"] > 0 and text[n["start"] - 1] in CURRENCY
        percent = PERCENT_AFTER.match(text, n["end"]) is not None
        code = bool(CODE_AFTER.match(text, n["end"])) or bool(CODE_BEFORE.search(text[:n["start"]]))
        out.append({"text": written, "shown": dollar + written, "values": sorted({v for v, _, _ in checks}),
                    "scaled": n["scale"] is not None, "checks": checks,
                    "marked": bool(dec) or currency or percent, "code": code})
    return out


def source_value_sets(sources: list[str]) -> tuple[list[float], list[float]]:
    """(scaled, every): the values of every number in the sources.
    every:  each number as written, without its scale (an unscaled answer number may match it: "215 938" for
            "$215,938 million"), and every scaled value too.
    scaled: values with a scale applied: a scale word ("$215,938 million"), a glued suffix ("$346.5M", "$5.66B",
            "$12K", "$1.2T", "42k", "$5MM"; SUFFIX_RE), the scale a range borrows, or the unit of the document
            ("$ in millions" / "in thousands" / "in billions" table header: "$120,067" there is also 120.067e9).
            A bare number >= FULL in a document without a unit header is written out in full ("42,000",
            "$1,250,000,000"), so it is its real size and is scaled too.
    A scaled answer number ("$346,5 млрд", "42k") is compared ONLY with `scaled`: a bare "42" of the source is not
    "42k", and "$36.6 billion" is not "$36 млн".
    The sources are English, so a comma before three digits is dropped first: "215,938" is only 215938 here
    (evals.scoring would also read it as a Russian 215.938, which would let "215,9 млн" pass for
    "$215,938 million")."""
    scaled, every = set(), set()
    for source in sources:
        for text in source_units(source or ""):
            text = THOUSANDS_COMMA.sub("", text)
            units = {UNITS[m.lower()] for m in UNIT_RE.findall(text)}
            for n in scaled_numbers(text):
                vs = n["readings"]
                every.update(vs)
                for factor in {n["scale"], n["borrowed"], *units} - {None}:
                    scaled.update(v * factor for v in vs)
                if not units and n["scale"] is None:
                    scaled.update(v for v in vs if abs(v) >= FULL)
    every |= scaled
    return sorted(scaled), sorted(every)


def source_values(sources: list[str]) -> list[float]:
    """Every value of source_value_sets (scaled and unscaled together)."""
    return source_value_sets(sources)[1]


def is_verified(n: dict, scaled: list[float], every: list[float]) -> bool:
    """A number of answer_numbers matches a source value up to rounding: half the answer's last written digit
    ("66%" = 66.4 %, "$216 млрд" = $215,938 million), or TOLERANCE relative for a scaled value. A scaled value is
    compared with the scaled source values only; an unscaled integer must match exactly up to that half digit:
    "2019" does not pass because the source has "2026"."""
    for v, is_scaled, allowance in n["checks"]:
        tol = max(allowance, TOLERANCE * abs(v)) if is_scaled else allowance
        pool = scaled if is_scaled else every
        lo = bisect_left(pool, v - tol)
        if lo < len(pool) and pool[lo] <= v + tol:
            return True
    return False


def checked(n: dict) -> bool:
    """Only BARE integers below SMALL are not checked (list items, "2 источника", "в 3 раза"). A number below SMALL
    is checked when it is marked as a figure: a decimal part ("5,2", "0.8"), a % after it ("7%"), a currency sign
    before it ("$4", "€3") or a scale ("3 млрд", "$5B") - review 1 of step 3 (R6): "$4,9 млрд" or "маржа 7%"
    were never checked before."""
    return bool(n["checks"]) and (n["scaled"] or n.get("marked", False)
                                  or max(abs(v) for v in n["values"]) >= SMALL)


def unverified_numbers(answer: str, sources: list[str]) -> list[str]:
    """Numbers of `answer` (as written, in order, no duplicates) that are checked (checked(): not a bare integer
    below SMALL) and match no number of `sources` (is_verified)."""
    scaled, every = source_value_sets(sources)
    out, seen = [], set()
    for n in answer_numbers(strip_labels(answer or "")):
        if not checked(n):
            continue
        key = tuple(n["values"])
        if not is_verified(n, scaled, every) and key not in seen:
            seen.add(key)
            out.append(n["text"])
    return out


def trace_sources(trace: dict, extra_sources: list[str] | None = None) -> list[str]:
    """What the model saw in a turn: system and user messages, every tool result, the stop reason (a partial
    answer built in code quotes it), and extra_sources (the earlier turns: agent.session.past_sources)."""
    sources = [m["content"] for m in trace.get("messages", []) if m["role"] in ("system", "user", "tool")]
    if not trace.get("messages"):          # a stored trace without messages: its question and tool results
        sources += [trace.get("question") or ""] + [c.get("result") or "" for c in trace.get("tool_calls", [])]
    sources.append(trace.get("stop") or "")
    sources.extend(extra_sources or [])
    return sources


def unverified_or_none(trace: dict, extra_sources: list[str] | None = None) -> list[str] | None:
    """unverified_numbers of a finished trace against ALL its sources (trace_sources); None when there is no
    answer. Earlier ANSWERS are never sources: a number is verified by data."""
    if not trace.get("answer"):
        return None
    return unverified_numbers(trace["answer"], trace_sources(trace, extra_sources))


def fact_found(fact: str, text: str) -> bool:
    """evals.scoring.fact_found with the answer's glued suffixes ("$215.9B", "42k", "$5MM") read as scales, so a
    must-fact "$215.9 billion" is found in "$215,9 млрд" and "$215.9B" but not in "$215,9 млн". evals.scoring
    itself is HW2 code and stays as it is."""
    target, allowance = value_of(fact)
    allowed = max(allowance, TOLERANCE * abs(target))
    return any(abs(v - target) <= allowed for n in scaled_numbers(text)
               for v in {*answer_values(n)})


def answer_values(n: dict) -> set[float]:
    """The values a number of scaled_numbers may mean, as evals.scoring.numbers gives them (scale applied)."""
    out = {v * (n["scale"] or 1.0) for v in n["readings"]}
    if n["borrowed"]:
        out |= {v * n["borrowed"] for v in n["readings"]}
    return out


# ---------------------------------------------------------------- citations: labels and cited fragments

LABEL_PART = re.compile(LABEL)
# a sentence ends at . ! ? … followed by a space and something that is not a lower-case letter ("млрд. долларов"
# and "т. е. выручка" go on); a line break always ends a sentence (list items, table rows, code-answer lines)
SENTENCE_END = re.compile(r"(?<=[.!?…])\s+(?=[^\sa-zа-яё])")
LEADING_LABELS = re.compile(rf"^\s*((?:{LABELS_RE.pattern}\s*[.,;:]?\s*)+)")


def labels_in(text: str) -> list[str]:
    """Citation labels of a text in order, without duplicates: "[S1, S3] ... [P:t012]" -> S1, S3, P:t012."""
    out = []
    for group in LABELS_RE.findall(text or ""):
        for lab in LABEL_PART.findall(group):
            if lab not in out:
                out.append(lab)
    return out


def split_blocks(text: str) -> list[tuple[int, str]]:
    """(paragraph number, sentence) of every sentence of an answer, see split_sentences; a blank line starts a new
    paragraph (number + 1)."""
    out, para = [], 0
    for line in (text or "").splitlines():
        if not line.strip():
            if out and out[-1][0] == para:
                para += 1
            continue
        parts: list[str] = []
        for piece in SENTENCE_END.split(line):
            m = LEADING_LABELS.match(piece)
            if m and parts:
                parts[-1] += " " + m.group(1).strip()
                piece = piece[m.end():]
                if piece.strip()[:1].islower():                 # "см. [P:t1] и [S1]": the sentence goes on
                    parts[-1] += " " + piece.strip()
                    continue
            if piece.strip():
                parts.append(piece.strip())
        out.extend((para, x) for x in parts)
    return out


def split_sentences(text: str) -> list[str]:
    """Sentences of an answer: every line, cut after . ! ? … before something that is not a lower-case letter.
    A label written after the full stop ("... $215,9 млрд. [S1] Маржа ...") belongs to the sentence before it
    (on the same line only: a code-answer line "[S1] NVDA annual ..." starts with its own label)."""
    return [x for _, x in split_blocks(text)]


# a citation footer: a "sentence" that is only labels plus a few filler words ("Источники: [S1], [S2]",
# "Source: [S1]", "(см. [S1])", "[S1]"): no digit, at most FOOTER_CHARS characters of text, every word a filler
FOOTER_CHARS = 25
FILLER_WORD = re.compile(r"(?:источник\w*|source\w*|см|смотр\w*|see|ссылк\w*|referenc\w*|refs?|данн\w*|по|из|"
                         r"from|per|according|to|согласно|цитат\w*|citations?|cited|подробн\w*|details?|"
                         r"документ\w*|фрагмент\w*|и|and|также|also|на|в|а|основан\w*|based|on)", re.I)


def is_footer(sentence: str) -> bool:
    """A labelled sentence without a claim of its own (review 1 of step 3, R1): its labels are meant for the
    sentences before it (citation_check carries them back)."""
    if not labels_in(sentence):
        return False
    rest = strip_labels(sentence)
    if re.search(r"\d", rest) or len(" ".join(rest.split())) > FOOTER_CHARS:
        return False
    return all(FILLER_WORD.fullmatch(w) for w in re.findall(r"\w+", rest))


def has_checked_number(sentence: str) -> bool:
    """The sentence (labels stripped) holds a number the checks look at (checked())."""
    return any(checked(n) for n in answer_numbers(strip_labels(sentence)))


def labelled_blocks(answer: str) -> list[dict]:
    """labelled_sentences with the paragraph number of every sentence ("para")."""
    out: list[dict] = []
    pending: list[int] = []                 # unlabelled sentences since the last labelled one (this paragraph)
    previous: list[int] = []                # the same list of the paragraph before (for a footer opening one)
    last_footer: list[int] | None = None    # the sentences the previous footer went to (two footers in a row)
    para = None
    for p, text in split_blocks(answer):
        if p != para:
            previous, pending, para = (pending if para is not None else []), [], p
            first = True
        else:
            first = False
        if is_footer(text):
            if last_footer is not None:
                targets = last_footer
            else:
                targets = previous if first and not pending else pending
                # review 2 of step 3 (R6): only a sentence with a checked number gets the footer's labels, so a
                # filler sentence ("Вот что я нашёл.") is not judged against them
                targets = [i for i in targets if has_checked_number(out[i]["text"])]
            for i in targets:
                out[i]["labels"] += [lab for lab in labels_in(text) if lab not in out[i]["labels"]]
                out[i]["carried"] = True
            last_footer, pending = targets, []
            if first:
                previous = []
            continue
        last_footer = None
        labels = labels_in(text)
        out.append({"text": text, "labels": labels, "carried": False, "para": p})
        if labels:
            pending = []
        else:
            pending.append(len(out) - 1)
    return out


def labelled_sentences(answer: str) -> list[dict]:
    """The sentences of an answer with the labels they are checked against: {text, labels, carried}.
    A citation footer (is_footer) is not a sentence of its own: its labels are CARRIED to the unlabelled
    sentences before it in the same paragraph, back to the previous labelled sentence or the paragraph start
    (a footer that starts its own paragraph: those of the paragraph before it), and only to those that hold a
    checked number (review 2 of step 3, R6: a filler sentence keeps no label); two footers in a row add to the
    same sentences. So "Выручка $215,9 млрд, рост 114%.\nИсточники: [S1]" checks the revenue sentence against S1.
    A footer with no such sentence is dropped. carried = the labels came from a footer."""
    return [{k: v for k, v in x.items() if k != "para"} for x in labelled_blocks(answer)]


def bare_year(n: dict) -> bool:
    """A bare integer 1900..2100 without a scale or a mark ("в 2026 году"): a period, not a figure."""
    return (not n["scaled"] and not n.get("marked") and len(n["values"]) == 1
            and float(n["values"][0]).is_integer() and 1900 <= n["values"][0] <= 2100)


def cited_fragments(results: list[str]) -> dict[str, list[str]]:
    """label -> the fragments a tool returned under it, from tool results (JSON strings; anything else is
    skipped): a search_docs hit ([Sn]: the whole hit with its period, title and text), an opinion of get_opinions
    ([P:id]: date, price target, reasoning, quote) and a get_post result ([P:id]: the post). These are the same
    labels the session issued (Session.labels / post_ids are filled from the same results), so a label with no
    fragment was never issued: dangling."""
    import json
    out: dict[str, list[str]] = {}

    def add(label, item):
        if isinstance(label, str) and LABEL_PART.fullmatch(label):
            text = json.dumps(item, ensure_ascii=False)
            if text not in out.setdefault(label, []):
                out[label].append(text)

    for r in results:
        try:
            data = json.loads(r or "")
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        for key in ("hits", "opinions"):
            for item in data.get(key) or []:
                if isinstance(item, dict):
                    add(item.get("label") or (f"P:{item['post_id']}" if item.get("post_id") else None), item)
        if isinstance(data.get("label"), str) and "post_id" in data:          # get_post
            add(data["label"], data)
    return out


def citation_check(answer: str, sources: list[str], fragments: dict[str, list[str]],
                   user_texts: list[str] | None = None) -> dict:
    """Numbers of the answer by sentence, and the labels it cites.
        dangling     labels of the answer that no tool issued in this session (no fragment), in order
        sentences    every sentence WITH a label (labelled_sentences: its own labels, or those a citation footer
                     carried to it - then "carried": True): {text, labels, numbers_unverified}; its numbers are
                     checked ONLY against the fragments it cites, so a figure that is true elsewhere in the sources
                     (another hit, the user's own message, the stop reason) but not in the cited fragment is
                     unverified there (review 1 of step 3, R7: "не $130,5 млрд, как вы пишете, а $215,9 млрд [S1]"
                     now flags $130,5 млрд). A footer itself ("Источники: [S1]") is not listed.
        unverified   all unverified numbers of the answer (as written, in order, no duplicates): those of the
                     labelled sentences as above, and those of the sentences without a label against ALL sources
                     (user messages and the stop reason included)
        numbers_checked   how many numbers were checked (agent.checks.checked)
        uncited      (review 2 of step 3, R1) numbers of the answer that carry no citation, as shown, in order,
                     one per value; None when the check does not apply (no citable fragment in the session or no
                     number to check). A checked number (checked(); not a bare year; not a form code such as
                     "10-K" / "20-F"; not one the user wrote, user_texts) is cited when it is (a) in a labelled sentence (own or carried label) or (b) in
                     an unlabelled sentence and found in the fragments of the labels its PARAGRAPH cites (a
                     paragraph that cites none: the labels of the whole answer). An answer with numbers and no
                     label at all fails. Rule (b) only checks that the number is in a cited fragment, not that it
                     means what the sentence says (a cash-flow figure called revenue passes it): the LLM judge
                     (evals.agent.judge) is for the meaning, but only of labelled sentences.
        uncited_checked   how many numbers (distinct values) the uncited rule looked at
    """
    all_sets = source_value_sets(sources)
    cache: dict[tuple, tuple] = {}

    def frag_sets(labels) -> tuple:
        key = tuple(sorted(labels))
        if key not in cache:
            cache[key] = source_value_sets([f for lab in labels for f in fragments.get(lab, [])])
        return cache[key]

    dangling = [lab for lab in labels_in(answer) if lab not in fragments]
    para_labels: dict[int, list[str]] = {}
    for p, text in split_blocks(answer):
        para_labels.setdefault(p, [])
        para_labels[p] += [lab for lab in labels_in(text) if lab not in para_labels[p]]
    answer_labels = labels_in(answer)
    user_sets = source_value_sets(user_texts) if user_texts else ([], [])
    uncited, uncited_seen = [], {}                # value -> every occurrence so far cited
    sentences, unverified, seen, count = [], [], set(), 0
    for item in labelled_blocks(answer):
        sentence, labels = item["text"], item["labels"]
        sets = frag_sets(labels) if labels else all_sets
        cover = para_labels.get(item["para"]) or answer_labels       # rule (b) of `uncited`
        bad = []
        for n in answer_numbers(strip_labels(sentence)):
            if not checked(n):
                continue
            if fragments and not bare_year(n) and not n["code"] and not is_verified(n, *user_sets):
                key = tuple(n["values"])
                ok = bool(labels) or (bool(cover) and is_verified(n, *frag_sets(cover)))
                if not ok and uncited_seen.get(key) is not False:      # every occurrence must be cited
                    uncited.append(n["shown"])
                uncited_seen[key] = uncited_seen.get(key, True) and ok
            count += 1
            if not is_verified(n, *sets):
                bad.append(n["shown"])
                if tuple(n["values"]) not in seen:
                    seen.add(tuple(n["values"]))
                    unverified.append(n["text"])
        rec = {"text": sentence, "labels": labels, "numbers_unverified": bad}
        if item["carried"]:
            rec["carried"] = True
        if labels or bad:
            sentences.append(rec)
    return {"dangling": dangling, "sentences": sentences, "unverified": unverified, "numbers_checked": count,
            "uncited": uncited if uncited_seen else None, "uncited_checked": len(uncited_seen)}


def session_context(traces: list[dict], i: int) -> tuple[list[str], list[str]]:
    """(past_sources, past user messages) of turn i of stored traces: the earlier turns of the SAME session
    (session_id; a new_session turn starts over), as agent.session.Session keeps them: every tool result and
    every question. For a rescore and for the scorer, so they check what the runtime checked."""
    sid = traces[i].get("session_id")
    past = [t for t in traces[:i] if t.get("session_id") == sid]
    results = [c["result"] for t in past for c in t.get("tool_calls", []) if c.get("result")]
    return results, [t.get("question") or "" for t in past]


def answer_fragments(trace: dict, past_sources: list[str] | None = None) -> dict[str, list[str]]:
    """label -> fragments a turn's answer can cite: the ok tool results of this turn and the earlier turns of
    the session (past_sources). The same fragments for check_answer and the LLM judge (evals.agent.judge)."""
    results = [c.get("result") or "" for c in trace.get("tool_calls", []) if c.get("status") == "ok"]
    return cited_fragments(results + list(past_sources or []))


def check_answer(trace: dict, past_sources: list[str] | None = None,
                 past_user: list[str] | None = None) -> dict | None:
    """citation_check of a finished turn; None when there is no answer. Fragments come from the ok tool results
    of this turn and the earlier turns of the session (past_sources); a labelled sentence uses ONLY them.
    Sentences without a label use all trace_sources (with past_user: the user's earlier messages, and the stop
    reason). The LLM judge of the scorer (evals.agent.judge) gets result["sentences"] and answer_fragments."""
    if not trace.get("answer"):
        return None
    fragments = answer_fragments(trace, past_sources)
    sources = trace_sources(trace, [*(past_sources or []), *(past_user or [])])
    users = [m["content"] for m in trace.get("messages", []) if m["role"] == "user"] or [trace.get("question") or ""]
    return citation_check(trace["answer"], sources, fragments, users + list(past_user or []))


def check_note(citations: dict | None) -> str:
    """A short Russian note for the user about what the check found, shown after the answer (agent.cli); the
    answer itself is never edited. Empty when everything is fine."""
    if not citations:
        return ""
    parts = []
    d = [f"[{lab}]" for lab in citations["dangling"]]
    if d:
        parts.append(f"метка {d[0]} не выдана инструментом" if len(d) == 1 else
                     f"метки {', '.join(d)} не выданы инструментами")
    said = set()
    for s in citations["sentences"]:
        for num in s["numbers_unverified"]:
            if (num, tuple(s["labels"])) in said:
                continue
            said.add((num, tuple(s["labels"])))
            labs = ", ".join(f"[{lab}]" for lab in s["labels"])
            if not s["labels"]:
                parts.append(f"число «{num}» не найдено в источниках")
            elif len(s["labels"]) == 1:
                parts.append(f"число «{num}» не найдено в процитированном фрагменте {labs}")
            else:
                parts.append(f"число «{num}» не найдено в процитированных фрагментах {labs}")
    # a number already "не найдено в источниках" is not repeated as uncited: that is the bigger problem
    said_nowhere = {num for s in citations["sentences"] if not s["labels"] for num in s["numbers_unverified"]}
    un = [f"«{x}»" for x in citations.get("uncited") or [] if x not in said_nowhere]
    if un:
        parts.append(f"число {un[0]} приведено без метки источника" if len(un) == 1 else
                     f"числа {', '.join(un)} приведены без метки источника")
    return ("⚠ Проверка ответа: " + "; ".join(parts) + ".") if parts else ""
