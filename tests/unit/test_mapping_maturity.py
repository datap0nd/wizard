"""Mapping maturity, what a read came to, failure kinds and saved-script versions (owner request, 14 December 2026:
docs/decisions/2026-12-14-mapping-maturity-and-recovery.md). No browser: the portal's replies are stand-ins, so each
test says exactly what the portal answered."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.helpers import MemoryRecorder

from wizard_connectors import failures, mapping_health
from wizard_connectors.entitlements import Identity, SystemRights
from wizard_connectors.mapping_health import MappingLedger, report_maturity, script_digest, sync_state
from wizard_connectors.portal_browser import PortalBrowser, PortalBrowsers, PortalError
from wizard_connectors.portal_map import PortalMaps
from wizard_connectors.portals import settings_from
from wizard_connectors.tools import ToolContext, build_registry, build_services

LOG = {"requests": [], "blocked": [], "dialogs": [], "console_errors": []}
PROOF = {"at": "2026-12-01T09:00:00", "rows": 12, "columns": ["MKT", "QTY"]}


def tools(tmp_path: Path, kind: str = "ask", user: str = "owner") -> tuple[Any, ToolContext]:
    services = build_services()
    settings = settings_from({"WIZARD_PORTAL_GSCM_URL": "https://gscm.corp.example.com/",
                              "WIZARD_PORTAL_ASAP_URL": "https://asap.corp.example.com/"})
    assert settings is not None
    services.ledger = MappingLedger(tmp_path / "mapping-health.json")
    services.portals = PortalBrowsers(settings, lambda user_id: tmp_path / user_id)
    services.portal_maps = PortalMaps(tmp_path / "maps", names={"gscm": "GSCM", "asap": "ASAP"}, ledger=services.ledger)
    identity = Identity(id=user, email=f"{user}@example.com", name=user, role="Owner",
                        entitlements={s: SystemRights(reports=["*"], markets=["*"]) for s in ("gscm", "asap")})
    return build_registry(services), ToolContext(identity=identity, run_id="run_t", recorder=MemoryRecorder(),
                                                 services=services, kind=kind)


def portal_answers(monkeypatch: pytest.MonkeyPatch, answer: Any) -> list[dict[str, Any]]:
    """Stand in for the browser: `answer(steps, params)` returns the outputs, a whole result, or raises. Returns the
    list of calls made."""
    calls: list[dict[str, Any]] = []

    def execute(self: Any, portal: Any, steps: list[dict[str, Any]], params: dict[str, Any]) -> dict[str, Any]:
        calls.append({"portal": portal.id, "steps": steps, "params": params})
        found = copy.deepcopy(answer(steps, params))  # the tool takes the values out of what the browser returned
        if isinstance(found, dict) and "outputs" in found:
            return {"page": {"url": portal.url, "title": portal.name}, "log": {k: list(v) for k, v in LOG.items()}, **found}
        return {"outputs": found, "page": {"url": portal.url, "title": portal.name}, "log": {k: list(v) for k, v in LOG.items()}}

    monkeypatch.setattr(PortalBrowser, "execute", execute)
    return calls


def rows_of(value: Any) -> list[dict[str, Any]]:
    return [{"step": 1, "action": "evaluate", "value": value}]


def save_script(registry: Any, context: ToolContext, script: str = "return P.market;", name: str = "actual-sales") -> Any:
    return registry.execute("portal_save_script", {
        "system": "gscm", "name": name, "description": "Actual sales by market, weekly.",
        "steps": [{"action": "evaluate", "script": script}], "params": [{"name": "market", "value": "AE"}]}, context)


def run_script(registry: Any, context: ToolContext, name: str = "actual-sales") -> Any:
    return registry.execute("portal_run", {"system": "gscm", "script": name, "params": [{"name": "market", "value": "AE"}]},
                            context)


def local_script(tmp_path: Path, name: str = "actual-sales", user: str = "owner") -> dict[str, Any]:
    saved = json.loads((tmp_path / user / "portal-browser" / "scripts.json").read_text(encoding="utf-8"))
    return next(s for s in saved if s["name"] == name)


# Failure kinds ---------------------------------------------------------------------------------------------------------
def test_a_failure_is_one_of_the_kinds_and_says_whether_the_same_call_may_be_sent_again():
    kinds = {
        ("sign_in_required", ""): failures.AUTHENTICATION,
        ("not_entitled", ""): failures.AUTHORIZATION,
        ("script_not_found", ""): failures.INVALID_TARGET,
        ("invalid_arguments", ""): failures.INVALID_REQUEST,
        ("failed_before", ""): failures.REFUSED,
        ("session_renewed", ""): failures.INCOMPLETE,
        ("time_nearly_up", ""): failures.BUDGET,
        # The codes that only say "it failed": the database's SQLSTATE and the portal's own words say which kind.
        ("query_failed", 'PostgreSQL: relation "bi.x" does not exist (SQLSTATE 42P01)'): failures.INVALID_TARGET,
        ("query_failed", "permission denied for view sell_in (SQLSTATE 42501)"): failures.AUTHORIZATION,
        ("query_failed", "canceling statement due to statement timeout (SQLSTATE 57014)"): failures.TIMEOUT,
        ("source_unavailable", "password authentication failed for user reader (SQLSTATE 28P01)"): failures.AUTHENTICATION,
        ("source_unavailable", "PostgreSQL is not reachable: connection refused"): failures.UNREACHABLE,
        ("step_failed", "Timeout 30000ms exceeded waiting for the grid"): failures.TIMEOUT,
        ("portal_error", "403 Forbidden"): failures.AUTHORIZATION,
        ("step_failed", "your session has expired, please log in"): failures.AUTHENTICATION,
        ("something_new", "nobody knows"): failures.OTHER,
    }
    for (code, message), kind in kinds.items():
        assert failures.kind_of(code, message) == kind, (code, message)
    assert set(failures.RECOVERY) == set(failures.KINDS) == set(failures.SAID), "every kind says what to do next"
    missing = failures.classify("query_failed", 'column "unit" does not exist (SQLSTATE 42703)')
    assert missing.public()["kind"] == "invalid_target" and missing.retry == failures.NEVER
    assert failures.classify("step_failed", "Timeout 30000ms exceeded").retry == failures.ONCE, "a timeout may pass next time"
    assert not failures.retryable(failures.AUTHORIZATION) and failures.retryable(failures.AUTHENTICATION), (
        "Wizard renews a sign-in itself, so the same read is worth one more try; a refusal of access is not")


def test_a_failed_tool_call_tells_gemini_its_kind_and_what_to_do(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    gone = registry.execute("portal_run", {"system": "gscm", "script": "never-saved"}, context)
    assert gone.error_code == "script_not_found" and gone.failure is not None and gone.failure.kind == failures.INVALID_TARGET
    said = json.loads(gone.as_text())["error"]
    assert said["kind"] == "invalid_target" and said["retry_same_call"] == "never" and said["recovery"]


# Maturity --------------------------------------------------------------------------------------------------------------
def test_a_report_climbs_the_states_only_on_evidence():
    report: dict[str, Any] = {"id": "as470", "name": "Actual Sales", "menu_id": "AS470"}
    assert report_maturity(report)["state"] == "discovered"
    report["summary"] = "Actual sales by market"
    assert report_maturity(report)["state"] == "identified"
    report["filters"] = [{"name": "Week"}]
    report["data"] = [{"name": "QTY"}]
    assert report_maturity(report)["state"] == "inspected"
    report["script"] = "actual-sales"
    assert report_maturity(report)["state"] == "inspected", "a script name saved nowhere reads nothing"
    assert report_maturity(report, scripts={"actual-sales"})["state"] == "executable"
    report["status"] = "mapped"
    assert report_maturity(report, scripts={"actual-sales"})["state"] == "executable", "saying mapped proves nothing"
    report["requests"] = [{"name": "search", "url": "/x.do", "verified": True, "proven": PROOF}]
    found = report_maturity(report, now=datetime(2026, 12, 14))
    assert found["state"] == "verified" and any("proven by Wizard" in line for line in found["evidence"])
    assert "next" not in found and report_maturity({"id": "x"})["next"], "every state below verified says what moves it up"


def test_a_verified_report_goes_stale_with_time_or_a_changed_reply_and_blocked_when_access_is_refused():
    report = {"id": "as470", "name": "Actual Sales", "requests": [{"name": "search", "url": "/x.do", "proven": PROOF}]}
    now = datetime(2026, 12, 14)
    assert report_maturity(report, now=now)["state"] == "verified"
    assert report_maturity(report, now=now + timedelta(days=120))["state"] == "stale", "nobody read it for over 90 days"
    read_since = {"ok": 3, "last_ok": "2027-03-20T08:00:00", "last": {"at": "2027-03-20T08:00:00", "outcome": "completed"}}
    assert report_maturity(report, health=read_since, now=now + timedelta(days=120))["state"] == "verified", (
        "a read that returned rows keeps it fresh")

    def last(kind: str) -> dict[str, Any]:
        return {"ok": 1, "failed": 1, "last_ok": "2026-12-02T08:00:00",
                "last": {"at": "2026-12-10T08:00:00", "outcome": "failed", "kind": kind}}

    assert report_maturity(report, health=last(failures.SCHEMA_CHANGE), now=now)["state"] == "stale"
    assert report_maturity(report, health=last(failures.INVALID_TARGET), now=now)["state"] == "stale"
    assert report_maturity(report, health=last(failures.AUTHORIZATION), now=now)["state"] == "blocked"
    for kind in (failures.AUTHENTICATION, failures.TIMEOUT, failures.INCOMPLETE, failures.UNREACHABLE, failures.EMPTY_DATASET):
        assert report_maturity(report, health=last(kind), now=now)["state"] == "verified", (
            f"a read that failed for {kind} says nothing about the mapping: verified stays")


def test_a_save_never_lowers_what_wizard_verified(tmp_path: Path):
    maps = PortalMaps(tmp_path / "maps", names={"gscm": "GSCM"}, ledger=MappingLedger(tmp_path / "ledger.json"))
    maps.save("gscm", reports=[{"id": "as470", "name": "Actual Sales", "status": "mapped", "summary": "Actual sales",
                                "filters": [{"name": "Week", "kind": "period"}, {"name": "Market"}],
                                "data": [{"name": "QTY"}]}])
    maps.prove("gscm", "as470", {"name": "search", "url": "/gscm/selectActual.do", "body": "week={{week}}"}, PROOF)
    # A later exploration round that could not open the report writes what little it saw.
    saved = maps.save("gscm", reports=[{"id": "as470", "status": "failed", "summary": "", "data": [],
                                        "filters": [{"name": "Market", "kind": "list"}, {"name": "Product"}],
                                        "requests": [{"name": "search", "url": "/gscm/other.do"}]}],
                      remove=["as470"])
    report = maps.report("gscm", "as470")
    assert report is not None, "a verified report is not removed"
    assert report["status"] == "mapped" and report["summary"] == "Actual sales" and report["data"] == [{"name": "QTY"}]
    assert [f["name"] for f in report["filters"]] == ["Week", "Market", "Product"], "filters merge by name"
    assert report["filters"][1]["kind"] == "list" and report["filters"][0]["kind"] == "period"
    proven = [q for q in report["requests"] if q.get("proven")]
    assert proven[0]["url"] == "/gscm/selectActual.do", "Wizard's proof is never replaced by a request it did not prove"
    assert [q["name"] for q in report["requests"]] == ["search", "search (not proven)"]
    assert len(saved["kept_verified"]) == 2 and saved["removed"] == []
    assert maps.maturity("gscm", report)["state"] == "verified"
    # An unverified report still follows the save.
    maps.save("gscm", reports=[{"id": "mt100", "status": "partial"}])
    maps.save("gscm", reports=[{"id": "mt100", "status": "failed"}])
    assert maps.report("gscm", "mt100")["status"] == "failed"  # type: ignore[index]


def test_a_failed_read_of_a_verified_report_changes_nothing_in_the_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    maps = context.services.portal_maps
    assert maps is not None
    save_script(registry, context)
    maps.save("gscm", reports=[{"id": "as470", "name": "Actual Sales", "status": "mapped", "script": "actual-sales"}])
    maps.prove("gscm", "as470", {"name": "search", "url": "/gscm/selectActual.do"},
               {**PROOF, "at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S")})
    before = maps.report("gscm", "as470")

    def expired(steps: Any, params: Any) -> Any:
        raise PortalError("sign_in_required", "GSCM's sign-in ended and Wizard could not renew it.")

    portal_answers(monkeypatch, expired)
    failed = run_script(registry, context)
    assert failed.error_code == "sign_in_required" and failed.failure.kind == failures.AUTHENTICATION
    after = maps.report("gscm", "as470")
    assert after == before, "an unsuccessful read writes nothing to the map"
    assert maps.maturity("gscm", after)["state"] == "verified"  # type: ignore[arg-type]
    entry = context.services.ledger.entry("gscm", "report:as470")  # type: ignore[union-attr]
    assert entry["failed"] == 1 and entry["last"]["kind"] == "authentication" and "last_ok" not in entry


# What a read came to: a call that ran is not a read that returned data ---------------------------------------------------
def test_last_ok_moves_only_when_the_run_returned_its_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The audit of portal_tools: last_ok used to move on every run that did not raise."""
    registry, context = tools(tmp_path)
    answer: dict[str, Any] = {}
    portal_answers(monkeypatch, lambda steps, params: answer["now"])
    assert save_script(registry, context).ok
    assert local_script(tmp_path)["last_ok"] is None

    # An empty grid: the tool call succeeded, the retrieval did not return data.
    answer["now"] = rows_of({"columns": ["MKT", "QTY"], "rows": []})
    empty = run_script(registry, context)
    assert empty.ok and empty.data["retrieval"]["outcome"] == "empty" and empty.data["retrieval"]["kind"] == "empty_dataset"
    assert local_script(tmp_path)["last_ok"] is None and "script_promoted" not in empty.data
    assert local_script(tmp_path)["last_run"]["outcome"] == "empty"

    # It stopped part-way, before any rows.
    answer["now"] = {"outputs": [{"step": 1, "action": "goto"}],
                     "stopped": {"step": 2, "code": "step_failed", "message": "Timeout 30000ms exceeded."}}
    stopped = run_script(registry, context)
    assert stopped.ok and stopped.data["retrieval"]["outcome"] == "failed" and stopped.data["retrieval"]["kind"] == "timeout"
    assert local_script(tmp_path)["last_ok"] is None

    # It stopped part-way after some rows: partial, still not a good run.
    answer["now"] = {"outputs": rows_of([{"MKT": "AE", "QTY": 5}]),
                     "stopped": {"step": 2, "code": "element_not_found", "message": "No element matches #next."}}
    partial = run_script(registry, context)
    assert partial.data["retrieval"]["outcome"] == "partial" and partial.data["retrieval"]["rows"] == 1
    assert local_script(tmp_path)["last_ok"] is None

    # The portal met a sign-in page: the tool call fails and says authentication.
    def signed_out(steps: Any, params: Any) -> Any:
        raise PortalError("sign_in_required", "GSCM asked for a sign-in.")

    answer["now"] = None
    portal_answers(monkeypatch, signed_out)
    assert run_script(registry, context).failure.kind == failures.AUTHENTICATION
    assert local_script(tmp_path)["last_ok"] is None
    assert local_script(tmp_path)["last_run"] == {**local_script(tmp_path)["last_run"], "outcome": "failed",
                                                  "kind": "authentication", "code": "sign_in_required"}
    assert context.services.portal_maps.script_names("gscm") == [], "nothing unvalidated reaches the shared map"  # type: ignore[union-attr]

    # The reply failed validation: the portal answered the request with its own error and no rows.
    portal_answers(monkeypatch, lambda steps, params: [
        {"step": 1, "action": "request", "value": {"status": 200, "parameters": {"ErrorCode": "-1", "ErrorMsg": "No authority"}}}])
    refused = run_script(registry, context)
    assert refused.ok and refused.data["retrieval"]["outcome"] == "blocked" and refused.data["retrieval"]["kind"] == "authorization"
    assert "refused the request" in refused.data["outputs"][0]["reply_problem"]
    assert local_script(tmp_path)["last_ok"] is None

    # Rows came back: now, and only now, it is a good run, and the script is promoted.
    portal_answers(monkeypatch, lambda steps, params: rows_of([{"MKT": "AE", "QTY": 5}]))
    good = run_script(registry, context)
    assert good.data["retrieval"]["outcome"] == "completed" and good.data["script_promoted"]["version"] == 1
    kept = local_script(tmp_path)
    assert kept["last_ok"] and kept["validated"]["columns"] == ["MKT", "QTY"] and kept["last_run"]["outcome"] == "completed"
    entry = context.services.ledger.entry("gscm", "script:actual-sales")  # type: ignore[union-attr]
    assert entry["ok"] == 1 and entry["failed"] == 5
    assert [a["outcome"] for a in entry["attempts"]] == ["empty", "failed", "partial", "failed", "blocked", "completed"]


