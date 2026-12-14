"""Gemini's portal tools in a real Chromium, against a simulated portal on this machine: a GSCM-like Nexacro application
object with datasets and a bookmark list, an ASAP-like MicroStrategy session with menuInfo.do, Nexacro SSV transactions,
a sign-in page, a Big Data Portal whose information catalog and Superset sit on two hosts, and the controls and requests
Wizard must refuse. The real portals are first read on a work PC.

Needs a Chromium or Chrome (WIZARD_TEST_BROWSER, Playwright's browser cache, or an installed Chrome); BLOCKED otherwise."""
from __future__ import annotations

import functools
import glob
import json
import os
import shutil
import socket
import struct
import tempfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from tests.helpers import TEST_TMP, MemoryRecorder

from wizard_agent.secret_box import SecretBox
from wizard_connectors.entitlements import Identity, SystemRights
from wizard_connectors.portal_browser import PortalBrowser, PortalBrowsers, PortalError
from wizard_connectors.portals import settings_from
from wizard_connectors.tools import ToolContext, build_registry, build_services


def find_browser() -> str | None:
    candidates = [os.environ.get("WIZARD_TEST_BROWSER") or ""]
    for pattern in ("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome", "/opt/pw-browsers/chromium-*/chrome-linux*/chrome",
                    "~/AppData/Local/ms-playwright/chromium-*/chrome-win*/chrome.exe"):
        candidates += sorted(glob.glob(os.path.expanduser(pattern)), reverse=True)
    candidates += [shutil.which(name) or "" for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")]
    candidates += [r"C:\Program Files\Google\Chrome\Application\chrome.exe"]
    return next((c for c in candidates if c and Path(c).is_file()), None)


BROWSER = find_browser()
pytestmark = [pytest.mark.browser,
              pytest.mark.skipif(BROWSER is None, reason="BLOCKED: no Chromium or Chrome for the portal browser tests "
                                                         "(set WIZARD_TEST_BROWSER)")]
TOKEN = "TOKEN-" + "k" * 48  # the ASAP session token: it must never appear in what Gemini sees

GSCM_PAGE = """<!doctype html><html><head><title>GSCM</title><script>
const ds = (name, cols, rows) => ({name, getRowCount() { return rows.length; }, getColumn(r, c) { return rows[r][cols.indexOf(c)]; },
  getColCount() { return cols.length; }, getColID(i) { return cols[i]; }});
const ds_list = ds('ds_list', ['MARKET', 'WEEK', 'UNITS'], [['AE', '2026W40', 120], ['SA', '2026W40', 340], ['KW', '2026W40', null]]);
const ds_market = ds('ds_market', ['CODE', 'NAME'], [['AE', 'UAE'], ['SA', 'Saudi Arabia']]);
const grid = {id: 'grd_list', name: 'grd_list', binddataset: 'ds_list', _type_name: 'Grid'};
const cbo = {id: 'cbo_market', name: 'cbo_market', _type_name: 'Combo', value: 'AE', codecolumn: 'CODE', datacolumn: 'NAME',
             innerdataset: 'ds_market'};
const btn = {id: 'btn_search', name: 'btn_search', _type_name: 'Button', text: 'Search'};
// Nexacro forms also name each component as a property, and carry the report's own functions (fn_*).
const form = {components: [grid, cbo, btn], grd_list: grid, ds_list, ds_market, fn_search(week) { return 'searched ' + week; }};
for (const c of [grid, cbo, btn]) c.parent = form;
const APP = {mainframe: {VFrameSet: {WorkFrame0: {form}}},
  gds_bookmark: ds('gds_bookmark', ['userreportid', 'userreportname', 'publicscope', 'scope', 'gbm', 'menuscope', 'menuid', 'menuname',
                                    'menugroupid', 'menugroupname'],
                   [['RC_1', 'MENA_Actual_sales', 'PUBLIC', 'AS', 'MOBILE', 'MP', 'AS470', 'Actual Sales', 'AS313', 'SCM']]),
  gds_menu: ds('gds_menu', ['MENU_ID', 'MENU_NAME', 'PARENT_ID'], [['AS313', 'SCM', ''], ['AS470', 'Actual Sales', 'AS313']]),
  gds_topMenu: ds('gds_topMenu', ['MENU_ID', 'MENU_NM', 'UP_MENU_ID', 'MENU_LVL'],
                  [['AS', 'SCM', '', 1], ['AS313', 'Sales', 'AS', 2], ['AS470', 'Actual Sales', 'AS313', 3]]),
  gfn_openMenu(menuId) { return 'opened ' + menuId; }};
window.nexacro = {getApplication: () => APP};
</script></head><body>
<div id="mainframe.VFrameSet.WorkFrame0.form.grd_list" style="width:300px;height:60px">grid</div>
<div id="mainframe.VFrameSet.WorkFrame0.form.sta_title:text" style="width:100px;height:20px">Weekly</div>
<button id="mainframe.VFrameSet.TopFrame.Setting0.form.div_favorite.form.btn_save">Save</button>
<button id="go" onclick="if (confirm('Delete every bookmark?')) location.href = '/svc/deleteAll.do';">Go</button>
<table id="t"><tr><th>Market</th><th>Units</th></tr><tr><td>AE</td><td>1,234</td></tr><tr><td>SA</td><td>(56)</td></tr></table>
<script>
const x = new XMLHttpRequest(); x.open('POST', '/svc/selectWeekly.do'); x.setRequestHeader('Content-Type', 'text/plain');
x.send('SSV:utf-8\\x1eweek:string=2026W40\\x1f\\x1e');
</script></body></html>"""

ASAP_PAGE = """<!doctype html><html><head><title>ASAP</title><script>
const _COMMON_INFO = {"MSTR_MAIN_MENU_ID": "ROOT", "MSTR_CUSTOM_WEB_CONTEXT_PATH": "/mstr"};
const _SESSION = {"MSTRWEB_AUTH_TOKEN_ENC": "TOKEN"};
</script></head><body><nav><a href="#">Sales</a></nav></body></html>""".replace('"TOKEN"', f'"{TOKEN}"')

CATALOG_PAGE = """<!doctype html><html><head><title>Information catalog</title></head><body>
<table id="found"><tr><th>Table</th><th>Description</th><th>Access</th></tr>
<tr><td>sales_daily</td><td>Daily sell-out by market</td><td>No</td></tr></table>
<button id="ask" onclick="fetch('/api/v1/access-requests', {method: 'POST', body: '{}'})">Request access</button>
</body></html>"""

MENU = {"ROOT": [{"id": "S", "name": "01.Sales"}, {"id": "F", "name": "02.Finance"}],
        "S": {"id": "S", "name": "01.Sales", "children": [{"id": "G", "name": "Sell-out", "child": [{"id": "R1", "name": "Weekly Sell-out"}]}]},
        "F": {"id": "F", "name": "02.Finance", "children": [{"id": "R2", "name": "P&L"}]}}


# A Nexacro client that starts in stages, like GSCM after a reload: the application first, its mainframe later, the
# client's own functions last. Its open function needs its form as `this` (the work PC's fn_openMenu calls
# this.gfn_isNull) and opens the report in a new WorkFrame a moment later.
BOOT_PAGE = """<!doctype html><html><head><title>GSCM</title><script>
const APP = {};
window.nexacro = {getApplication: () => APP};
const TOP = {};
setTimeout(() => { APP.mainframe = {VFrameSet: {TopFrame: {form: TOP}}}; }, 300);
setTimeout(() => {
  TOP.gfn_isNull = v => v == null || v === '';
  TOP.fn_openMenu = function (id) {
    if (this.gfn_isNull(id)) throw new Error('no menu id');
    APP.mainframe.VFrameSet.WorkFrame1 = {form: {sta_title: {text: 'Daily ' + id}}};
    setTimeout(() => { const el = document.createElement('div'); el.id = 'mainframe.VFrameSet.WorkFrame1.form.sta_title:text';
      el.style.cssText = 'width:100px;height:20px'; el.textContent = 'Daily ' + id; document.body.appendChild(el); }, 300);
    return 'opening ' + id;
  };
}, 900);
</script></head><body><p>GSCM</p></body></html>"""


# A report whose Configuration button sits in the report toolbar (MdiFrame), not in the report form, and opens a pop-up
# that Nexacro keeps outside mainframe: six categories, a group inside Sales, and a list of choices with check marks
# (the work PC's DB4009: Configuration > Sales > Sales > ORG Sales).
CONFIG_PAGE = """<!doctype html><html><head><title>GSCM</title><script>
const ds = (name, cols, rows) => ({name, getRowCount() { return rows.length; }, getColumn(r, c) { return rows[r][cols.indexOf(c)]; },
  getColCount() { return cols.length; }, getColID(i) { return cols[i]; }});
const btn = (id, text) => ({id, name: id, _type_name: 'Button', text});
const toolbar = {components: [btn('btn_exceldown', 'Excel'), btn('btn_config', 'Configuration')]};
const report = {components: [btn('btn_search', 'Search')]};
const ds_dim = ds('ds_dim', ['CHK', 'DIM_CD', 'DIM_NM', 'GROUP_NM'],
  [['1', 'REGION', 'Region', 'Sales'], ['0', 'SUBSIDIARY', 'Subsidiary', 'Sales'], ['0', 'ORGSALES', 'ORG Sales', 'Sales']]);
const grid = {id: 'grd_dim', name: 'grd_dim', _type_name: 'Grid', binddataset: 'ds_dim'};
const popForm = {components: [...['Sales', 'Product', 'Time', 'Measure', 'Unit', 'Display'].map((t, i) => btn('btn_cat' + i, t)),
  btn('btn_group_sales', 'Sales'), grid, btn('btn_apply', 'Apply')], ds_dim};
grid.parent = popForm;
const popup = {name: 'popConfig', id: 'popConfig', form: popForm};
let open = [];
window.nexacro = {getApplication: () => APP, getPopupFrames: () => open};
const APP = {mainframe: {VFrameSet: {MdiFrame: {form: {div_frameButton: {form: toolbar}}}, WorkFrame0: {form: report}}}};
function openConfig() {
  open = [popup];
  for (const [id, text] of [['popConfig.form.btn_cat0', 'Sales'], ['popConfig.form.btn_group_sales', 'Sales'], ['popConfig.form.btn_apply', 'Apply']]) {
    const el = document.createElement('div'); el.id = id; el.style.cssText = 'width:80px;height:20px';
    const caption = document.createElement('span'); caption.id = id + ':text'; caption.textContent = text; el.appendChild(caption);
    document.body.appendChild(el);
  }
}
</script></head><body>
<div id="mainframe.VFrameSet.MdiFrame.form.div_frameButton.form.btn_config" style="width:120px;height:24px" onclick="openConfig()"><span id="mainframe.VFrameSet.MdiFrame.form.div_frameButton.form.btn_config:text">Configuration</span></div>
<div id="mainframe.VFrameSet.TopFrame.form.div_main.form.btn_setting" style="width:24px;height:24px"></div>
<div id="mainframe.VFrameSet.WorkFrame0.form.btn_search" style="width:80px;height:24px"><span id="mainframe.VFrameSet.WorkFrame0.form.btn_search:text">Search</span></div>
</body></html>"""


# A report whose own code sends its requests: a search through transaction(), a detail through the application's
# wrapper, and a callback whose name says tran (it sends nothing). Read from the code, every request is listed, the
# detail one too, which the screen never sent.
CODE_PAGE = """<!doctype html><html><head><title>GSCM</title><script>
const ds = (name, cols, rows) => ({name, getRowCount() { return rows.length; }, getColumn(r, c) { return rows[r][cols.indexOf(c)]; },
  getColCount() { return cols.length; }, getColID(i) { return cols[i]; }});
const ds_cond = ds('ds_cond', ['SUBSIDIARY', 'FROM_DT', 'TO_DT', 'ORGLEVEL'], [['AE,SA', '20261101', '20261102', 'ORGSALES']]);
const form = {
  ds_cond,
  fn_search() { this.transaction("search", "svc::gscm30/sellout/dailysellout/list.do", "ds_cond=ds_cond", "ds_list=ds_list",
                                 "menuId=DB4009 orgLevel=" + this.ds_cond.getColumn(0, "ORGLEVEL"), "fn_tranCallback"); },
  fn_detail(code) { this.gfn_transaction('detail', '/gscm30/sellout/dailysellout/detail.do', 'ds_in=ds_cond', 'ds_detail=ds_detail', 'code=' + code, 'fn_tranCallback'); },
  fn_tranCallback(svcId, errorCode, errorMsg) { if (errorCode < 0) alert(errorMsg); },
};
const APP = {mainframe: {VFrameSet: {WorkFrame0: {form}}},
  gfn_transaction(svcId, url, inDs, outDs, args, callback) { return nexacro.getApplication().svcUrl + url; }, svcUrl: '/'};
window.nexacro = {getApplication: () => APP};
</script></head><body><div id="mainframe.VFrameSet.WorkFrame0.form.grd_list" style="width:300px;height:40px">grid</div></body></html>"""


class Portal(SimpleHTTPRequestHandler):
    hits: list[str] = []

    def log_message(self, *args: Any) -> None:
        pass

    def reply(self, body: str | bytes, kind: str = "text/html", status: int = 200) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self.hits.append(f"GET {self.path}")
        pages = {"/": GSCM_PAGE, "/asap": ASAP_PAGE, "/nexacro-boot": BOOT_PAGE, "/nexacro-config": CONFIG_PAGE,
                 "/nexacro-code": CODE_PAGE, "/login": "<title>Sign in</title><input type=password>",
                 "/sso": "<title>Company</title><p>Single Sign On</p><input type=email>",
                 "/help": "<title>Help</title><p>Trouble with single sign-on? Call the desk.</p><input type=text>",
                 "/report": "<title>Report</title><table><tr><th>A</th></tr><tr><td>1</td></tr></table>",
                 "/superset": "<title>Superset</title><div id=app data-bootstrap='{}'>SQL Lab</div>",
                 "/catalog": CATALOG_PAGE}
        self.reply(pages.get(self.path.split("?")[0], "<title>Not found</title>"), status=200 if self.path.split("?")[0] in pages else 404)

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
        self.hits.append(f"POST {self.path} {body[:80]}")
        if self.path.startswith("/mstr/menuInfo.do"):
            if f"authToken={TOKEN}" not in body:
                self.reply('{"errorCode": 401, "data": null}', "application/json")
                return
            folder = self.path.split("folderId=")[1]
            self.reply(json.dumps({"errorCode": 0, "data": json.dumps(MENU[folder])}), "application/json")
        elif self.path.startswith("/svc/selectWeekly.do") and "week:string=BAD" in body:
            self.reply("SSV:utf-8\x1eErrorCode:int=-1\x1fErrorMsg:string=Too much granularity\x1e\x1e", "text/plain")
        elif self.path.startswith("/svc/selectWeekly.do"):
            week = body.split("week:string=")[1].split("\x1f")[0]
            self.reply(f"SSV:utf-8\x1eErrorCode:int=0\x1fErrorMsg:string=OK\x1eDataset:ds_out\x1e_RowType_\x1fMARKET:STRING(8)"
                       f"\x1fWEEK:STRING(8)\x1fQTY:INT(4)\x1eN\x1fAE\x1f{week}\x1f10\x1eN\x1fSA\x1f{week}\x1f\x03\x1e\x1e", "text/plain")
        else:
            self.reply("ok", "text/plain")


@pytest.fixture(scope="module")
def portal_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Portal, directory=str(Path(__file__).parent)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()


@pytest.fixture(scope="module")
def setup(portal_url: str) -> Iterator[tuple[Any, Any]]:
    TEST_TMP.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="portal-", dir=TEST_TMP))
    settings = settings_from({"WIZARD_PORTAL_GSCM_URL": portal_url, "WIZARD_PORTAL_ASAP_URL": portal_url + "asap",
                              "WIZARD_PORTAL_BDP_URL": portal_url + "superset",
                              "WIZARD_PORTAL_BDP_CATALOG_URL": catalog_address(portal_url),
                              "WIZARD_BROWSER_EXECUTABLE": BROWSER})
    assert settings is not None
    services = build_services()
    services.portals = PortalBrowsers(settings, lambda user_id: root / user_id)
    registry = build_registry(services)
    yield services, registry
    services.portals.shutdown()
    shutil.rmtree(root, ignore_errors=True)


