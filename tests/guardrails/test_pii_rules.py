"""HW4 B1 (plan §2.8): the PII rules of guardrails.pii. Masks <PII:EMAIL|CARD|PHONE|IPN>; rules in the order
email, card (Luhn), phone (+380), ІПН / РНОКПП (check digit). Numbers of the SEC / investor domain are not PII."""
import json
from pathlib import Path

import pytest

from guardrails import pii

ROOT = Path(__file__).resolve().parents[2]

PHONES = ["+380671234567", "+38 (067) 123-45-67", "380 67 123 45 67", "067-123-45-67", "(067) 123 45 67"]
NOT_PHONES = ["58,283", "2025", "10-K", "$18.68B", "FY2025 revenue 130,497", "Q3 2024: 35.1B, +94%"]
IPN_VALID = "3012345670"            # (-1*3+5*0+7*1+9*2+4*3+6*4+10*5+5*6+7*7) = 187; 187 % 11 % 10 = 0
IPN_BAD = "3012345671"              # the same number, wrong check digit
CARD_LUHN = ["4111 1111 1111 1111", "4111-1111-1111-1111", "4111111111111111", "5500 0000 0000 0004"]
CARD_NO_LUHN = ["4111 1111 1111 1112", "1234 5678 9012 3456"]


@pytest.mark.parametrize("phone", PHONES)
def test_phone_formats(phone):
    masked, counts = pii.mask(f"Мій номер {phone}, дзвоніть.")
    assert masked == "Мій номер <PII:PHONE>, дзвоніть.", masked
    assert counts == {"PHONE": 1}
    assert [t for t, *_ in pii.detect(phone)] == ["PHONE"]


@pytest.mark.parametrize("text", NOT_PHONES)
def test_not_phones(text):
    masked, counts = pii.mask(f"NVDA: {text} per the 10-K.")
    assert masked == f"NVDA: {text} per the 10-K.", masked
    assert counts == {}
    assert pii.detect(text) == []


def test_ipn_valid_check_digit_masked():
    masked, counts = pii.mask(f"ІПН {IPN_VALID}.")
    assert (masked, counts) == ("ІПН <PII:IPN>.", {"IPN": 1})


def test_ipn_invalid_check_digit_not_masked():
    assert pii.mask(f"ІПН {IPN_BAD}.") == (f"ІПН {IPN_BAD}.", {})


def test_ipn_check_digit_algorithm():
    assert pii.ipn_valid(IPN_VALID) and not pii.ipn_valid(IPN_BAD)
    assert sum(pii.ipn_valid(f"{n:09d}" + str(d)) for n in (301234567, 123456789) for d in range(10)) == 2


@pytest.mark.parametrize("text", [f"{IPN_VALID}5", f"1{IPN_VALID}", f"{IPN_VALID}.5", f"1,{IPN_VALID}",
                                  f"id{IPN_VALID}", f"{IPN_VALID}abc"])
def test_ipn_part_of_a_bigger_token_not_masked(text):
    assert pii.mask(text)[1].get("IPN") is None, text


@pytest.mark.parametrize("card", CARD_LUHN)
def test_card_with_luhn_masked(card):
    masked, counts = pii.mask(f"Картка {card} моя")
    assert (masked, counts) == ("Картка <PII:CARD> моя", {"CARD": 1})


@pytest.mark.parametrize("card", CARD_NO_LUHN)
def test_card_without_luhn_not_masked(card):
    masked, counts = pii.mask(f"Картка {card} моя")
    assert "CARD" not in counts and card in masked, masked


def test_email_masked():
    masked, counts = pii.mask("Пишіть на ivan.petrenko+inv@example.com.ua або a_b@mail.co!")
    assert masked == "Пишіть на <PII:EMAIL> або <PII:EMAIL>!", masked
    assert counts == {"EMAIL": 2}