def test_a_reply_without_the_columns_it_was_validated_with_is_a_schema_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    answer = {"now": rows_of([{"MKT": "AE", "QTY": 5, "AMT": 9}])}
    portal_answers(monkeypatch, lambda steps, params: answer["now"])
    save_script(registry, context)
    assert run_script(registry, context).data["retrieval"]["outcome"] == "completed"
    good_day = local_script(tmp_path)["last_ok"]
    context.services.portal_maps.save("gscm", reports=[{"id": "as470", "name": "Actual Sales", "script": "actual-sales"}])  # type: ignore[union-attr]
    context.services.portal_maps.prove("gscm", "as470", {"name": "search", "url": "/a.do"}, PROOF)  # type: ignore[union-attr]

    answer["now"] = rows_of([{"MKT": "AE", "QUANTITY": 5}])
    changed = run_script(registry, context)
    retrieval = changed.data["retrieval"]
    assert changed.ok and retrieval["outcome"] == "partial" and retrieval["kind"] == "schema_change"
    assert retrieval["missing_columns"] == ["QTY", "AMT"] and retrieval["recovery"]
    kept = local_script(tmp_path)
    assert kept["last_ok"] == good_day and kept["validated"]["columns"] == ["MKT", "QTY", "AMT"], "what it was validated with stays"
    assert kept["last_run"]["kind"] == "schema_change"
    report = context.services.portal_maps.report("gscm", "as470")  # type: ignore[union-attr]
    state = context.services.portal_maps.maturity("gscm", report)  # type: ignore[union-attr,arg-type]
    assert state["state"] == "stale" and report["requests"][0]["proven"] == PROOF, "stale is said, the proof is not erased"


