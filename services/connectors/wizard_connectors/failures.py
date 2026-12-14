"""What kind of failure a tool call ended in, and what may be done about it.

Owner request (14 December 2026, docs/decisions/2026-12-14-mapping-maturity-and-recovery.md): a failed read used to
come back as one error code and a sentence, and the same call was tried again whatever it said. Every failure now has a
kind, so Gemini, the run's gate and the mapping health all tell an expired sign-in from a missing right, a missing
parameter, a target that does not exist, an empty result, a timeout, a changed schema and a read that stopped
part-way, and each kind says whether the same call may be sent again.

A classification describes; it chooses nothing. The tools still refuse what they refused, Gemini still decides what to
read next, and the gate (runs.py) only stops a call that already failed for a reason sending it again cannot change."""
from __future__ import annotations

import re
from dataclasses import dataclass

AUTHENTICATION = "authentication"          # the sign-in ended, or the account's credentials were refused
AUTHORIZATION = "authorization"            # signed in, but this person or account may not read it
MISSING_PARAMETERS = "missing_parameters"  # the call lacks a value the target needs
INVALID_TARGET = "invalid_target"          # the report, script, table, column, frame or element does not exist
EMPTY_DATASET = "empty_dataset"            # it ran and answered with no rows
TIMEOUT = "timeout"                        # it did not answer in time
SCHEMA_CHANGE = "schema_change"            # it answered with other columns than the mapping holds
INCOMPLETE = "incomplete_execution"        # it stopped part-way: some steps ran, or the reply was cut
UNREACHABLE = "unreachable"                # the source could not be reached at all (network, VPN, the service down)
REFUSED = "refused"                        # Wizard's own rules refused it: sending it again changes nothing
INVALID_REQUEST = "invalid_request"        # the call itself is wrong (its SQL, a step, an argument)
BUDGET = "budget"                          # the run's own limits: tool calls, time, usage
OTHER = "other"
KINDS = (AUTHENTICATION, AUTHORIZATION, MISSING_PARAMETERS, INVALID_TARGET, EMPTY_DATASET, TIMEOUT, SCHEMA_CHANGE,
         INCOMPLETE, UNREACHABLE, REFUSED, INVALID_REQUEST, BUDGET, OTHER)

# Each kind in a few words, for the person (the run's outcome line, the mapping health).
SAID = {
    AUTHENTICATION: "the sign-in ended", AUTHORIZATION: "no access", MISSING_PARAMETERS: "a parameter was missing",
    INVALID_TARGET: "it was not found under that name", EMPTY_DATASET: "it returned no rows", TIMEOUT: "it did not "
    "answer in time", SCHEMA_CHANGE: "its columns changed", INCOMPLETE: "it stopped part-way", UNREACHABLE: "it could "
    "not be reached", REFUSED: "Wizard's read-only rules refused it", INVALID_REQUEST: "the call was not valid",
    BUDGET: "the run's limit was reached", OTHER: "it failed",
}

# Whether the identical call may be sent again in the same run. NEVER: the answer cannot differ (the tools only read).
# ONCE: the cause may pass (a view being refreshed, a dropped connection, a browser started again).
NEVER, ONCE = "never", "once"

RECOVERY = {
    AUTHENTICATION: "The sign-in ended. Wizard already tried to renew it; the person signs in again (the yellow bar names "
                    "the portal). Answer with what the other sources read and say what this one would have added.",
    AUTHORIZATION: "This person may not read it: another way to the same object is refused too. Name what is needed and "
                   "where access is requested, and use a source they can read.",
    MISSING_PARAMETERS: "Give every parameter the error names, in the format of its example, then send the call again.",
    INVALID_TARGET: "It does not exist under that name. Look the name up (the portal's map, the dataset note, "
                    "information_schema) rather than guessing another spelling.",
    EMPTY_DATASET: "It ran and answered with no rows. Check the filter values and their format against the map or the "
                   "note (a week written as a date, a code written as a name) before you conclude there is no data.",
    TIMEOUT: "It did not answer in time. Narrow it (fewer rows, a shorter period, fewer steps in one call) rather than "
             "sending the same call again.",
    SCHEMA_CHANGE: "The source answers with other columns than its mapping holds: read what it returns now, say that the "
                   "mapping is out of date, and do not fill the missing columns in.",
    INCOMPLETE: "It stopped part-way. Read what the steps before returned, then continue from the step that stopped "
                "instead of starting over.",
    UNREACHABLE: "The source cannot be reached from this PC now (the network, the VPN or the service itself). Signing in "
                 "does not help. Answer with what the other sources read and say this one could not be reached.",
    REFUSED: "Wizard's read-only rules refused it, and they refuse it every time. Read the data another way, or say what "
             "could not be read.",
    INVALID_REQUEST: "The call itself is wrong. Correct it as the error says, then send the corrected call.",
    BUDGET: "The run's limit is reached. Answer with what you have and say what is missing.",
    OTHER: "Read the error, then try another way to the same data once; otherwise answer with what you have.",
}

