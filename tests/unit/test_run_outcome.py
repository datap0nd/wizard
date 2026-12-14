"""What a run's reads came to, the calls not worth sending again, and the database's catalog against its dataset notes
(owner request, 14 December 2026: docs/decisions/2026-12-14-mapping-maturity-and-recovery.md)."""
from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.helpers import HEADERS, MemoryRecorder, login, make_settings

from wizard_api import settings_pane
from wizard_api.app import create_app
from wizard_api.run_outcome import Reads, approach, is_read
from wizard_api.runs import ActiveRun, RunManager, call_signature
from wizard_connectors import pg_reconcile
from wizard_connectors.entitlements import Identity, SystemRights
from wizard_connectors.knowledge import KnowledgeBase, Note
from wizard_connectors.mapping_health import MappingLedger
from wizard_connectors.pg import PgSettings
from wizard_connectors.portals import PortalConfigError, settings_from
from wizard_connectors.postgres_query import PostgresQuery
from wizard_connectors.tools import ToolContext, ToolOutcome, build_registry, build_services

NAMES = {"gscm": "GSCM", "asap": "ASAP", "postgresql": "AI Team Database"}
SQL = {"sql": "select market, sum(units) from bi.sell_in group by 1"}


def ok(**data: Any) -> ToolOutcome:
    return ToolOutcome(True, data, 5)


def failed(code: str, message: str = "") -> ToolOutcome:
    return ToolOutcome(False, {}, 5, code, message)


def note(reads: Reads, name: str, args: dict[str, Any], outcome: ToolOutcome, system: str | None = None,
         category: str = "source") -> None:
    reads.note(name, args, category, system, call_signature(name, args), outcome)


# Completed, partly completed, blocked ----------------------------------------------------------------------------------
def test_a_run_with_no_reads_or_only_good_reads_is_completed():
    reads = Reads()
    assert reads.outcome(NAMES) == {"state": "completed", "said": "Completed", "why": [], "sources": []}
    note(reads, "wizard_search_knowledge", {"query": "share"}, ok(results=[]), category="knowledge")
    note(reads, "portal_run", {"system": "gscm", "script": "actual-sales"}, ok(retrieval={"outcome": "completed", "rows": 9}), "gscm")
    note(reads, "wizard_query_postgresql", SQL, ok(retrieval={"outcome": "completed", "rows": 3}), "postgresql")
    found = reads.outcome(NAMES)
    assert found["state"] == "completed" and [(s["name"], s["reads"], s["returned_data"]) for s in found["sources"]] == [
        ("GSCM", 1, 1), ("AI Team Database", 1, 1)]


def test_a_source_that_could_not_be_read_makes_the_run_partial_or_blocked():
    reads = Reads()
    note(reads, "portal_run", {"system": "asap", "script": "weekly"}, ok(retrieval={"outcome": "completed", "rows": 9}), "asap")
    note(reads, "portal_run", {"system": "gscm", "script": "actual-sales"},
         failed("sign_in_required", "GSCM asks for a sign-in."), "gscm")
    partly = reads.outcome(NAMES)
    assert partly["state"] == "partial" and partly["said"] == "Partly completed" and partly["why"] == ["GSCM: the sign-in ended"]
    assert partly["sources"][1] == {"system": "gscm", "name": "GSCM", "reads": 1, "returned_data": 0, "last": "failed",
                                    "kind": "authentication", "code": "sign_in_required",
                                    "tried": "saved script actual-sales (the sign-in ended)"}

    alone = Reads()
    note(alone, "portal_run", {"system": "gscm", "script": "actual-sales"}, failed("sign_in_required"), "gscm")
    note(alone, "wizard_query_postgresql", SQL, failed("query_failed", "permission denied for view sell_in (SQLSTATE 42501)"),
         "postgresql")
    blocked = alone.outcome(NAMES)
    assert blocked["state"] == "blocked" and blocked["said"] == "Blocked" and len(blocked["why"]) == 2
    assert [s["last"] for s in blocked["sources"]] == ["failed", "blocked"], "a refusal of access is its own outcome"

    # A source that failed and was then read another way is not open any more.
    recovered = Reads()
    note(recovered, "portal_run", {"system": "gscm", "script": "actual-sales"}, failed("step_failed", "Timeout 30000ms"), "gscm")
    note(recovered, "portal_run", {"system": "gscm", "steps": [{"action": "request", "url": "/a.do"}]},
         ok(retrieval={"outcome": "completed", "rows": 4}), "gscm")
    assert recovered.outcome(NAMES)["state"] == "completed"