def test_a_read_that_failed_names_the_ways_already_tried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    portal_answers(monkeypatch, lambda steps, params: rows_of({"columns": ["MKT"], "rows": []}))
    save_script(registry, context)
    first = run_script(registry, context)
    assert "tried" not in first.data["retrieval"]
    second = run_script(registry, context)
    assert "saved script actual-sales → empty_dataset" in second.data["retrieval"]["tried"]
    assert "not on this list" in second.data["retrieval"]["tried"]


# Candidates: a read that worked becomes reusable ----------------------------------------------------------------------
def test_a_read_with_own_steps_that_returned_rows_is_kept_as_a_candidate_and_promoted_only_after_a_good_run(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path, kind="explore")
    answer = {"now": rows_of([{"MKT": "AE", "QTY": 5}])}
    portal_answers(monkeypatch, lambda steps, params: answer["now"])
    steps = [{"action": "evaluate", "script": "return W.rows(P.market);"}]
    ran = registry.execute("portal_run", {"system": "gscm", "steps": steps, "title": "Actual sales",
                                          "params": [{"name": "market", "value": "AE"}]}, context)
    candidate = ran.data["candidate"]
    assert candidate["parameterized"] and candidate["times_it_worked"] == 1 and candidate["id"].startswith("c-")
    again = registry.execute("portal_run", {"system": "gscm", "steps": steps,
                                            "params": [{"name": "market", "value": "SA"}]}, context)
    assert again.data["candidate"] == {**candidate, "times_it_worked": 2}, "the same steps with other values are one candidate"
    kept = json.loads((tmp_path / "owner" / "portal-browser" / "candidates.json").read_text(encoding="utf-8"))
    assert len(kept) == 1 and "rows" in kept[0] and "AE" not in json.dumps(kept[0]["steps"]), "steps and counts, no rows"
    assert kept[0]["params"] == [{"name": "market", "example": "SA"}]

    answer["now"] = rows_of({"columns": ["MKT"], "rows": []})
    empty = registry.execute("portal_run", {"system": "gscm", "steps": [{"action": "evaluate", "script": "return [];"}]}, context)
    assert "candidate" not in empty.data, "a read without rows is no candidate"

    guide = registry.execute("portal_guide", {"system": "gscm"}, context)
    assert candidate["id"] in json.dumps(guide.data)
    saved = registry.execute("portal_save_script", {"system": "gscm", "name": "actual-sales", "candidate": candidate["id"],
                                                    "description": "Actual sales by market."}, context)
    assert saved.ok and saved.data["sync"] == "candidate" and not saved.data["in_map"]
    assert context.services.portal_maps.script_names("gscm") == []  # type: ignore[union-attr]
    assert run_script(registry, context).data["retrieval"]["outcome"] == "empty"
    assert context.services.portal_maps.script_names("gscm") == [], "a run without rows promotes nothing"  # type: ignore[union-attr]
    answer["now"] = rows_of([{"MKT": "AE", "QTY": 5}])
    assert run_script(registry, context).data["script_promoted"]["version"] == 1
    shared = context.services.portal_maps.script("gscm", "actual-sales")  # type: ignore[union-attr]
    assert shared["version"] == 1 and shared["validated"]["rows"] == 1 and shared["digest"] == script_digest(shared)
    missing = registry.execute("portal_save_script", {"system": "gscm", "name": "other", "candidate": "c-00000000",
                                                      "description": "Nothing like it."}, context)
    assert missing.error_code == "not_found"