BY_CODE = {
    # Sign-in and sessions.
    "sign_in_required": AUTHENTICATION, "session_needed": AUTHENTICATION, "signing_in": AUTHENTICATION,
    "gemini_signin_required": AUTHENTICATION, "chatgpt_signin_required": AUTHENTICATION,
    "claude_signin_required": AUTHENTICATION, "claude_code_signin_required": AUTHENTICATION,
    # Rights.
    "not_entitled": AUTHORIZATION, "schema_not_allowed": AUTHORIZATION, "portal_not_available": AUTHORIZATION,
    "system_not_available": AUTHORIZATION, "report_not_available": AUTHORIZATION, "not_a_nerp_view": AUTHORIZATION,
    "system_off": AUTHORIZATION, "access_denied": AUTHORIZATION,
    # What the call lacks.
    "script_params_missing": MISSING_PARAMETERS, "missing_prompt": MISSING_PARAMETERS,
    # What does not exist.
    "script_not_found": INVALID_TARGET, "not_found": INVALID_TARGET, "frame_not_found": INVALID_TARGET,
    "element_not_found": INVALID_TARGET, "page_not_found": INVALID_TARGET, "unknown_system": INVALID_TARGET,
    "unknown_note": INVALID_TARGET, "unknown_file": INVALID_TARGET, "unknown_part": INVALID_TARGET,
    "unknown_evidence": INVALID_TARGET, "unknown_column": INVALID_TARGET, "unknown_deck": INVALID_TARGET,
    "unknown_area": INVALID_TARGET, "unknown_tool": INVALID_TARGET, "path_gone": INVALID_TARGET,
    "wrong_system": INVALID_TARGET,
    # Retrieval outcomes that are not errors of the tool.
    "empty_dataset": EMPTY_DATASET, "schema_changed": SCHEMA_CHANGE,
    # Time.
    "browser_timeout": TIMEOUT,
    # Part-way.
    "step_failed": INCOMPLETE, "browser_failed": INCOMPLETE, "tool_failed": INCOMPLETE, "result_too_large": INCOMPLETE,
    "portal_error": INCOMPLETE, "session_renewed": INCOMPLETE,
    # Out of reach.
    "portal_unreachable": UNREACHABLE, "source_unavailable": UNREACHABLE, "browser_unavailable": UNREACHABLE,
    "browser_busy": UNREACHABLE, "metronome_unavailable": UNREACHABLE, "portals_unavailable": UNREACHABLE,
    "not_configured": UNREACHABLE,
    # Wizard's own rules.
    "request_refused": REFUSED, "click_refused": REFUSED, "host_not_allowed": REFUSED, "use_saved_script": REFUSED,
    "refused": REFUSED, "navigation_only": REFUSED, "task_only": REFUSED, "unproven_absence": REFUSED,
    "repeated_call": REFUSED, "failed_before": REFUSED, "no_one_to_ask": REFUSED, "already_asked": REFUSED,
    "asked_person": REFUSED, "not_a_query": REFUSED, "verified_kept": REFUSED,
    # The call itself.
    "invalid_arguments": INVALID_REQUEST, "invalid_sql": INVALID_REQUEST, "invalid_step": INVALID_REQUEST,
    "invalid_filter": INVALID_REQUEST, "invalid_group_by": INVALID_REQUEST, "invalid_measure": INVALID_REQUEST,
    "invalid_sort": INVALID_REQUEST, "invalid_visual": INVALID_REQUEST, "invalid_change": INVALID_REQUEST,
    "calculation_error": INVALID_REQUEST,
    # Limits.
    "tool_budget_exhausted": BUDGET, "loop_stopped": BUDGET, "usage_budget_reached": BUDGET, "time_nearly_up": BUDGET,
}

