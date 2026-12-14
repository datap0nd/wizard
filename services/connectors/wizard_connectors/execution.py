"""The structured result of one read: what ran, what it came to, and whether that is what was asked for.

Owner request (14 December 2026, docs/decisions/2026-12-14-reporting-sessions-and-execution-results.md). A read on the
work PC stopped at its second step and its tool event said `ok: true`, since the tool call itself had run; the run was
then recorded as succeeded. One flag was standing for five different things. They are apart here:

- transport_ok: the tool was called and answered (no exception, no refusal by Wizard);
- execution_ok: every step it was sent ran to its end;
- data_retrieved: rows of business data came back;
- validated: those rows are what the read was for (not a sign-in page, an error, a description, part of the pages);
- status: SUCCESS, PARTIAL_SUCCESS, EMPTY, METADATA_ONLY, PENDING, FAILED or BLOCKED, read off the four above and the
  call's intent.

`ok` in a tool event is true only when the step did what it was for (runs.py); a failed required step is never an
unqualified success. Everything here is derived from what the tool returned; nothing is chosen for Gemini."""
from __future__ import annotations

from typing import Any

from . import failures
from .mapping_health import BLOCKED_READ, COMPLETED, EMPTY, NO_DATA, PARTIAL

SUCCESS, PARTIAL_SUCCESS, EMPTY_STATUS, METADATA_ONLY, PENDING, FAILED_STATUS, BLOCKED = (
    "SUCCESS", "PARTIAL_SUCCESS", "EMPTY", "METADATA_ONLY", "PENDING", "FAILED", "BLOCKED")
STATUSES = (SUCCESS, PARTIAL_SUCCESS, EMPTY_STATUS, METADATA_ONLY, PENDING, FAILED_STATUS, BLOCKED)
# A step whose status is one of these did not do what it was for: its tool event is not ok.
NOT_OK = frozenset({FAILED_STATUS, BLOCKED})
DATA, DESCRIBE = "data", "metadata"
INTENTS = (DATA, DESCRIBE)
# Needs the person or a right nobody in the run can give: a recovery in code stops here.
NEEDS_PERSON = frozenset({failures.AUTHENTICATION_REQUIRED, failures.ACCESS_DENIED})
SAID = {SUCCESS: "done", PARTIAL_SUCCESS: "partly", EMPTY_STATUS: "no rows", METADATA_ONLY: "no business rows",
        PENDING: "still running", FAILED_STATUS: "failed", BLOCKED: "blocked"}


def of_retrieval(retrieval: dict[str, Any], *, intent: str = DATA, steps: int = 0, completed_steps: int | None = None,
                 failed_step: int | None = None, failure_code: str | None = None, recovery: list[dict[str, Any]] | None = None,
                 described: bool = False) -> dict[str, Any]:
    """The structured result of a read that answered, from its retrieval outcome (mapping_health) and what its steps
    did. `described`: something that is not rows was read (a menu, prompts, a page's outline)."""
    outcome = str(retrieval.get("outcome"))
    code = failure_code or (failures.CODE_OF_KIND.get(str(retrieval["kind"])) if retrieval.get("kind") else None)
    rows = int(retrieval.get("rows") or 0)
    execution_ok = failed_step is None
    if outcome == COMPLETED:
        status = SUCCESS
    elif outcome == PARTIAL:
        status = PARTIAL_SUCCESS
    elif outcome == EMPTY:
        status = EMPTY_STATUS
    elif outcome == BLOCKED_READ:
        status = BLOCKED
    elif outcome == NO_DATA:
        status = SUCCESS if intent == DESCRIBE and execution_ok else METADATA_ONLY
        code = None if status == SUCCESS else code or failures.METADATA_ONLY
    else:
        status = PENDING if code == failures.REPORT_EXECUTION_PENDING else BLOCKED if code in NEEDS_PERSON else FAILED_STATUS
    if intent == DESCRIBE and status in (EMPTY_STATUS, PARTIAL_SUCCESS) and execution_ok and described:
        status = SUCCESS  # a description was asked for and read; that it holds few or no rows is not a fault
    result: dict[str, Any] = {
        "status": status, "intent": intent, "transport_ok": True, "execution_ok": execution_ok,
        "data_retrieved": rows > 0, "validated": status == SUCCESS and (rows > 0 or intent == DESCRIBE),
        "rows": rows, "steps": steps, "completed_steps": steps if completed_steps is None else completed_steps,
    }
    if failed_step is not None:
        result["failed_step"] = failed_step
    if status != SUCCESS and code:
        result["failure_code"] = code
        result["retryable"] = failures.retryable_code(code)
        result["next"] = failures.ADVICE[code]
    if recovery:
        result["recovery_attempts"] = len(recovery)
        result["recovery"] = recovery
    else:
        result["recovery_attempts"] = 0
    return result


def of_error(code: str | None, message: str | None, *, intent: str = DATA, recovery: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The structured result of a read that ended in an error before anything was read."""
    failure = failures.code_of(code, message)
    kind = failures.kind_of(code, message)
    transport = kind not in (failures.REFUSED, failures.INVALID_REQUEST, failures.BUDGET)
    return {"status": BLOCKED if failure in NEEDS_PERSON else FAILED_STATUS, "intent": intent, "transport_ok": transport,
            "execution_ok": False, "data_retrieved": False, "validated": False, "rows": 0, "failure_code": failure,
            "retryable": failures.retryable_code(failure), "recovery_attempts": len(recovery or []),
            **({"recovery": recovery} if recovery else {})}


def of_outcome(name: str, ok: bool, data: dict[str, Any], error_code: str | None, error_message: str | None) -> dict[str, Any]:
    """The structured result of any tool call, for its event: a read's own when it carries one, else what its rows
    and its error say. A tool that does not read data is SUCCESS or FAILED."""
    own = data.get("execution")
    if isinstance(own, dict) and own.get("status") in STATUSES:
        return own
    if not ok:
        return of_error(error_code, error_message)
    retrieval = data.get("retrieval")
    if isinstance(retrieval, dict) and retrieval.get("outcome"):
        return of_retrieval(retrieval)
    if name.endswith("_run_report") or "row_count" in data:
        rows = data.get("row_count")
        if rows == 0:
            return {"status": EMPTY_STATUS, "intent": DATA, "transport_ok": True, "execution_ok": True,
                    "data_retrieved": False, "validated": False, "rows": 0, "failure_code": failures.EMPTY_RESULT,
                    "retryable": False, "recovery_attempts": 0}
        if isinstance(rows, int):
            return {"status": SUCCESS, "intent": DATA, "transport_ok": True, "execution_ok": True, "data_retrieved": True,
                    "validated": True, "rows": rows, "recovery_attempts": 0}
    return {"status": SUCCESS, "transport_ok": True, "execution_ok": True, "recovery_attempts": 0}


def event_fields(result: dict[str, Any]) -> dict[str, Any]:
    """What a tool event carries of a structured result: enough to tell a call that ran from a read that returned its
    data, without the advice written for Gemini."""
    kept = ("status", "transport_ok", "execution_ok", "data_retrieved", "validated", "failure_code", "retryable",
            "recovery_attempts", "completed_steps", "failed_step", "rows", "intent")
    return {key: result[key] for key in kept if key in result and not (key == "recovery_attempts" and not result[key])}
