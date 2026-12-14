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
    "portal_error": INCOMPLETE, "session_renewed": INCOMPLETE, "reporting_not_ready": INCOMPLETE,
    "app_not_ready": INCOMPLETE, "execution_pending": INCOMPLETE, "metadata_only": INCOMPLETE,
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
    said = _said_code(text) or _not_ready(text)
    if said is not None:
        return KIND_OF_CODE[said]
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


# Failure codes -------------------------------------------------------------------------------------------------------
# Owner request (14 December 2026, docs/decisions/2026-12-14-reporting-sessions-and-execution-results.md): the kinds
# above say what a retry can change; these codes say what happened, finely enough for a bounded recovery to choose its
# next step in code (recovery.py) and for the run's record to tell a reporting application that had not started from a
# sign-in that ended. A code comes from structured information first: a helper's own coded error ([CODE] at the start of
# its message, W.fail in portal_helpers.js), then the tool's error code, then the words of a page that was not ready,
# and only then the kind.
AUTHENTICATION_REQUIRED = "AUTHENTICATION_REQUIRED"
SESSION_EXPIRED = "SESSION_EXPIRED"
APPLICATION_NOT_READY = "APPLICATION_NOT_READY"
REPORTING_SESSION_UNAVAILABLE = "REPORTING_SESSION_UNAVAILABLE"
ACCESS_DENIED = "ACCESS_DENIED"
TARGET_NOT_FOUND = "TARGET_NOT_FOUND"
TARGET_TYPE_MISMATCH = "TARGET_TYPE_MISMATCH"
MISSING_PARAMETERS_CODE = "MISSING_PARAMETERS"
INVALID_PARAMETERS = "INVALID_PARAMETERS"
FILTER_VALUE_UNAVAILABLE = "FILTER_VALUE_UNAVAILABLE"
REPORT_EXECUTION_PENDING = "REPORT_EXECUTION_PENDING"
REPORT_EXECUTION_FAILED = "REPORT_EXECUTION_FAILED"
EMPTY_RESULT = "EMPTY_RESULT"
METADATA_ONLY = "METADATA_ONLY"
SCHEMA_CHANGED = "SCHEMA_CHANGED"
PAGINATION_INCOMPLETE = "PAGINATION_INCOMPLETE"
TRANSIENT_NETWORK_FAILURE = "TRANSIENT_NETWORK_FAILURE"
TIMEOUT_CODE = "TIMEOUT"
UNSUPPORTED_OPERATION = "UNSUPPORTED_OPERATION"
LIMIT_REACHED = "LIMIT_REACHED"
UNKNOWN_ERROR = "UNKNOWN_ERROR"

KIND_OF_CODE = {
    AUTHENTICATION_REQUIRED: AUTHENTICATION, SESSION_EXPIRED: AUTHENTICATION, APPLICATION_NOT_READY: INCOMPLETE,
    REPORTING_SESSION_UNAVAILABLE: INCOMPLETE, ACCESS_DENIED: AUTHORIZATION, TARGET_NOT_FOUND: INVALID_TARGET,
    TARGET_TYPE_MISMATCH: INVALID_TARGET, MISSING_PARAMETERS_CODE: MISSING_PARAMETERS, INVALID_PARAMETERS: INVALID_REQUEST,
    FILTER_VALUE_UNAVAILABLE: INVALID_REQUEST, REPORT_EXECUTION_PENDING: INCOMPLETE, REPORT_EXECUTION_FAILED: INCOMPLETE,
    EMPTY_RESULT: EMPTY_DATASET, METADATA_ONLY: INCOMPLETE, SCHEMA_CHANGED: SCHEMA_CHANGE,
    PAGINATION_INCOMPLETE: INCOMPLETE, TRANSIENT_NETWORK_FAILURE: UNREACHABLE, TIMEOUT_CODE: TIMEOUT,
    UNSUPPORTED_OPERATION: REFUSED, LIMIT_REACHED: BUDGET, UNKNOWN_ERROR: OTHER,
}
CODES = tuple(KIND_OF_CODE)

