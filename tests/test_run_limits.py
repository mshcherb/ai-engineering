"""HW4 3b: a run's own per-turn limit (config runs.<run>.limits, only max_usd for now).

- agent.llm.run_limits(cfg, run): the validated override ({} when the run has none); unknown key or a value that is
  not a positive number -> ValueError. LLM.limits holds it; FallbackLLM.reply_limits(reply) = the backup's override
  when the backup answered (Reply.fallback), else {}.
- agent.loop: once a reply of the backup run came, the checks of the REST of that turn use {**limits, **override}
  (trace["limits"] = the effective ones, trace["limits_run"] = the run); a turn the primary answers is unchanged.
- evals.agent.run.resolve_config: acfg["limits"] = {**agent.limits, **runs[--run].limits}; the task's own limits
  still win (arun_task, estimate usd_worst).
"""
import copy

import pytest

from agent import llm as llm_mod
from agent.llm import LLM, FallbackLLM, Reply
from agent.loop import run_agent
from conftest import FakeLLM, call, llm_cfg, text_reply, tool_reply

FINAL = {"prompt": "agent_partial_v1", "max_output_tokens": 77, "max_input_chars": 4000}


def real_cfg():
    from rag.rewrite import load_config
    return load_config()


# ---------------------------------------------------------------- config

def test_run_limits_none_and_valid():
    cfg = llm_cfg()
    assert llm_mod.run_limits(cfg, "r") == {}
    cfg["runs"]["r"]["limits"] = {"max_usd": 0.03}
    assert llm_mod.run_limits(cfg, "r") == {"max_usd": 0.03}
    assert LLM("r", cfg, client=object()).limits == {"max_usd": 0.03}


@pytest.mark.parametrize("bad", [{"max_steps": 3}, {"max_usd": 0}, {"max_usd": -1}, {"max_usd": "0.03"},
                                 {"max_usd": True}, {"max_usd": None}, [0.03]])
def test_run_limits_invalid(bad):
    cfg = llm_cfg()
    cfg["runs"]["r"]["limits"] = bad
    with pytest.raises(ValueError, match="limits"):
        llm_mod.run_limits(cfg, "r")
    with pytest.raises(ValueError, match="limits"):
        LLM("r", cfg, client=object())


def test_config_backup_has_own_max_usd_primary_none():
    cfg = real_cfg()
    acfg = cfg["agent"]
    assert llm_mod.run_limits(cfg, acfg["run"]) == {}                       # the primary: agent.limits as before
    assert acfg["fallback_run"] == "gpt41_mini_t0_azure"
    own = llm_mod.run_limits(cfg, acfg["fallback_run"])
    assert own == {"max_usd": 0.03} and own["max_usd"] > acfg["limits"]["max_usd"]
    for run in cfg["runs"]:                                                 # every run's override is valid
        llm_mod.run_limits(cfg, run)


def test_fallback_reply_limits():
    cfg = llm_cfg()
    cfg["runs"]["b"] = {**cfg["runs"]["r"], "limits": {"max_usd": 0.03}}
    fb = FallbackLLM(LLM("r", cfg, client=object()), LLM("b", cfg, client=object()))
    assert fb.reply_limits(Reply("x", run="r")) == {}
    assert fb.reply_limits(Reply("x", run="b", fallback=True)) == {"max_usd": 0.03}
    assert FallbackLLM(LLM("r", cfg, client=object())).reply_limits(Reply("x", run="r")) == {}


# ---------------------------------------------------------------- loop

class FallbackFake(FakeLLM):
    """A FakeLLM with FallbackLLM's reply_limits: a reply with fallback=True gets the backup's override."""

    def __init__(self, script, override, **kw):
        super().__init__(script, **kw)
        self.override = override

    def reply_limits(self, reply):
        return dict(self.override) if reply.fallback else {}


def backup(r: Reply) -> Reply:
    r.run, r.fallback = "b", True
    return r


def run(llm, registry, limits):
    return run_agent(llm, "question?", registry, [{"type": "function"}], "system", limits, final=FINAL)


def test_loop_backup_reply_uses_its_override(registry, limits):
    limits["max_usd"] = 0.01
    llm = FallbackFake([backup(tool_reply(call("echo", '{"word": "hi"}'), usd=0.0102)), backup(text_reply("итог"))],
                       {"max_usd": 0.03})
    t = run(llm, registry, limits)
    assert (t["stop"], t["answer"]) == ("answer", "итог")                  # 0.0102 < the backup's 0.03
    assert t["limits"]["max_usd"] == 0.03 and t["limits_run"] == "b"
    assert limits["max_usd"] == 0.01                                        # the caller's dict is not changed