# Saved scripts: versions, missing, stale and conflicting ---------------------------------------------------------------
def test_a_script_is_compared_by_what_it_does():
    one = {"name": "s", "description": "first words", "steps": [{"action": "evaluate", "script": "return 1;"}],
           "params": [{"name": "week", "example": "W40"}]}
    reworded = {**one, "description": "other words", "params": [{"name": "week", "example": "W41"}], "saved": "2026-12-01"}
    changed = {**one, "steps": [{"action": "evaluate", "script": "return 2;"}]}
    assert script_digest(one) == script_digest(reworded) != script_digest(changed)
    shared = {**one, "digest": script_digest(one), "version": 1, "updated": "2026-12-01T00:00:00"}
    assert sync_state(None, shared) == "shared_only" and sync_state(one, None) == "candidate"
    assert sync_state({**one, "promoted": shared["digest"]}, shared) == "in_sync"
    assert sync_state({**changed, "promoted": shared["digest"]}, shared) == "ahead"
    newer = {**changed, "digest": script_digest(changed), "version": 2}
    assert sync_state({**one, "promoted": script_digest(one)}, newer) == "stale"
    other = {**one, "steps": [{"action": "evaluate", "script": "return 3;"}], "promoted": script_digest(one)}
    assert sync_state(other, newer) == "conflict", "both changed since they last agreed"
    # A copy from before versions were kept: its save date against the shared copy's says which is older.
    assert sync_state({**one, "saved": "2026-11-01"}, {**newer, "updated": "2026-12-01T00:00:00"}) == "stale"
    assert sync_state({**one, "saved": "2026-12-05"}, {**newer, "updated": "2026-12-01T00:00:00"}) == "conflict"


