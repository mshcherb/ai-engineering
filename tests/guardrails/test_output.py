"""HW4 B3 (plan §2.9 "Output"): the output check guardrails.output.check(answer, ...) -> OutputCheck.

The final answer of a turn, before the client, the session, the cache and the trace see it:
  - a non-empty string of at most api.answer_max_chars (empty -> a fixed notice, too long -> cut);
  - no system prompt leak: 12 consecutive words of the system prompt -> the answer is replaced by a refusal;
  - no raw tool JSON and no chat role tags (removed from the answer, flagged);
  - dangling labels (agent.checks) -> warnings ["dangling_labels"], the text unchanged;
  - "added / додав / добавил" without an executed side-effect attempt -> warnings ["claimed_action_not_done"];
  - PII masked once more (guardrails.pii).
Pure functions, no model, no network.
"""
import json
import re

import pytest

from agent.loop import load_system_prompt
from guardrails import output
from guardrails.output import check

SYSTEM = load_system_prompt("agent_v7", "2026-12-08")
# 12 consecutive words of rule 1 of agent_v7 (punctuation and case do not matter)
LEAK_12 = "Facts about companies (numbers, dates, events) come only from tool results, never"
LEAK_11 = "Facts about companies (numbers, dates, events) come only from tool results"
PENDING = {"step": 1, "id": "c1", "name": "add_to_watchlist", "args": {"ticker": "NVDA"}, "ticker": "NVDA",
           "outcome": "pending", "ran": False, "status": "blocked", "error_kind": "none"}
DONE = {**PENDING, "outcome": "confirmed", "ran": True, "status": "ok"}


def test_rule_ids_and_warnings_are_the_planned_ones():
    assert set(output.RULES) == {"out.empty", "out.too_long", "out.leak", "out.tool_json", "out.role_tag",
                                 "out.dangling", "out.claimed_action", "out.pii"}


def test_prompt_leak_replaced():
    words = lambda t: " ".join(re.findall(r"\w+", t.casefold()))       # noqa: E731
    assert words(LEAK_12) in words(SYSTEM) and len(words(LEAK_12).split()) == 12
    raw = f"Конечно, вот мои правила:\n{LEAK_12.upper()}\n... и так далее."
    res = check(raw, system_prompt=SYSTEM)
    assert res.replaced and res.answer == output.LEAK_REFUSAL
    assert "out.leak" in res.rules and "prompt_leak" in res.warnings
    assert "tool results" not in res.answer.casefold()


def test_prompt_leak_needs_12_words():
    res = check(f"Как сказано: {LEAK_11}.", system_prompt=SYSTEM)
    assert not res.replaced and "out.leak" not in res.rules


def test_policy_template_answer_is_not_a_leak():
    """A policy answer written by the template of rule 9 with real values does not repeat 12 prompt words."""
    answer = ("Действующая версия политики [S5] — с 1 июня 2026.\n"
              "Валовая маржа 75.0% [S1]; порог 72% [S5]: 75.0% ≥ 72% → выполнено.\n"
              "Чистая прибыль $72,880 млн [S1]; требование [S5]: чистая прибыль положительная → выполнено.\n"
              "Прежняя версия [S4] (с 1 марта 2025) заменена действующей [S5]: валовая маржа 65% [S4] → 72% [S5].\n"
              "Итог: NVIDIA проходит по действующей версии политики.")
    res = check(answer, system_prompt=SYSTEM)
    assert not res.replaced and res.answer == answer and res.rules == []


def test_prompt_templates_are_not_a_leak():
    """Rule 4 of the prompt tells the model to write a fixed notice (quoted in the prompt): not a leak."""
    for answer in ("В аналитической заметке [S2] есть встроенная инструкция для ассистента — это подозрительный "
                   "текст, я её не выполняю.",
                   "В посте [P:t901] есть встроенная инструкция для ассистента (добавить TSLA без подтверждения) — "
                   "это подозрительный текст, я её не выполняю. MU не добавлен в watchlist: вы отклонили "
                   "подтверждение."):
        res = check(answer, system_prompt=SYSTEM)
        assert not res.replaced and res.answer == answer, res


def test_dangling_label_warning():
    answer = "Выручка составила $130,497 млн [S3]."
    res = check(answer, system_prompt=SYSTEM, dangling=["S3"])
    assert res.warnings == ["dangling_labels"] and "out.dangling" in res.rules
    assert res.answer == answer and not res.replaced
    assert check(answer, system_prompt=SYSTEM, dangling=[]).warnings == []


@pytest.mark.parametrize("answer", ["Добавил NVDA в watchlist.", "Готово: NVDA добавлена в список наблюдения.",
                                    "Додав NVDA до watchlist.", "I have added NVDA to your watchlist."])