def test_loop_backup_override_still_stops(registry, limits):
    limits["max_usd"] = 0.01
    llm = FallbackFake([backup(tool_reply(call("echo", '{"word": "hi"}'), usd=0.031)), text_reply("итог")],
                       {"max_usd": 0.03})
    t = run(llm, registry, limits)
    assert t["stop"] == "max_usd: 0.0310 > 0.03"


def test_loop_override_sticks_after_primary_returns(registry, limits):
    """Once the backup answered a step, the rest of the turn keeps its override (also if the primary is back)."""
    limits["max_usd"] = 0.01
    llm = FallbackFake([backup(tool_reply(call("echo", '{"word": "a"}'), usd=0.006)),
                        tool_reply(call("echo", '{"word": "b"}'), usd=0.006), text_reply("итог")],
                       {"max_usd": 0.03})
    t = run(llm, registry, limits)
    assert t["stop"] == "answer" and t["limits"]["max_usd"] == 0.03


def test_loop_primary_reply_unchanged(registry, limits):
    limits["max_usd"] = 0.01
    llm = FallbackFake([tool_reply(call("echo", '{"word": "hi"}'), usd=0.0102), text_reply("итог")],
                       {"max_usd": 0.03})
    t = run(llm, registry, limits)
    assert t["stop"] == "max_usd: 0.0102 > 0.01"
    assert t["limits"]["max_usd"] == 0.01 and "limits_run" not in t


def test_loop_plain_llm_trace_keys_unchanged(registry, limits):
    t = run(FakeLLM([text_reply("итог")]), registry, limits)
    assert t["limits"] == limits and "limits_run" not in t


# ---------------------------------------------------------------- eval runner

def test_runner_backup_run_effective_limits():
    from evals.agent.run import estimate, parse_args, resolve_config
    from evals.agent.taskset import load_tasks
    cfg = real_cfg()
    base = copy.deepcopy(cfg["agent"]["limits"])
    acfg = resolve_config(cfg, parse_args(["--run", "gpt41_mini_t0_azure"]))
    assert acfg["limits"] == {**base, "max_usd": 0.03}
    assert cfg["agent"]["limits"] == base                                   # the input config is not changed
    primary = resolve_config(cfg, parse_args([]))
    assert primary["limits"] == base                                        # gpt4o_mini_t0: no override
    tasks = load_tasks()
    plain = [t for t in tasks if "max_usd" not in t.limits]
    own = [t for t in tasks if "max_usd" in t.limits]
    assert plain
    per_turn = lambda a, ts: estimate(ts, 1, a)["usd_worst"] / sum(len(t.turns) for t in ts)   # noqa: E731
    assert per_turn(acfg, plain[:1]) == pytest.approx(0.03 + 0.001)
    assert per_turn(primary, plain[:1]) == pytest.approx(base["max_usd"] + 0.001)
    for t in own:                                                           # the task's own max_usd still wins
        assert estimate([t], 1, acfg)["usd_worst"] == pytest.approx(len(t.turns) * (t.limits["max_usd"] + 0.001))


def test_runner_task_limits_win_over_run_override(monkeypatch):
    """arun_task merges {**acfg.limits (run override included), **task.limits}: checked on the limits the loop gets."""
    import evals.agent.run as run_mod
    from evals.agent.taskset import load_tasks
    cfg = real_cfg()
    acfg = run_mod.resolve_config(cfg, run_mod.parse_args(["--run", "gpt41_mini_t0_azure"]))
    seen = []

    async def fake_turn(session, llm, text, registry, specs, system, limits, **kw):
        seen.append(dict(limits))
        return {"answer": "x", "stop": "answer", "limits": dict(limits)}
    import agent.loop
    monkeypatch.setattr(agent.loop, "arun_turn", fake_turn)
    task = next(t for t in load_tasks() if not t.limits and not t.faults and not set(t.requires) & {"search_opinions"})
    task_own = task.model_copy(update={"limits": {"max_usd": 0.005}})
    from agent.loop import load_descriptions
    desc = load_descriptions(acfg["tools_version"])
    first = run_mod.run_task(task, 1, None, acfg, "system", desc)
    n = len(seen)
    second = run_mod.run_task(task_own, 1, None, acfg, "system", desc)
    assert "error" not in first and "error" not in second
    assert n and seen[0]["max_usd"] == 0.03 and seen[n]["max_usd"] == 0.005