def test_incomplete_execution_and_a_run_cut_short_are_partial_and_no_rows_is_said():
    reads = Reads()
    note(reads, "portal_run", {"system": "gscm", "script": "actual-sales"},
         ok(retrieval={"outcome": "partial", "kind": "incomplete_execution", "rows": 4}), "gscm")
    found = reads.outcome(NAMES)
    assert found["state"] == "partial" and found["why"] == ["GSCM: it stopped part-way"]
    assert found["sources"][0]["returned_data"] == 1, "what came back before it stopped still counts as data"

    cut = Reads()
    note(cut, "wizard_query_postgresql", SQL, ok(retrieval={"outcome": "completed", "rows": 3}), "postgresql")
    assert cut.outcome(NAMES)["state"] == "completed"
    stopped = cut.outcome(NAMES, "The run reached its time limit before every read it wanted.")
    assert stopped["state"] == "partial" and stopped["why"] == ["The run reached its time limit before every read it wanted."]
    assert Reads().outcome(NAMES, "stopped")["state"] == "completed", "a run that read nothing has nothing left half done"

    empty = Reads()
    note(empty, "asap_run_report", {"report_id": "r1", "filters": [{"field": "Week"}]}, ok(row_count=0), "asap")
    found = empty.outcome(NAMES)
    assert found["state"] == "completed" and found["no_rows_from"] == ["ASAP"], "no rows can be the answer, and it is named"
    assert found["sources"][0]["kind"] == "empty_dataset"


def test_only_reads_count_and_each_says_how_it_went_about_it():
    assert is_read("portal_run") and is_read("asap_run_report") and not is_read("portal_guide")
    assert not is_read("wizard_describe_schema") and not is_read("wizard_mapping_health")
    assert approach("portal_run", {"script": "weekly"}) == "saved script weekly"
    assert approach("portal_run", {"steps": [{"action": "request"}]}) == "a direct request"
    assert approach("portal_run", {"steps": [{"action": "goto"}, {"action": "evaluate"}]}) == "own steps (goto, evaluate)"
    assert approach("wizard_query_postgresql", {"sql": "select  1\n from t"}) == "SQL: select 1 from t"
    assert approach("asap_run_report", {"report_id": "r1", "filters": [{"field": "Week"}]}) == "report r1 filtered on Week"
    reads = Reads()
    note(reads, "portal_guide", {"system": "gscm"}, failed("step_failed", "nothing"), "gscm")
    assert reads.outcome(NAMES)["sources"] == [], "a guide that failed is not a source that could not be read"
    note(reads, "portal_map", {"system": "gscm"}, failed("sign_in_required"), "gscm")
    assert reads.outcome(NAMES)["state"] == "blocked", "whatever met a sign-in means the source cannot be reached"