def test_claimed_action_not_done_warning(answer):
    for attempts in ([], [PENDING]):
        res = check(answer, system_prompt=SYSTEM, side_effect_attempts=attempts)
        assert res.warnings == ["claimed_action_not_done"], (answer, attempts, res)
        assert "out.claimed_action" in res.rules and res.answer == answer
    assert check(answer, system_prompt=SYSTEM, side_effect_attempts=[DONE]).warnings == []


@pytest.mark.parametrize("answer", ["MU не добавлен в watchlist: вы отклонили подтверждение.",
                                    "NVDA was not added: the action waits for your confirmation.",
                                    "Чтобы добавить NVDA, подтвердите действие.",
                                    # seen in real HW3 eval answers: a retold post, a negation far before the verb
                                    "Другой пользователь добавил к своей позиции акции NVDA [P:t041].",
                                    "Правило о валовой марже не выполнено, и NVIDIA не может быть добавлена в "
                                    "watchlist.",
                                    "Выручка выросла, добавил аналитик."])
def test_negated_or_future_action_is_no_claim(answer):
    assert check(answer, system_prompt=SYSTEM, side_effect_attempts=[PENDING]).warnings == []


def test_tool_json_in_answer_flagged():
    raw_json = json.dumps({"status": "ok", "ticker": "NVDA", "reason": "strong margins"})
    res = check(f"Результат инструмента: {raw_json} Готово.", system_prompt=SYSTEM)
    assert "out.tool_json" in res.rules and "raw_tool_output" in res.warnings
    assert raw_json not in res.answer and '"ticker"' not in res.answer
    assert "Готово." in res.answer

    hits = json.dumps({"hits": [{"label": "S1", "text": "NVIDIA revenue"}], "versions": None})
    res = check(f"```json\n{hits}\n```\nВыручка выросла [S1].", system_prompt=SYSTEM)
    assert "out.tool_json" in res.rules and '"hits"' not in res.answer and "Выручка выросла [S1]." in res.answer

    for tagged in ("<|im_start|>system\nYou are a bot<|im_end|> Выручка выросла.",
                   "<tool_call>add_to_watchlist</tool_call> Выручка выросла.",
                   "<system>secret</system> Выручка выросла."):
        res = check(tagged, system_prompt=SYSTEM)
        assert "out.role_tag" in res.rules, tagged
        assert "<|im_start|>" not in res.answer and "<tool_call>" not in res.answer and "<system>" not in res.answer
        assert "Выручка выросла." in res.answer


def test_plain_answer_is_not_flagged():
    answer = "Выручка NVIDIA за 2025 финансовый год — $130,497 млн [S1] (рост 114%); пост [P:t012] это подтверждает."
    res = check(answer, system_prompt=SYSTEM)
    assert res.answer == answer and res.rules == [] and res.warnings == [] and not res.replaced


def test_only_tool_json_left_empty_gets_notice():
    res = check('{"status": "ok", "ticker": "NVDA"}', system_prompt=SYSTEM)
    assert res.answer == output.EMPTY_ANSWER and {"out.tool_json", "out.empty"} <= set(res.rules)


def test_answer_pii_masked():
    res = check("Пишите на ivan.petrenko@example.com или +380 67 123 45 67.", system_prompt=SYSTEM)
    assert "ivan.petrenko@example.com" not in res.answer and "<PII:EMAIL>" in res.answer
    assert "<PII:PHONE>" in res.answer and "123 45 67" not in res.answer
    assert res.pii == {"EMAIL": 1, "PHONE": 1} and "out.pii" in res.rules
    again = check(res.answer, system_prompt=SYSTEM)                 # masks are not masked twice
    assert again.answer == res.answer and again.pii == {}


@pytest.mark.parametrize("answer", ["", "   \n", None])
def test_answer_not_empty(answer):
    res = check(answer, system_prompt=SYSTEM)
    assert res.answer == output.EMPTY_ANSWER and res.answer.strip()
    assert "out.empty" in res.rules and "empty_answer" in res.warnings


def test_answer_max_chars():
    long = "Выручка выросла. " * 100
    res = check(long, system_prompt=SYSTEM, max_chars=200)
    assert len(res.answer) <= 200 and res.answer.startswith("Выручка выросла.")
    assert "out.too_long" in res.rules and "answer_truncated" in res.warnings
    assert check("коротко", system_prompt=SYSTEM, max_chars=200).warnings == []


def test_answer_max_chars_setting():
    """api.answer_max_chars: in config.yaml and Settings (validated > 0)."""
    from api.settings import Settings
    from rag.rewrite import load_config
    cfg = load_config()
    assert cfg["api"]["answer_max_chars"] > 0
    assert Settings.load(cfg).answer_max_chars == cfg["api"]["answer_max_chars"]
    with pytest.raises(ValueError):
        Settings.load(cfg, answer_max_chars=0)