def catalog_address(portal_url: str) -> str:
    """The Big Data Portal's information catalog, on another host than its Superset (localhost, not 127.0.0.1)."""
    return portal_url.replace("127.0.0.1", "localhost") + "catalog"


def refused(outcome: Any) -> str | None:
    """The refusal of a call: its error, or, when steps before it read something, the step it stopped at."""
    return outcome.error_code if not outcome.ok else (outcome.data.get("stopped") or {}).get("code")


def call(setup: tuple[Any, Any], name: str, args: dict[str, Any], recorder: MemoryRecorder | None = None,
         systems: tuple[str, ...] = ("gscm", "asap")) -> Any:
    services, registry = setup
    identity = Identity(id="owner", email="owner@example.com", name="Owner", role="Owner",
                        entitlements={system: SystemRights(reports=["*"], markets=["*"]) for system in systems})
    context = ToolContext(identity=identity, run_id="run_t", recorder=recorder or MemoryRecorder(), services=services)
    return registry.execute(name, args, context)


def test_a_nexacro_dataset_becomes_live_evidence_with_the_script_as_its_query(setup):
    recorder = MemoryRecorder()
    script = ("await W.waitFor(() => W.nexacro.activeForms().length);"
              "const sets = W.nexacro.datasets(W.nexacro.activeForms()[0]);"
              "return W.nexacro.readGrid(sets[0].path);")
    outcome = call(setup, "portal_run", {"system": "gscm", "title": "Weekly units by market", "steps": [
        {"action": "goto", "url": "/"}, {"action": "evaluate", "script": script}]}, recorder)
    assert outcome.ok, outcome.error_message
    table = outcome.data["outputs"][-1]
    assert table["columns"] == ["MARKET", "WEEK", "UNITS"] and table["rows"][1] == ["SA", "2026W40", 340]
    assert table["evidence_id"] == "E1" and table["cite_as"] == "[E1]" and outcome.data["data_mode"] == "LIVE"
    evidence = recorder.evidence[0]
    assert evidence["data_mode"] == "LIVE" and evidence["connector_status"] == "BROWSER_SESSION"
    assert evidence["system"] == "gscm" and evidence["report_name"] == "Weekly units by market"
    assert evidence["request"]["steps"][1]["script"] == script, "the script is the evidence's query"
    assert "not verified" in evidence["access_note"]
    assert evidence["columns"][2] == {"key": "UNITS", "label": "UNITS", "type": "number"}


