"""The portal map (owner, 30 Oct 2026): what Gemini learned exploring a portal, kept on this PC, read first by later
questions, published to the knowledge base with the write token entered on this PC, and the rounds of a mapping run
that follow one another until nothing is left to map. Gemini is scripted here; the browser is not needed."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.helpers import HEADERS, MemoryRecorder, ask, login, make_settings

from wizard_agent.prompting import compose
from wizard_agent.runtime import AgentFailure
from wizard_api import provisioning
from wizard_api.app import create_app
from wizard_connectors.content import errors, validate_content
from wizard_connectors.entitlements import Identity, SystemRights
from wizard_connectors.portal_browser import PortalBrowsers
from wizard_connectors.portal_map import PortalMaps, Published, render
from wizard_connectors.portals import settings_from
from wizard_connectors.tools import ToolContext, build_registry, build_services

TOKEN = "Tk" + "x" * 50
REPORTS = [{"id": "as470", "name": "Actual Sales", "path": ["SCM", "Sales", "Actual Sales"], "menu_id": "AS470"},
           {"id": "as480", "name": "Weekly Sell-out", "path": ["SCM", "Sales", "Weekly Sell-out"], "menu_id": "AS480"},
           {"id": "mt100", "name": "Model master", "path": ["MDM", "Model master"], "menu_id": "MT100"}]


def test_the_map_merges_what_each_save_adds_and_finds_reports_by_business_words(tmp_path: Path):
    maps = PortalMaps(tmp_path / "maps", names={"gscm": "GSCM"})
    assert maps.status("gscm")["source"] == "none" and maps.summary("gscm")["counts"]["todo"] == 0
    first = maps.save("gscm", overview="A Nexacro client.", reports=REPORTS, note="Listed the menu.")
    assert first["added"] == ["as470", "as480", "mt100"] and first["counts"]["todo"] == 3
    maps.save("gscm", topics=[{"id": "open-report", "title": "Open a report by menu id",
                               "text": "application.gfn_openMenu('AS470') opens it in a new WorkFrame."}],
              reports=[{"id": "as480", "status": "mapped", "summary": "Sell-out units by market and week.",
                        "filters": [{"name": "Week", "kind": "Calendar", "values": "YYYYWW", "param": "week"}],
                        "requests": [{"name": "search", "method": "POST", "url": "/gscm/selectSellout.do",
                                      "body": "SSV:utf-8\x1eweek:string={{week}}", "params": ["week"], "verified": True}]}])
    report = maps.report("gscm", "AS480")
    assert report and report["name"] == "Weekly Sell-out" and report["status"] == "mapped", "kept fields and the new ones"
    assert report["requests"][0]["body"].endswith("{{week}}")
    assert [r["id"] for r in maps.find("gscm", "weekly sell-out by market")][:1] == ["as480"]
    assert [r["id"] for r in maps.todo("gscm")] == ["as470", "mt100"]
    summary = maps.summary("gscm")
    assert summary["overview"] == "A Nexacro client." and summary["counts"] == {"todo": 2, "mapped": 1, "partial": 0,
                                                                                 "failed": 0, "skipped": 0}
    assert summary["reports"] == [{"id": "as480", "name": "Weekly Sell-out", "path": "SCM > Sales > Weekly Sell-out",
                                   "status": "mapped", "maturity": "executable", "fast": True}]
    assert summary["maturity"]["discovered"] == 2 and summary["maturity"]["executable"] == 1
    assert summary["topics"][0]["text"].startswith("application.gfn_openMenu")
    maps.save("gscm", remove=["mt100"])
    assert maps.report("gscm", "mt100") is None and maps.load("gscm")["log"][0]["note"] == "Listed the menu."
    assert "Weekly Sell-out (mapped)" in render(maps.load("gscm"))
    assert maps.forget("gscm") and maps.status("gscm")["source"] == "none"


def test_a_map_keeps_no_secrets(tmp_path: Path):
    maps = PortalMaps(tmp_path / "maps")
    maps.save("gscm", reports=[{"id": "r1", "notes": f"session {TOKEN}", "requests": [
        {"name": "search", "url": "/x.do", "headers": {"Content-Type": "text/plain", "X-Auth-Token": "abc"}}]}])
    text = maps.path("gscm").read_text(encoding="utf-8")
    assert TOKEN not in text and '"X-Auth-Token": "<redacted>"' in text and '"Content-Type": "text/plain"' in text


def test_publishing_writes_the_map_and_a_readable_page_under_the_knowledge_base_folder(tmp_path: Path):
    sent: list[tuple[dict[str, bytes], str]] = []

    def writer(files: dict[str, bytes], message: str) -> Published:
        sent.append((files, message))
        return Published("published", "Committed.", "c0ffee")

    maps = PortalMaps(tmp_path / "maps", writer=writer, names={"gscm": "GSCM"}, repo_prefix="content")
    assert maps.publish("gscm").outcome == "unchanged", "nothing of this PC's own to publish yet"
    maps.save("gscm", overview="How it works.", reports=REPORTS[:1])
    result = maps.publish("gscm")
    assert result.outcome == "published" and result.commit == "c0ffee"
    files, message = sent[0]
    assert set(files) == {"content/portal-maps/gscm.json", "content/portal-maps/gscm.md"}
    assert json.loads(files["content/portal-maps/gscm.json"])["system"] == "gscm" and message.startswith("Wizard: GSCM map")
    assert maps.status("gscm")["published"]["commit"] == "c0ffee"
    maps.save("gscm", reports=[{"id": "as470", "notes": "token ghp_" + "a" * 36}])
    assert "ghp_" + "a" * 36 not in maps.path("gscm").read_text(encoding="utf-8"), "a long token is gone on save"
    maps.save("gscm", reports=[{"id": "as470", "notes": "password = 'hunter22x'"}])
    refused = maps.publish("gscm")
    assert refused.outcome == "failed" and "password assignment" in refused.message and len(sent) == 1
    assert PortalMaps(tmp_path / "other").publish("gscm").outcome == "not_configured"


def test_a_pc_without_its_own_map_starts_from_the_published_one(tmp_path: Path):
    published = tmp_path / "kb" / "portal-maps"
    published.mkdir(parents=True)
    (published / "gscm.json").write_text(json.dumps({"system": "gscm", "overview": "Shared.", "reports": REPORTS}), "utf-8")
    maps = PortalMaps(tmp_path / "maps", published)
    assert maps.status("gscm")["source"] == "knowledge_base" and maps.load("gscm")["overview"] == "Shared."
    maps.save("gscm", reports=[{"id": "as470", "status": "mapped"}])
    assert maps.status("gscm")["source"] == "this_pc" and maps.status("gscm")["reports"] == 3


def test_the_published_map_always_wins_over_this_pcs_own(tmp_path: Path):
    """Owner, 11 Nov 2026: the repository is the master copy. A PC's file is read only while it continues the published
    map it has; once the repository's copy is another one, that one is the map, whatever the PC had saved."""
    published = tmp_path / "kb" / "portal-maps"
    published.mkdir(parents=True)

    def publish_elsewhere(overview: str) -> None:
        (published / "gscm.json").write_text(json.dumps({"system": "gscm", "overview": overview, "reports": REPORTS}), "utf-8")

    # A file from before this rule (no record of what it continues) loses to the published map.
    (tmp_path / "maps").mkdir()
    (tmp_path / "maps" / "gscm.json").write_text(json.dumps({"system": "gscm", "overview": "Old, this PC.", "reports": []}), "utf-8")
    publish_elsewhere("Shared.")
    maps = PortalMaps(tmp_path / "maps", published)
    assert maps.status("gscm")["source"] == "knowledge_base" and maps.load("gscm")["overview"] == "Shared."
    assert maps.publish("gscm").outcome == "not_configured"
    # Work saved on top of the published map is kept while the repository's copy stays the same...
    maps.save("gscm", overview="Shared, and more.")
    assert maps.status("gscm")["source"] == "this_pc" and maps.load("gscm")["overview"] == "Shared, and more."
    # ...and the repository's newer copy replaces it.
    publish_elsewhere("Newer, from another PC.")
    assert maps.status("gscm")["source"] == "knowledge_base" and maps.load("gscm")["overview"] == "Newer, from another PC."
    assert maps.mapped("gscm") == sum(1 for r in REPORTS if r.get("status") in ("mapped", "partial"))
    # A save now builds on the newer copy, never on what this PC had.
    maps.save("gscm", note="A note.")
    assert maps.load("gscm")["overview"] == "Newer, from another PC." and maps.status("gscm")["source"] == "this_pc"
    # Without a published map, the PC's own file is the map.
    alone = PortalMaps(tmp_path / "maps")
    assert alone.status("gscm")["source"] == "this_pc"