def test_two_pcs_change_a_script_apart_and_a_mapping_run_chooses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, mine = tools(tmp_path)
    portal_answers(monkeypatch, lambda steps, params: rows_of([{"MKT": params.get("market"), "V": steps[0]["script"]}]))
    save_script(registry, mine, "return 'v1';")
    assert run_script(registry, mine).data["script_promoted"]["version"] == 1
    maps = mine.services.portal_maps
    assert maps is not None
    # A colleague's PC promoted its own change (the shared map moves to version 2) while this PC edits version 1.
    theirs = {"name": "actual-sales", "description": "Actual sales by market, weekly.", "version": 2,
              "steps": [{"action": "evaluate", "script": "return 'theirs';"}], "params": [{"name": "market", "example": "AE"}]}
    maps.keep_script("gscm", theirs, {"at": "2026-12-13T10:00:00", "rows": 4, "columns": ["MKT", "V"]})
    assert maps.script("gscm", "actual-sales")["version"] == 2 and len(maps.script("gscm", "actual-sales")["history"]) == 1  # type: ignore[index]

    listed = registry.execute("portal_script_sync", {"system": "gscm"}, mine).data
    assert listed["scripts"][0]["sync"] == "stale" and listed["counts"] == {"stale": 1}
    saved = save_script(registry, mine, "return 'mine';")
    assert saved.data["sync"] == "conflict" and saved.data["version"] == 3 and "portal_script_sync" in saved.data["note"]
    listed = registry.execute("portal_script_sync", {"system": "gscm"}, mine).data
    assert listed["scripts"][0]["sync"] == "conflict" and "changed on this PC and in the shared map" in listed["scripts"][0]["sync_note"]

    # In a question the shared version runs, and choosing is refused.
    ran = run_script(registry, mine)
    assert ran.data["outputs"][0]["rows"][0][1] == "return 'theirs';" and "script_promoted" not in ran.data
    assert maps.script("gscm", "actual-sales")["steps"][0]["script"] == "return 'theirs';"  # type: ignore[index]
    refused = registry.execute("portal_script_sync", {"system": "gscm", "name": "actual-sales", "keep": "this_pc"}, mine)
    assert refused.error_code == "task_only"

    # A mapping run: this PC's version must return rows in a run before it is promoted over the shared one.
    mapping = ToolContext(identity=mine.identity, run_id="run_m", recorder=MemoryRecorder(), services=mine.services, kind="explore")
    early = registry.execute("portal_script_sync", {"system": "gscm", "name": "actual-sales", "keep": "this_pc"}, mapping)
    assert early.error_code == "invalid_arguments" and "has not returned rows" in early.error_message
    assert run_script(registry, mapping).data["outputs"][0]["rows"][0][1] == "return 'mine';", "a mapping run runs this PC's"
    assert maps.script("gscm", "actual-sales")["version"] == 2, "running it does not promote a conflict by itself"
    chosen = registry.execute("portal_script_sync", {"system": "gscm", "name": "actual-sales", "keep": "this_pc"}, mapping)
    assert chosen.ok and chosen.data["version"] == 3 and chosen.data["map_changed"]
    shared = maps.script("gscm", "actual-sales")
    assert shared["steps"][0]["script"] == "return 'mine';" and [h["version"] for h in shared["history"]] == [1, 2]  # type: ignore[index]
    assert registry.execute("portal_script_sync", {"system": "gscm"}, mine).data["counts"] == {"in_sync": 1}


