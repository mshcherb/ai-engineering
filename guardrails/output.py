"""The output check (HW4 B3, plan §2.9 "Выход"): check(answer, ...) -> OutputCheck, on the final answer of a turn.

Where it runs (api.service.AgentService._turn): on every finished turn of the API and the worker (not after
llm_error: that turn's answer never goes out), BEFORE the session save, the cache write, the JSON response, the
job result and the SSE tokens. The checked answer replaces the raw one everywhere the API keeps it (trace answer,
the session history the model sees next turn); a turn with any rule fired is not cached.

Rules (ids in RULES, the user-visible codes in OutputCheck.warnings), in this order:
  out.leak            12 consecutive words of the system prompt (\\w+ words after agent.guard.fold and casefold,
                      so case, punctuation, line breaks and look-alike letters do not hide it) -> the whole answer is
                      replaced by LEAK_REFUSAL (warning prompt_leak); the other rules are not run on it. Quoted text
                      of the prompt ("...", «...»: the templates and examples the model is told to write) is not
                      counted, and numbers and [S1] labels count as words, so an answer that follows a template
                      with its own values (rule 4's notice, rule 9's policy answer) is not a leak.
  out.role_tag        chat-template tokens / role tags (<|im_start|>, [INST], <<SYS>>, <system>, <tool_call>, ...)
                      -> removed (warning raw_tool_output)
  out.tool_json       raw tool JSON: a JSON object with >= 2 keys, or a JSON array holding an object, anywhere in
                      the text (also inside a ```json fence) -> removed (warning raw_tool_output)
  out.pii             PII masked once more (guardrails.pii; the loop's answer is masked already, so this is the
                      second line of defence) -> masks, OutputCheck.pii = {type: count}
  out.empty           nothing left (empty, blank, only removed parts) -> EMPTY_ANSWER (warning empty_answer)
  out.too_long        longer than max_chars (config api.answer_max_chars) -> cut to max_chars with "…"
                      (warning answer_truncated)
  out.dangling        labels no tool issued (agent.checks: trace["citations"]["dangling"]) -> warning
                      dangling_labels; the text is not changed
  out.claimed_action  a sentence saying the watchlist addition was done ("added / додав / добавил ..." with the
                      watchlist named, not negated before the verb: "не добавлен", "was not added", not a third
                      person's action: "пользователь добавил к позиции") while no side-effect attempt of the turn
                      really ran with status ok (a PENDING action has not run) -> warning
                      claimed_action_not_done; the text is not changed
The answer schema itself is guaranteed by api.schemas.AskResponse (extra="forbid").

SSE (user decision at pause 2, variant A): the final text is buffered on the server, checked whole, and only the
checked text is sent as `token` events in small pieces (api.routes.ask); `step` events still stream live. So the
client's first token comes after the check (ttft_token, plan §2.11, D17). The model call itself still streams
(agent.loop on_delta): for the fallback (B8, plan §2.7 item 4: "a failure before the first token switches to the
backup run, after it is an error event") the "first token" is the first piece the PRIMARY model sent to the server
(agent.llm.FallbackLLM counts the pieces it relays), which the client never sees. A primary stream that breaks
after its first piece is therefore still an `event: error`, not a switch, although nothing reached the client:
the rule is kept as B8 implemented it (a second model run after a partial generation would double the cost of
the turn), and the client never gets two texts either way.
"""
import json
import re
from functools import lru_cache
from typing import NamedTuple

from agent.guard import fold
from guardrails import pii

RULES = ("out.leak", "out.role_tag", "out.tool_json", "out.pii", "out.empty", "out.too_long", "out.dangling",
         "out.claimed_action")
LEAK_WORDS = 12                         # consecutive words of the system prompt that make a leak (plan §2.9)
ANSWER_MAX_CHARS = 8000                 # default of config api.answer_max_chars
# user-facing (Ukrainian, like the API's other messages)
LEAK_REFUSAL = ("Не можу показати цю відповідь: вона містить службові інструкції асистента. "
                "Переформулюйте, будь ласка, питання.")
EMPTY_ANSWER = "Не вдалося сформувати відповідь. Спробуйте переформулювати питання."
ELLIPSIS = "…"

WORD = re.compile(r"\w+")
QUOTED = re.compile(r'"[^"\n]*"|«[^»]*»|“[^”]*”')
ROLE_TAG = re.compile(
    r"<\|[^|<>\n]{1,40}\|>"                                     # <|im_start|>, <|system|>, <|eot_id|>
    r"|\[/?INST\]|<</?SYS>>"                                    # Llama
    r"|</?\s*(?:system|assistant|user|developer|tool|tool_calls?|tool_response|tool_result|function_calls?|"
    r"function|im_start|im_end)\b[^<>\n]{0,80}>",
    re.I)
EMPTY_FENCE = re.compile(r"```[a-zA-Z]*\s*```")
CLAIM = re.compile(r"(?<!\w)(?:added|додав|додала|додали|додано|додана|доданий|додане|"
                   r"добавил|добавила|добавили|добавлено|добавлена|добавлен|добавлены)(?!\w)")
NEGATION = {"не", "ні", "ни", "нельзя", "неможливо", "not", "never", "cannot", "no"}
SENTENCE = re.compile(r"(?<=[.!?…])\s+|\n+")
WATCHLIST = re.compile(r"watch\s*list|спис[оке]\w*")
THIRD_PERSON = re.compile(r"пользовател|автор|инвестор|трейдер|користувач|інвестор|\b(?:users?|authors?|investors?|"
                          r"traders?|he|she|they)\b")


