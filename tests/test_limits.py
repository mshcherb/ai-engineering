"""agent.loop: every limit stops with its name in trace["stop"], the partial-answer call without tools,
the code fallback, max_repeats. No network: a scripted FakeLLM."""
import time

from agent.loop import run_agent, stop_reason
from agent.tools import make_tool
from conftest import EchoArgs, EchoOut, FakeLLM, call, text_reply, tool_reply

FINAL = {"prompt": "agent_partial_v1", "max_output_tokens": 77, "max_input_chars": 4000}


def run(llm, registry, limits, **kw):
    return run_agent(llm, "question?", registry, [{"type": "function"}], "system", limits, final=FINAL, **kw)


def searching(n):
    """n tool-calling replies, each with new arguments (no repeats)."""
    return [tool_reply(call("echo", f'{{"word": "w{i}"}}', id=f"c{i}")) for i in range(n)]


def test_answer_is_not_partial(registry, limits):
    llm = FakeLLM([tool_reply(call("echo", '{"word": "hi"}')), text_reply("done [E1]")])
    t = run(llm, registry, limits)
    assert (t["stop"], t["answer"], t["partial"], t["answer_source"]) == ("answer", "done [E1]", False, "model")
    assert t["final_call"] is None and len(llm.calls) == 2
    assert t["tool_calls"][0]["error_kind"] == "none"


def test_max_steps_then_final_call_without_tools(registry, limits):
    limits["max_steps"] = 2
    llm = FakeLLM(searching(2) + [text_reply("частичный итог [E1]", tin=500, tout=50, usd=0.0005)])
    t = run(llm, registry, limits)
    assert t["stop"].startswith("max_steps: 2 model calls")
    final = llm.calls[-1]
    assert final["specs"] is None and final["max_tokens"] == 77           # no tools, hard output cap
    assert all(m["role"] in ("system", "user") for m in final["messages"])  # flat context, no tool messages
    prompt = final["messages"][-1]["content"]
    assert "stopped by the limit max_steps" in prompt and "[E1] w0" in prompt
    assert (t["answer"], t["partial"], t["answer_source"]) == ("частичный итог [E1]", True, "final_call")
    assert t["final_call"]["status"] == "ok" and t["final_call"]["usd"] == 0.0005
    assert abs(t["usd"] - (2 * tool_reply().usd + 0.0005)) < 1e-9             # final call counted in the total
    assert t["tokens_in"] == 2 * 100 + 500


def test_final_call_fails_answer_built_in_code(registry, limits):
    limits["max_steps"] = 1
    llm = FakeLLM(searching(1) + [RuntimeError("provider down")])
    t = run(llm, registry, limits)
    assert t["final_call"]["status"] == "error" and "provider down" in t["final_call"]["error"]
    assert t["partial"] and t["answer_source"] == "code"
    assert "Работа остановлена по лимиту max_steps" in t["answer"] and "[E1]" in t["answer"]


def test_final_call_empty_answer_built_in_code(registry, limits):
    limits["max_steps"] = 1
    t = run(FakeLLM(searching(1) + [text_reply("")]), registry, limits)
    assert t["final_call"]["status"] == "empty" and t["answer_source"] == "code" and t["answer"]


def test_max_tokens_spent(registry, limits):
    limits["max_tokens"] = 1000
    t = run(FakeLLM([tool_reply(call("echo", '{"word": "hi"}'), tin=1200), text_reply("итог")]), registry, limits)
    assert t["stop"] == "max_tokens: 1220 > 1000"
    assert t["partial"] and t["answer"] == "итог"


def test_max_tokens_forecast_of_next_call(registry, limits):
    limits["max_tokens"] = 700                     # 320 used; the next call carries ~320 + tool result + 100 out
    t = run(FakeLLM([tool_reply(call("echo", '{"word": "hi"}'), tin=300), text_reply("итог")]), registry, limits)
    assert t["stop"].startswith("max_tokens: 320 used + ~") and t["stop"].endswith("for the next call > 700")
    assert len(t["steps"]) == 1


def test_max_tokens_before_the_first_call(registry, limits):
    limits["max_tokens"] = 50
    llm = FakeLLM([text_reply("итог")])
    t = run_agent(llm, "q" * 600, registry, [], "system", limits, final=FINAL)
    assert t["stop"].startswith("max_tokens: 0 used + ~") and t["steps"] == []
    assert t["answer"] == "итог" and t["partial"]


def test_max_usd_spent(registry, limits):
    limits["max_usd"] = 0.01
    t = run(FakeLLM([tool_reply(call("echo", '{"word": "hi"}'), usd=0.0102), text_reply("итог")]), registry, limits)
    assert t["stop"] == "max_usd: 0.0102 > 0.01"