# The code of a kind when nothing finer is known.
CODE_OF_KIND = {
    AUTHENTICATION: AUTHENTICATION_REQUIRED, AUTHORIZATION: ACCESS_DENIED, MISSING_PARAMETERS: MISSING_PARAMETERS_CODE,
    INVALID_TARGET: TARGET_NOT_FOUND, EMPTY_DATASET: EMPTY_RESULT, TIMEOUT: TIMEOUT_CODE, SCHEMA_CHANGE: SCHEMA_CHANGED,
    INCOMPLETE: REPORT_EXECUTION_FAILED, UNREACHABLE: TRANSIENT_NETWORK_FAILURE, REFUSED: UNSUPPORTED_OPERATION,
    INVALID_REQUEST: INVALID_PARAMETERS, BUDGET: LIMIT_REACHED, OTHER: UNKNOWN_ERROR,
}
# A tool's own error code, where it says more than its kind.
CODE_OF_TOOL_CODE = {
    "sign_in_required": AUTHENTICATION_REQUIRED, "signing_in": AUTHENTICATION_REQUIRED,
    "session_needed": SESSION_EXPIRED, "session_renewed": SESSION_EXPIRED,
    "reporting_not_ready": REPORTING_SESSION_UNAVAILABLE, "app_not_ready": APPLICATION_NOT_READY,
    "execution_pending": REPORT_EXECUTION_PENDING, "metadata_only": METADATA_ONLY,
    "script_not_found": TARGET_NOT_FOUND,
    "script_params_missing": MISSING_PARAMETERS_CODE, "missing_prompt": MISSING_PARAMETERS_CODE,
    "invalid_filter": INVALID_PARAMETERS, "result_too_large": PAGINATION_INCOMPLETE,
    "browser_failed": TRANSIENT_NETWORK_FAILURE, "browser_busy": TRANSIENT_NETWORK_FAILURE,
    "portal_unreachable": TRANSIENT_NETWORK_FAILURE, "browser_timeout": TIMEOUT_CODE,
    "empty_dataset": EMPTY_RESULT, "schema_changed": SCHEMA_CHANGED,
}
SAID_CODE = re.compile(r"\[([A-Z][A-Z_]{3,40})\]")
# A page whose reporting application has not started (or is gone): what its scripts and helpers say. Checked before
# the general words: "_COMMON_INFO is not defined" is not a target that does not exist, and a retry after the
# application has started does differ.
REPORTING_NOT_READY = re.compile(
    r"_COMMON_INFO|_SESSION\b[^.\n]{0,40}is not defined|no ASAP session on this page|"
    r"report(ing)? (session|application|app|context)[^.\n]{0,60}(unavailable|not (available|ready|initiali[sz]ed|started)|"
    r"missing|expired|lost)|MicroStrategy[^.\n]{0,60}(unavailable|not (available|ready|initiali[sz]ed))", re.I)
APP_NOT_READY = re.compile(
    r"nexacro is not defined|reading 'mainframe'|reading 'getApplication'|getApplication is not a function|"
    r"client (is|has) not (ready|started|finished starting)|application (is )?not (ready|initiali[sz]ed|started)|"
    r"frame was detached|execution context was destroyed|still (loading|starting)", re.I)

# Whether the same call may differ after Wizard has done something about the cause (the page brought back, the
# application waited for). These are what a bounded recovery acts on; everything else goes to Gemini with its advice.
RECOVERABLE_IN_CODE = frozenset({APPLICATION_NOT_READY, REPORTING_SESSION_UNAVAILABLE, SESSION_EXPIRED,
                                 REPORT_EXECUTION_PENDING, TRANSIENT_NETWORK_FAILURE})