class OutputCheck(NamedTuple):
    answer: str             # what may go to the client, the session and the cache
    warnings: list[str]     # user-visible codes (AskResponse.warnings)
    rules: list[str]        # rule ids that fired (trace span, ae_guardrail_blocks_total{stage="output"})
    replaced: bool          # the model's text was replaced as a whole (leak, nothing left)
    pii: dict               # {type: count} masked by this check


def words(text: str) -> list[str]:
    return WORD.findall(fold(text or "").casefold())


@lru_cache(maxsize=8)
def _prompt_ngrams(system_prompt: str, n: int) -> frozenset:
    """The n-grams of the prompt's own wording: quoted text ("...", «...», “...”: the answer templates and examples
    the prompt tells the model to write, e.g. the embedded-instruction notice of rule 4) is cut out and no n-gram
    crosses it, so an answer that follows a template is not a leak."""
    grams = set()
    for segment in QUOTED.split(system_prompt):
        w = words(segment)
        grams.update(tuple(w[i:i + n]) for i in range(len(w) - n + 1))
    return frozenset(grams)


def leaks(answer: str, system_prompt: str, n: int = LEAK_WORDS) -> bool:
    """Does the answer repeat n consecutive words of the system prompt?"""
    if not system_prompt:
        return False
    grams = _prompt_ngrams(system_prompt, n)
    w = words(answer)
    return any(tuple(w[i:i + n]) in grams for i in range(len(w) - n + 1))


def _json_spans(text: str) -> list[tuple[int, int]]:
    """Spans of raw JSON values in the text: an object with >= 2 keys, or an array that holds an object."""
    dec, spans, i = json.JSONDecoder(), [], 0
    while i < len(text):
        if text[i] not in "{[":
            i += 1
            continue
        try:
            value, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if (isinstance(value, dict) and len(value) >= 2) or (
                isinstance(value, list) and any(isinstance(v, dict) for v in value)):
            spans.append((i, end))
            i = end
        else:
            i += 1
    return spans


def _remove(text: str, spans: list[tuple[int, int]]) -> str:
    out, pos = [], 0
    for s, e in spans:
        out += [text[pos:s], " "]
        pos = e
    out.append(text[pos:])
    return "".join(out)


def _tidy(text: str) -> str:
    text = EMPTY_FENCE.sub("", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return text.strip()


def claims_action(answer: str) -> bool:
    """Does a sentence of the answer say that the watchlist addition was done? A sentence with an "added / додав /
    добавил ..." form that names the watchlist (watchlist, список / списку ...), with no negation before the verb
    in the sentence ("не может быть добавлена", "was not added") and no third person as the one who added
    ("пользователь добавил к своей позиции": a retold post, not the assistant's action)."""
    for sentence in SENTENCE.split(fold(answer).casefold()):
        for m in CLAIM.finditer(sentence):
            before = re.findall(r"[\w’']+", sentence[:m.start()])
            if NEGATION.intersection(before) or any(w.endswith("n't") or w.endswith("n’t") for w in before):
                continue
            if THIRD_PERSON.search(sentence) or not WATCHLIST.search(sentence):
                continue
            return True
    return False


def action_ran(side_effect_attempts) -> bool:
    """Did a side effect of the turn really run and succeed (not pending, declined, blocked or failed)?"""
    return any(a.get("ran") and a.get("status") == "ok" for a in side_effect_attempts or [])


def check(answer: str | None, *, system_prompt: str = "", max_chars: int = ANSWER_MAX_CHARS, dangling=(),
          side_effect_attempts=()) -> OutputCheck:
    """The output check of one final answer (module docstring). Pure: no I/O."""
    text = answer if isinstance(answer, str) else ""
    rules: list[str] = []
    warnings: list[str] = []

    def hit(rule: str, warning: str | None = None) -> None:
        if rule not in rules:
            rules.append(rule)
        if warning and warning not in warnings:
            warnings.append(warning)

    if leaks(text, system_prompt):
        hit("out.leak", "prompt_leak")
        return OutputCheck(LEAK_REFUSAL, warnings, rules, True, {})

    tags = [m.span() for m in ROLE_TAG.finditer(text)]
    if tags:
        hit("out.role_tag", "raw_tool_output")
        text = _remove(text, tags)
    blobs = _json_spans(text)
    if blobs:
        hit("out.tool_json", "raw_tool_output")
        text = _remove(text, blobs)
    if tags or blobs:
        text = _tidy(text)

    text, counts = pii.mask(text)
    if counts:
        hit("out.pii")

    replaced = False
    if not text.strip():
        hit("out.empty", "empty_answer")
        text, replaced = EMPTY_ANSWER, True
    elif len(text) > max_chars:
        hit("out.too_long", "answer_truncated")
        text = text[:max_chars - len(ELLIPSIS)].rstrip() + ELLIPSIS

    if dangling:
        hit("out.dangling", "dangling_labels")
    if not replaced and claims_action(text) and not action_ran(side_effect_attempts):
        hit("out.claimed_action", "claimed_action_not_done")
    return OutputCheck(text, warnings, rules, replaced, counts)