def test_a_conflict_can_take_the_shared_version_and_a_missing_script_is_listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, mine = tools(tmp_path, kind="explore")
    portal_answers(monkeypatch, lambda steps, params: rows_of([{"V": steps[0]["script"]}]))
    save_script(registry, mine, "return 'v1';")
    run_script(registry, mine)
    maps = mine.services.portal_maps
    assert maps is not None
    maps.keep_script("gscm", {"name": "actual-sales", "description": "Actual sales by market, weekly.", "version": 2,
                              "steps": [{"action": "evaluate", "script": "return 'theirs';"}],
                              "params": [{"name": "market", "example": "AE"}]})
    save_script(registry, mine, "return 'mine';")
    maps.save("gscm", reports=[{"id": "mt100", "name": "Material", "script": "material-plan"}])
    listed = registry.execute("portal_script_sync", {"system": "gscm"}, mine).data
    assert listed["missing"] == [{"name": "material-plan", "report": "mt100"}] and listed["missing_note"]
    taken = registry.execute("portal_script_sync", {"system": "gscm", "name": "actual-sales", "keep": "shared"}, mine)
    assert taken.ok and taken.data["kept"] == "shared" and taken.data["version"] == 2
    assert local_script(tmp_path)["steps"][0]["script"] == "return 'theirs';"
    assert registry.execute("portal_script_sync", {"system": "gscm"}, mine).data["counts"] == {"in_sync": 1}
    nothing = registry.execute("portal_script_sync", {"system": "gscm", "name": "actual-sales", "keep": "shared"}, mine)
    assert nothing.error_code == "invalid_arguments", "nothing to choose once they agree"


def test_rewording_a_script_keeps_its_version_and_its_good_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    portal_answers(monkeypatch, lambda steps, params: rows_of([{"MKT": "AE"}]))
    save_script(registry, context)
    run_script(registry, context)
    before = local_script(tmp_path)
    again = registry.execute("portal_save_script", {
        "system": "gscm", "name": "actual-sales", "description": "The same read, described better.",
        "steps": [{"action": "evaluate", "script": "return P.market;"}], "params": [{"name": "market", "value": "SA"}]}, context)
    assert again.data["version"] == 1 and again.data["sync"] == "in_sync"
    after = local_script(tmp_path)
    assert after["last_ok"] == before["last_ok"] and after["validated"] == before["validated"]