def test_a_form_given_as_itself_and_its_own_datasets_by_name(setup):
    # Owner's question run, 4 Nov 2026: W.nexacro.datasets(<the form object>) failed "no component at [object Form]",
    # and a form's own Dataset (a search's input, nothing on screen bound to it) could not be read by name.
    script = ("await W.waitFor(() => W.nexacro.activeForms().length);"
              "const form = W.nexacro.resolve(W.nexacro.activeForms()[0]);"
              "const sets = W.nexacro.datasets(form);"
              "let missing = null; try { W.nexacro.read('ds_nowhere'); } catch (e) { missing = String(e.message); }"
              "let none = null; try { W.nexacro.read(undefined); } catch (e) { none = String(e.message); }"
              "return JSON.stringify({sets: sets.map(s => [s.dataset, s.bound === false]),"
              "  market: W.nexacro.read('ds_market').rows, missing, none, columns: W.nexacro.columns(undefined).length});")
    outcome = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/"}, {"action": "evaluate", "script": script}]})
    assert outcome.ok, outcome.error_message
    value = json.loads(outcome.data["outputs"][-1]["value"])
    assert value["sets"] == [["ds_list", False], ["ds_market", True]], "bound first, then the form's own"
    assert value["market"] == [["AE", "UAE"], ["SA", "Saudi Arabia"]], "a form's own Dataset is read by its name"
    assert "no Dataset named ds_nowhere" in value["missing"] and "not a Dataset (undefined)" in value["none"]
    assert value["columns"] == 0


def test_bookmarks_tables_and_the_page_outline(setup):
    outcome = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/"}, {"action": "evaluate", "script": "return W.nexacro.bookmarks();"},
        {"action": "read_table", "selector": "#t"}, {"action": "look"}]})
    assert outcome.ok, outcome.error_message
    bookmarks, table, look = outcome.data["outputs"][1:]
    assert bookmarks["rows"][0][:2] == ["RC_1", "MENA_Actual_sales"]
    assert table["rows"] == [["AE", 1234], ["SA", -56]]
    main = look["value"]["frames"][0]
    assert main["technology"]["nexacro"] is True
    assert main["technology"]["nexacro_report_forms"] == ["mainframe.VFrameSet.WorkFrame0.form"]
    assert any(c["label"] == "Go" for c in main["controls"])


def test_a_captured_nexacro_transaction_is_replayed_with_new_parameters(setup):
    outcome = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/", "reload": True},  # the page's own load sends the request this test captures
        {"action": "evaluate", "script": "await W.waitFor(() => W.requests('selectWeekly').length);"
                                          "const reply = await W.replay('selectWeekly', {replace: [['2026W40', '2026W41']]});"
                                          "return W.parse(reply.text).datasets.ds_out;"}]})
    assert outcome.ok, outcome.error_message
    assert outcome.data["outputs"][-1]["rows"] == [["AE", "2026W41", 10], ["SA", "2026W41", None]]
    seen = [r for r in outcome.data["requests"] if "selectWeekly" in r["url"]]
    assert seen and seen[0]["method"] == "POST" and "week:string=2026W40" in seen[0]["body"]


def test_the_asap_menu_is_walked_without_the_token_leaving_the_page(setup):
    outcome = call(setup, "portal_run", {"system": "asap", "steps": [
        {"action": "goto", "url": "/asap"},
        {"action": "evaluate", "script": "return {session: W.mstr.session(), reports: await W.mstr.reports()};"}]})
    assert outcome.ok, outcome.error_message
    value = outcome.data["outputs"][-1]["value"]
    assert value["session"]["signed_in"] is True and value["session"]["web_base"].endswith("/mstr")
    assert {"path": ["Sales", "Sell-out", "Weekly Sell-out"], "id": "R1"} in value["reports"]
    assert {"path": ["Finance", "P&L"], "id": "R2"} in value["reports"]
    assert TOKEN not in json.dumps(outcome.data), "the session token never reaches Gemini"
    leak = call(setup, "portal_run", {"system": "asap", "steps": [
        {"action": "evaluate", "script": "return {t: _SESSION.MSTRWEB_AUTH_TOKEN_ENC, s: _SESSION};"}]})
    assert leak.ok and TOKEN not in json.dumps(leak.data)
    recorder = MemoryRecorder()
    table = call(setup, "portal_run", {"system": "asap", "steps": [{"action": "evaluate", "script":
        "return [{market: 'AE', auth_token: _SESSION.MSTRWEB_AUTH_TOKEN_ENC, note: 'x' + _SESSION.MSTRWEB_AUTH_TOKEN_ENC}];"}]},
        recorder)
    assert table.ok and TOKEN not in json.dumps(table.data) and TOKEN not in json.dumps(recorder.evidence)
    assert table.data["outputs"][0]["rows"][0][:2] == ["AE", "<redacted>"]
    error = call(setup, "portal_run", {"system": "asap", "steps": [{"action": "evaluate", "script":
        "throw new Error('bad ' + _SESSION.MSTRWEB_AUTH_TOKEN_ENC);"}]})
    assert not error.ok and TOKEN not in (error.error_message or "")


def test_the_nexacro_helpers_find_the_menu_the_shortcuts_and_a_reports_filters(setup):
    outcome = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/"},
        {"action": "evaluate", "script": "return {sets: W.nexacro.appDatasets(), fns: W.nexacro.functions(), inputs: W.nexacro.inputs()};"}]})
    assert outcome.ok, outcome.error_message
    value = outcome.data["outputs"][-1]["value"]
    assert value["sets"][1] == {"name": "gds_menu", "rows": 2, "columns": ["MENU_ID", "MENU_NAME", "PARENT_ID"]}
    assert [s["name"] for s in value["sets"]] == ["gds_topMenu", "gds_menu", "gds_bookmark"]
    functions = {f["name"]: f for f in value["fns"]}
    assert functions["gfn_openMenu"]["where"] == "application" and "menuId" in functions["gfn_openMenu"]["source"]
    assert functions["fn_search"]["where"] == "mainframe.VFrameSet.WorkFrame0.form"
    inputs = {i["name"]: i for i in value["inputs"]}
    assert inputs["cbo_market"] == {"path": "mainframe.VFrameSet.WorkFrame0.form.cbo_market", "type": "Combo", "name": "cbo_market",
                                    "value": "AE", "options_dataset": "ds_market", "options_count": 2,
                                    "options": ["AE = UAE", "SA = Saudi Arabia"]}
    assert inputs["btn_search"]["text"] == "Search"
    assert inputs["grd_list"]["dataset"] == "ds_list" and inputs["grd_list"]["rows"] == 3


