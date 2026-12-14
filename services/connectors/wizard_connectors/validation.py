"""What a reply is, before it is kept as evidence: business rows, a description of a report, or no data at all.

Owner request (14 December 2026, docs/decisions/2026-12-14-reporting-sessions-and-execution-results.md). A portal
answers a request that went wrong in many shapes that are not an HTTP error: a sign-in page or a JSON sign-in refusal
with status 200, an application's own error envelope, an HTML error page, a report still running, the report's prompts
or layout in place of its rows, an empty grid, one page of several. Each of these used to be kept as evidence the way
rows are, so an answer could cite a refusal as a number.

`inspect` reads one value a step returned and says what it is. It decides nothing about the question: whether a
description is what was wanted is the caller's (the call's `intent`). A reply that is an error is not evidence; it is
kept, redacted and cut, as the step's diagnostic."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import failures

ERROR, METADATA, PENDING, PARTIAL_PAGES, EMPTY_GRID = "error", "metadata", "pending", "partial_pages", "empty_grid"

HTML_START = re.compile(r"^\s*(<!doctype html|<html[\s>])", re.I)
SIGN_IN_WORDS = re.compile(r"type=[\"']?password|sign[- ]?in|log[- ]?in|single sign[- ]on|session (has )?(expired|ended|"
                           r"timed out)|re-?authenticate|please authenticate", re.I)
ERROR_PAGE_WORDS = re.compile(r"\b(40[0-9]|50[0-9])\b|not found|internal server error|service unavailable|bad gateway|"
                              r"an error (has )?occurred|error page|access denied|forbidden", re.I)
SESSION_WORDS = re.compile(r"session[^.\n]{0,40}(expired|ended|invalid|timed out|not (found|valid))|re-?authenticate|"
                           r"not (logged|signed) in|log ?in (failed|required)|sign[- ]in (failed|required)|"
                           r"authentication (failed|required)|unauthori[sz]ed|invalid (credentials|token|user)", re.I)
ACCESS_WORDS = re.compile(r"permission|privilege|access (is )?denied|not authori[sz]ed|forbidden|no access|"
                          r"do(es)? not have access", re.I)
PARAMETER_WORDS = re.compile(r"prompt[^.\n]{0,60}(required|not answered|unanswered|missing)|required (prompt|parameter|"
                             r"filter)|missing (prompt|parameter|answer)", re.I)
VALUE_WORDS = re.compile(r"invalid (value|answer|parameter|element|filter)|(value|element)[^.\n]{0,40}(not (valid|found|"
                         r"available)|does not exist)", re.I)
NOT_FOUND_WORDS = re.compile(r"(object|report|document|dossier|folder)[^.\n]{0,60}(not found|does not exist|deleted)|"
                             r"\bnot found\b", re.I)
SUCCESS_CODES = frozenset({"0", "success", "ok", "200", "none", "null", ""})
ERROR_STATES = frozenset({"error", "fail", "failed", "failure", "exception"})
PENDING_STATES = frozenset({"pending", "running", "executing", "in_progress", "inprogress", "queued", "processing",
                            "prompted", "waiting"})
# Keys that describe a report and hold no rows of it.
DESCRIBING = frozenset({"prompts", "chapters", "visualizations", "definition", "attributes", "metrics", "pages",
                        "availableobjects", "layouts", "panels", "filters", "selectors"})
DATA_KEYS = frozenset({"rows", "data", "metricvalues", "values", "records", "result", "results", "items", "datasets"})


@dataclass(frozen=True)
class Finding:
    """What one reply is. `evidence` is False for a reply that must not be cited (an error, a sign-in page)."""
    what: str          # ERROR, METADATA, PENDING, PARTIAL_PAGES or EMPTY_GRID
    code: str          # a failure code (failures.CODES)
    said: str          # in words, for Gemini and the record
    evidence: bool

    @property
    def kind(self) -> str:
        return failures.KIND_OF_CODE[self.code]

    def public(self) -> dict[str, Any]:
        return {"what": self.what, "failure_code": self.code, "said": self.said}


def _lower_keys(value: dict[str, Any]) -> dict[str, Any]:
    return {str(k).casefold(): v for k, v in value.items()}


def _error_code(text: str, status: Any = None) -> str:
    """The failure code of an application's own error from its words (and its HTTP status when it has one)."""
    if status in (401,) or SESSION_WORDS.search(text):
        return failures.SESSION_EXPIRED
    if status in (403,) or ACCESS_WORDS.search(text):
        return failures.ACCESS_DENIED
    if PARAMETER_WORDS.search(text):
        return failures.MISSING_PARAMETERS_CODE
    if VALUE_WORDS.search(text):
        return failures.INVALID_PARAMETERS
    if status in (404,) or NOT_FOUND_WORDS.search(text):
        return failures.TARGET_NOT_FOUND
    if status in (408, 504):
        return failures.TIMEOUT_CODE
    if isinstance(status, int) and status in (502, 503):
        return failures.TRANSIENT_NETWORK_FAILURE
    # Then what the general words say (failures.BY_WORDS: "No authority", "timed out", a page that was not ready).
    found = failures.code_of("portal_error", text)
    return found if found != failures.UNKNOWN_ERROR else failures.REPORT_EXECUTION_FAILED


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value[:600]
    if isinstance(value, dict):
        keys = _lower_keys(value)
        return " ".join(str(keys[k])[:300] for k in ("message", "errormessage", "error_msg", "errormsg", "msg", "error",
                                                     "detail", "description", "reason") if keys.get(k))
    return ""