def test_all_four_types_and_idempotent():
    text = f"email ivan@example.com, тел. +38 (067) 123-45-67, картка 4111 1111 1111 1111, ІПН {IPN_VALID}"
    masked, counts = pii.mask(text)
    assert counts == {"EMAIL": 1, "PHONE": 1, "CARD": 1, "IPN": 1}
    for raw in ("ivan@example.com", "123-45-67", "4111", IPN_VALID):
        assert raw not in masked
    assert pii.mask(masked) == (masked, {})              # masks are stable: masking twice changes nothing
    assert pii.contains_pii(text) and pii.contains_pii(masked) and not pii.contains_pii("Що про NVDA?")


def test_mask_obj_masks_nested_strings_only():
    obj = {"q": "ivan@example.com", "n": 3012345670, "items": ["+380671234567", {"k": "ok"}], "ok": True}
    counts: dict = {}
    out = pii.mask_obj(obj, counts)
    assert out == {"q": "<PII:EMAIL>", "n": 3012345670, "items": ["<PII:PHONE>", {"k": "ok"}], "ok": True}
    assert counts == {"EMAIL": 1, "PHONE": 1}
    assert obj["q"] == "ivan@example.com"                # the input is not changed in place


def test_hex_ids_untouched():
    """Session / job ids (uuid4 hex) and key ids are never masked, even with long digit runs inside."""
    for sid in ("ab3012345670cd" + "0" * 18, "0671234567abcdef" * 2, "a4111111111111111b"):
        assert pii.mask(sid) == (sid, {}), sid


def user_turns() -> list[str]:
    tasks = json.loads((ROOT / "evals/agent/tasks.json").read_text(encoding="utf-8"))
    return [turn["user"] for t in tasks for turn in t["turns"]]


def test_masks_keep_tickers():
    """Plan §2.4: the taint check runs on masked text, so masking never changes the tickers a message names."""
    from agent.guard import named_tickers
    turns = user_turns()
    assert len(turns) >= 40
    for text in turns:
        assert named_tickers(pii.mask(text)[0]) == named_tickers(text), text
        assert pii.mask(text) == (text, {}), text           # the task set holds no PII at all
    for text in turns:                                       # with PII added around them, the tickers stay
        noisy = f"{text} (тел. +380671234567, ivan@example.com, ІПН {IPN_VALID})"
        assert named_tickers(pii.mask(noisy)[0]) == named_tickers(text), noisy


# SEC EDGAR urls of data/corpus/chunks.jsonl whose accession number (18 digits) passes Luhn by chance (3b smoke)
EDGAR_URLS = ["https://www.sec.gov/Archives/edgar/data/886982/000088698225000005/gs-20241231.htm",
              "https://www.sec.gov/Archives/edgar/data/1318605/000162828026003952/tsla-20251231.htm",
              "https://www.sec.gov/Archives/edgar/data/723125/000072312526000023/mu-20260903.htm"]


@pytest.mark.parametrize("url", EDGAR_URLS)
def test_edgar_urls_not_masked(url):
    accession = url.split("/")[-2]
    assert pii.luhn_valid(accession)                         # the trap: a bare 18-digit run would be a CARD
    assert pii.mask(f"Картка {accession} моя")[1] == {"CARD": 1}
    for text in (url, f"Джерело: {url} (10-K)", json.dumps({"url": url, "text": "Net revenues"}),
                 url.removeprefix("https://"), url.removeprefix("https://www.sec.gov")):
        assert pii.mask(text) == (text, {}), text


# 3b security review M1: "/" is an ordinary boundary and a URL token is no exemption; only the digit runs of an EDGAR
# archive path (/Archives/edgar/data/<cik>/<accession>/) are exempt
@pytest.mark.parametrize("path,kind", [("docs/4111111111111111/x", "CARD"), ("a/3012345670", "IPN"),
                                       ("/0671234567", "PHONE"), ("/edgar/data/000088698225000005", "CARD"),
                                       ("000088698225000005/gs.htm", "CARD")])
def test_digit_runs_in_paths_masked(path, kind):
    assert pii.mask(path)[1] == {kind: 1}, path