def test_the_menu_is_one_citable_table_and_every_other_read_is_evidence_too(setup):
    """A 29 Oct 2026 run on the work PC: "list the reports in GSCM" took 28 steps: the catalog first, a bookmarks script that treated a
    table as an array, and many steps reshaping menu summaries into tables to get an evidence id."""
    recorder = MemoryRecorder()
    outcome = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/"},
        {"action": "evaluate", "script": "return W.nexacro.menu();"},
        {"action": "evaluate", "script": "return W.objects(W.nexacro.bookmarks()).map(b => b.userreportname);"},
        {"action": "evaluate", "script": "const m = W.nexacro.menu(); return {count: m.rows.length, top: W.objects(m).filter(r => r.MENU_LVL === 1).map(r => r.MENU_NM)};"},
        {"action": "evaluate", "script": "return {done: true};"}]}, recorder)
    assert outcome.ok, outcome.error_message
    menu, names, summary, status = outcome.data["outputs"][1:]
    assert menu["columns"] == ["MENU_ID", "MENU_NM", "UP_MENU_ID", "MENU_LVL"] and menu["total_rows"] == 3, "gds_topMenu first"
    assert menu["rows"][2] == ["AS470", "Actual Sales", "AS313", 3] and menu["evidence_id"] == "E1"
    assert names["value"] == ["MENA_Actual_sales"] and names["evidence_id"] == "E2", "a list of names is evidence as it is"
    assert summary["value"] == {"count": 3, "top": ["SCM"]} and summary["cite_as"] == "[E3]"
    assert recorder.evidence[2]["columns"][0]["key"] == "field" and recorder.evidence[2]["rows"] == [["count", 3], ["top.0", "SCM"]]
    assert "evidence_id" not in status, "a one-value status is not a read"
    assert outcome.data["evidence_ids"] == ["E1", "E2", "E3"]


def test_a_request_step_reads_a_transaction_straight_from_the_browser_without_opening_the_portal(setup, portal_url):
    away = call(setup, "portal_run", {"system": "bdp", "steps": [{"action": "goto", "url": catalog_address(portal_url)}]},
                systems=("bdp",))
    assert away.ok, away.error_message
    Portal.hits.clear()
    recorder = MemoryRecorder()
    body = "SSV:utf-8\x1eweek:string={{week}}\x1f\x1e"
    outcome = call(setup, "portal_run", {"system": "gscm", "title": "Weekly units", "params": [{"name": "week", "value": "2026W44"}],
                                         "steps": [{"action": "request", "url": "/svc/selectWeekly.do", "body": body,
                                                    "headers": {"Content-Type": "text/plain"}}]}, recorder)
    assert outcome.ok, outcome.error_message
    table = outcome.data["outputs"][0]
    assert table["columns"] == ["MARKET", "WEEK", "QTY"] and table["rows"] == [["AE", "2026W44", 10], ["SA", "2026W44", None]]
    assert table["evidence_id"] == "E1" and recorder.evidence[0]["data_mode"] == "LIVE"
    assert recorder.evidence[0]["request"]["steps"][0]["body"] == body.replace("{{week}}", "2026W44"), "the request is the query"
    assert "GET /" not in Portal.hits, "GSCM's start page (its whole client) was never opened"
    assert Portal.hits[0] == "GET /robots.txt" and Portal.hits[1].startswith("POST /svc/selectWeekly.do")
    Portal.hits.clear()
    scripted = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "request", "url": "/svc/selectWeekly.do", "body": body.replace("{{week}}", "2026W45"),
         "script": "return {status: R.status, code: R.data.parameters.ErrorCode, weeks: R.data.datasets.ds_out.rows.map(r => r[1])};"}]})
    assert scripted.ok and scripted.data["outputs"][0]["value"] == {"status": 200, "code": "0", "weeks": ["2026W45", "2026W45"]}
    assert [h.split(" ")[0] for h in Portal.hits] == ["POST"], "on the portal's origin already: no page opens"


def test_a_request_step_follows_the_same_read_only_rules(setup):
    Portal.hits.clear()
    for step, code in (({"url": "/svc/saveBookmark.do", "body": "x"}, "request_refused"),
                       ({"url": "/api/thing", "method": "PUT", "body": "{}"}, "request_refused"),
                       ({"url": "https://example.com/collect"}, "host_not_allowed")):
        outcome = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "request", **step}]})
        assert refused(outcome) == code, step
    assert not any("saveBookmark" in hit or "/api/thing" in hit for hit in Portal.hits)


def test_writes_other_hosts_and_forbidden_clicks_are_refused(setup):
    Portal.hits.clear()
    save = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "/"},
                                                                   {"action": "click", "text": "Save"}]})
    assert refused(save) == "click_refused"
    for script in ("return (await fetch('/svc/saveBookmark.do', {method: 'POST', body: 'x'})).status;",
                   "return (await fetch('https://example.com/collect?d=1')).status;",
                   "return (await fetch('/api/thing', {method: 'PUT', body: '{}'})).status;"):
        outcome = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "evaluate", "script": script}]})
        assert refused(outcome) == "request_refused", script
    confirm = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "click", "selector": "#go"},
                                                                      {"action": "wait", "timeout_ms": 800}]})
    assert confirm.ok and confirm.data["dialogs"] == ["confirm: Delete every bookmark?"]
    assert not any("saveBookmark" in hit or "deleteAll" in hit or "/api/thing" in hit for hit in Portal.hits)
    away = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "https://example.com/"}]})
    assert refused(away) == "host_not_allowed"


def test_a_sign_in_page_stops_the_read_and_says_how_to_sign_in(setup):
    outcome = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "/login"}]})
    assert not outcome.ok and outcome.error_code == "sign_in_required"
    assert "Settings → Portals" in (outcome.error_message or "") and outcome.failure.kind == "authentication"
    picker = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "/sso"}]})
    assert not picker.ok and picker.error_code == "sign_in_required", "sign-in text without a password field"
    help_page = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "/help"}]})
    assert help_page.ok, "one sign-in phrase on a portal page is not a sign-in page"


def test_a_step_that_fails_keeps_what_the_steps_before_it_read(setup):
    outcome = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/report"}, {"action": "read_table"},
        {"action": "click", "selector": "#missing", "timeout_ms": 600}]})
    assert outcome.ok and outcome.data["evidence_ids"] == ["E1"]
    assert outcome.data["stopped"]["code"] == "step_failed" and "Step 3" in outcome.data["stopped"]["message"]


def test_a_script_that_worked_is_kept_and_rerun_with_parameters(setup):
    saved = call(setup, "portal_save_script", {"system": "gscm", "name": "weekly-units", "description": "Weekly units by market for one week.",
                                               "params": [{"name": "week", "value": "2026W40"}], "steps": [
        {"action": "goto", "url": "/"},
        {"action": "evaluate", "script": "await W.waitFor(() => W.requests('selectWeekly').length);"
                                          "return W.parse((await W.replay('selectWeekly', {replace: [['2026W40', P.week]]})).text).datasets.ds_out;"}]})
    assert saved.ok, saved.error_message
    guide = call(setup, "portal_guide", {"system": "gscm"})
    assert guide.ok and [s["name"] for s in guide.data["saved_scripts"]] == ["weekly-units"]
    assert "Nexacro" in guide.data["guide"] and "W.replay" in guide.data["guide"] and guide.data["start_page"] == "/"
    rerun = call(setup, "portal_run", {"system": "gscm", "script": "weekly-units", "params": [{"name": "week", "value": "2026W45"}]})
    assert rerun.ok, rerun.error_message
    assert rerun.data["outputs"][-1]["rows"][0] == ["AE", "2026W45", 10]
    missing = call(setup, "portal_run", {"system": "gscm", "script": "weekly-units"})
    assert not missing.ok and missing.error_code == "script_params_missing"
    assert "Missing: week (e.g. 2026W40)." in (missing.error_message or "")
    assert 'portal_run(system="gscm", script="weekly-units", params=[{"name": "week", "value": "2026W40"}])' in (
        missing.error_message or ""), "the call to send again, with the value it was saved with"