def test_what_this_pc_published_and_saved_since_survives_the_sync_that_brings_it_back(tmp_path: Path):
    published = tmp_path / "kb" / "portal-maps"
    published.mkdir(parents=True)
    (published / "gscm.json").write_text(json.dumps({"system": "gscm", "overview": "Shared.", "reports": []}), "utf-8")
    sent: dict[str, bytes] = {}

    def writer(files, message):
        sent.update(files)
        return Published("published", "Committed.", "c0ffee")

    maps = PortalMaps(tmp_path / "maps", published, writer)
    maps.save("gscm", overview="Round one.")
    assert maps.publish("gscm").outcome == "published"
    assert b"based_on" not in sent["portal-maps/gscm.json"] and b'"sent"' not in sent["portal-maps/gscm.json"]
    maps.writer = lambda files, message: Published("failed", "No network.")
    maps.save("gscm", overview="Round two.")
    assert maps.publish("gscm").outcome == "failed"
    (published / "gscm.json").write_bytes(sent["portal-maps/gscm.json"])  # the next sync: round one, as this PC sent it
    assert maps.status("gscm")["source"] == "this_pc" and maps.load("gscm")["overview"] == "Round two."
    (published / "gscm.json").write_text(json.dumps({"system": "gscm", "overview": "Another PC.", "reports": []}), "utf-8")
    assert maps.status("gscm")["source"] == "knowledge_base" and maps.load("gscm")["overview"] == "Another PC."


