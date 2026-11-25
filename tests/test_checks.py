"""agent.checks.unverified_numbers: numbers of a Russian answer checked by value against English sources."""
import pytest

from agent.checks import unverified_numbers, unverified_or_none

FILING = ("Revenue for fiscal year 2026 was $215,938 million, up 65% from a year ago. "
          "Gross margin was 71.1%. Data Center revenue was $193.7 billion. Employees: 36,000.")


@pytest.mark.parametrize("answer", [
    "Выручка за 2026 финансовый год составила $215,9 млрд [S1].",
    "Выручка составила 215.9 billion долларов [S1].",
    "Выручка составила $215 938 млн [S1].",
    "Выручка составила $215,938 миллиона [S1].",      # thousands comma read as a Russian decimal comma
    "Выручка составила $216 млрд, рост на 65% [S1].",  # rounded to the last written digit
    "Валовая маржа 71,1 % [S1], выручка дата-центров $193,7 млрд [S2].",
    "Сотрудников около 36 000 [S1].",
])
def test_numbers_from_sources_are_verified(answer):
    assert unverified_numbers(answer, ["system prompt", FILING]) == []


def test_made_up_numbers_in_order_without_duplicates():
    answer = "Выручка $130,5 млрд [S1], маржа 75% [S1], снова $130,5 млрд и 130.5 billion; рост 65% [S2]."
    assert unverified_numbers(answer, [FILING]) == ["130,5 млрд", "75"]


def test_decimal_comma_equals_dot():
    assert unverified_numbers("Цена 43,50 EUR", ["price 43.5 EUR"]) == []
    assert unverified_numbers("Цена 43,50 EUR", ["price 44.5 EUR"]) == ["43,50"]


def test_scale_mismatch_is_caught():
    assert unverified_numbers("Выручка $215,9 млн", [FILING]) == ["215,9 млн"]      # million, not billion


def test_small_numbers_and_labels_ignored():
    answer = "Нашёл 2 источника [S12], [S1, S3] и пост [P:t012]; см. S14 и FY2026."
    assert unverified_numbers(answer, ["nothing here"]) == []


def test_small_number_with_scale_is_checked():
    assert unverified_numbers("Прибыль $5,2 млрд", ["no numbers"]) == ["5,2 млрд"]


def test_years_need_a_source():
    assert unverified_numbers("В 2026 году", ["Today is 2026-11-22."]) == []
    assert unverified_numbers("В 2019 году", ["Today is 2026-11-22."]) == ["2019"]


def test_percentages():
    assert unverified_numbers("Рост на 66%", ["grew 66.4 %"]) == []
    assert unverified_numbers("Рост на 68%", ["grew 66.4 %"]) == ["68"]


def test_trace_sources_and_no_answer():
    trace = {"answer": "Остановлено: max_seconds: 61.0 s > 60; выручка $215,9 млрд [S1]", "stop": "max_seconds: 61.0 s > 60",
             "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "q"},
                          {"role": "assistant", "content": "$999 млрд"},      # the model's own words are no source
                          {"role": "tool", "content": FILING}]}
    assert unverified_or_none(trace) == []
    trace["answer"] += " и $999 млрд"
    assert unverified_or_none(trace) == ["999 млрд"]
    assert unverified_or_none({**trace, "answer": None}) is None


# ---------------------------------------------------------------- unit headers ("$ in millions")

TABLE = "| ($ in millions, except per share data) | | |\n| Net income | $120,067 | $72,880 |\n| Net revenues | $58,283 |"


def test_unit_header_scales_bare_numbers():
    assert unverified_numbers("Чистая прибыль $120,1 млрд [S1].", [TABLE]) == []
    assert unverified_numbers("Выручка $58,283 миллиарда.", [TABLE]) == []      # Russian decimal comma: 58.283e9
    assert unverified_numbers("Чистая прибыль $72,9 млрд.", [TABLE]) == []


def test_unit_header_keeps_unscaled_integers_exact():
    assert unverified_numbers("Прибыль 120 067 (в млн).", [TABLE]) == []         # the bare reading stays
    assert unverified_numbers("Прибыль 120 068.", [TABLE]) == ["120 068"]
    assert unverified_numbers("Прибыль $120,1 млн.", [TABLE]) == ["120,1 млн"]  # wrong scale still caught


def test_no_unit_header_no_extra_scale():
    assert unverified_numbers("Прибыль $120,1 млрд.", ["Net income | $120,067 |"]) == ["120,1 млрд"]


def test_unit_header_of_one_hit_does_not_scale_another():
    import json
    result = json.dumps({"query_en": "q", "filters": {}, "note": None,
                         "hits": [{"label": "S1", "text": "($ in millions) Revenue | $215,938"},
                                  {"label": "S2", "text": "Employees: 36,000"}]})
    assert unverified_numbers("Выручка $215,9 млрд.", [result]) == []
    assert unverified_numbers("Сотрудников 36 млрд.", [result]) == ["36 млрд"]


SUFFIXED = ('{"opinions": [{"text": "AMZN ad revenue $346.5M last quarter, cloud backlog $5.66B, '
            'AWS op income $947.6M; total 18.68B. Buyback $12K? no, $1.2T market cap."}]}')


@pytest.mark.parametrize("answer", [
    "Рекламная выручка $346,5 млн [P:t001].",
    "Бэклог 5,66 млрд [P:t001], операционная прибыль 947,6 млн.",
    "Итого $18,68 млрд.",
    "Капитализация $1,2 трлн, $12 тыс.",
    "Рекламная выручка 346,5 [P:t001].",                 # the unscaled reading stays
])
def test_glued_suffix_in_source_scales_the_number(answer):
    assert unverified_numbers(answer, [SUFFIXED]) == []


def test_glued_suffix_wrong_scale_still_caught():
    assert unverified_numbers("Рекламная выручка $346,5 млрд.", [SUFFIXED]) == ["346,5 млрд"]
    assert unverified_numbers("Бэклог 5,66 млн.", [SUFFIXED]) == ["5,66 млн"]


@pytest.mark.parametrize("source", [
    "Bought 50 MU shares at 120",      # a ticker after a space is not a suffix
    "Bought 50 M shares",               # a separated letter is not a suffix
    "Speed 50Mbps",                     # a unit word, not a suffix
    "Held for 50m",                     # lower case: minutes / metres
    "Flagged 50MU",                     # letters after the suffix: a word
])
def test_letters_that_are_not_a_suffix(source):
    assert unverified_numbers("Позиция 50 млн.", [source]) == ["50 млн"]