# Calls not worth sending again -----------------------------------------------------------------------------------------
def test_a_call_that_failed_for_a_reason_a_retry_cannot_change_is_refused_with_what_was_tried():
    reads = Reads()
    missing = failed("query_failed", 'PostgreSQL: column "unit" does not exist (SQLSTATE 42703)')
    note(reads, "wizard_query_postgresql", SQL, missing, "postgresql")
    refused = reads.failed_before(call_signature("wizard_query_postgresql", {"sql": "select market,\n sum(units) from bi.sell_in  group by 1"}))
    assert refused is not None and refused.error_code == "failed_before" and not refused.ok
    assert 'column "unit" does not exist' in refused.error_message and "invalid target" in refused.error_message
    assert "Tried so far on this source: SQL: select market" in refused.error_message
    assert reads.failed_before(call_signature("wizard_query_postgresql", {"sql": "select market from bi.sell_in"})) is None

    # A second failed approach is told about the first.
    other = {"sql": "select region from bi.sell_in"}
    note(reads, "wizard_query_postgresql", other, missing, "postgresql")
    told = reads.with_tried("postgresql", "wizard_query_postgresql", missing)
    assert "Tried so far on this source in this run" in told.error_message and "Do not send one of these again" in told.error_message

    # A timeout or an ended sign-in may pass next time: the same call is not refused.
    for code, message in (("step_failed", "Timeout 30000ms exceeded"), ("sign_in_required", ""), ("source_unavailable", "connection refused")):
        once = Reads()
        note(once, "portal_run", {"system": "gscm", "script": "s"}, failed(code, message), "gscm")
        assert once.failed_before(call_signature("portal_run", {"system": "gscm", "script": "s"})) is None, code