def test_the_knowledge_base_checks_published_maps(tmp_path: Path):
    root = tmp_path / "content"
    (root / "portal-maps").mkdir(parents=True)
    (root / "portal-maps" / "gscm.json").write_text(json.dumps({"system": "gscm"}), "utf-8")
    assert not errors(validate_content(root)), "a map alone is content to load"
    (root / "portal-maps" / "asap.json").write_text(json.dumps({"system": "gscm", "x": "ghp_" + "b" * 36}), "utf-8")
    found = [str(p) for p in errors(validate_content(root))]
    assert any("GitHub token" in p for p in found) and any("match its file name" in p for p in found)


def test_the_write_token_is_chosen_on_the_pc_never_in_a_company_file(tmp_path: Path):
    with pytest.raises(provisioning.ProvisionError, match="set on each PC"):
        provisioning.parse(json.dumps({"wizard_provision": 1, "settings": {"WIZARD_KB_WRITE_TOKEN": "github_pat_x"}}))
    provisioning.update_local(tmp_path / "var", {"WIZARD_KB_REPO": "acme/kb", "WIZARD_KB_TOKEN": "read",
                                                 "WIZARD_KB_WRITE_TOKEN": "write"})
    settings = make_settings(tmp_path, WIZARD_AGENT_RUNTIME="code-assist")
    assert settings.kb_write_token == "write" and settings.kb_token == "read"
    from wizard_api import settings_pane
    field = settings_pane.BY_KEY["WIZARD_KB_WRITE_TOKEN"]
    assert field.section == "knowledge" and field.secret and "Contents read and write" in field.help


def test_the_mapping_request_names_the_portal_and_its_round():
    prompt = compose("Map GSCM (round 3)", [], "explore", __import__("datetime").date(2026, 10, 30),
                     explore={"system": "gscm", "name": "GSCM", "round": 3})
    assert "You are mapping GSCM (portal 'gscm')" in prompt and "This is round 3" in prompt
    assert "portal_map(system='gscm', todo=true)" in prompt and "{{param}}" in prompt


# The tools, without a browser ------------------------------------------------------------------------------------------
def tools(tmp_path: Path) -> tuple[Any, Any]:
    services = build_services()
    settings = settings_from({"WIZARD_PORTAL_GSCM_URL": "https://gscm.corp.example.com/"})
    assert settings is not None
    services.portals = PortalBrowsers(settings, lambda user_id: tmp_path / user_id)
    services.portal_maps = PortalMaps(tmp_path / "maps", names={"gscm": "GSCM"})
    identity = Identity(id="owner", email="owner@example.com", name="Owner", role="Owner",
                        entitlements={s: SystemRights(reports=["*"], markets=["*"]) for s in ("gscm", "nerp")})
    return build_registry(services), ToolContext(identity=identity, run_id="run_t", recorder=MemoryRecorder(), services=services)