def test_max_usd_forecast(registry, limits):
    limits["max_usd"] = 0.015                      # expensive model: the next call alone would cost > $0.014
    llm = FakeLLM([tool_reply(call("echo", '{"word": "hi"}'), usd=0.001), text_reply("итог")], price_in=200)
    t = run(llm, registry, limits)
    assert t["stop"].startswith("max_usd: 0.0010 used + ~") and len(t["steps"]) == 1


def test_max_seconds_bounds_a_running_tool(limits):
    limits["max_seconds"] = 1
    reg = {"echo": make_tool(EchoArgs, EchoOut, lambda a: time.sleep(3) or {"label": "E1", "text": "x"})}
    llm = FakeLLM([tool_reply(call("echo", '{"word": "hi"}'))])
    t0 = time.perf_counter()
    t = run(llm, reg, limits, tool_timeout=10)
    assert time.perf_counter() - t0 < 2.5                         # not 3 s of the tool, not 10 s of tool_timeout
    assert t["tool_calls"][0]["error_kind"] == "timeout"
    assert t["stop"].startswith("max_seconds:")
    assert t["final_call"]["status"] == "skipped" and len(llm.calls) == 1   # no time for a model call
    assert t["answer_source"] == "code" and "остановлена по лимиту max_seconds" in t["answer"]


def test_max_repeats_error_then_stop(limits):
    ran = []
    reg = {"echo": make_tool(EchoArgs, EchoOut, lambda a: ran.append(1) or {"label": "E1", "text": a.word})}
    same = ['{"word": "hi"}', '{"times": 1, "word": "hi"}', '{"word":"hi"}', '{"word": "hi", "times": 1}']
    llm = FakeLLM([tool_reply(call("echo", a, id=f"c{i}")) for i, a in enumerate(same)] + [text_reply("итог")])
    t = run(llm, reg, limits)                                     # max_repeats 2
    assert len(ran) == 2                                          # the 3rd and 4th identical calls are not run
    kinds = [c["error_kind"] for c in t["tool_calls"]]
    assert kinds == ["none", "none", "repeat", "repeat"]
    assert "already called 2 times" in t["tool_calls"][2]["result"]
    assert t["stop"] == "max_repeats: echo called 4 times with the same arguments (limit 2)"
    assert t["answer"] == "итог" and t["partial"]


def test_repeat_error_lets_the_model_recover(registry, limits):
    llm = FakeLLM([tool_reply(call("echo", '{"word": "hi"}', id=f"c{i}")) for i in range(3)]
                  + [tool_reply(call("echo", '{"word": "other"}', id="c9")), text_reply("готово")])
    t = run(llm, registry, limits)
    assert t["stop"] == "answer" and not t["partial"]
    assert [c["error_kind"] for c in t["tool_calls"]] == ["none", "none", "repeat", "none"]


def test_llm_error_stop_with_code_answer(registry, limits):
    llm = FakeLLM([tool_reply(call("echo", '{"word": "hi"}')), TimeoutError("read timeout")])
    t = run(llm, registry, limits)
    assert t["stop"] == "llm_error: TimeoutError: read timeout"
    assert t["final_call"]["status"] == "skipped" and len(llm.calls) == 2
    assert t["answer_source"] == "code" and "ошибки модели" in t["answer"] and "[E1]" in t["answer"]


def test_code_answer_without_tool_results(registry, limits):
    t = run(FakeLLM([RuntimeError("boom")]), registry, limits)
    assert t["partial"] and "ничего не вернули" in t["answer"]


def test_errors_reach_the_model_as_text(registry, limits):
    llm = FakeLLM([tool_reply(call("echo", '{"wrd": "hi"}')), tool_reply(call("echo", '{"word": "hi"}', id="c2")),
                   text_reply("ok")])
    t = run(llm, registry, limits)
    second = llm.calls[1]["messages"]
    assert second[-1]["role"] == "tool" and "wrd: unknown field" in second[-1]["content"]
    assert [c["error_kind"] for c in t["tool_calls"]] == ["bad_args", "none"]


def test_stop_reason_order_and_names():
    base = {"steps": [{}] * 2, "tool_calls": [], "tokens_in": 0, "tokens_out": 0, "usd": 0.0}
    lim = {"max_steps": 6, "max_tokens": 1000, "max_usd": 0.01, "max_seconds": 60, "max_repeats": 2}
    assert stop_reason(base, lim, 0) is None
    assert stop_reason({**base, "steps": [{}] * 6}, lim, 0).startswith("max_steps")
    assert stop_reason(base, lim, 61).startswith("max_seconds")
    assert stop_reason({**base, "tokens_in": 1001}, lim, 0).startswith("max_tokens")
    assert stop_reason({**base, "usd": 0.02}, lim, 0).startswith("max_usd")
    assert stop_reason(base, lim, 0, next_tokens=1001).startswith("max_tokens")
    assert stop_reason(base, lim, 0, next_usd=0.011).startswith("max_usd")
