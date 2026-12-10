"""Request / response bodies of the API (Pydantic, extra="forbid" both ways).

The question's length cap comes from Settings.max_question_chars (config api.max_question_chars) and is checked
in AgentService.admit, so it follows the config without a schema rebuild; an over-long question is the same 422
invalid_request as any other bad body. QUESTION_MAX_CHARS is a static upper bound in the schema itself, so a
huge body is refused by validation whatever the config says.

AskResponse.stop is the stop CODE only (the text before the first ":", e.g. "max_tokens"); the full reason with
its numbers stays in the trace and the log."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator

SESSION_ID_PATTERN = r"^[0-9a-f]{32}$"     # = api.sessions.SESSION_ID_RE (uuid4 hex); anything else is a 422
QUESTION_MAX_CHARS = 20000                 # static cap; the configurable (smaller) one is api.max_question_chars


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AskRequest(Strict):
    question: StrictStr = Field(min_length=1, max_length=QUESTION_MAX_CHARS, description="the user's question")
    session_id: StrictStr | None = Field(None, pattern=SESSION_ID_PATTERN,
                                         description="continue this session of the same key; absent = a new one")
    no_cache: bool = Field(False, description="neither read nor write the response cache (benchmarks, alert demo)")

    @field_validator("question")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("question is blank")
        return v


class Usage(Strict):
    steps: int
    tokens_in: int
    tokens_out: int
    cached_tokens: int
    usd: float                      # from the token prices in config.yaml
    usd_real: float | None = None   # usage.cost reported by the provider, None when absent


class PendingAction(Strict):
    """A side effect that waits for the person (B4, D5): confirm or decline it with
    POST /v1/actions/{action_id}/confirm {"approve": true | false} and the same API key, within expires_in_s."""
    action_id: str
    tool: str
    args: dict                      # the tool's arguments, PII masked
    expires_in_s: int


class AskResponse(Strict):
    answer: str
    session_id: str
    trace_id: str
    user_turn_id: int
    stop: str | None = None         # None = answered within the limits; else the stop code (partial answer)
    partial: bool = False
    check_note: str = ""            # note of the numbers / citations check ("" = all fine)
    usage: Usage
    pending_action: PendingAction | None = None         # the (first) action waiting for confirmation
    pending_actions: list[PendingAction] = Field(default_factory=list)  # all of them (several distinct calls)
    fallback: Literal["backup"] | None = None   # "backup": the primary model failed, the backup run answered
    degraded: bool = False          # both models down: the stale copy of a cached answer (X-Degraded: stale-cache)
    # the output check (guardrails.output): prompt_leak, raw_tool_output, empty_answer, answer_truncated,
    # dangling_labels, claimed_action_not_done ([] = nothing to say)
    warnings: list[str] = Field(default_factory=list)


class ConfirmRequest(Strict):
    approve: StrictBool = Field(description="true = do the action, false = decline it")


class ConfirmResponse(Strict):
    action_id: str
    status: Literal["done", "declined"]
    tool: str
    args: dict                      # PII masked
    result: dict | None = None      # the tool's result (status "done")
    session_id: str
    trace_id: str


class ErrorBody(Strict):
    error: str                      # machine code: invalid_request, unauthorized, not_found, unavailable, ...
    message: str
    trace_id: str | None = None


def stop_code(stop: str | None) -> str | None:
    """The code of a HW3 stop reason ("max_tokens: 1234 used ..." -> "max_tokens"); None for a plain answer."""
    if stop is None or stop == "answer":
        return None
    return str(stop).split(":", 1)[0].strip() or None


def to_response(trace: dict, trace_id: str) -> AskResponse:
    """The JSON answer of one finished turn (the HW3 trace with session_id / user_turn_id). stop: the code only."""
    return AskResponse(
        answer=trace["answer"] or "", session_id=trace["session_id"], trace_id=trace_id,
        user_turn_id=trace["user_turn_id"], stop=stop_code(trace.get("stop")),
        partial=bool(trace.get("partial")), check_note=trace.get("check_note") or "",
        usage=Usage(steps=len(trace.get("steps") or []), tokens_in=trace.get("tokens_in", 0),
                    tokens_out=trace.get("tokens_out", 0), cached_tokens=trace.get("cached_tokens", 0),
                    usd=trace.get("usd", 0.0), usd_real=trace.get("usd_real")),
        pending_action=(trace.get("pending") or [None])[0], pending_actions=trace.get("pending") or [],
        fallback=trace.get("fallback"), degraded=bool(trace.get("degraded")),
        warnings=list(trace.get("warnings") or []))


class JobAccepted(Strict):
    job_id: str
    status: Literal["queued"] = "queued"


class JobStatus(Strict):
    job_id: str
    status: Literal["queued", "running", "done", "failed"]
    result: AskResponse | None = None   # status "done"
    error: str | None = None            # status "failed": model_unavailable, not_found, session_busy, job_failed, ...
    message: str | None = None