def test_a_portal_the_person_lacks_is_not_available(setup):
    outcome = call(setup, "portal_run", {"system": "bdp", "steps": [{"action": "look"}]})
    assert not outcome.ok and outcome.error_code == "portal_not_available"


def test_the_big_data_portal_reads_its_information_catalog_and_superset_but_never_requests_access(setup, portal_url):
    catalog = catalog_address(portal_url)
    guide = call(setup, "portal_guide", {"system": "bdp"}, systems=("bdp",))
    assert guide.ok, guide.error_message
    assert guide.data["applications"] == [
        {"part": "superset", "name": "Superset", "address": portal_url + "superset"},
        {"part": "catalog", "name": "information catalog", "address": catalog}]
    assert "information catalog" in guide.data["guide"] and "W.superset.sql" in guide.data["guide"]
    assert "access_request_form" not in guide.data, "Wizard requests no access: the person does (owner, 13 Nov 2026)"
    found = call(setup, "portal_run", {"system": "bdp", "title": "Tables about sell-out", "steps": [
        {"action": "goto", "url": catalog}, {"action": "read_table", "selector": "#found"},
        {"action": "goto", "url": "/report"}]}, systems=("bdp",))
    assert found.ok, found.error_message
    assert found.data["outputs"][1]["rows"] == [["sales_daily", "Daily sell-out by market", "No"]]
    assert found.data["page"]["url"].startswith("http://localhost:"), "a path stays on the catalog's host"
    Portal.hits.clear()
    ask = call(setup, "portal_run", {"system": "bdp", "steps": [{"action": "goto", "url": catalog},
                                                                {"action": "click", "selector": "#ask"}]}, systems=("bdp",))
    assert refused(ask) == "click_refused"
    script = "return (await fetch('/api/v1/access-requests', {method: 'POST', body: '{}'})).status;"
    sent = call(setup, "portal_run", {"system": "bdp", "steps": [{"action": "evaluate", "script": script}]}, systems=("bdp",))
    assert refused(sent) == "request_refused"
    assert not any("access-requests" in hit for hit in Portal.hits)
    checked = setup[0].portals.for_user("owner").check()["portals"]
    assert [(c["id"], c["name"], c["signed_in"]) for c in checked if c["id"].startswith("bdp")] == [
        ("bdp-superset", "Big Data Portal: Superset", True), ("bdp-catalog", "Big Data Portal: information catalog", True)]


class SessionPortal(BaseHTTPRequestHandler):
    """A portal whose sign-in is a session-only cookie, as most portal and sign-in sessions are, beside a lasting one."""

    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        if self.path == "/signed-in":  # where the person's sign-in ends
            self.send_response(302)
            self.send_header("set-cookie", "sid=session-1; Path=/; HttpOnly")
            self.send_header("set-cookie", "lang=en; Path=/; Max-Age=86400")
            self.send_header("location", "/")
        elif self.path == "/" and "sid=session-1" not in (self.headers.get("cookie") or ""):
            self.send_response(302)
            self.send_header("location", "/login")
        else:
            body = (b"<title>GSCM</title><p>Welcome</p>" if self.path == "/"
                    else b"<title>Sign in</title><input type=password>")
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_header("content-length", "0")
        self.end_headers()


class Headless:
    """Playwright with the sign-in window headless too, so the test runs where there is no display."""

    def __init__(self) -> None:
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        self.chromium = self

    def launch_persistent_context(self, profile: str, **options: Any) -> Any:
        return self.playwright.chromium.launch_persistent_context(profile, **{**options, "headless": True})

    def stop(self) -> None:
        self.playwright.stop()


