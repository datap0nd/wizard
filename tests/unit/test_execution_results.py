"""What a read came to, apart from whether its tool call ran; what a reply is before it is evidence; the failure codes
and the bounded recovery (owner request, 14 December 2026:
docs/decisions/2026-12-14-reporting-sessions-and-execution-results.md). No browser: the portal's replies are stand-ins,
so each test says exactly what the portal answered. The browser's own part (a reporting application that was not
ready) is in tests/integration/test_reporting_sessions.py."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_mapping_maturity import local_script, portal_answers, rows_of, run_script, save_script, tools

from wizard_api.run_outcome import Reads
from wizard_api.runs import call_signature, tool_event
from wizard_connectors import execution, failures, recovery, validation
from wizard_connectors.portal_browser import PortalError
from wizard_connectors.portal_readiness import EXPIRED, READY, Track, state_of_verdict
from wizard_connectors.portals import table_from
from wizard_connectors.tools import ToolOutcome

NAMES = {"gscm": "GSCM", "asap": "ASAP", "postgresql": "AI Team Database"}
TABLE = {"columns": ["MKT", "QTY"], "rows": [["AE", 10], ["SA", 0]]}
STOPPED = {"code": "step_failed", "message": "Step 2 (evaluate) failed: Error: ASAP is signed in but the MicroStrategy "
                                             "reporting session is unavailable.."}


def run(registry: Any, context: Any, system: str = "asap", **args: Any) -> ToolOutcome:
    return registry.execute("portal_run", {"system": system, "steps": [
        {"action": "goto", "url": "/"}, {"action": "evaluate", "script": "return 1;"}], **args}, context)


def note(reads: Reads, name: str, args: dict[str, Any], outcome: ToolOutcome, system: str | None = None,
         category: str = "source") -> None:
    reads.note(name, args, category, system, call_signature(name, args), outcome)


# Execution integrity ---------------------------------------------------------------------------------------------------
def test_the_first_step_ran_and_the_second_required_step_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The read on the work PC: step 1 opened ASAP, step 2 failed, and the tool event said ok: true.
    registry, context = tools(tmp_path)
    portal_answers(monkeypatch, lambda steps, params: {
        "outputs": [{"step": 1, "action": "goto", "status": 200, "url": "https://asap.corp.example.com/"}],
        "stopped": STOPPED, "steps": {"total": 2, "completed": 1, "failed": 2}})
    outcome = run(registry, context)
    assert outcome.ok, "the tool call itself ran: Gemini reads what the first step did"
    result = outcome.data["execution"]
    assert result == {**result, "status": "FAILED", "transport_ok": True, "execution_ok": False, "data_retrieved": False,
                      "validated": False, "failure_code": "REPORTING_SESSION_UNAVAILABLE", "retryable": True,
                      "recovery_attempts": 0, "completed_steps": 1, "failed_step": 2, "steps": 2}
    assert "not a sign-in problem" in result["next"]
    event, _ = tool_event("c1", "portal_run", outcome)
    assert event["ok"] is False, "a failed required step is never an unqualified successful tool event"
    assert event["transport_ok"] is True and event["status"] == "FAILED" and event["error_code"] == "step_failed"
    assert event["failure_code"] == "REPORTING_SESSION_UNAVAILABLE" and event["failed_step"] == 2
    assert event["summary"].startswith("failed (REPORTING_SESSION_UNAVAILABLE) · "), event["summary"]
    assert context.recorder.evidence == [], "nothing was read: nothing can be cited"


def test_partial_outputs_are_kept_and_said_to_be_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    portal_answers(monkeypatch, lambda steps, params: {
        "outputs": [{"step": 1, "action": "evaluate", "value": TABLE}],
        "stopped": {"code": "browser_timeout", "message": "Stopped before step 2: the steps took too long."},
        "steps": {"total": 2, "completed": 1, "failed": 2}})
    outcome = run(registry, context)
    result = outcome.data["execution"]
    assert result["status"] == "PARTIAL_SUCCESS" and result["data_retrieved"] and not result["execution_ok"]
    assert not result["validated"] and result["failure_code"] == "TIMEOUT" and result["rows"] == 2
    assert outcome.data["outputs"][0]["rows"] == [["AE", 10], ["SA", 0]] and len(context.recorder.evidence) == 1
    event, _ = tool_event("c1", "portal_run", outcome)
    assert event["ok"] is True and event["status"] == "PARTIAL_SUCCESS" and event["summary"].startswith("partly (TIMEOUT)")


def test_a_read_that_returned_its_rows_is_a_plain_success_and_a_zero_is_a_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    portal_answers(monkeypatch, lambda steps, params: rows_of(TABLE))
    outcome = run(registry, context)
    result = outcome.data["execution"]
    assert result["status"] == "SUCCESS" and result["validated"] and result["data_retrieved"] and result["rows"] == 2
    assert "failure_code" not in result and "next" not in result
    event, _ = tool_event("c1", "portal_run", outcome)
    assert event["ok"] is True and event["status"] == "SUCCESS" and not event["summary"].startswith(("failed", "partly"))
    # One row whose measure is zero is data; a grid without rows is empty, which is not a technical failure.
    portal_answers(monkeypatch, lambda steps, params: rows_of({"columns": ["MKT", "QTY"], "rows": [["AE", 0]]}))
    assert run(registry, context).data["execution"]["status"] == "SUCCESS"
    portal_answers(monkeypatch, lambda steps, params: rows_of({"columns": ["MKT", "QTY"], "rows": []}))
    empty = run(registry, context)
    assert empty.data["execution"] == {**empty.data["execution"], "status": "EMPTY", "failure_code": "EMPTY_RESULT",
                                       "execution_ok": True, "data_retrieved": False}
    assert tool_event("c1", "portal_run", empty)[0]["ok"] is True, "empty is qualified, not failed"


def test_a_sign_in_reply_or_an_error_is_never_recorded_as_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    replies = [
        ({"code": "ERR009", "message": "The user's session has expired, please reauthenticate"}, "SESSION_EXPIRED"),
        ({"success": False, "message": "Login failed: invalid credentials", "loginUrl": "/login"}, "SESSION_EXPIRED"),
        ("<!doctype html><html><head><title>Sign in</title></head><body><input type='password'></body></html>", "SESSION_EXPIRED"),
        ("<html><head><title>500 Internal Server Error</title></head><body>error</body></html>", "REPORT_EXECUTION_FAILED"),
        ({"status": 200, "errorCode": 5, "errorMessage": "You do not have the privilege to run this report"}, "ACCESS_DENIED"),
        ({"error": {"message": "Analytical engine error"}, "status": "error"}, "REPORT_EXECUTION_FAILED"),
    ]
    for value, code in replies:
        portal_answers(monkeypatch, lambda steps, params, value=value: [{"step": 1, "action": "request", "value": value}])
        outcome = run(registry, context)
        result = outcome.data["execution"]
        assert result["failure_code"] == code and result["status"] in ("FAILED", "BLOCKED"), (value, result)
        assert result["transport_ok"] and not result["data_retrieved"]
        output = outcome.data["outputs"][0]
        assert "evidence_id" not in output and "not recorded as evidence" in output["not_evidence"]
        assert tool_event("c1", "portal_run", outcome)[0]["ok"] is False
    assert context.recorder.evidence == [], "an authentication response is not business evidence"
    assert "evidence_id" not in outcome.data


def test_a_description_is_not_the_data_unless_a_description_was_asked_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    prompts = {"target": {"id": "R1", "kind": "report"}, "prompts": [{"name": "Week", "required": True}]}
    portal_answers(monkeypatch, lambda steps, params: rows_of(prompts))
    asked_for_data = run(registry, context)
    result = asked_for_data.data["execution"]
    assert result["status"] == "METADATA_ONLY" and result["failure_code"] == "METADATA_ONLY" and not result["validated"]
    assert "holds no rows" in asked_for_data.data["retrieval"]["why"]
    assert any("not business rows" in w for w in context.recorder.evidence[0]["warnings"]), "the evidence says what it is"
    event, _ = tool_event("c1", "portal_run", asked_for_data)
    assert event["ok"] is True and event["status"] == "METADATA_ONLY" and event["summary"].startswith("no business rows")
    inspected = run(registry, context, intent="metadata")
    assert inspected.data["execution"]["status"] == "SUCCESS" and inspected.data["execution"]["intent"] == "metadata"
    assert not inspected.data["execution"]["data_retrieved"], "an inspection that succeeded still read no data"
    # A dashboard's layout, a report still running and one page of several are each said to be that.
    layout = {"chapters": [{"key": "C1", "pages": [{"visualizations": [{"key": "V1", "name": "Units"}]}]}]}
    portal_answers(monkeypatch, lambda steps, params: rows_of(layout))
    assert run(registry, context).data["execution"]["status"] == "METADATA_ONLY"
    portal_answers(monkeypatch, lambda steps, params: rows_of({"status": "pending", "instance": {"id": "I1"}}))
    waiting = run(registry, context).data["execution"]
    assert waiting["status"] == "PENDING" and waiting["failure_code"] == "REPORT_EXECUTION_PENDING"
    assert "do not start it a second time" in waiting["next"]
    paged = {**TABLE, "total_rows": 5, "paging": {"total": 5, "fetched": 2, "complete": False}}
    portal_answers(monkeypatch, lambda steps, params: rows_of(paged))
    part = run(registry, context)
    assert part.data["execution"]["status"] == "PARTIAL_SUCCESS"
    assert part.data["execution"]["failure_code"] == "PAGINATION_INCOMPLETE" and part.data["outputs"][0]["read"]["paging"]["total"] == 5


def test_an_error_before_anything_was_read_carries_its_structured_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)

    def not_ready(steps: Any, params: Any) -> Any:
        raise PortalError("step_failed", "Step 1 (evaluate) failed: ReferenceError: _COMMON_INFO is not defined.", {
            "steps": {"total": 2, "completed": 0, "failed": 1}, "readiness": {"state": "portal_authenticated"},
            "recovery": [{"code": "REPORTING_SESSION_UNAVAILABLE", "action": "establish_reporting", "outcome": "unchanged"}]})

    portal_answers(monkeypatch, not_ready)
    outcome = run(registry, context)
    assert not outcome.ok and outcome.error_code == "step_failed"
    assert outcome.failure.kind == failures.INCOMPLETE and outcome.failure.retry == failures.ONCE, (
        "a page that was not ready is not a target that does not exist: the call may differ once it is")
    result = outcome.data["execution"]
    assert result == {**result, "status": "FAILED", "transport_ok": True, "execution_ok": False, "recovery_attempts": 1,
                      "failure_code": "REPORTING_SESSION_UNAVAILABLE", "failed_step": 1, "completed_steps": 0}
    said = outcome.as_text()
    assert '"failure_code": "REPORTING_SESSION_UNAVAILABLE"' in said and "do not ask the person to sign in" in said
    event, _ = tool_event("c1", "portal_run", outcome)
    assert event["ok"] is False and event["transport_ok"] is True and event["recovery_attempts"] == 1

    def signed_out(steps: Any, params: Any) -> Any:
        raise PortalError("sign_in_required", "ASAP asked for a sign-in.")

    portal_answers(monkeypatch, signed_out)
    blocked = run(registry, context)
    assert blocked.data["execution"]["status"] == "BLOCKED" and blocked.data["execution"]["failure_code"] == "AUTHENTICATION_REQUIRED"
    # Wizard's own refusal never reached the portal: the transport did not happen.
    assert execution.of_error("request_refused", "Wizard refused POST /save")["transport_ok"] is False


def test_a_saved_script_keeps_its_attempts_successes_and_failures_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    portal_answers(monkeypatch, lambda steps, params: rows_of(TABLE))
    assert save_script(registry, context).ok
    stored = local_script(tmp_path)
    assert stored["last_ok"] is None and "last_attempt" not in stored, "an older scripts file reads the same: no new field is required"
    portal_answers(monkeypatch, lambda steps, params: {"outputs": [{"step": 1, "action": "goto", "status": 200}],
                                                       "stopped": STOPPED, "steps": {"total": 1, "completed": 0, "failed": 1}})
    assert run_script(registry, context).data["execution"]["status"] == "FAILED"
    assert run_script(registry, context).data["execution"]["status"] == "FAILED"
    stored = local_script(tmp_path)
    assert stored["last_ok"] is None and "last_success" not in stored, "a failed execution never moves last_ok"
    assert stored["consecutive_failures"] == 2 and stored["failure_category"] == "REPORTING_SESSION_UNAVAILABLE"
    assert stored["last_failure"]["failure_code"] == "REPORTING_SESSION_UNAVAILABLE" and stored["last_attempt"]
    listed = next(s for s in registry.execute("portal_guide", {"system": "gscm"}, context).data["saved_scripts"]
                  if s["name"] == "actual-sales")
    assert listed["consecutive_failures"] == 2 and listed["failure_category"] == "REPORTING_SESSION_UNAVAILABLE"
    # No rows is not a failure of the script: it neither counts nor resets.
    portal_answers(monkeypatch, lambda steps, params: rows_of({"columns": ["MKT", "QTY"], "rows": []}))
    assert run_script(registry, context).data["execution"]["status"] == "EMPTY"
    assert local_script(tmp_path)["consecutive_failures"] == 2 and local_script(tmp_path)["last_ok"] is None
    portal_answers(monkeypatch, lambda steps, params: rows_of(TABLE))
    assert run_script(registry, context).data["execution"]["status"] == "SUCCESS"
    stored = local_script(tmp_path)
    assert stored["last_ok"] and stored["last_success"] == stored["last_validated"] == stored["last_attempt"]
    assert stored["consecutive_failures"] == 0 and "failure_category" not in stored
    assert stored["last_failure"]["failure_code"] == "REPORTING_SESSION_UNAVAILABLE", "the last failure stays on record"


def test_other_tools_events_say_what_they_came_to():
    empty, _ = tool_event("c1", "asap_run_report", ToolOutcome(True, {"row_count": 0, "rows": []}, 4))
    assert empty["ok"] is True and empty["status"] == "EMPTY" and empty["failure_code"] == "EMPTY_RESULT"
    rows, _ = tool_event("c2", "wizard_query_postgresql", ToolOutcome(True, {"row_count": 3, "retrieval": {"outcome": "completed", "rows": 3}}, 4))
    assert rows["ok"] is True and rows["status"] == "SUCCESS" and rows["data_retrieved"] is True
    guide, _ = tool_event("c3", "portal_guide", ToolOutcome(True, {"name": "ASAP"}, 4))
    assert guide == {**guide, "ok": True, "status": "SUCCESS", "transport_ok": True} and "recovery_attempts" not in guide
    denied, _ = tool_event("c4", "wizard_query_postgresql", ToolOutcome(False, {}, 4, "query_failed", "SQLSTATE 42501 permission denied"))
    assert denied["ok"] is False and denied["status"] == "BLOCKED" and denied["failure_code"] == "ACCESS_DENIED"


# What a reply is ------------------------------------------------------------------------------------------------------
def test_replies_are_told_apart_before_they_are_kept():
    def what(value: Any) -> tuple[str, str] | None:
        found = validation.inspect(value, table_from(value))
        return (found.what, found.code) if found else None

    assert what(TABLE) is None and what([{"MKT": "AE", "QTY": 0}]) is None, "rows, a zero among them, are clean"
    assert what({"total": 12, "by_market": {"AE": 5}}) is None, "a summary a script worked out is not a problem"
    assert what({"status": 200, "parameters": {"ErrorCode": "0", "ErrorMsg": "OK"}}) is None
    assert what({"status": 200, "parameters": {"ErrorCode": "-1", "ErrorMsg": "No authority"}}) == ("error", "ACCESS_DENIED")
    assert what({"status": 404, "text": "Not Found"}) == ("error", "TARGET_NOT_FOUND")
    assert what({"status": 503, "text": "busy"}) == ("error", "TRANSIENT_NETWORK_FAILURE")
    assert what({"code": "ERR001", "message": "Prompt Week is required and not answered"}) == ("error", "MISSING_PARAMETERS")
    assert what({"errorCode": 12, "message": "Invalid value for filter Market"}) == ("error", "INVALID_PARAMETERS")
    assert what({"error": "the reporting session is unavailable"}) == ("error", "REPORTING_SESSION_UNAVAILABLE")
    assert what({"error": None, "rows": [], "columns": ["A"]}) is None, "an empty grid is not an error envelope"
    assert what({"status": 202, "instanceId": "I1"}) == ("pending", "REPORT_EXECUTION_PENDING")
    assert what({"prompts": [{"name": "Week"}]}) == ("metadata", "METADATA_ONLY")
    assert what({"definition": {"grid": {}}, "metricValues": {"raw": [[1]]}}) is None, "a definition beside its values is data"
    assert what({**TABLE, "paging": {"total": 2, "fetched": 2, "complete": True}}) is None
    assert what({**TABLE, "paging": {"total": 9, "offset": 0, "current": 2}}) == ("partial_pages", "PAGINATION_INCOMPLETE")
    assert what("<html><body><table><tr><td>Units</td></tr></table></body></html>") == ("metadata", "METADATA_ONLY")
    assert what("plain text a script returned") is None


# Failure codes --------------------------------------------------------------------------------------------------------
def test_failure_codes_come_from_structure_before_words():
    code = failures.code_of
    assert code("step_failed", "Step 1 (evaluate) failed: Error: [MISSING_PARAMETERS] required prompt(s): Week.") == "MISSING_PARAMETERS"
    assert code("sign_in_required", "x") == "AUTHENTICATION_REQUIRED" and code("session_renewed", "x") == "SESSION_EXPIRED"
    assert code("step_failed", "ReferenceError: _COMMON_INFO is not defined") == "REPORTING_SESSION_UNAVAILABLE"
    assert code("step_failed", "TypeError: Cannot read properties of undefined (reading 'mainframe')") == "APPLICATION_NOT_READY"
    assert code("step_failed", "ReferenceError: totals is not defined") == "TARGET_NOT_FOUND", "any other missing name is as before"
    assert code("frame_not_found", "No frame named 'content-frame'.") == "TARGET_NOT_FOUND"
    assert code("request_refused", "x") == "UNSUPPORTED_OPERATION" and code("browser_timeout", "x") == "TIMEOUT"
    assert code("portal_unreachable", "x") == "TRANSIENT_NETWORK_FAILURE" and code("tool_budget_exhausted", "x") == "LIMIT_REACHED"
    assert code("query_failed", 'SQLSTATE 42703 column "week" does not exist') == "TARGET_NOT_FOUND"
    assert code("schema_changed", "x") == "SCHEMA_CHANGED" and code("nothing_known", "it broke") == "UNKNOWN_ERROR"
    assert failures.kind_of("step_failed", "Error: [ACCESS_DENIED] GET /objects answered 403") == failures.AUTHORIZATION
    assert set(failures.ADVICE) == set(failures.CODES) == set(failures.KIND_OF_CODE)
    assert all(failures.CODE_OF_KIND[kind] in failures.CODES for kind in failures.KINDS)
    assert not failures.retryable_code("ACCESS_DENIED") and failures.retryable_code("REPORTING_SESSION_UNAVAILABLE")


# The bounded recovery -------------------------------------------------------------------------------------------------
class Strategy:
    """A platform that can wait and open its reporting application; `works` says after how many actions it is ready."""

    def __init__(self, works_after: int = 1, can: tuple[str, ...] = (recovery.WAIT, recovery.ESTABLISH)):
        self.done: list[str] = []
        self.works_after, self.can = works_after, can

    def supports(self, action: str) -> bool:
        return action in self.can

    def carry_out(self, action: str) -> bool:
        self.done.append(action)
        return len(self.done) >= self.works_after


def test_a_recoverable_failure_is_put_right_and_the_read_is_worth_one_more_run():
    one = recovery.Recovery()
    strategy = Strategy()
    assert one.run(failures.REPORTING_SESSION_UNAVAILABLE, strategy) is True and strategy.done == [recovery.ESTABLISH]
    assert one.public()[0] == {**one.public()[0], "code": "REPORTING_SESSION_UNAVAILABLE", "action": "establish_reporting",
                               "outcome": "recovered"}


def test_the_same_failure_again_stops_within_the_budget():
    one = recovery.Recovery(recovery.Budget(attempts=2, seconds=60))
    never = Strategy(works_after=99)
    assert one.run(failures.APPLICATION_NOT_READY, never) is False and never.done == [recovery.WAIT]
    assert one.run(failures.APPLICATION_NOT_READY, never) is False and never.done == [recovery.WAIT, recovery.ESTABLISH]
    assert one.run(failures.APPLICATION_NOT_READY, never) is False and len(never.done) == 2, "nothing is tried a third time"
    assert not one.next(failures.APPLICATION_NOT_READY) and "attempts are used" in one.next(failures.APPLICATION_NOT_READY).why
    # The same action is not repeated for the same failure, whatever the budget.
    wide = recovery.Recovery(recovery.Budget(attempts=9, seconds=60))
    only = Strategy(works_after=99)
    for _ in range(4):
        wide.run(failures.REPORTING_SESSION_UNAVAILABLE, only)
    assert only.done == [recovery.ESTABLISH] and "every action" in wide.next(failures.REPORTING_SESSION_UNAVAILABLE).why
    # Time is a limit too.
    clock = iter([0.0, 100.0, 100.0])
    late = recovery.Recovery(recovery.Budget(attempts=2, seconds=60), clock=lambda: next(clock))
    assert not late.next(failures.APPLICATION_NOT_READY) and "time is used" in late.next(failures.APPLICATION_NOT_READY).why


def test_what_needs_the_person_or_gemini_is_not_recovered_in_code():
    one = recovery.Recovery()
    strategy = Strategy()
    for code, whose in ((failures.AUTHENTICATION_REQUIRED, "the person"), (failures.ACCESS_DENIED, "does not go around it"),
                        (failures.MISSING_PARAMETERS_CODE, "Gemini"), (failures.INVALID_PARAMETERS, "Gemini"),
                        (failures.TARGET_NOT_FOUND, "Gemini"), (failures.EMPTY_RESULT, "Gemini")):
        decision = one.next(code)
        assert not decision and whose in decision.why, (code, decision)
        assert one.run(code, strategy) is False
    assert strategy.done == [] and one.attempts == [], "a genuine need for the person stops the recovery before it starts"
    # A report still running is asked for again; a strategy that fails is recorded, never raised over the read's error.
    assert recovery.Recovery().next(failures.REPORT_EXECUTION_PENDING).action == recovery.POLL

    class Broken(Strategy):
        def carry_out(self, action: str) -> bool:
            raise RuntimeError("the page went")

    broken = recovery.Recovery()
    assert broken.run(failures.APPLICATION_NOT_READY, Broken()) is False and broken.attempts[0]["outcome"] == "failed"
    # A platform that cannot open its application (a Nexacro client is never reloaded) is only waited for.
    nexacro = Strategy(works_after=99, can=(recovery.WAIT,))
    waited = recovery.Recovery()
    waited.run(failures.APPLICATION_NOT_READY, nexacro)
    assert waited.run(failures.APPLICATION_NOT_READY, nexacro) is False and nexacro.done == [recovery.WAIT]


def test_readiness_is_its_own_state_and_is_forgotten_when_it_no_longer_holds():
    track = Track()
    assert track.public()["state"] == "unknown" and not track.healthy()
    track.verified("menu")
    assert track.healthy() and track.public()["state"] == READY and track.public()["verified_by"] == "menu"
    track.forget("the portal's sign-in ended")
    assert not track.healthy() and track.public()["state"] == "unknown"
    assert track.public()["transitions"][-1]["why"] == "the portal's sign-in ended"
    assert state_of_verdict({"ok": False, "code": "SESSION_EXPIRED"}) == EXPIRED
    assert state_of_verdict({"ok": False, "code": "ACCESS_DENIED"}) == "report_access_denied"
    assert state_of_verdict({"ok": False, "code": "TRANSIENT_NETWORK_FAILURE"}) == "reporting_service_unavailable"
    assert state_of_verdict(None) == "unknown" and state_of_verdict({"ok": True}) == READY


# Another source, and what the request was for --------------------------------------------------------------------------
def read_outcome(system: str, outcome: str, **more: Any) -> ToolOutcome:
    return ToolOutcome(True, {"retrieval": {"outcome": outcome, **more}, "evidence_id": "E1"}, 5)


def fallback(registry: Any, context: Any, **args: Any) -> ToolOutcome:
    return registry.execute("wizard_declare_fallback", args, context)


def test_a_failed_primary_with_the_same_data_elsewhere_is_completed(tmp_path: Path):
    registry, context = tools(tmp_path)
    reads = Reads()
    note(reads, "portal_run", {"system": "asap", "script": "sell-out"}, read_outcome("asap", "failed", kind="incomplete_execution"), "asap")
    note(reads, "wizard_query_postgresql", {"sql": "select 1"}, read_outcome("postgresql", "completed", rows=40), "postgresql")
    assert reads.outcome(NAMES)["state"] == "partial", "without a declaration a source that failed leaves the request open"
    declared = fallback(registry, context, instead_of="asap", used="postgresql", coverage="equivalent",
                        differs="The database view holds the same weekly sell-out by market as the ASAP report.")
    assert declared.ok and declared.data["counts_as"] == "completed"
    note(reads, "wizard_declare_fallback", {}, declared, None, category="knowledge")
    outcome = reads.outcome(NAMES)
    assert outcome["state"] == "completed" and outcome["why"] == []
    assert "ASAP could not be read; AI Team Database holds the same data" in outcome["covered_by_another_source"][0]


def test_a_failed_primary_with_only_a_proxy_elsewhere_stays_partial(tmp_path: Path):
    registry, context = tools(tmp_path)
    reads = Reads()
    note(reads, "portal_run", {"system": "asap", "script": "sell-out"}, read_outcome("asap", "failed", kind="incomplete_execution"), "asap")
    note(reads, "wizard_query_postgresql", {"sql": "select 1"}, read_outcome("postgresql", "completed", rows=40), "postgresql")
    for coverage in ("proxy_metric", "narrower_population", "complementary"):
        declared = fallback(registry, context, instead_of="asap", used="postgresql", coverage=coverage,
                            differs="Sell-in from the database stands in for sell-out; five markets only.")
        assert declared.data["counts_as"] == "partial" and "do not present its numbers" in declared.data["note"]
        note(reads, "wizard_declare_fallback", {}, declared, None, category="knowledge")
        outcome = reads.outcome(NAMES)
        assert outcome["state"] == "partial" and "covered_by_another_source" not in outcome
        assert f"answered from AI Team Database instead ({coverage.replace('_', ' ')}: Sell-in" in outcome["why"][0]
    # An equivalent source that returned nothing in this run covers nothing.
    alone = Reads()
    note(alone, "portal_run", {"system": "asap", "script": "sell-out"}, read_outcome("asap", "failed", kind="incomplete_execution"), "asap")
    note(alone, "wizard_declare_fallback", {}, fallback(registry, context, instead_of="asap", used="postgresql",
                                                        coverage="equivalent", differs="The same weekly sell-out."), None, "knowledge")
    assert alone.outcome(NAMES)["state"] == "blocked"
    assert not fallback(registry, context, instead_of="asap", used="asap", coverage="equivalent", differs="The same source.").ok


def test_a_presentation_made_without_all_its_data_is_a_qualified_result():
    reads = Reads()
    note(reads, "portal_run", {"system": "asap", "script": "sell-out"}, read_outcome("asap", "failed", kind="incomplete_execution"), "asap")
    note(reads, "wizard_query_postgresql", {"sql": "select 1"}, read_outcome("postgresql", "completed", rows=40), "postgresql")
    note(reads, "wizard_make_presentation", {}, ToolOutcome(True, {"deck_id": "D1", "slides": 6}, 5), None, category="present")
    outcome = reads.outcome(NAMES)
    assert outcome["state"] == "partial", "making the presentation does not complete the request"
    assert outcome["said"] == "Partly completed: the presentation was made, and not all the data needed was read"
    assert outcome["objectives"] == [
        {"objective": "retrieve the data", "state": "partial"},
        {"objective": "create the presentation", "state": "completed", "qualified": "the data it needed was not all read"}]
    whole = Reads()
    note(whole, "wizard_query_postgresql", {"sql": "select 1"}, read_outcome("postgresql", "completed", rows=40), "postgresql")
    note(whole, "wizard_make_presentation", {}, ToolOutcome(True, {"deck_id": "D1", "slides": 6}, 5), None, category="present")
    assert whole.outcome(NAMES)["state"] == "completed" and "qualified" not in whole.outcome(NAMES)["objectives"][1]


def test_an_inspection_asked_for_as_one_is_not_a_read_of_the_data_and_recoveries_are_counted():
    reads = Reads()
    inspected = ToolOutcome(True, {"retrieval": {"outcome": "no_data"}, "execution": {
        "status": "SUCCESS", "intent": "metadata", "recovery_attempts": 1}}, 5)
    note(reads, "portal_run", {"system": "asap", "steps": [{"action": "look"}]}, inspected, "asap")
    assert reads.by_system == {} and reads.outcome(NAMES)["state"] == "completed"
    assert reads.outcome(NAMES)["recovery_attempts"] == 1
    looked = ToolOutcome(True, {"retrieval": {"outcome": "no_data"}, "execution": {"status": "METADATA_ONLY", "intent": "data"}}, 5)
    note(reads, "portal_run", {"system": "asap", "steps": [{"action": "look"}]}, looked, "asap")
    assert reads.outcome(NAMES)["state"] == "blocked", "a read for data that returned only a description is still open"
