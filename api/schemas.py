"""Request / response bodies of the API (Pydantic, extra="forbid" both ways).

The question's length cap comes from Settings.max_question_chars (config api.max_question_chars) and is checked
in the route, so it follows the config without a schema rebuild; an over-long question is the same 422
invalid_request as any other bad body."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

SESSION_ID_PATTERN = r"^[0-9a-f]{32}$"     # = api.sessions.SESSION_ID_RE (uuid4 hex); anything else is a 422


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AskRequest(Strict):
    question: StrictStr = Field(min_length=1, description="the user's question")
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


class AskResponse(Strict):
    answer: str
    session_id: str
    trace_id: str
    user_turn_id: int
    stop: str | None = None         # None = answered within the limits; else the HW3 stop reason (partial answer)
    partial: bool = False
    check_note: str = ""            # note of the numbers / citations check ("" = all fine)
    usage: Usage


class ErrorBody(Strict):
    error: str                      # machine code: invalid_request, unauthorized, not_found, unavailable, ...
    message: str
    trace_id: str | None = None


def to_response(trace: dict, trace_id: str) -> AskResponse:
    """The JSON answer of one finished turn (the HW3 trace with session_id / user_turn_id)."""
    stop = trace.get("stop")
    return AskResponse(
        answer=trace["answer"] or "", session_id=trace["session_id"], trace_id=trace_id,
        user_turn_id=trace["user_turn_id"], stop=None if stop == "answer" else stop,
        partial=bool(trace.get("partial")), check_note=trace.get("check_note") or "",
        usage=Usage(steps=len(trace.get("steps") or []), tokens_in=trace.get("tokens_in", 0),
                    tokens_out=trace.get("tokens_out", 0), cached_tokens=trace.get("cached_tokens", 0),
                    usd=trace.get("usd", 0.0), usd_real=trace.get("usd_real")))


class JobAccepted(Strict):
    job_id: str
    status: Literal["queued"] = "queued"


class JobStatus(Strict):
    job_id: str
    status: Literal["queued", "running", "done", "failed"]
    result: AskResponse | None = None   # status "done"
    error: str | None = None            # status "failed": model_unavailable, not_found, session_busy, job_failed, ...
    message: str | None = None