def _html(text: str) -> Finding | None:
    if not HTML_START.match(text):
        return None
    head = text[:6000]
    if SIGN_IN_WORDS.search(head):
        return Finding(ERROR, failures.SESSION_EXPIRED, "a sign-in page came back in place of data", False)
    if ERROR_PAGE_WORDS.search(head):
        return Finding(ERROR, _error_code(re.sub(r"<[^>]+>", " ", head)), "an HTML error page came back in place of data",
                       False)
    return Finding(METADATA, failures.METADATA_ONLY, "an HTML page came back, not rows", True)


def _paging(keys: dict[str, Any], rows: int | None) -> Finding | None:
    """A reply that says itself it is one page of more."""
    paging = keys.get("paging") or keys.get("pagination") or keys.get("page")
    paging = _lower_keys(paging) if isinstance(paging, dict) else {}
    if paging.get("complete") is False or keys.get("has_more") is True or keys.get("hasmore") is True or \
            paging.get("has_more") is True or paging.get("hasmore") is True:
        total = paging.get("total")
        return Finding(PARTIAL_PAGES, failures.PAGINATION_INCOMPLETE,
                       "only part of the rows were read" + (f" ({rows:,} of {total:,})" if isinstance(total, int)
                                                            and isinstance(rows, int) else ""), True)
    total, offset = paging.get("total"), paging.get("offset") or 0
    current = paging.get("current", paging.get("fetched", rows))
    if isinstance(total, int) and isinstance(current, int) and isinstance(offset, int) and offset + current < total:
        return Finding(PARTIAL_PAGES, failures.PAGINATION_INCOMPLETE,
                       f"only part of the rows were read ({offset + current:,} of {total:,})", True)
    return None


def inspect(value: Any, table: tuple[list[str], list[list[Any]], int] | None = None) -> Finding | None:
    """What a step's value is, or None for a clean reply (rows, or a value nothing here recognises as a problem).
    `table` is the value as a table when it is one (portals.table_from)."""
    if isinstance(value, str):
        return _html(value)
    if not isinstance(value, dict):
        return None
    keys = _lower_keys(value)
    if table is not None:  # rows: only its own paging can qualify it
        return _paging(keys, len(table[1]))
    status = keys.get("status")
    http = status if isinstance(status, int) and 100 <= status <= 599 else None
    text = keys.get("text")
    if isinstance(text, str):
        found = _html(text)
        if found is not None and found.what == ERROR:
            return found
    said = _text_of(value)
    # An application's own error envelope, whatever the HTTP status was.
    code = next((keys[k] for k in ("errorcode", "error_code", "errcode") if keys.get(k) is not None), None)
    parameters = keys.get("parameters")
    if code is None and isinstance(parameters, dict):
        code = parameters.get("ErrorCode")
        said = said or str(parameters.get("ErrorMsg") or "")
    refused = False
    if code is not None:
        try:
            refused = int(code) != 0 if not isinstance(code, bool) else False
            if isinstance(parameters, dict) or "error_code" in keys:  # Nexacro: only a negative code refuses
                refused = int(code) < 0
        except (TypeError, ValueError):
            refused = str(code).strip().casefold() not in SUCCESS_CODES
    vendor = keys.get("code")
    if isinstance(vendor, str) and re.match(r"^ERR\d+", vendor):  # MicroStrategy REST: {code: "ERR009", message}
        refused = True
    if keys.get("success") is False or (isinstance(status, str) and status.casefold() in ERROR_STATES) or \
            (keys.get("error") not in (None, "", False, 0) and not (DATA_KEYS & set(keys))) or "iservercode" in keys or \
            (keys.get("exception") not in (None, "", False)):
        refused = True
    if http is not None and http >= 400:
        return Finding(ERROR, _error_code(said, http), f"the portal answered {http} {said}".strip()[:300], False)
    if refused:
        return Finding(ERROR, _error_code(said or str(code or vendor or "")),
                       ("the portal refused the request: " + " ".join(str(v) for v in (code if code is not None else vendor, said)
                                                                     if v not in (None, "")))[:300], False)
    if http in (301, 302, 303, 307, 308):
        return Finding(ERROR, failures.SESSION_EXPIRED, "the portal answered with a redirect (its session needs renewing)",
                       False)
    # A report that has not finished: its status says so and it holds no rows.
    state = str(status).casefold() if isinstance(status, str) else None
    if (http == 202 or state in PENDING_STATES or keys.get("pending") is True) and not (
            {"rows", "metricvalues", "records"} & set(keys)):
        return Finding(PENDING, failures.REPORT_EXECUTION_PENDING, "the report is still running", True)
    # A description of the report in place of its rows.
    describing = DESCRIBING & set(keys)
    if describing and not ({"rows", "metricvalues", "records", "values"} & set(keys)):
        return Finding(METADATA, failures.METADATA_ONLY,
                       "it describes the report (" + ", ".join(sorted(describing)[:4]) + ") and holds no rows", True)
    return _paging(keys, None)