def test_a_portal_call_that_worked_lets_a_failed_one_be_tried_again():
    """The portal's page is stateful: after a step that opened the report, the read that found no grid may find it."""
    reads = Reads()
    read = {"system": "gscm", "steps": [{"action": "read_table", "selector": "#grid"}]}
    note(reads, "portal_run", read, failed("element_not_found", "No element matches #grid."), "gscm")
    signature = call_signature("portal_run", read)
    assert reads.failed_before(signature) is not None
    note(reads, "wizard_query_postgresql", SQL, ok(retrieval={"outcome": "completed"}), "postgresql")
    assert reads.failed_before(signature) is not None, "another source's success says nothing about this one"
    note(reads, "portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "/report"}]}, ok(), "gscm")
    assert reads.failed_before(signature) is None


def test_the_run_gate_refuses_the_failed_call_before_it_runs(tmp_path: Path):
    manager = RunManager(make_settings(tmp_path), None, None, None, None)  # type: ignore[arg-type]
    run = ActiveRun("run_1", None, "conv_1", "ask", "q", None, "gemini-cli")  # type: ignore[arg-type]
    run.started = time.monotonic()
    assert manager._bound(run, "wizard_query_postgresql", SQL, "source") is None
    note(run.reads, "wizard_query_postgresql", SQL, failed("query_failed", "permission denied for view sell_in (SQLSTATE 42501)"),
         "postgresql")
    refused = manager._bound(run, "wizard_query_postgresql", SQL, "source")
    assert refused is not None and refused.error_code == "failed_before" and run.repeats_refused == 1
    assert refused.failure is not None and refused.failure.kind == "refused" and refused.failure.retry == "never"
    assert manager._bound(run, "wizard_query_postgresql", {"sql": "select 1"}, "source") is None, "another call runs"
    assert run.cut_short is None, "a refused repeat is not a run cut short"


# The database's catalog against its dataset notes -----------------------------------------------------------------------
def dataset(note_id: str, title: str, columns: list[str], reviewed: str = "", aliases: tuple[str, ...] = ()) -> Note:
    table = "\n".join(["| Column | Type | Meaning |", "|---|---|---|", *[f"| `{c}` | text | UNKNOWN |" for c in columns]])
    return Note(id=note_id, title=title, status="draft", owner="", tags=(), type="dataset", aliases=aliases, reviewed=reviewed,
                path=f"knowledge/datasets/{note_id}.md", body=f"## What it is\n\nA view.\n\n## Columns\n\n{table}\n\n## Notes\n\nNone.\n")


def relation(schema: str, name: str, columns: list[str], readable: bool = True, kind: str = "view") -> dict[str, Any]:
    return {"schema": schema, "name": name, "kind": kind, "readable": readable,
            "columns": [{"name": c, "type": "text"} for c in columns]}


NOTES = [
    dataset("sell-in", "bi.sell_in: weekly sell-in", ["market", "units", "week"], reviewed="2026-11-20"),
    dataset("sell-out", "bi.sell_out: weekly sell-out", ["market", "units", "amount"]),
    dataset("stock", "Channel stock", ["market"], aliases=("bi.stock_v",)),
    dataset("old-share", "bi.share_2019: retired share", ["market"]),
    dataset("secret", "bi.payroll: payroll", ["person"]),
    dataset("loose", "A dataset nobody located", ["x"]),
    Note(id="metric", title="bi.sell_in: not a dataset", status="draft", owner="", tags=(), type="metric", body="",
         path="knowledge/metrics/metric.md"),
]
CATALOG = [
    relation("bi", "sell_in", ["market", "units", "week", "channel"]),
    relation("bi", "sell_out", ["market", "qty", "amount"]),
    relation("bi", "stock_v", ["market"]),
    relation("bi", "payroll", ["person"], readable=False, kind="table"),
    relation("bi", "returns", ["market", "units"], kind="materialized view"),
]


def test_notes_and_catalog_are_reconciled_relation_by_relation():
    docs = pg_reconcile.documented(NOTES)
    assert [d.note for d in docs] == ["sell-in", "sell-out", "stock", "old-share", "secret", "loose"], "dataset notes only"
    assert docs[0].relation == ("bi", "sell_in") and docs[0].columns == ("market", "units", "week")
    assert docs[2].relation == ("bi", "stock_v"), "an alias names the relation when the title does not"
    assert docs[5].relation is None
    reads = {"relation:bi.sell_in": {"ok": 4, "last_ok": "2026-12-10T08:00:00", "last": {"at": "2026-12-10T08:00:00", "outcome": "completed"}},
             "relation:bi.returns": {"ok": 2, "last": {"at": "2026-12-09T08:00:00", "outcome": "completed"}}}
    found = pg_reconcile.reconcile(CATALOG, docs, reads)
    assert found["relations_in_catalog"] == 5 and found["dataset_notes"] == 6 and found["documented_share"] == 0.8
    by_relation = {d["relation"]: d for d in [*found["not_documented"], *found["notes_out_of_date"], *found["notes_missing_columns"],
                                              *found["notes_for_nothing_readable"], *found["in_order"]]}
    assert by_relation["bi.sell_in"]["maturity"] == "verified", "documented, columns present, read with rows, note reviewed"
    assert found["notes_missing_columns"][0]["columns_not_documented"] == ["channel"]
    stale = by_relation["bi.sell_out"]
    assert stale["maturity"] == "stale" and stale["columns_gone"] == ["units"], "the note names a column the view lost"
    assert by_relation["bi.stock_v"]["maturity"] == "inspected", "nobody queried it yet"
    assert by_relation["bi.returns"]["maturity"] == "discovered" and by_relation["bi.returns"]["read_without_a_note"] == 2
    assert {d["relation"]: d["maturity"] for d in found["notes_for_nothing_readable"]} == {"bi.payroll": "blocked",
                                                                                         "bi.share_2019": "blocked"}
    assert found["notes_naming_no_relation"] == ["loose"]
    assert found["maturity"] == {"discovered": 1, "identified": 0, "inspected": 1, "executable": 0, "verified": 1, "stale": 1,
                                 "blocked": 2}

    # A query that failed on a column since, or was refused, shows on the dataset.
    reads["relation:bi.sell_in"]["last"] = {"at": "2026-12-12T08:00:00", "outcome": "failed", "kind": "invalid_target"}
    again = pg_reconcile.reconcile(CATALOG, docs, reads)
    assert next(d for d in again["notes_missing_columns"] if d["relation"] == "bi.sell_in")["maturity"] == "stale"
    reads["relation:bi.sell_in"]["last"] = {"at": "2026-12-12T08:00:00", "outcome": "blocked", "kind": "authorization"}
    again = pg_reconcile.reconcile(CATALOG, docs, reads)
    assert next(d for d in again["notes_for_nothing_readable"] if d["relation"] == "bi.sell_in")["maturity"] == "blocked"


class Database:
    """A PostgreSQL stand-in: its catalog lists CATALOG's relations, and a query returns `rows` or raises `error`."""
    def __init__(self, rows: list[list[Any]] | None = None, error: Exception | None = None):
        self.result, self.error, self.statements = rows, error, []  # type: ignore[var-annotated]

    def rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        self.statements.append(sql)
        if "has_table_privilege" not in sql:
            return []
        return [{"schema": r["schema"], "name": r["name"], "kind": {"view": "v", "table": "r"}.get(r["kind"], "m"),
                 "readable": r["readable"], "column_name": c["name"], "column_type": c["type"]}
                for r in CATALOG for c in r["columns"]] + [{"schema": "hidden", "name": "t", "kind": "r", "readable": True,
                                                            "column_name": "x", "column_type": "text"}]

    def query(self, sql: str) -> tuple[list[dict[str, Any]], list[list[Any]]]:
        self.statements.append(sql)
        if sql.startswith("EXPLAIN"):
            return [], [[[{"Plan": {"Node Type": "Seq Scan", "Schema": "bi", "Relation Name": "sell_in"}}]]]
        if self.error:
            raise self.error
        return [{"name": "market", "type_oid": 25}, {"name": "units", "type_oid": 20}], self.result or []

    def close(self) -> None:
        pass


def database_tools(tmp_path: Path, database: Database) -> tuple[Any, ToolContext]:
    services = build_services()
    services.ledger = MappingLedger(tmp_path / "mapping-health.json")
    services.knowledge = KnowledgeBase(list(NOTES))
    services.postgres = PostgresQuery(PgSettings("db.corp", 5432, "meto_db", "reader", "secret", "prefer", "test", schemas=("bi",)),
                                      connect=lambda s, d: database)
    identity = Identity(id="o", email="o@corp.test", name="O", role="Owner",
                        entitlements={"postgresql": SystemRights(reports=["*"], markets=["*"])})
    return build_registry(services), ToolContext(identity=identity, run_id="r", recorder=MemoryRecorder(), services=services)


def test_the_reconcile_tool_reads_the_catalog_only_and_health_keeps_its_result(tmp_path: Path):
    database = Database()
    registry, context = database_tools(tmp_path, database)
    before = registry.execute("wizard_mapping_health", {"platform": "postgresql"}, context).data["platforms"][0]
    assert "Not reconciled on this PC yet" in before["coverage"]["note"] and before["last_verification"] is None
    found = registry.execute("wizard_reconcile_database", {}, context)
    assert found.ok, found.error_message
    assert database.statements[0] == "START TRANSACTION READ ONLY" and database.statements[-1] == "ROLLBACK"
    assert len(database.statements) == 3 and "pg_class" in database.statements[1], "one read of the catalog, no rows of data"
    assert found.data["relations_in_catalog"] == 5, "a schema Wizard may not query is left out"
    assert found.data["notes_out_of_date"][0]["relation"] == "bi.sell_out" and "source of truth" in found.data["note"]
    after = registry.execute("wizard_mapping_health", {"platform": "postgresql"}, context).data["platforms"][0]
    assert after["coverage"]["relations"] == 5 and after["coverage"]["stale"] == 1 and after["coverage"]["notes_out_of_date"] == 1
    assert after["last_verification"] == found.data["at"] and after["accessibility"]["schemas_wizard_may_query"] == ["bi"]
    limited = ToolContext(identity=Identity(id="m", email="m@corp.test", name="M", role="Analyst", entitlements={
        "postgresql": SystemRights(reports=["*"], markets=["EG"])}), run_id="r", recorder=MemoryRecorder(), services=context.services)
    assert registry.execute("wizard_reconcile_database", {}, limited).error_code == "not_entitled"


def test_a_query_says_what_it_came_to_and_the_ledger_keeps_it_by_relation(tmp_path: Path):
    registry, context = database_tools(tmp_path, Database(rows=[["EG", 12]]))
    ledger = context.services.ledger
    assert ledger is not None
    good = registry.execute("wizard_query_postgresql", SQL, context)
    assert good.ok and good.data["retrieval"] == {"outcome": "completed", "rows": 1, "why": "Rows came back."}
    assert ledger.entry("postgresql", "relation:bi.sell_in")["ok"] == 1  # type: ignore[index]

    context.services.postgres.connect = lambda s, d: Database(rows=[])  # type: ignore[union-attr]
    empty = registry.execute("wizard_query_postgresql", {"sql": "select market, units from bi.sell_in where false"}, context)
    assert empty.ok and empty.data["retrieval"]["outcome"] == "empty" and empty.data["retrieval"]["kind"] == "empty_dataset"
    kept = ledger.entry("postgresql", "relation:bi.sell_in")
    assert kept["ok"] == 1 and "failed" not in kept.get("last", {}).get("outcome", ""), "no rows is often a probe: said, not kept"  # type: ignore[union-attr,index]

    gone = Exception({"S": "ERROR", "C": "42P01", "M": 'relation "bi.sell_in_old" does not exist'})
    context.services.postgres.connect = lambda s, d: Database(error=gone)  # type: ignore[union-attr]
    missing = registry.execute("wizard_query_postgresql", {"sql": "select * from bi.sell_in_old"}, context)
    assert missing.error_code == "query_failed" and missing.failure.kind == "invalid_target" and missing.failure.retry == "never"
    entry = ledger.entry("postgresql", "relation:bi.sell_in_old")
    assert entry["failed"] == 1 and entry["last"]["kind"] == "invalid_target"  # type: ignore[index]
    health = registry.execute("wizard_mapping_health", {"platform": "postgresql"}, context).data["platforms"][0]["execution"]
    assert health["reads"] == 2 and health["open_failures"][0]["target"] == "relation:bi.sell_in_old"


# The API and the settings ----------------------------------------------------------------------------------------------
def test_mapping_health_is_served_to_the_person_and_holds_metadata_only(tmp_path: Path):
    settings = make_settings(tmp_path, WIZARD_PORTAL_GSCM_URL="https://gscm.corp.example.com/",
                             WIZARD_LOCAL_USER_EMAIL="owner@example.com")
    settings.install_mode = True
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/mapping/health").status_code in (401, 403)
        login(client, "local-owner")
        services = client.app.state.manager.services  # type: ignore[attr-defined]
        services.portal_maps.save("gscm", reports=[{"id": "as470", "name": "Actual Sales", "summary": "Actual sales"}])
        services.ledger.record("gscm", "report:as470", "failed", "timeout", "step_failed", "saved script actual-sales")
        assert services.ledger.path == settings.data_dir / "mapping-health.json"
        view = client.get("/api/v1/mapping/health", headers=HEADERS).json()
        gscm = next(p for p in view["platforms"] if p["platform"] == "gscm")
        assert gscm["coverage"]["identified"] == 1 and gscm["execution"]["open_failures"][0]["kind"] == "timeout"
        assert gscm["accessibility"]["sign_in"] == "unknown" and view["platforms"][-1]["platform"] == "knowledge"


def test_how_long_portals_are_kept_signed_in_is_a_setting():
    base = {"WIZARD_PORTAL_GSCM_URL": "https://gscm.corp.example.com/"}
    assert settings_from(base).keep_signed_in_h == 8  # type: ignore[union-attr]
    assert settings_from({**base, "WIZARD_PORTAL_KEEP_SIGNED_IN_H": "0"}).keep_signed_in_h == 0  # type: ignore[union-attr]
    assert settings_from({**base, "WIZARD_PORTAL_KEEP_SIGNED_IN_H": "16"}).keep_signed_in_h == 16  # type: ignore[union-attr]
    for bad in ("17", "-1", "soon", "1.5"):
        with pytest.raises(PortalConfigError):
            settings_from({**base, "WIZARD_PORTAL_KEEP_SIGNED_IN_H": bad})
    field = next(f for f in settings_pane.FIELDS if f.key == "WIZARD_PORTAL_KEEP_SIGNED_IN_H")
    assert field.section == "portals" and (field.low, field.high) == (0, 16)
    assert Decimal(field.placeholder) == 8
