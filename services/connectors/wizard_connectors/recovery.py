"""A bounded recovery, decided in code: what Wizard does about a failure before Gemini hears of it.

Owner request (14 December 2026, docs/decisions/2026-12-14-reporting-sessions-and-execution-results.md). On the work PC
a read of ASAP failed once with "the reporting session is unavailable" and the run left ASAP for another source with
other coverage. The failure was one Wizard could have put right by itself: the portal was signed in and its reporting
application had not started on the page the browser was on.

A recovery here is small and closed. For the few failure codes whose cause Wizard can change without choosing anything
for the question (an application still starting, a reporting page that is gone, a sign-in that ended, a report still
running, a dropped connection), `Recovery.next` names the next action, each connector's strategy carries it out, and
the read runs once more. It never repeats an action that changed nothing, never starts a report a second time, never
changes what was asked for, and stops at its limits (attempts, seconds) or as soon as the failure is one for the
person (a sign-in Wizard could not renew, a missing right) or for Gemini (a missing answer, a wrong value, a target
that is not there). Those go on with the code's advice (failures.ADVICE): the meaning of the question stays Gemini's.

The run's own gate (runs.py) keeps its limits beside this: tool calls, time, usage, and a call that already failed for
a reason sending it again cannot change."""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import failures

# Actions a connector's strategy can carry out.
WAIT = "wait_for_application"        # wait for the application that is starting, without reloading it
ESTABLISH = "establish_reporting"    # open the reporting application the portal's own way, then check it with a light read
RENEW = "renew_sign_in"              # the supported renewal: single sign-on, then the account the person saved
POLL = "poll_execution"              # ask for the same execution again; never start another
RESEND = "send_once_more"            # a dropped connection: the same read, once
ACTIONS = (WAIT, ESTABLISH, RENEW, POLL, RESEND)

# The actions worth trying for a code, in order. A code that is not here is not recovered in code.
PLAN: dict[str, tuple[str, ...]] = {
    failures.APPLICATION_NOT_READY: (WAIT, ESTABLISH),
    failures.REPORTING_SESSION_UNAVAILABLE: (ESTABLISH,),
    failures.SESSION_EXPIRED: (RENEW,),
    failures.REPORT_EXECUTION_PENDING: (POLL,),
    failures.TRANSIENT_NETWORK_FAILURE: (RESEND,),
}
# Why a code is not recovered in code, for the record.
LEFT_TO = {
    failures.AUTHENTICATION_REQUIRED: "the person (Wizard could not renew the sign-in)",
    failures.ACCESS_DENIED: "the person (a right is missing; Wizard does not go around it)",
}
DONE, UNCHANGED, FAILED_ACTION = "recovered", "unchanged", "failed"


@dataclass(frozen=True)
class Budget:
    attempts: int = 2
    seconds: float = 60.0


@dataclass(frozen=True)
class Decision:
    action: str | None
    why: str

    def __bool__(self) -> bool:
        return self.action is not None


class Strategy(Protocol):
    """What a platform can do about a failure. Each returns True when the cause is gone."""
    def supports(self, action: str) -> bool: ...
    def carry_out(self, action: str) -> bool: ...


@dataclass
class Recovery:
    """One read's recovery: what was tried, and whether anything is left to try within the limits."""
    budget: Budget = field(default_factory=Budget)
    clock: Callable[[], float] = time.monotonic
    attempts: list[dict[str, Any]] = field(default_factory=list)
    started: float | None = None

    def __post_init__(self) -> None:
        if self.started is None:
            self.started = self.clock()

    def next(self, code: str, supported: Callable[[str], bool] | None = None) -> Decision:
        """The next action for this failure code, or a Decision with no action and the reason to stop."""
        plan = PLAN.get(code)
        if plan is None:
            return Decision(None, "left to " + LEFT_TO.get(code, "Gemini (the failure is about the request, not the session)"))
        if len(self.attempts) >= self.budget.attempts:
            return Decision(None, f"the recovery's {self.budget.attempts} attempts are used")
        assert self.started is not None
        if self.clock() - self.started > self.budget.seconds:
            return Decision(None, "the recovery's time is used")
        tried = {a["action"] for a in self.attempts if a["code"] == code}
        for action in plan:
            if action in tried:
                continue  # the same action for the same failure changes nothing a second time
            if supported is not None and not supported(action):
                continue
            return Decision(action, f"{code}: {action.replace('_', ' ')}")
        return Decision(None, "every action for this failure was tried and it came back")

    def record(self, code: str, action: str, outcome: str, detail: str = "") -> None:
        assert self.started is not None
        self.attempts.append({"code": code, "action": action, "outcome": outcome,
                              "after_s": round(self.clock() - self.started, 1), **({"detail": detail[:200]} if detail else {})})

    def run(self, code: str, strategy: Strategy) -> bool:
        """Carry out the next action for this code with the platform's strategy. True: the cause is gone and the read
        is worth running once more."""
        decision = self.next(code, strategy.supports)
        if not decision or decision.action is None:
            return False
        try:
            gone = strategy.carry_out(decision.action)
        except Exception as error:  # noqa: BLE001 - a recovery that fails is recorded, never raised over the read's own error
            self.record(code, decision.action, FAILED_ACTION, str(error).splitlines()[0] if str(error) else type(error).__name__)
            return False
        self.record(code, decision.action, DONE if gone else UNCHANGED)
        return gone

    def public(self) -> list[dict[str, Any]]:
        return list(self.attempts)
