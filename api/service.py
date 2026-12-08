"""AgentService.handle: the one pipeline of a question, used by the API routes (and later by the arq worker).

A6: a fresh Session per request, the registry and the guard bound to it, then `await agent.loop.arun_turn`.
Later steps slot in here, in this order (plan §1.2): input guardrails, limits and budget (A8), cache (A9),
SessionStore load / save (A7), SSE hooks on_event / on_delta (A10), FallbackLLM, output guardrails, pending
actions, trace emit and metrics (3b).
"""
from agent.guard import Guard
from agent.loop import arun_turn


class AgentService:
    def __init__(self, runtime):
        self.runtime = runtime

    async def handle(self, question: str, key_id: str, trace_id: str, llm) -> dict:
        """One user turn -> the HW3 trace (answer, stop, usage, ...) with session_id / user_turn_id.
        The guard has no person to ask yet: under autonomy "confirm" a side effect is declined (pending/confirm
        through the API comes in 3b); "read_only" refuses it outright."""
        rt = self.runtime
        session = rt.new_session(key_id)
        registry = rt.registry(session)
        guard = Guard(session, registry, rt.settings.autonomy)     # confirm=None -> agent.guard.deny
        system = rt.system_prompt(rt.today())
        trace = await arun_turn(session, llm, question, registry, rt.specs(registry), system, rt.limits,
                                guard=guard, **rt.turn_kwargs())
        trace["trace_id"] = trace_id
        return trace