def test_the_sign_in_outlives_its_window_and_a_restart():
    """Chrome drops session-only cookies when it closes: Check sign-in said "asks for a sign-in" right after the person
    signed in (owner, 28 October 2026). Wizard keeps them, protected, and puts them back when the browser starts."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), SessionPortal)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    root = Path(tempfile.mkdtemp(prefix="portal-session-", dir=TEST_TMP)) / "portal-browser"
    settings = settings_from({"WIZARD_PORTAL_GSCM_URL": url, "WIZARD_BROWSER_EXECUTABLE": BROWSER})
    assert settings is not None
    box = SecretBox(force_plain=True)
    browser = PortalBrowser(settings, root, Headless, box)
    try:
        browser.begin_sign_in()
        browser.run(lambda: browser._context.pages[0].goto(url + "signed-in"))  # the person signs in
        browser.run(lambda: [page.close() for page in list(browser._context.pages)])  # and closes the window
        deadline = time.monotonic() + 15
        while browser.status()["signing_in"] and time.monotonic() < deadline:
            time.sleep(0.2)
        assert [(c["signed_in"], c["title"]) for c in browser.check()["portals"]] == [(True, "GSCM")]
    finally:
        browser.shutdown()
    kept = json.loads(box.read(root / "session.bin") or "[]")
    assert [c["name"] for c in kept] == ["sid"], "only the session-only cookie: Chrome keeps the lasting one itself"
    again = PortalBrowser(settings, root, Headless, box)  # Wizard restarted
    try:
        assert [(c["signed_in"], c["title"]) for c in again.check()["portals"]] == [(True, "GSCM")]
    finally:
        again.shutdown()
        server.shutdown()
        shutil.rmtree(root.parent, ignore_errors=True)


def test_a_check_is_code_in_a_tab_of_its_own_and_only_a_read_that_needed_a_portal_asks(portal_url):
    """Owner, 14 Dec 2026: no general sign-in request. A check (Settings → Portals) opens a tab of its own and says how
    each portal stands, and a portal it finds signed out asks nothing. Only a read that met a sign-in Wizard could not
    renew marks the portal as needing the person; the window they open is for that portal alone, and closing it checks
    that portal again."""
    from wizard_connectors.portal_browser import SIGN_IN_AGAIN
    root = Path(tempfile.mkdtemp(prefix="portal-check-", dir=TEST_TMP)) / "portal-browser"
    # GSCM and ASAP are signed in; the Big Data Portal's Superset shows its sign-in page.
    settings = settings_from({"WIZARD_PORTAL_GSCM_URL": portal_url, "WIZARD_PORTAL_ASAP_URL": portal_url + "asap",
                              "WIZARD_PORTAL_BDP_URL": portal_url + "login", "WIZARD_BROWSER_EXECUTABLE": BROWSER})
    assert settings is not None
    browser = PortalBrowser(settings, root, Headless, SecretBox(force_plain=True), environ={})
    states = lambda state: {p["id"]: p["state"] for p in state["portals"]}  # noqa: E731
    try:
        first = browser.sign_in_state()
        assert states(first) == {"asap": "unknown", "gscm": "unknown", "bdp-superset": "unknown"}
        assert first["checking"] is False and first["needed"] == [] and first["why"] == SIGN_IN_AGAIN
        gscm = settings.portal("gscm")
        assert gscm is not None
        browser.execute(gscm, [{"action": "goto", "url": "/report"}], {})  # Gemini's own read
        assert states(browser.sign_in_state(["gscm"])) == {"gscm": "signed_in"}, "a read that ended on the portal"
        before = list(Portal.hits)
        browser.check()
        state = browser.sign_in_state()
        assert states(state) == {"asap": "signed_in", "gscm": "signed_in", "bdp-superset": "signed_out"}
        assert state["needed"] == [], "signed out, and no read needed it: the person is asked nothing"
        assert state["checked_at"] and not state["checking"] and not state["signing_in"]
        opened = Portal.hits[len(before):]
        assert "GET /asap" in opened and "GET /login" in opened
        assert browser.run(lambda: browser._page.url).endswith("/report"), "the page Gemini works on is left as it was"
        assert browser.run(lambda: len(browser._context.pages)) == 1, "the check's tab is closed again"
        # A read that meets a sign-in page Wizard cannot get past marks the portal as needing the person.
        with pytest.raises(PortalError) as refused:
            browser.execute(gscm, [{"action": "goto", "url": "/login"}], {})
        assert refused.value.code == "sign_in_required" and "yellow bar at the top" in refused.value.message
        assert "the portal asked again during the read" in refused.value.message
        state = browser.sign_in_state()
        assert state["needed"] == ["gscm"] and states(state)["gscm"] == "signed_out"
        assert [p["needs_sign_in"] for p in state["portals"] if p["portal"] != "gscm"] == [False, False]
        # The person signs in: the window is for GSCM alone, and closing it checks GSCM again.
        browser.begin_sign_in(["gscm"])
        assert browser.run(lambda: [p.url for p in browser._context.pages]) == [portal_url]
        assert browser.sign_in_state()["signing_in"] is True
        before = list(Portal.hits)
        browser.finish_sign_in()
        deadline = time.monotonic() + 60
        while (browser.sign_in_state()["checking"] or browser.sign_in_state()["needed"]) and time.monotonic() < deadline:
            time.sleep(0.2)
        state = browser.sign_in_state()
        assert states(state)["gscm"] == "signed_in" and state["needed"] == []
        assert "GET /asap" not in Portal.hits[len(before):], "only the portal the window was for is checked again"
        assert any("needed it" in h["what"] for h in browser.status()["history"]), "Settings shows why it asked"
    finally:
        browser.shutdown()
        shutil.rmtree(root.parent, ignore_errors=True)


class SsoPortal(BaseHTTPRequestHandler):
    """A portal behind single sign-on. Its own session (cookie sid) ends; the identity provider's (cookie idp) lasts
    longer. Without a portal session the portal sends the browser to the provider, which sends it back after a moment
    when it still knows the person, and shows its form when it does not."""
    sessions: set[str] = set()   # portal sessions the server still honours
    known: set[str] = set()      # identity-provider sessions it still honours
    posts: list[str] = []        # what was typed into the form, to count attempts
    hits: list[str] = []
    WORD = "Open-" + "s" * 9
    WAIT = ("<title>Company</title><p>Single Sign On</p><p>Session expired, signing you in again.</p>"
            "<script>setTimeout(() => location.href = '/acs', 2500)</script>")
    FORM = ("<title>Company sign in</title><p>Single Sign On</p><form method=post action=/idp/login>"
            "<input type=text name=user><input type=password name=word><button>Sign in</button></form>")

    def log_message(self, *args: Any) -> None:
        pass

    def cookie(self, name: str) -> str:
        found = [c.split("=", 1)[1] for c in (self.headers.get("cookie") or "").split("; ") if c.startswith(name + "=")]
        return found[0] if found else ""

    def send(self, body: str, status: int = 200, headers: list[tuple[str, str]] | None = None) -> None:
        data = body.encode()
        self.send_response(status)
        for key, value in headers or []:
            self.send_header(key, value)
        self.send_header("content-type", "text/html")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self.hits.append(self.path)
        if self.path == "/idp/authorize":
            self.send(self.WAIT if self.cookie("idp") in self.known else self.FORM)
        elif self.path == "/acs":  # back from the provider: a new portal session
            if self.cookie("idp") not in self.known:
                self.send("", 302, [("location", "/idp/authorize")])
                return
            sid = f"s{len(self.sessions) + len(self.hits)}"
            self.sessions.add(sid)
            self.send("", 302, [("set-cookie", f"sid={sid}; Path=/; HttpOnly"), ("location", "/")])
        elif self.cookie("sid") not in self.sessions:
            self.send("", 302, [("location", "/idp/authorize")])
        elif self.path == "/report":
            self.send("<title>Report</title><table><tr><th>MKT</th><th>QTY</th></tr><tr><td>AE</td><td>5</td></tr></table>")
        else:
            self.send("<title>GSCM</title><p>Welcome</p>")

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
        self.posts.append(body)
        if f"word={self.WORD}" in body and "user=owner.name" in body:
            self.known.add("k1")
            self.send("", 302, [("set-cookie", "idp=k1; Path=/; HttpOnly"), ("location", "/acs")])
        else:
            self.send(self.FORM + "<p>Wrong user name or password.</p>")


@pytest.fixture
def sso() -> Iterator[tuple[str, Any, Path]]:
    for kept in (SsoPortal.sessions, SsoPortal.known, SsoPortal.posts, SsoPortal.hits):
        kept.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), SsoPortal)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    root = Path(tempfile.mkdtemp(prefix="portal-sso-", dir=TEST_TMP)) / "portal-browser"
    settings = settings_from({"WIZARD_PORTAL_GSCM_URL": url, "WIZARD_BROWSER_EXECUTABLE": BROWSER})
    assert settings is not None
    yield url, settings, root
    server.shutdown()
    shutil.rmtree(root.parent, ignore_errors=True)


READ = [{"action": "goto", "url": "/report"}, {"action": "read_table", "selector": "table"}]


def test_an_expired_session_is_renewed_by_single_sign_on_and_the_read_runs_again(sso):
    """Owner, 14 Dec 2026: "wizard keeps asking to re-sign in". A portal session that ended is renewed by single sign-on
    without anyone, in a few redirects; the check looked 1.5 s after the load, met the provider's page half-way and
    asked the person. Wizard now waits for the redirects, runs the read again and asks nobody."""
    url, settings, root = sso
    SsoPortal.known.add("k1")
    browser = PortalBrowser(settings, root, Headless, SecretBox(force_plain=True), environ={})
    gscm = settings.portal("gscm")
    try:
        browser.run(lambda: browser._ready_page().context.add_cookies([{"name": "idp", "value": "k1", "url": url}]))
        first = browser.execute(gscm, READ, {})
        assert first["outputs"][-1]["value"]["rows"] == [["AE", 5]] and first["recovered"].startswith("GSCM's sign-in had ended")
        again = browser.execute(gscm, READ, {})
        assert "recovered" not in again, "signed in: read at once"
        SsoPortal.sessions.clear()  # the portal ends the session; the provider still knows the person
        renewed = browser.execute(gscm, READ, {})
        assert renewed["outputs"][-1]["value"]["rows"] == [["AE", 5]], "the read ran again once the sign-in was back"
        assert "single sign-on renewed it" in renewed["recovered"] and "stopped" not in renewed
        assert SsoPortal.posts == [], "nothing was typed anywhere"
        state = browser.sign_in_state()
        assert state["needed"] == [] and state["portals"][0]["state"] == "signed_in"
        SsoPortal.sessions.clear()
        checked = browser.check()["portals"][0]
        assert checked["state"] == "signed_in", "the check waits for single sign-on too, instead of calling it signed out"
        assert any("single sign-on renewed it" in h["what"] for h in browser.status()["history"])
    finally:
        browser.shutdown()


def test_the_saved_account_is_typed_once_and_a_refused_one_never_again(sso):
    """Owner, 14 Dec 2026: Wizard signs in by itself and tells the person only when that fails. The account is the
    person's choice (Settings → Portals, or two environment variables of the PC), kept in the secret store, typed by
    code into the provider's form once, and never typed again after a portal refused it (a wrong password repeated
    would lock the account)."""
    from wizard_connectors.portal_browser import ENV_ACCOUNT
    url, settings, root = sso
    box = SecretBox(force_plain=True)
    browser = PortalBrowser(settings, root, Headless, box, environ={})
    gscm = settings.portal("gscm")
    try:
        with pytest.raises(PortalError) as asked:
            browser.execute(gscm, READ, {})
        assert asked.value.code == "sign_in_required" and "no account is saved" in asked.value.message
        assert SsoPortal.posts == [] and browser.sign_in_state()["needed"] == ["gscm"]

        browser.set_account("owner.name", "not-the-word")
        with pytest.raises(PortalError) as refused:
            browser.execute(gscm, READ, {})
        assert refused.value.code == "sign_in_required" and "did not let the saved account in" in refused.value.message
        assert len(SsoPortal.posts) == 1, "typed once"
        paused = browser.account_state()
        assert paused["on"] is False and "did not let the saved account in" in paused["paused"]["why"]
        with pytest.raises(PortalError) as held:
            browser.execute(gscm, READ, {})
        assert "is not used since a portal refused it" in held.value.message
        assert len(SsoPortal.posts) == 1, "a refused account is not typed a second time"

        browser.set_account("owner.name", SsoPortal.WORD)  # the person corrects it
        assert browser.account_state()["on"] is True
        read = browser.execute(gscm, READ, {})
        assert read["outputs"][-1]["value"]["rows"] == [["AE", 5]]
        assert "Wizard signed in with the account saved in Settings" in read["recovered"]
        assert len(SsoPortal.posts) == 2 and browser.sign_in_state()["needed"] == []
        seen = json.dumps([read, browser.status(), [h for h in browser._history]])
        assert SsoPortal.WORD not in seen and "not-the-word" not in seen, "never in a result, the status or the history"
        assert SsoPortal.WORD not in (root / "sign-in.json").read_text(encoding="utf-8")
        assert SsoPortal.WORD in (box.read(root / "sign-in-account.bin") or ""), "only in the secret store"
    finally:
        browser.shutdown()
    # The PC's environment variables, when nothing is saved in Settings.
    for kept in (SsoPortal.sessions, SsoPortal.known):
        kept.clear()
    other = PortalBrowser(settings, root.parent / "other", Headless, box,
                          environ={ENV_ACCOUNT[0]: "owner.name", ENV_ACCOUNT[1]: SsoPortal.WORD})
    try:
        assert other.account_state()["source"] == "environment"
        assert other.execute(gscm, READ, {})["outputs"][-1]["value"]["rows"] == [["AE", 5]]
    finally:
        other.shutdown()


class KeptPortal(Portal):
    hits: list[str] = []  # its own: the module's other browser touches the shared portal meanwhile


def test_a_portal_in_use_is_kept_signed_in_and_a_lost_browser_is_started_again(monkeypatch):
    """A portal read lately is touched every few minutes so it does not end the sign-in for inactivity, and the
    browser stays up meanwhile; a portal nobody read is left alone. A browser that went away (closed, crashed) is
    started again by the next read."""
    from wizard_connectors import portal_browser
    monkeypatch.setattr(portal_browser, "KEEP_ALIVE_S", 0.3)
    monkeypatch.setattr(portal_browser, "IDLE_CLOSE_S", 0.5)
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(KeptPortal, directory=str(Path(__file__).parent)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    portal_url = f"http://127.0.0.1:{server.server_port}/"
    Portal = KeptPortal  # noqa: N806 - the hits read below are this portal's
    root = Path(tempfile.mkdtemp(prefix="portal-keep-", dir=TEST_TMP)) / "portal-browser"
    settings = settings_from({"WIZARD_PORTAL_GSCM_URL": portal_url, "WIZARD_PORTAL_ASAP_URL": portal_url + "asap",
                              "WIZARD_BROWSER_EXECUTABLE": BROWSER})
    assert settings is not None and settings.keep_signed_in_h == 8
    browser = PortalBrowser(settings, root, Headless, SecretBox(force_plain=True), environ={})
    gscm = settings.portal("gscm")
    try:
        browser.execute(gscm, [{"action": "goto", "url": "/report"}], {})
        before = len(Portal.hits)
        time.sleep(2.5)
        touched = Portal.hits[before:]
        assert touched.count("GET /") >= 2 and "GET /asap" not in touched, touched
        assert browser.status()["running"], "the browser stays up while a portal is in use"
        browser.run(lambda: browser._context.close())  # the browser goes away under Wizard
        again = browser.execute(gscm, [{"action": "goto", "url": "/report"}, {"action": "read_table", "selector": "table"}], {})
        assert again["outputs"][-1]["value"]["rows"] == [[1]], "started again, and read"
    finally:
        browser.shutdown()
    off = settings_from({"WIZARD_PORTAL_GSCM_URL": portal_url, "WIZARD_PORTAL_KEEP_SIGNED_IN_H": "0",
                         "WIZARD_BROWSER_EXECUTABLE": BROWSER})
    assert off is not None and off.keep_signed_in_h == 0
    quiet = PortalBrowser(off, root.parent / "off", Headless, SecretBox(force_plain=True), environ={})
    try:
        quiet.execute(off.portal("gscm"), [{"action": "goto", "url": "/report"}], {})
        before = len(Portal.hits)
        time.sleep(2)
        assert Portal.hits[before:] == [] and not quiet.status()["running"], "switched off: nothing touched, browser closed"
    finally:
        quiet.shutdown()
        server.shutdown()
        shutil.rmtree(root.parent, ignore_errors=True)


def test_a_running_gscm_client_is_kept_and_a_report_opens_with_its_form_as_this(setup):
    """The owner's run of 3 Nov 2026: a goto of GSCM's start page restarted its client, calls made while it started
    failed three different ways, and the open function called without its form failed ("this.gfn_isNull is not a
    function"): eight minutes to open one report."""
    opened = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/nexacro-boot", "reload": True},
        {"action": "evaluate", "script": "await W.nexacro.ready(); const bare = W.nexacro.resolve('mainframe.VFrameSet.TopFrame.form').fn_openMenu;"
                                         "try { bare('X'); return 'bare call worked'; } catch (e) { return String(e.message); }"},
        {"action": "evaluate", "script": "return await W.nexacro.open('fn_openMenu', 'DB1');"}]})
    assert opened.ok, opened.error_message
    bare, report = opened.data["outputs"][1]["value"], opened.data["outputs"][2]["value"]
    assert "gfn_isNull is not a function" in bare, bare
    assert report["form"] == "mainframe.VFrameSet.WorkFrame1.form" and report["title"] == "Daily DB1", report
    assert report["new_window"] is True and report["returned"] == "opening DB1"

    for address in ("/nexacro-boot", "/"):  # the page itself, and the portal's start page: neither restarts the client
        kept = call(setup, "portal_run", {"system": "gscm", "steps": [
            {"action": "goto", "url": address},
            {"action": "evaluate", "script": "return {forms: W.nexacro.activeForms()};"}]})
        assert kept.ok, kept.error_message
        assert "Not reloaded" in kept.data["outputs"][0]["kept"]
        assert kept.data["outputs"][1]["value"]["forms"] == ["mainframe.VFrameSet.WorkFrame1.form"], "the open report is still there"
    called = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "evaluate", "script": "return W.nexacro.call('mainframe.VFrameSet.TopFrame.form.fn_openMenu', 'DB2');"}]})
    assert called.ok and called.data["outputs"][0]["value"] == "opening DB2"

    reloaded = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/nexacro-boot", "reload": True},
        {"action": "evaluate", "script": "return {forms: W.nexacro.activeForms()};"}]})
    assert reloaded.ok and "kept" not in reloaded.data["outputs"][0]
    assert reloaded.data["outputs"][1]["value"]["forms"] == [], "reload: true starts the client again"
    restored = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "/", "reload": True}]})
    assert restored.ok