def test_gemini_reads_the_map_first_and_adds_to_it(tmp_path: Path):
    registry, context = tools(tmp_path)
    saved = registry.execute("portal_map_save", {"system": "gscm", "overview": "A Nexacro client.", "reports": REPORTS,
                                                 "note": "menu"}, context)
    assert saved.ok and saved.data["counts"]["todo"] == 3
    mapped = registry.execute("portal_map_save", {"system": "gscm", "reports": [
        {"id": "as470", "status": "mapped", "summary": "Actual sales by market",
         "requests": [{"name": "search", "url": "/gscm/selectActual.do", "body": "SSV:utf-8\x1emarket:string={{market}}",
                       "params": ["market"], "verified": True}], "script": "actual-sales"}]}, context)
    assert mapped.ok and mapped.data["updated"] == ["as470"]
    assert "saved as partial" in mapped.data["warning"], "mapped only once Wizard proved a request (portal_prove_request)"
    found = registry.execute("portal_map", {"system": "gscm", "find": "actual sales by market"}, context)
    assert found.ok and found.data["reports"][0]["requests"][0]["url"] == "/gscm/selectActual.do"
    todo = registry.execute("portal_map", {"system": "gscm", "todo": True}, context)
    assert [r["id"] for r in todo.data["todo"]] == ["as480", "mt100", "as470"], "a partial report is still to finish"
    guide = registry.execute("portal_guide", {"system": "gscm"}, context)
    assert guide.ok and guide.data["map"]["reports"][0]["id"] == "as470" and "portal_map(find=" in guide.data["map"]["how_to_use"]
    assert "Read the map first" in guide.data["guide"] and "W.nexacro.functions()" in guide.data["guide"]
    assert not registry.execute("portal_map", {"system": "gscm", "report": "nope"}, context).ok
    assert registry.execute("portal_map_save", {"system": "gscm"}, context).error_code == "invalid_arguments"
    bad = registry.execute("portal_map_save", {"system": "gscm", "reports": [{"id": "../x"}]}, context)
    assert bad.error_code == "invalid_arguments"


def test_saved_scripts_travel_with_the_map_and_a_missing_one_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The owner's run of 3 Nov 2026: the published map named a script that was saved on no PC reading it, and the run
    spent a step finding that out. Scripts are kept in the map now, and a report whose script nobody saved says so.
    Since 14 Dec 2026 a saved script is this PC's candidate until one run of it returned rows; that run promotes it."""
    from wizard_connectors.portal_browser import PortalBrowser
    from wizard_connectors.tools import portal_tools

    def execute(self: Any, portal: Any, steps: list[dict[str, Any]], params: dict[str, Any]) -> dict[str, Any]:
        return {"outputs": [{"step": 1, "action": "evaluate", "value": [{"MKT": params["market"], "QTY": 5}]}],
                "page": {"url": portal.url, "title": portal.name},
                "log": {"requests": [], "blocked": [], "dialogs": [], "console_errors": []}}

    monkeypatch.setattr(PortalBrowser, "execute", execute)

    registry, context = tools(tmp_path)
    saved = registry.execute("portal_map_save", {"system": "gscm", "reports": [
        {"id": "as470", "name": "Actual Sales", "status": "mapped", "script": "actual-sales"}]}, context)
    assert saved.ok and "actual-sales" in saved.data["warning"], "a script name nobody saved is flagged at once"
    report = registry.execute("portal_map", {"system": "gscm", "report": "as470"}, context).data["report"]
    assert "not saved on this PC or in the map" in report["script_missing"]
    found = registry.execute("portal_map", {"system": "gscm", "find": "actual sales"}, context).data["reports"][0]
    assert "script_missing" in found

    kept = registry.execute("portal_save_script", {"system": "gscm", "name": "actual-sales", "description": "Actual sales by market.",
                                                   "steps": [{"action": "evaluate", "script": "return P.market;"}],
                                                   "params": [{"name": "market", "value": "AE"}]}, context)
    assert kept.ok and kept.data["sync"] == "candidate" and not kept.data["in_map"], "a candidate until it returned rows"
    assert context.services.portal_maps.script_names("gscm") == []
    assert "script_missing" not in registry.execute("portal_map", {"system": "gscm", "report": "as470"}, context).data["report"]
    ran = registry.execute("portal_run", {"system": "gscm", "script": "actual-sales",
                                          "params": [{"name": "market", "value": "AE"}]}, context)
    assert ran.ok and ran.data["retrieval"]["outcome"] == "completed" and ran.data["map_changed"]
    assert ran.data["script_promoted"]["version"] == 1, "the validated run promotes it to the shared map"
    assert context.services.portal_maps.script_names("gscm") == ["actual-sales"]
    assert "## Saved scripts" in render(context.services.portal_maps.load("gscm"))

    # Another person (another PC) has no scripts of their own, only the map: the script runs from the map's copy.
    other = ToolContext(identity=Identity(id="colleague", email="c@example.com", name="C", role="Owner",
                                          entitlements={"gscm": SystemRights(reports=["*"], markets=["*"])}),
                        run_id="run_u", recorder=MemoryRecorder(), services=context.services)
    guide = registry.execute("portal_guide", {"system": "gscm"}, other)
    assert [(s["name"], s.get("from")) for s in guide.data["saved_scripts"]] == [("actual-sales", "map")]
    portal = context.services.portals.settings.portal("gscm")
    steps, params = portal_tools._steps(other, portal_tools.RunArgs(system="gscm", script="actual-sales",
                                                                    params=[{"name": "market", "value": "SA"}]), portal)
    assert steps == [{"action": "evaluate", "script": "return P.market;"}] and params == {"market": "SA"}
    gone = registry.execute("portal_run", {"system": "gscm", "script": "never-saved"}, other)
    assert gone.error_code == "script_not_found" and "request or its open steps" in gone.error_message