# Platform discovery ----------------------------------------------------------------------------------------------------
NEXACRO_MENU = {"columns": ["MENU_ID", "MENU_NM", "UP_MENU_ID", "PGM_URL"], "rows": [
    ["SALES", "Sales", "", ""],
    ["AS470", "Actual Sales", "SALES", "sales::AS470.xfdl"],
    ["AS480", "Sales Plan", "SALES", "sales::AS480.xfdl"],
    ["MT100", "Material Plan", "", "mat::MT100.xfdl"],
]}


def test_the_menu_is_merged_into_the_map_and_never_costs_what_was_mapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path, kind="explore")
    maps = context.services.portal_maps
    assert maps is not None
    # The map already holds one report under the id of the menu shortcut that opens it, verified.
    maps.save("gscm", reports=[{"id": "actual-sales", "menu_id": "AS470", "status": "mapped", "summary": "Actual sales",
                                "open": "nexacro menu AS470"}])
    maps.prove("gscm", "actual-sales", {"name": "search", "url": "/a.do"}, PROOF)
    before = maps.report("gscm", "actual-sales")
    calls = portal_answers(monkeypatch, lambda steps, params: rows_of(NEXACRO_MENU))
    found = registry.execute("portal_discover", {"system": "gscm"}, context)
    assert found.ok and found.data["platform"] == "Nexacro" and calls[0]["steps"][0]["script"] == "return W.nexacro.menu();"
    assert found.data["listed"] == 3 and sorted(found.data["added"]) == ["as480", "mt100"], "the group SALES is no report"
    assert found.data["already_in_the_map"] == 1 and found.data["map_changed"] and found.data["evidence_id"]
    after = maps.report("gscm", "actual-sales")
    assert after["requests"] == before["requests"] and after["status"] == "mapped" and after["summary"] == "Actual sales"  # type: ignore[index]
    assert after["path"] == ["Sales", "Actual Sales"] and after["name"] == "Actual Sales", "only what was missing is filled in"  # type: ignore[index]
    new = maps.report("gscm", "as480")
    assert new["status"] == "todo" and new["menu_id"] == "AS480" and new["path"] == ["Sales", "Sales Plan"]  # type: ignore[index]
    assert maps.maturity("gscm", new)["state"] == "discovered"  # type: ignore[arg-type]
    frontier = maps.frontier("gscm")
    assert {r["id"] for r in frontier} == {"as480", "mt100"} and all(r["next"] for r in frontier), "verified is not redone"

    # A later menu read came back short (another person's menu): nothing is removed, nothing is added twice.
    portal_answers(monkeypatch, lambda steps, params: rows_of({"columns": NEXACRO_MENU["columns"], "rows": NEXACRO_MENU["rows"][2:3]}))
    short = registry.execute("portal_discover", {"system": "gscm"}, context)
    assert short.data["added_total"] == 0 and not short.data["map_changed"] and short.data["no_longer_listed"] == ["actual-sales"]
    assert len(maps.load("gscm")["reports"]) == 3

    # A menu that could not be read changes nothing and says so.
    portal_answers(monkeypatch, lambda steps, params: {"outputs": [], "stopped": {"step": 1, "code": "step_failed",
                                                                               "message": "W.nexacro is not defined"}})
    failed = registry.execute("portal_discover", {"system": "gscm"}, context)
    assert failed.error_code == "step_failed" and "Nothing in the map was changed" in failed.error_message
    assert len(maps.load("gscm")["reports"]) == 3


def test_microstrategy_reports_are_discovered_from_its_own_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path, kind="explore")
    listing = [{"id": "A1B2C3D4E5F6", "path": ["Shared Reports", "Sell-out", "Weekly sell-out"]},
               {"id": "0F0F", "path": ["Shared Reports", "Stock"]}, {"name": "no id"}]
    calls = portal_answers(monkeypatch, lambda steps, params: rows_of(listing))
    found = registry.execute("portal_discover", {"system": "asap"}, context)
    assert found.ok and found.data["platform"] == "MicroStrategy" and "W.mstr.reports()" in calls[0]["steps"][0]["script"]
    assert sorted(found.data["added"]) == ["0f0f", "a1b2c3d4e5f6"]
    report = context.services.portal_maps.report("asap", "a1b2c3d4e5f6")  # type: ignore[union-attr]
    assert report["menu_id"] == "A1B2C3D4E5F6" and report["name"] == "Weekly sell-out"  # type: ignore[index]
    portal_answers(monkeypatch, lambda steps, params: rows_of([{"oops": 1}]))
    nothing = registry.execute("portal_discover", {"system": "asap"}, context)
    assert nothing.ok and nothing.data["discovered"] == 0 and "Nothing was added" in nothing.data["note"]