# PostgreSQL's own error classes (SQLSTATE), as its messages carry them.
SQLSTATE = re.compile(r"SQLSTATE ([0-9A-Z]{5})")
BY_SQLSTATE = {"28000": AUTHENTICATION, "28P01": AUTHENTICATION, "42501": AUTHORIZATION, "42P01": INVALID_TARGET,
               "42703": INVALID_TARGET, "3F000": INVALID_TARGET, "3D000": INVALID_TARGET, "42883": INVALID_TARGET,
               "57014": TIMEOUT, "42601": INVALID_REQUEST, "08006": UNREACHABLE, "08001": UNREACHABLE,
               "57P03": UNREACHABLE, "53300": UNREACHABLE}
# What a message says when its code does not: the database's and the browser's own words.
BY_WORDS = (
    (AUTHENTICATION, re.compile(r"password authentication failed|session (has )?(expired|ended)|needs renewing|"
                                r"sign[- ]in (page|required)|not signed in|\b401\b|unauthori[sz]ed", re.I)),
    (AUTHORIZATION, re.compile(r"permission denied|not authori[sz]ed|access (is )?denied|\b403\b|forbidden|"
                               r"no (privilege|permission|authority)|insufficient privilege", re.I)),
    (TIMEOUT, re.compile(r"timeout|timed out|statement timeout|canceling statement|took too long|did not finish within",
                         re.I)),
    (INVALID_TARGET, re.compile(r"(relation|column|schema|database|function) \"?[^\"\n]{1,80}\"? does not exist|"
                                r"\b404\b|no such (table|column|report)|is not defined", re.I)),
    (UNREACHABLE, re.compile(r"not reachable|could not be reached|connection (refused|reset|closed)|could not connect|"
                             r"name or service not known|net::ERR_", re.I)),
    (INVALID_REQUEST, re.compile(r"syntax error|multiple commands", re.I)),
)
NEVER_AGAIN = frozenset({AUTHORIZATION, MISSING_PARAMETERS, INVALID_TARGET, REFUSED, INVALID_REQUEST, SCHEMA_CHANGE,
                         EMPTY_DATASET, BUDGET})


@dataclass(frozen=True)
class Failure:
    kind: str
    retry: str  # NEVER or ONCE
    recovery: str

    def public(self) -> dict[str, str]:
        return {"kind": self.kind, "retry_same_call": self.retry, "recovery": self.recovery}


# Codes that only say "it failed": the message says which kind.
GENERIC = frozenset({"query_failed", "query_not_checked", "source_unavailable", "step_failed", "tool_failed",
                     "browser_failed", "portal_error"})


def kind_of(code: str | None, message: str | None = None) -> str:
    """The kind of a failure from its code, then (for the codes that only say "it failed") from its message: the
    database's SQLSTATE or the words a browser or a portal used."""
    kind = BY_CODE.get(code or "")
    if kind is not None and code not in GENERIC:
        return kind
    text = message or ""
    if code in ("query_failed", "source_unavailable", "query_not_checked"):
        for state in SQLSTATE.findall(text):
            if state in BY_SQLSTATE:
                return BY_SQLSTATE[state]
    for found, pattern in BY_WORDS:
        if pattern.search(text):
            return found
    if kind is not None:
        return kind
    return INVALID_REQUEST if code == "query_failed" else OTHER


def classify(code: str | None, message: str | None = None) -> Failure:
    kind = kind_of(code, message)
    return Failure(kind, NEVER if kind in NEVER_AGAIN else ONCE, RECOVERY[kind])


def retryable(kind: str) -> bool:
    """The identical call may be sent once more in the same run."""
    return kind not in NEVER_AGAIN