def test_the_catalog_tools_say_the_portal_itself_is_read_live(tmp_path: Path):
    registry, context = tools(tmp_path)
    found = registry.execute("gscm_search_reports", {"query": "report"}, context)
    assert found.ok and "not GSCM itself" in found.data["live_portal"] and "portal_map(system='gscm')" in found.data["live_portal"]
    listed = registry.execute("wizard_list_sources", {}, context).data["sources"]
    catalogs = {s["system"]: s for s in listed if s["connector_status"] != "BROWSER_SESSION"}
    assert "portal_run" in catalogs["gscm"]["live_portal"] and "live_portal" not in catalogs["nerp"]
    assert any(s["system"] == "gscm" and s["connector_status"] == "BROWSER_SESSION" for s in listed)


# Business routing: what each mapped report is for --------------------------------------------------------------------
MAPPED = [{"id": "as470", "name": "Actual Sales", "path": ["SCM", "Sales", "Actual Sales"], "menu_id": "AS470",
           "status": "mapped", "open": "application.gfn_openMenu('AS470')",
           "filters": [{"name": "Market", "kind": "Combo", "param": "market"}],
           "data": [{"dataset": "ds_list", "columns": ["MKT", "QTY"], "labels": "QTY = Sell-in units"}],
           "requests": [{"name": "search", "url": "/gscm/selectActual.do", "params": ["market"], "verified": True}]},
          {"id": "ms100", "name": "Shipment share", "path": ["Market", "Share"], "menu_id": "MS100", "status": "mapped",
           "summary": "Shipment share by vendor and quarter.", "notes": "Slow on Mondays."}]


def mapped_maps(tmp_path: Path) -> PortalMaps:
    maps = PortalMaps(tmp_path / "maps", names={"gscm": "GSCM"})
    maps.save("gscm", overview="A Nexacro client.", reports=MAPPED)
    return maps


def without_routing(report: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in report.items() if k not in ("use_for", "not_for", "definitions", "routed", "summary")}


def test_routing_says_what_mapped_reports_are_for_and_changes_nothing_else(tmp_path: Path):
    maps = mapped_maps(tmp_path)
    before = {r["id"]: dict(r) for r in maps.load("gscm")["reports"]}
    assert maps.status("gscm")["reports_to_route"] == 2
    listed = maps.to_route("gscm")
    assert [r["id"] for r in listed] == ["as470", "ms100"] and listed[0]["filters"] == ["Market"]
    assert listed[0]["data"][0]["labels"] == "QTY = Sell-in units", "enough to route without opening the report"
    result = maps.route("gscm", [
        {"id": "ms100", "use_for": ["shipment market share by vendor"], "summary": "Something else.",
         "not_for": [{"question": "our own sell-in units", "use_instead": "as470"}], "definitions": ["market-share"]},
        {"id": "as470", "use_for": ["sell-in units by market"], "summary": "Sell-in units by market.",
         "definitions": ["sell-in-sell-out"]}], note="Routed the mapped reports.")
    assert result == {"routed": ["ms100", "as470"], "summary_kept": ["ms100"], "left": 0}
    after = {r["id"]: r for r in maps.load("gscm")["reports"]}
    assert all(without_routing(after[i]) == without_routing(before[i]) for i in before), "mapping proved it: untouched"
    assert after["ms100"]["summary"] == "Shipment share by vendor and quarter.", "an existing summary is kept"
    assert after["as470"]["summary"] == "Sell-in units by market.", "a missing one is filled"
    assert after["as470"]["routed"] and maps.unrouted(maps.load("gscm")) == []
    assert [r["id"] for r in maps.find("gscm", "shipment share by vendor")][:1] == ["ms100"]
    assert [(s, r["id"]) for s, r in maps.defined_by("market-share")] == [("gscm", "ms100")]
    page = render(maps.load("gscm"))
    assert "- Use for: shipment market share by vendor" in page and "- Not for: our own sell-in units (use as470)" in page