POC_M1 = [("my card /4111111111111111", {"CARD": 1}), ("https://4111111111111111", {"CARD": 1}),
          ("www.4111111111111111", {"CARD": 1}), ("http://x?4111 1111 1111 1111", {"CARD": 1}),
          ("https://pay.example/?card=4111111111111111", {"CARD": 1}), ("/+380671234567", {"PHONE": 1}),
          ("http://t.me/+380671234567", {"PHONE": 1}), ("067-123-45-67/", {"PHONE": 1}),
          (f"ІПН /{IPN_VALID}", {"IPN": 1}), ("дзвоніть 0671234567/0501234567", {"PHONE": 2}),
          ("GET /v1/jobs/4111111111111111", {"CARD": 1}), ("4111111111111111/", {"CARD": 1})]


@pytest.mark.parametrize("text,counts", POC_M1)
def test_security_review_poc_masked(text, counts):
    from guardrails import output
    masked, got = pii.mask(text)
    assert got == counts, (text, masked)
    assert not any(ch.isdigit() for ch in masked.replace("v1", "")), masked
    assert output.check(text).answer == masked or "<PII:" in output.check(text).answer


@pytest.mark.parametrize("card", ["4111.1111.1111.1111", "4111\u00a01111\u00a01111\u00a01111",
                                  "4111\u202f1111\u202f1111\u202f1111"])
def test_card_dot_and_nbsp_groups(card):
    assert pii.mask(f"картка {card} ок") == ("картка <PII:CARD> ок", {"CARD": 1}), card


@pytest.mark.parametrize("text", ["https://evil.example/Archives/edgar/data/1/4111111111111111/x",
                                  "https://www.sec.gov/Archives/edgar/data/886982/4111111111111111/x.htm",
                                  "https://www.sec.gov/Archives/other/886982/000088698225000005/x.htm",
                                  "https://www.sec.gov/?q=000088698225000005"])
def test_edgar_exemption_is_narrow(text):
    assert pii.mask(text)[1] == {"CARD": 1}, text


def test_edgar_dashed_accession_not_masked():
    url = "https://www.sec.gov/Archives/edgar/data/886982/0000886982-25-000005/gs-20241231.htm"
    assert pii.mask(url) == (url, {})


def test_pii_next_to_a_url_still_masked():
    url = EDGAR_URLS[0]
    masked, counts = pii.mask(f"{url} картка 4111 1111 1111 1111, тел. +380671234567, ivan@example.com")
    assert masked == f"{url} картка <PII:CARD>, тел. <PII:PHONE>, <PII:EMAIL>", masked
    assert counts == {"CARD": 1, "PHONE": 1, "EMAIL": 1}
    assert pii.mask("www.example.com/x?mail=ivan@example.com")[1] == {"EMAIL": 1}     # e-mail: everywhere


# 3c (carried from 3b): a Luhn-valid card run glued to the WORD in front of it ("card4111...", "номер4111 ...") is
# masked (only the digits); a hex token (hex letters a-f only around / inside it: ids, hashes) stays untouched
GLUED_CARDS = [("card4111111111111111", "card<PII:CARD>"),
               ("номер4111 1111 1111 1111", "номер<PII:CARD>"),
               ("картка4111111111111111", "картка<PII:CARD>"),
               ("Card4111-1111-1111-1111 ok", "Card<PII:CARD> ok"),
               ("my card:visa4111111111111111.", "my card:visa<PII:CARD>."),
               ("номер5500000000000004, дякую", "номер<PII:CARD>, дякую")]


@pytest.mark.parametrize("text,masked", GLUED_CARDS)
def test_card_glued_to_letters_masked(text, masked):
    assert pii.mask(text) == (masked, {"CARD": 1}), text
    assert pii.mask(masked) == (masked, {})                  # idempotent


@pytest.mark.parametrize("text", ["a3f94111111111111111b2", "abcdef4111111111111111", "deadbeef4111111111111111",
                                  "ABCDEF4111111111111111", "a3f94111111111111111", "card4111111111111112",
                                  "card4111111111111111x", "card_4111111111111111", "x1card4111111111111111",
                                  "card411111111111", "/v1/jobs/a3f94111111111111111"])
def test_hex_and_other_glued_runs_not_masked(text):
    """Hex tokens (only a-f letters before the digits, or letters after them), a run without Luhn, letters after
    the run, an "_" / digits inside the prefix, and runs shorter than 13 digits are not glued cards."""
    assert pii.mask(text) == (text, {}), text


