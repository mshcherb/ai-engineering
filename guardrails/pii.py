"""PII masks (HW4 B1, plan §2.8): detect(text), mask(text) -> (masked, counts), mask_obj(obj).

Masks are <PII:EMAIL>, <PII:CARD>, <PII:PHONE>, <PII:IPN>: angle brackets, so they are never confused with the
source labels [S1] / [P:id] (agent.checks), and they hold no ticker, digit or "$" (the taint check of
agent.guard runs on masked text: named_tickers(mask(t)) == named_tickers(t)).

Rules, in this order (a span taken by an earlier rule is not looked at again):
  1. EMAIL  local@domain.tld (ASCII).
  2. CARD   13-19 digits, optionally grouped by single spaces (also no-break U+00A0 / U+202F) or hyphens, or
            dot-grouped 4.4.4.4(-7) / 4.6.5, that pass the Luhn check. Also glued to the word in front (3c):
            "card4111111111111111", "номер4111 1111 1111 1111" -> "card<PII:CARD>", unless that word is made of hex
            letters a-f only (a hex id / hash: "abcdef4111111111111111" stays).
            Known gaps, NOT masked (accepted, the regex is not widened): letters right after the number
            ("4111...card"); "_" before it ("card_4111..."); a word holding digits before it ("x1card4111...");
            zero-width characters (U+200B etc.) between the digits; a word before it made only of letters a-f in
            any case, ordinary words included ("face4111...", "cafe4111...", "Bad4111...").
  3. PHONE  Ukrainian numbers: +380671234567, +38 (067) 123-45-67, 380 67 123 45 67, 067-123-45-67,
            (067) 123 45 67 (the operator code starts with 0; the country code 38 / +38 is optional).
  4. IPN    ІПН / РНОКПП: exactly 10 digits whose 10th digit is the check digit (ipn_valid); a number without
            a valid check digit is not masked.
Every rule (except the glued card above) needs a token boundary: no letter, digit or "_" right before or after, and not a piece of a bigger
number (a digit followed by "." / "," / "-" and more digits; for cards also " "): 58,283, 10-K, $18.68B, 2025 are
not PII. "/", "?", "=", ":" are ordinary boundaries: a number in a path or a URL is still PII (3b security review).
So hex ids (session / job ids, key ids) are never masked, even when they hold a long digit run.
EDGAR archive paths (3b smoke finding) are the ONLY exemption: the digits of /Archives/edgar/data/<cik>/<accession>
(cik 1-10 digits, accession 18 digits or 10-2-6 with hyphens, then "/" or the end of the token), with or without
the sec.gov host in front, are never CARD / PHONE / IPN: an accession number in a search_docs url
(.../edgar/data/886982/000088698225000005/gs-20241231.htm) is 18 digits and may pass Luhn by chance. Any other
URL or path gets no exemption. EMAIL is looked for everywhere.
Masking is idempotent: masked text has nothing left to mask.
"""
import re

TYPES = ("EMAIL", "CARD", "PHONE", "IPN")
MASK = "<PII:{}>"
MASK_RE = re.compile(r"<PII:(EMAIL|CARD|PHONE|IPN)>")

_BEFORE = r"(?<![\w+])(?<!\d[.,-])"            # no word char / "+" before; not after "1," "1." "1-"
_AFTER = r"(?!\w|[.,-]\d)"                      # no word char after; not followed by ",5" ".5" "-5"
_SP = "[ \u00a0\u202f]"                           # a space inside a grouped number (also the no-break spaces)
# an EDGAR archive path: the digit rules (CARD / PHONE / IPN) skip any match that overlaps its cik / accession
EDGAR_RE = re.compile(r"/Archives/edgar/data/\d{1,10}/(?:\d{18}|\d{10}-\d{2}-\d{6})(?=/|$|[\s\"'<>)\],])", re.I)
DIGIT_RULES = ("CARD", "PHONE", "IPN")

EMAIL_RE = re.compile(r"(?<![\w.%+-])[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
                      r"(?![A-Za-z0-9-])")
# a card is also not a piece of a longer space-grouped digit run ("(?<!\d )", "(?! \d)")
# "." only in the strict 4-4-4-4(-3) / Amex 4-6-5 layouts: a free "." grouping matches tables of decimals
# ("37.72 39.26 39.34 37.72" passed Luhn in data/corpus/chunks.jsonl)
_CARD_BODY = r"(?:\d(?:[ \u00a0\u202f-]?\d){12,18}|\d{4}(?:\.\d{4}){2}\.\d{4,7}|\d{4}\.\d{6}\.\d{5})"
CARD_RE = re.compile(_BEFORE + "(?<!\\d" + _SP + ")" + _CARD_BODY + _AFTER + "(?!" + _SP + "\\d)")
# 3c: a card glued to the word in front of it ("card4111...", "номер4111 1111 ..."): a whole run of letters (no digit,
# no "_") starting at a token boundary, then the card; only the digits (group "pii") are masked. Not when every
# letter of that run is a hex letter a-f: then the token may be a hex id / hash (_glued_card); letters AFTER the
# run make it no card either (_AFTER), so a3f94111111111111111b2 stays.
GLUED_CARD_RE = re.compile(r"(?<!\w)(?P<pre>[^\W\d_]+)(?P<pii>" + _CARD_BODY + ")" + _AFTER + "(?!" + _SP + "\\d)")
HEX_LETTERS = re.compile(r"[a-fA-F]+")
# plan §2.8 gives (?:\+?38)?[\s(-]*0\d{2}[\s)-]*\d{3}[\s-]?\d{2}[\s-]?\d{2}; that misses "380 67 123 45 67" (the
# 0 of the operator code glued to 38), hence the three openings. Separators are spaces, "-", "(", ")" only (no
# newline: a number never spans lines).
PHONE_RE = re.compile(_BEFORE + r"(?:\+?380[ (-]*\d{2}|\+?38[ (-]*0\d{2}|\(?0\d{2})"
                                r"[ )-]*\d{3}[ -]?\d{2}[ -]?\d{2}" + _AFTER)