def test_routing_refuses_what_would_change_the_map_beyond_routing(tmp_path: Path):
    maps = mapped_maps(tmp_path)
    saved = maps.load("gscm")
    with pytest.raises(Exception, match="Not in the gscm map: as999"):
        maps.route("gscm", [{"id": "as999", "use_for": ["anything"]}])
    with pytest.raises(Exception, match="no map holds: ms100 → nope"):
        maps.route("gscm", [{"id": "ms100", "not_for": [{"question": "x", "use_instead": "nope"}]}])
    with pytest.raises(Exception, match="asap:ms1"):
        maps.route("gscm", [{"id": "ms100", "not_for": [{"question": "x", "use_instead": "asap:ms1"}]}])
    assert maps.load("gscm") == saved, "a refused routing writes nothing"
    maps.route("gscm", [{"id": "ms100", "routing_note": "The map does not say what the share is of."}])
    assert maps.report("gscm", "ms100")["routed"] and "Routing: The map does not say" in render(maps.load("gscm"))


def test_the_route_tool_takes_routing_only_and_checks_its_notes(tmp_path: Path):
    registry, context = tools(tmp_path)
    context.services.portal_maps.save("gscm", overview="A Nexacro client.", reports=MAPPED)
    todo = registry.execute("portal_map", {"system": "gscm", "todo": True}, context).data
    assert [r["id"] for r in todo["to_route"]] == ["as470", "ms100"] and todo["to_route_left"] == 2
    sneaky = registry.execute("portal_map_route", {"system": "gscm", "reports": [{"id": "as470", "status": "todo"}]}, context)
    assert sneaky.error_code == "invalid_arguments", "status, filters, requests... are not routing"
    unknown = registry.execute("portal_map_route", {"system": "gscm", "reports": [
        {"id": "as470", "use_for": ["sell-in"], "definitions": ["no-such-note"]}]}, context)
    assert unknown.error_code == "unknown_note"
    routed = registry.execute("portal_map_route", {"system": "gscm", "reports": [
        {"id": "ms100", "use_for": ["shipment market share by vendor"], "definitions": ["market-share"]}]}, context)
    assert routed.ok and routed.data["left"] == 1
    share = registry.execute("wizard_lookup_definitions", {"query": "market share"}, context).data["definitions"]
    note = next(d for d in share if d["id"] == "market-share")
    assert note["portal_reports"] == [{"system": "gscm", "report": "ms100", "name": "Shipment share",
                                       "use_for": ["shipment market share by vendor"]}]
    saved = registry.execute("portal_map_save", {"system": "gscm", "reports": [
        {"id": "mt100", "name": "Model master", "status": "mapped", "use_for": ["model codes and names"]}]}, context)
    assert saved.ok and context.services.portal_maps.report("gscm", "mt100")["routed"], "mapping a report routes it too"


def test_mapped_reports_without_their_options_are_explored_again(tmp_path: Path):
    registry, context = tools(tmp_path)
    maps = context.services.portal_maps
    maps.save("gscm", overview="A Nexacro client.", reports=MAPPED)
    assert maps.status("gscm")["reports_to_configure"] == 2
    todo = registry.execute("portal_map", {"system": "gscm", "todo": True}, context).data
    assert [r["id"] for r in todo["to_configure"]] == ["as470", "ms100"] and todo["to_configure_left"] == 2
    assert todo["to_configure"][0]["data"][0]["columns"] == ["MKT", "QTY"]
    saved = registry.execute("portal_map_save", {"system": "gscm", "reports": [
        {"id": "as470", "views": [{"name": "Configuration (gear)", "component": "...form.btn_config",
                                   "options": "OrgSales (off), Country (off)", "columns": ["orgsales"],
                                   "effect": "adds request parameter orgsales=Y"}]},
        {"id": "ms100", "views": []}]}, context)
    assert saved.ok, saved
    assert maps.unviewed(maps.load("gscm")) == [] and "to_configure" not in registry.execute(
        "portal_map", {"system": "gscm", "todo": True}, context).data, "an empty list means explored, none there"
    assert [r["id"] for r in maps.find("gscm", "orgsales")][:1] == ["as470"]
    assert "- Option Configuration (gear): OrgSales (off), Country (off) (adds orgsales)" in render(maps.load("gscm"))