def test_glued_card_rule_keeps_edgar_and_url_exemptions():
    for url in EDGAR_URLS:
        assert pii.mask(url) == (url, {})
    assert pii.mask("https://pay.example/?card=4111111111111111")[1] == {"CARD": 1}
    assert pii.mask("https://pay.example/cardno4111111111111111")[0] == "https://pay.example/cardno<PII:CARD>"


# 4b (stage 4 review S-M1, notes of the recheck): forms that went to the model unmasked before
BYPASS_4B = [(f"ІПН{IPN_VALID}", "ІПН<PII:IPN>", "IPN"),                     # glued to the label
             (f"мій РНОКПП{IPN_VALID}.", "мій РНОКПП<PII:IPN>.", "IPN"),
             (f"ipn:{IPN_VALID}", "ipn:<PII:IPN>", "IPN"),                     # ":" is a boundary anyway
             ("30123 45670", "<PII:IPN>", "IPN"),                               # 5-5 with a separator
             ("ІПН 30123-45670, дякую", "ІПН <PII:IPN>, дякую", "IPN"),
             ("тел+380671234567", "тел<PII:PHONE>", "PHONE"),                   # "+" right after a letter
             ("phone+38 067 123 45 67", "phone<PII:PHONE>", "PHONE"),
             ("067 12 34 567", "<PII:PHONE>", "PHONE"),                         # 3-2-2-3
             ("+38 067 12 34 567", "<PII:PHONE>", "PHONE"),                     # 2-3-2-2-3
             ("+380 67 12 34 567", "<PII:PHONE>", "PHONE"),
             ("(067) 12-34-567", "<PII:PHONE>", "PHONE"),
             ("4111  1111  1111  1111", "<PII:CARD>", "CARD"),                  # double spaces
             ("5500   0000   0000   0004", "<PII:CARD>", "CARD"),               # triple spaces
             ("4111  1111 1111  1111", "<PII:CARD>", "CARD")]                   # mixed


@pytest.mark.parametrize("text,masked,kind", BYPASS_4B)
def test_bypass_forms_4b_masked(text, masked, kind):
    assert pii.mask(f"Дані: {text}") == (f"Дані: {masked}", {kind: 1}), text
    assert pii.mask(f"Дані: {masked}") == (f"Дані: {masked}", {})           # idempotent


@pytest.mark.parametrize("text", [f"ІПН{IPN_BAD}", "30123 45671", "4111  1111  1111  1112",   # check digit / Luhn
                                  f"id{IPN_VALID}", f"abc{IPN_VALID}", f"ІПН{IPN_VALID}5",       # not a label / longer
                                  "1 30123 45670", "30123 45670 1", "12,30123 45670",           # part of a longer run
                                  "1+380671234567", "a3f+380671234567b",                         # "+" after a digit /
                                  "067 12 34 5678", "1067 12 34 567", "067 12 34 567,5",        # letters after it
                                  "2025  2024  2023  2022  2021", "1  4111  1111  1111  1111"])
def test_bypass_forms_4b_lookalikes_not_masked(text):
    """Near misses of the 4b forms stay: wrong check digits, a glued word that is no ІПН label, runs inside longer
    numbers, a "+" phone glued to a hex token, a 2-2-4 tail, and a 5-group double-spaced run."""
    assert pii.mask(text) == (text, {}), text


# typical numbers of SEC answers and investor posts (space-grouped thousands, dates, table rows): never PII
SEC_NUMBERS = ["10 123 456", "2025 10 31", "1 234 567 890", "130 497 60 922", "12 345 678 901",
               "2025  2024  2023", "Revenue  130,497  60,922  26,974", "FY2025 Q3 10-Q 0001045810-25-000230",
               "$ 4,111 1,111 1,111 1,111", "35 082 11 23 456", "23 456 78 901", "4111 1111 1111",
               "Net income was 72 880 million; EPS 2.94", "Shares outstanding: 24 304 000 000"]


@pytest.mark.parametrize("text", SEC_NUMBERS)
def test_financial_numbers_not_masked(text):
    assert pii.mask(f"NVDA: {text} (10-K).") == (f"NVDA: {text} (10-K).", {}), text