IPN_RE = re.compile(_BEFORE + r"\d{10}" + _AFTER)

# РНОКПП (formerly ІПН) check digit, the public description of the number's structure: digits 1-5 = days since
# 31.12.1899 (the birth date), 6-8 = serial, 9 = sex (odd = male), 10 = check digit
#     d10 = ((-1*d1 + 5*d2 + 7*d3 + 9*d4 + 4*d5 + 6*d6 + 10*d7 + 5*d8 + 7*d9) mod 11) mod 10
# Source: uk.wikipedia.org, "Реєстраційний номер облікової картки платника податків" (section on the structure
# and the control digit); the same weights are used by the public validators of the number.
IPN_WEIGHTS = (-1, 5, 7, 9, 4, 6, 10, 5, 7)


def ipn_valid(digits: str) -> bool:
    """10 digits with a correct РНОКПП check digit."""
    if len(digits) != 10 or not digits.isdigit():
        return False
    total = sum(w * int(d) for w, d in zip(IPN_WEIGHTS, digits))
    return total % 11 % 10 == int(digits[9])


def luhn_valid(digits: str) -> bool:
    if not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _card(m: re.Match) -> bool:
    digits = re.sub(r"\D", "", m.group(0))
    return 13 <= len(digits) <= 19 and luhn_valid(digits)


def _glued_card(m: re.Match) -> bool:
    if HEX_LETTERS.fullmatch(m.group("pre")):
        return False
    digits = re.sub(r"\D", "", m.group("pii"))
    return 13 <= len(digits) <= 19 and luhn_valid(digits)


RULES = (("EMAIL", EMAIL_RE, None), ("CARD", CARD_RE, _card), ("CARD", GLUED_CARD_RE, _glued_card),
         ("PHONE", PHONE_RE, None), ("IPN", IPN_RE, lambda m: ipn_valid(m.group(0))))


def detect(text: str) -> list[tuple[str, int, int]]:
    """The PII spans of `text`: [(type, start, end)] sorted by start, non-overlapping (rule order wins)."""
    if not text:
        return []
    found: list[tuple[str, int, int]] = []
    exempt = [m.span() for m in EDGAR_RE.finditer(text)]
    for kind, regex, check in RULES:
        for m in regex.finditer(text):
            s, e = m.span("pii") if "pii" in regex.groupindex else m.span()
            if check is not None and not check(m):
                continue
            if kind in DIGIT_RULES and any(s < xe and xs < e for xs, xe in exempt):
                continue
            if any(s < fe and fs < e for _, fs, fe in found):
                continue
            found.append((kind, s, e))
    return sorted(found, key=lambda f: f[1])


def mask(text: str) -> tuple[str, dict[str, int]]:
    """-> (text with every PII span replaced by its mask, {type: count}) (counts only of what was masked now)."""
    spans = detect(text)
    if not spans:
        return text, {}
    out, counts, pos = [], {}, 0
    for kind, s, e in spans:
        out += [text[pos:s], MASK.format(kind)]
        counts[kind] = counts.get(kind, 0) + 1
        pos = e
    out.append(text[pos:])
    return "".join(out), counts


def mask_text(text: str) -> str:
    """mask() without the counts."""
    return mask(text)[0]


def mask_obj(obj, counts: dict[str, int] | None = None):
    """A copy of a JSON-like value (dict / list / tuple / str / scalars) with every string masked; dict keys are
    kept. counts (optional) is incremented in place with what was masked."""
    if isinstance(obj, str):
        masked, c = mask(obj)
        if counts is not None:
            for k, n in c.items():
                counts[k] = counts.get(k, 0) + n
        return masked
    if isinstance(obj, dict):
        return {k: mask_obj(v, counts) for k, v in obj.items()}
    if isinstance(obj, list):
        return [mask_obj(v, counts) for v in obj]
    if isinstance(obj, tuple):
        return tuple(mask_obj(v, counts) for v in obj)
    return obj


def masks_in(text: str) -> dict[str, int]:
    """{type: count} of the masks already in the text (e.g. a question masked on admission, then queued)."""
    counts: dict[str, int] = {}
    for m in MASK_RE.finditer(text or ""):
        counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    return counts


def contains_pii(text: str) -> bool:
    """Raw PII or its masks in the text (a masked question is still a question with PII: never cached)."""
    return bool(detect(text)) or bool(MASK_RE.search(text or ""))


def add_counts(total: dict[str, int], more: dict[str, int]) -> dict[str, int]:
    for k, n in more.items():
        total[k] = total.get(k, 0) + n
    return total