# Mapping rounds through the API, with a scripted Gemini --------------------------------------------------------------
class Mapper:
    """Each mapping round maps one more report; a question answers at once. `stall` makes rounds add nothing, `hold`
    keeps a round running until it is cancelled, `signed_out` reads a portal that asks for a sign-in."""
    kind = "code-assist"
    model = "gemini-3.8-flash"

    def __init__(self, stall: bool = False, hold: bool = False, signed_out: bool = False):
        self.stall, self.hold, self.signed_out = stall, hold, signed_out
        self.prompts: list[str] = []
        self.maps: PortalMaps | None = None  # set by mapping_app: where a proof is kept

    def label(self) -> str:
        return "Mapping test runtime"

    async def readiness(self, home: Path, email: str) -> dict[str, Any]:
        return {"ready": True, "reason": None}

    async def run(self, request: Any, emit: Any, tools: Any, cancelled: Any) -> None:
        if request.kind != "explore":
            await emit("text_delta", {"text": "Answered."})
            return
        self.prompts.append(request.prompt)
        if self.signed_out:
            await tools.call("portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "/"}]})
            await emit("text_delta", {"text": "GSCM asks for a sign-in."})
            return
        if self.hold:
            while not cancelled():
                await asyncio.sleep(0.02)
            raise AgentFailure("cancelled", "cancelled")
        if not self.stall:
            ok, text = await tools.call("portal_map", {"system": "gscm", "todo": True})
            reply = json.loads(text) if ok else {}
            todo, to_route = reply.get("todo", []), reply.get("to_route", [])
            to_configure = reply.get("to_configure", [])
            if to_configure:
                await tools.call("portal_map_save", {"system": "gscm", "reports": [
                    {"id": r["id"], "views": [{"name": "Configuration", "options": "OrgSales (off)", "columns": ["orgsales"]}]}
                    for r in to_configure]})
            if to_route:
                await tools.call("portal_map_route", {"system": "gscm", "reports": [
                    {"id": r["id"], "use_for": [f"{r['name']} by market"]} for r in to_route]})
            elif to_configure:
                pass
            elif "This is round 1;" in request.prompt:
                await tools.call("portal_map_save", {"system": "gscm", "overview": "A Nexacro client.", "reports": REPORTS})
            elif todo:
                request = {"name": "search", "url": f"/gscm/{todo[0]['id']}.do", "body": "SSV:utf-8\x1eweek:string={{week}}",
                           "params": ["week"]}
                if self.maps is not None:  # what portal_prove_request keeps; it needs a browser, which this test has not
                    self.maps.prove("gscm", todo[0]["id"], request, {"at": "2026-11-04T08:00:00", "first": {"week": "2026W40"},
                                                                    "second": {"week": "2026W39"}})
                await tools.call("portal_map_save", {"system": "gscm", "reports": [
                    {"id": todo[0]["id"], "status": "mapped", "views": [], "requests": [request],
                     "use_for": [f"{todo[0]['name']} by market"]}]})
        await emit("text_delta", {"text": "Round done."})


def mapping_app(tmp_path: Path, runtime: Mapper) -> TestClient:
    settings = make_settings(tmp_path, WIZARD_PORTAL_GSCM_URL="https://gscm.corp.example.com/",
                             WIZARD_LOCAL_USER_EMAIL="owner@example.com")
    settings.install_mode = True
    app = create_app(settings, runtime=runtime)
    runtime.maps = app.state.manager.services.portal_maps
    return TestClient(app)


def wait_mapping(client: TestClient, done: Any, timeout: float = 20) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        view = client.get("/api/v1/portals/gscm/map").json()
        if done(view):
            return dict(view)
        time.sleep(0.05)
    raise AssertionError(f"mapping did not get there: {view}")


def test_mapping_runs_in_rounds_until_nothing_is_left_and_a_question_can_run_meanwhile(tmp_path: Path):
    runtime = Mapper()
    with mapping_app(tmp_path, runtime) as client:
        login(client, "local-owner")
        assert client.get("/api/v1/portals").json()["maps"]["gscm"]["source"] == "none"
        started = client.post("/api/v1/portals/gscm/map", headers=HEADERS)
        assert started.status_code == 200, started.text
        view = wait_mapping(client, lambda v: v["mapping"]["state"] != "running")
        assert view["mapping"]["state"] == "finished" and view["mapping"]["round"] == 4, view
        assert view["map"]["reports_mapped"] == 3 and view["map"]["reports_todo"] == 0 and view["map"]["source"] == "this_pc"
        assert "This is round 4;" in runtime.prompts[-1] and len(runtime.prompts) == 4
        runs = client.get(f"/api/v1/conversations/{view['mapping']['conversation_id']}").json()["runs"]
        assert [r["question"] for r in runs] == ["Map GSCM", "Map GSCM (round 2)", "Map GSCM (round 3)", "Map GSCM (round 4)"]
        assert all(r["status"] == "succeeded" for r in runs)
        assert client.get("/api/v1/portals").json()["mapping"]["state"] == "finished"


def test_a_finished_map_is_routed_by_the_next_mapping_before_anything_else(tmp_path: Path):
    runtime = Mapper()
    with mapping_app(tmp_path, runtime) as client:
        maps = client.app.state.manager.services.portal_maps
        maps.save("gscm", overview="A Nexacro client.", reports=MAPPED)
        # A report's own time stamp moves when its views are saved; everything else must stay as it was.
        before = {r["id"]: without_routing({k: v for k, v in r.items() if k != "updated"})
                  for r in maps.load("gscm")["reports"]}
        login(client, "local-owner")
        assert client.get("/api/v1/portals").json()["maps"]["gscm"]["reports_to_route"] == 2
        assert client.post("/api/v1/portals/gscm/map", headers=HEADERS).status_code == 200
        view = wait_mapping(client, lambda v: v["mapping"]["state"] != "running")
        assert view["mapping"]["state"] == "finished" and view["mapping"]["round"] == 1, view
        assert view["map"]["reports_to_route"] == 0 and "step 5" in runtime.prompts[0]
        assert view["map"]["reports_to_configure"] == 0, "the options of reports mapped before are explored too"
        assert {r["id"]: without_routing({k: v for k, v in r.items() if k not in ("views", "updated")})
                for r in maps.load("gscm")["reports"]} == before


def test_mapping_stops_when_rounds_add_nothing(tmp_path: Path):
    with mapping_app(tmp_path, Mapper(stall=True)) as client:
        login(client, "local-owner")
        assert client.post("/api/v1/portals/gscm/map", headers=HEADERS).status_code == 200
        view = wait_mapping(client, lambda v: v["mapping"]["state"] != "running")
        assert view["mapping"]["state"] == "failed" and view["mapping"]["round"] == 2
        assert "added nothing" in view["mapping"]["message"]


def test_mapping_stops_at_once_when_the_portal_asks_for_a_sign_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from wizard_connectors.portal_browser import PortalBrowser, PortalError

    def signed_out(self: PortalBrowser, portal: Any, steps: Any, params: Any) -> Any:
        raise PortalError("sign_in_required", "GSCM asks for a sign-in in Wizard's browser.")
    monkeypatch.setattr(PortalBrowser, "execute", signed_out)
    with mapping_app(tmp_path, Mapper(signed_out=True)) as client:
        login(client, "local-owner")
        assert client.post("/api/v1/portals/gscm/map", headers=HEADERS).status_code == 200
        view = wait_mapping(client, lambda v: v["mapping"]["state"] != "running")
        assert view["mapping"]["state"] == "failed" and view["mapping"]["round"] == 1
        assert "asks for a sign-in" in view["mapping"]["message"] and "Continue mapping" in view["mapping"]["message"]


def test_the_person_stops_a_mapping_and_asks_questions_while_it_runs(tmp_path: Path):
    with mapping_app(tmp_path, Mapper(hold=True)) as client:
        login(client, "local-owner")
        assert client.post("/api/v1/portals/gscm/map", headers=HEADERS).status_code == 200
        assert client.post("/api/v1/portals/gscm/map", headers=HEADERS).status_code == 429, "one mapping at a time"
        assert ask(client, "How are sales?")["answer"] == "Answered.", "a question runs beside the mapping"
        assert client.delete("/api/v1/portals/gscm/map", headers=HEADERS).status_code == 409, "stop it first"
        stopped = client.post("/api/v1/portals/gscm/map/stop", headers=HEADERS).json()
        assert stopped["mapping"]["state"] == "stopped"
        view = wait_mapping(client, lambda v: v["mapping"]["run_id"] and client.get(
            f"/api/v1/runs/{v['mapping']['run_id']}").json()["status"] == "cancelled")
        assert view["mapping"]["round"] == 1
        assert client.post("/api/v1/portals/gscm/map/publish", headers=HEADERS).status_code == 409, "no write token here"


def test_a_round_that_saved_to_the_map_publishes_it(tmp_path: Path):
    published: list[str] = []
    with mapping_app(tmp_path, Mapper()) as client:
        maps = client.app.state.manager.services.portal_maps
        maps.writer = lambda files, message: (published.append(message), Published("published", "ok", "abc"))[1]
        login(client, "local-owner")
        client.post("/api/v1/portals/gscm/map", headers=HEADERS)
        wait_mapping(client, lambda v: v["mapping"]["state"] != "running")
        assert len(published) == 4 and maps.status("gscm")["published"]["commit"] == "abc"
        status = client.get("/api/v1/portals").json()["maps"]["gscm"]
        assert status["can_publish"] is True and status["published"]["outcome"] == "published"