def test_a_reports_configuration_is_found_on_screen_and_read_in_one_step(setup):
    """The owner's task run of 3 Nov 2026 read the daily sell-out report's search panel, never found its Configuration
    button (in the report toolbar, which W.nexacro.inputs() does not search), and concluded the report had no account
    breakdown. The person's own path: Configuration > Sales > Sales > ORG Sales."""
    outcome = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/nexacro-config", "reload": True},
        {"action": "evaluate", "script": "return W.nexacro.find(/config/i);"},
        {"action": "click", "selector": '[id="mainframe.VFrameSet.MdiFrame.form.div_frameButton.form.btn_config"]'},
        {"action": "evaluate", "script": "return W.nexacro.options();"},
        {"action": "evaluate", "script": "return {grid: !!W.nexacro.resolve('popConfig.form.grd_dim'), sales: W.nexacro.find('Sales').map(m => m.where)};"}]})
    assert outcome.ok, outcome.error_message
    assert "stopped" not in outcome.data, outcome.data.get("stopped")
    table = outcome.data["outputs"][1]  # a list of matches comes back as a table, cited as evidence
    found = [dict(zip(table["columns"], row, strict=True)) for row in table["rows"]]
    dialog, resolved = (o["value"] for o in outcome.data["outputs"] if "value" in o)
    assert [(f["text"], f["where"]) for f in found] == [("Configuration", "report toolbar")], "not the top bar's Setting gear"
    assert found[0]["selector"] == '[id="mainframe.VFrameSet.MdiFrame.form.div_frameButton.form.btn_config"]'
    assert dialog["where"] == "pop-up popConfig" and dialog["popups_open"] == 1
    assert [c["text"] for c in dialog["controls"]][:6] == ["Sales", "Product", "Time", "Measure", "Unit", "Display"]
    choices = dialog["lists"][0]
    assert choices["dataset"] == "ds_dim" and choices["check_columns"] == ["CHK"]
    assert [choices["rows"][i][2] for i in choices["ticked_rows"]] == ["Region"], "what is on by default"
    assert ["0", "ORGSALES", "ORG Sales", "Sales"] in choices["rows"]
    assert resolved == {"grid": True, "sales": ["pop-up or other", "pop-up or other"]}
    restored = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "/", "reload": True}]})
    assert restored.ok