# What each code calls for next, for Gemini: the semantic part of a recovery stays its decision.
ADVICE = {
    AUTHENTICATION_REQUIRED: RECOVERY[AUTHENTICATION],
    SESSION_EXPIRED: "The sign-in ended during the read. Wizard renews it by itself; when the call says it was renewed, "
                     "send it once more. Only a renewal that failed needs the person.",
    APPLICATION_NOT_READY: "The portal's application had not finished starting. Wizard waits for it by itself; when it "
                           "still was not ready, look at the page once (look) rather than reloading it, then send the "
                           "read again.",
    REPORTING_SESSION_UNAVAILABLE: "The portal is signed in and its reporting application was not ready. Wizard already "
                                   "opened the portal's own start page and waited for it; this is not a sign-in "
                                   "problem, so do not ask the person to sign in. Send the read once more; when it ends "
                                   "the same way, say that the portal's reporting application did not start.",
    ACCESS_DENIED: RECOVERY[AUTHORIZATION],
    TARGET_NOT_FOUND: "Nothing answers under that id or name. Read the portal's live menu for that branch (the map may "
                      "be out of date) and resolve the entry to what it opens; do not guess another id.",
    TARGET_TYPE_MISMATCH: "The id names another kind of object than the call assumed (a menu shortcut, a folder, a "
                          "document where a report was expected). Resolve it first, then use the call for its kind.",
    MISSING_PARAMETERS_CODE: "The target needs answers it did not get. Inspect its prompts (which are required, their "
                             "defaults and their values), then answer every required one.",
    INVALID_PARAMETERS: "A value was not accepted. Compare it with the values the target offers and correct only a "
                        "format that is unambiguous (a week written as a date); never change what was asked for.",
    FILTER_VALUE_UNAVAILABLE: "The filter does not offer that value. Read the values it offers; when the asked one is "
                              "not there, say so instead of taking a near one.",
    REPORT_EXECUTION_PENDING: "The report is still running. Ask for the same execution again (its instance) after a "
                              "moment; do not start it a second time.",
    REPORT_EXECUTION_FAILED: "The report was run and did not finish. Read the error, check the answers it was given, and "
                             "try once another way to the same data.",
    EMPTY_RESULT: RECOVERY[EMPTY_DATASET],
    METADATA_ONLY: "What came back describes the report (its definition, prompts or layout) and holds no rows. Go on to "
                   "the read that returns the data.",
    SCHEMA_CHANGED: RECOVERY[SCHEMA_CHANGE],
    PAGINATION_INCOMPLETE: "Only part of the rows were read. Read the remaining pages, or aggregate at the source; say "
                           "how many of how many rows the answer is based on.",
    TRANSIENT_NETWORK_FAILURE: RECOVERY[UNREACHABLE],
    TIMEOUT_CODE: RECOVERY[TIMEOUT],
    UNSUPPORTED_OPERATION: RECOVERY[REFUSED],
    LIMIT_REACHED: RECOVERY[BUDGET],
    UNKNOWN_ERROR: RECOVERY[OTHER],
}


def _said_code(text: str) -> str | None:
    """The code a helper put at the start of its own error ([REPORTING_SESSION_UNAVAILABLE] ...), when it is one."""
    for found in SAID_CODE.findall(text or ""):
        if found in KIND_OF_CODE:
            return str(found)
    return None


def _not_ready(text: str) -> str | None:
    if REPORTING_NOT_READY.search(text or ""):
        return REPORTING_SESSION_UNAVAILABLE
    if APP_NOT_READY.search(text or ""):
        return APPLICATION_NOT_READY
    return None


def code_of(code: str | None, message: str | None = None, kind: str | None = None) -> str:
    """The failure code of an error: what a helper said itself, the tool's code, the words of a page that was not
    ready, then the kind."""
    text = message or ""
    said = _said_code(text)
    if said is not None:
        return said
    if code in CODE_OF_TOOL_CODE and code not in GENERIC:
        return CODE_OF_TOOL_CODE[code]
    ready = _not_ready(text)
    if ready is not None:
        return ready
    found = kind or kind_of(code, text)
    if found == AUTHENTICATION and re.search(r"expired|ended|renew", text, re.I):
        return SESSION_EXPIRED
    return CODE_OF_KIND.get(found, UNKNOWN_ERROR)


def retryable_code(code: str) -> bool:
    """The identical call may be sent once more without the person doing anything first: its kind allows it, and it is
    not a sign-in only the person can give."""
    return code != AUTHENTICATION_REQUIRED and retryable(KIND_OF_CODE.get(code, OTHER))