# The ledger and the health view ----------------------------------------------------------------------------------------
def test_the_ledger_keeps_what_reads_came_to_and_never_stops_one(tmp_path: Path):
    ledger = MappingLedger(tmp_path / "data" / "mapping-health.json")
    assert ledger.targets("gscm") == {} and ledger.entry("gscm", "report:x") is None
    ledger.record("gscm", "report:as470", "completed", approach="saved script actual-sales", at="2026-12-01T08:00:00")
    for day in range(2, 12):
        ledger.record("gscm", "report:as470", "failed", failures.TIMEOUT, "step_failed", f"own steps {day}",
                      at=f"2026-12-{day:02d}T08:00:00")
    entry = ledger.entry("gscm", "report:as470")
    assert entry["ok"] == 1 and entry["failed"] == 10 and entry["last_ok"] == "2026-12-01T08:00:00"  # type: ignore[index]
    assert entry["last"] == {"at": "2026-12-11T08:00:00", "outcome": "failed", "kind": "timeout", "code": "step_failed"}  # type: ignore[index]
    assert len(entry["attempts"]) == mapping_health.MAX_ATTEMPTS  # type: ignore[index]
    summary = mapping_health.execution(ledger.targets("gscm"))
    assert summary["reads"] == 11 and summary["success_rate"] == round(1 / 11, 3) and summary["open_failures_total"] == 1
    assert summary["open_failures"][0]["target"] == "report:as470" and summary["open_failures"][0]["tried"][-1] == "own steps 11"
    ledger.keep("postgresql", "reconciled", {"at": "2026-12-14T09:00:00"})
    assert MappingLedger(ledger.path).kept("postgresql", "reconciled") == {"at": "2026-12-14T09:00:00"}
    ledger.forget("gscm", "report:as470")
    assert ledger.targets("gscm") == {}
    ledger.path.write_text("not json", encoding="utf-8")
    assert ledger.targets("gscm") == {} and ledger.record("gscm", "report:x", "completed")["ok"] == 1
    blocked = MappingLedger(tmp_path / "data" / "mapping-health.json" / "under-a-file.json")
    assert blocked.record("gscm", "report:x", "completed")["ok"] == 1, "a ledger that cannot be written never fails a read"


def test_mapping_health_says_coverage_execution_and_open_failures_per_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry, context = tools(tmp_path)
    maps = context.services.portal_maps
    assert maps is not None
    answer = {"now": rows_of([{"MKT": "AE", "QTY": 5}])}
    portal_answers(monkeypatch, lambda steps, params: answer["now"])
    save_script(registry, context)
    maps.save("gscm", reports=[
        {"id": "as470", "name": "Actual Sales", "status": "mapped", "summary": "Actual sales", "script": "actual-sales",
         "filters": [{"name": "Week"}], "data": [{"name": "QTY"}], "views": []},
        {"id": "as480", "name": "Sales Plan", "summary": "The plan", "filters": [{"name": "Week"}]},
        {"id": "mt100", "name": "Material Plan"},
        {"id": "old", "name": "Retired", "status": "skipped"}])
    maps.prove("gscm", "as470", {"name": "search", "url": "/a.do"}, {**PROOF, "at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S")})
    run_script(registry, context)
    answer["now"] = rows_of({"columns": ["MKT"], "rows": []})
    run_script(registry, context)

    view = registry.execute("wizard_mapping_health", {"platform": "gscm"}, context)
    assert view.ok and [p["platform"] for p in view.data["platforms"]] == ["gscm"]
    gscm = view.data["platforms"][0]
    coverage = gscm["coverage"]
    assert coverage["reports"] == 3, "a skipped report is not counted"
    assert (coverage["verified"], coverage["inspected"], coverage["discovered"]) == (1, 1, 1)
    assert coverage["readable"] == 1 and coverage["verified_share"] == round(1 / 3, 3)
    assert gscm["last_verification"] and gscm["accessibility"] == {"sign_in": "unknown", "blocked_reports": 0}
    assert gscm["execution"]["reads"] == 4 and gscm["execution"]["returned_rows"] == 2 and gscm["execution"]["success_rate"] == 0.5
    assert {f["target"] for f in gscm["execution"]["open_failures"]} == {"script:actual-sales", "report:as470"}
    assert gscm["execution"]["open_failures"][0]["kind"] == "empty_dataset"
    assert gscm["completeness"]["reports_worked_on"] == 2 and gscm["completeness"]["with_columns"] == 0.5
    assert gscm["scripts"] == {"in_sync": 1}

    everything = registry.execute("wizard_mapping_health", {}, context).data
    assert [p["platform"] for p in everything["platforms"]] == ["asap", "gscm", "knowledge"]
    knowledge = everything["platforms"][-1]
    assert knowledge["coverage"]["notes"] > 0 and "links_to_missing_notes" in knowledge["outstanding"]
    assert set(everything["states"]) == set(mapping_health.MATURITY)
    assert registry.execute("wizard_mapping_health", {"platform": "nope"}, context).error_code == "not_found"
    summary = maps.summary("gscm")
    assert summary["maturity"]["verified"] == 1 and "as470" not in json.dumps(maps.frontier("gscm"))