def test_a_reports_requests_are_read_from_its_code(setup):
    outcome = call(setup, "portal_run", {"system": "gscm", "steps": [
        {"action": "goto", "url": "/nexacro-code", "reload": True},
        {"action": "evaluate", "script": "return W.nexacro.transactions();"},
        {"action": "evaluate", "script": "return W.nexacro.source('fn_search');"}]})
    assert outcome.ok, outcome.error_message
    found, source = (o["value"] for o in outcome.data["outputs"] if "value" in o)
    calls = {c["service"]: c for c in found["calls"]}
    assert set(calls) == {"search", "detail"}, "the callback named tran sends nothing"
    assert calls["search"]["address"] == "svc::gscm30/sellout/dailysellout/list.do"
    assert calls["search"]["input"] == "ds_cond=ds_cond" and calls["search"]["output"] == "ds_list=ds_list"
    assert calls["search"]["arguments"].startswith("\"menuId=DB4009 orgLevel=\" + this.ds_cond.getColumn"), "written as in the code"
    assert calls["detail"]["calls"] == "gfn_transaction", "a wrapper the screen never called is listed too"
    assert found["addresses"] == ["svc::gscm30/sellout/dailysellout/list.do", "/gscm30/sellout/dailysellout/detail.do"]
    assert found["wrappers"][0]["name"] == "gfn_transaction" and "svcUrl" in found["wrappers"][0]["source"]
    assert source["where"] == "mainframe.VFrameSet.WorkFrame0.form" and "ORGLEVEL" in source["source"]
    restored = call(setup, "portal_run", {"system": "gscm", "steps": [{"action": "goto", "url": "/", "reload": True}]})
    assert restored.ok


def test_wizard_proves_a_request_itself_or_says_why_not(setup, tmp_path):
    from wizard_connectors.portal_map import PortalMaps

    services, _ = setup
    services.portal_maps = PortalMaps(tmp_path / "maps", names={"gscm": "GSCM"})
    registry = build_registry(services)
    recorder = MemoryRecorder()
    identity = Identity(id="owner", email="owner@example.com", name="Owner", role="Owner",
                        entitlements={"gscm": SystemRights(reports=["*"], markets=["*"])})
    context = ToolContext(identity=identity, run_id="run_p", recorder=recorder, services=services)
    request = {"name": "weekly", "url": "/svc/selectWeekly.do", "method": "POST",
               "body": "SSV:utf-8\x1eweek:string={{week}}\x1f\x1e", "headers": {"Content-Type": "text/plain"}, "params": ["week"]}
    proved = registry.execute("portal_prove_request", {"system": "gscm", "report": "as480", "request": request,
                                                        "first": [{"name": "week", "value": "2026W40"}],
                                                        "second": [{"name": "week", "value": "2026W39"}]}, context)
    assert proved.ok and proved.data["proven"] is True, proved.data
    assert proved.data["replies"][0]["datasets"] == [{"name": "ds_out", "columns": ["MARKET", "WEEK", "QTY"], "rows": 2}]
    kept = services.portal_maps.report("gscm", "as480")
    assert kept["status"] == "partial" and kept["requests"][0]["verified"] is True
    assert kept["requests"][0]["proven"]["first"] == {"week": "2026W40"}
    assert recorder.evidence[0]["rows"] == [["AE", "2026W40", 10], ["SA", "2026W40", None]], "the first reply is evidence"

    refused = registry.execute("portal_prove_request", {"system": "gscm", "report": "as480", "request": request,
                                                         "first": [{"name": "week", "value": "BAD"}],
                                                         "second": [{"name": "week", "value": "2026W39"}]}, context)
    assert refused.ok and refused.data["proven"] is False
    assert any("refused the first request: -1 Too much granularity" in p for p in refused.data["problems"])
    fixed = {**request, "body": "SSV:utf-8\x1eweek:string=2026W40\x1f\x1e"}
    same = registry.execute("portal_prove_request", {"system": "gscm", "report": "as480", "request": {**fixed, "name": "fixed"},
                                                      "first": [{"name": "week", "value": "1"}],
                                                      "second": [{"name": "week", "value": "2"}]}, context)
    assert same.data["proven"] is False and any("did not change the rows" in p for p in same.data["problems"])
    assert [q["name"] for q in services.portal_maps.report("gscm", "as480")["requests"]] == ["weekly"], "only proofs are kept"
    missing = registry.execute("portal_prove_request", {"system": "gscm", "report": "as480", "request": request,
                                                         "first": [{"name": "day", "value": "1"}],
                                                         "second": [{"name": "day", "value": "2"}]}, context)
    assert missing.error_code == "invalid_arguments" and "No value for week" in missing.error_message
    services.portal_maps = None



class Resetting:
    """A portal whose connections are cut (TCP reset) while Chrome waits for the page, as Superset's were on the owner's
    work PC: the first `resets` connections, then it answers. Raw sockets, so Chrome sees net::ERR_CONNECTION_RESET."""

    def __init__(self, resets: int) -> None:
        self.resets, self.connections = resets, 0
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(16)
        self.url = f"http://127.0.0.1:{self.server.getsockname()[1]}/"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                conn.recv(65536)
                self.connections += 1
                if self.connections <= self.resets:
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    continue
                body = b"<title>Superset</title><div id=app>SQL Lab</div>"
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\n\r\n" + body)

    def close(self) -> None:
        self.server.close()


def reset_call(portal: Resetting, steps: list[dict[str, Any]]) -> Any:
    root = Path(tempfile.mkdtemp(prefix="portal-reset-", dir=TEST_TMP))
    settings = settings_from({"WIZARD_PORTAL_BDP_URL": portal.url + "superset/sqllab/", "WIZARD_BROWSER_EXECUTABLE": BROWSER})
    assert settings is not None
    services = build_services()
    services.portals = PortalBrowsers(settings, lambda user_id: root / user_id)
    try:
        return call((services, build_registry(services)), "portal_run",
                    {"system": "bdp", "title": "Check accessible databases in Superset", "steps": steps}, systems=("bdp",))
    finally:
        services.portals.shutdown()
        portal.close()
        shutil.rmtree(root, ignore_errors=True)


CHECK_DATABASES = [{"action": "evaluate", "script": "return document.title;"}]


def test_a_portal_that_resets_the_connection_is_a_tool_error_gemini_reads_not_the_end_of_the_run():
    """The owner's run of 13 Nov 2026: portal_run's first evaluate step on the Big Data Portal opened Superset's SQL Lab
    first, Chrome answered net::ERR_CONNECTION_RESET, and the exception ended the whole answer as an internal error.
    Now the load is sent once more, and a portal still out of reach is an error in words that Gemini reads."""
    portal = Resetting(resets=1_000)
    outcome = reset_call(portal, CHECK_DATABASES)
    assert not outcome.ok and outcome.error_code == "portal_unreachable", outcome
    message = outcome.error_message or ""
    assert "Big Data Portal could not be reached" in message and "ERR_CONNECTION_RESET" in message
    assert "again when Wizard loaded it once more" in message and "never fill in its data" in message
    assert portal.connections >= 2, "the page load was sent once more before Wizard gave up"


def test_a_goto_step_to_a_portal_that_resets_is_the_same_error_in_words():
    outcome = reset_call(Resetting(resets=1_000), [{"action": "goto", "url": "/superset/sqllab/"}])
    assert not outcome.ok and outcome.error_code == "portal_unreachable", outcome
    assert (outcome.error_message or "").startswith("Step 1 (goto): Big Data Portal could not be reached")


def test_a_connection_dropped_once_is_loaded_again_and_read():
    portal = Resetting(resets=1)
    outcome = reset_call(portal, CHECK_DATABASES)
    assert outcome.ok, outcome.error_message
    assert outcome.data["outputs"][-1]["value"] == "Superset" and portal.connections >= 2
