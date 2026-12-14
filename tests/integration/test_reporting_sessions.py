"""A portal that is signed in is not a reporting application that is ready (owner request, 14 December 2026:
docs/decisions/2026-12-14-reporting-sessions-and-execution-results.md). In a real Chromium, against a simulated ASAP on
this machine: its shell with the session globals (at once, late, never, or behind a sign-in form), its menu service
(answering, expired, denied), a MicroStrategy REST server (a shortcut, reports with and without prompts, an empty grid,
a zero, several pages, a report that runs for a while, an error with status 200, a dossier), and a Nexacro client whose
menu and data arrive after the application.

Nothing here is a real portal or a real credential; the real ones are first read on a work PC (docs/live-validation.md).
Needs a Chromium or Chrome (WIZARD_TEST_BROWSER, Playwright's browser cache, or an installed Chrome); BLOCKED otherwise."""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from tests.helpers import TEST_TMP, MemoryRecorder
from tests.integration.test_portal_browser import find_browser

from wizard_api.runs import tool_event
from wizard_connectors.entitlements import Identity, SystemRights
from wizard_connectors.portal_browser import PortalBrowsers
from wizard_connectors.portals import settings_from
from wizard_connectors.tools import ToolContext, build_registry, build_services

BROWSER = find_browser()
pytestmark = [pytest.mark.browser,
              pytest.mark.skipif(BROWSER is None, reason="BLOCKED: no Chromium or Chrome for the portal browser tests "
                                                         "(set WIZARD_TEST_BROWSER)")]
REST_TOKEN = "REST-" + "r" * 48  # the REST session token: it must never appear in what Gemini sees

SHELL = """<!doctype html><html><head><title>ASAP</title><script>
%s
</script></head><body><nav><a href="#">Sales</a></nav></body></html>"""
GLOBALS = ('window._COMMON_INFO = {"MSTR_MAIN_MENU_ID": "ROOT", "MSTR_CUSTOM_WEB_CONTEXT_PATH": "/mstr"};'
           'window._SESSION = {"MSTRWEB_AUTH_TOKEN_ENC": "__T__"};')
SIGN_IN = "<!doctype html><title>Sign in</title><p>Single Sign On</p><input type=email><input type=password>"
LIGHT = "<!doctype html><title>ASAP notice</title><p>A signed-in page of the portal without its reporting application.</p>"

# A Nexacro client whose application is there at once, whose menu Dataset fills a moment later, and whose report
# Dataset arrives after that.
NEXACRO = """<!doctype html><html><head><title>GSCM</title><script>
const ds = (name, cols, rows) => ({name, getRowCount() { return rows.length; }, getColumn(r, c) { return rows[r][cols.indexOf(c)]; },
  getColCount() { return cols.length; }, getColID(i) { return cols[i]; }});
const menuRows = [], lateRows = [];
const form = {components: [], fn_search() { return 'searched'; }};
const APP = {mainframe: {VFrameSet: {WorkFrame0: {form}}}, gds_menu: ds('gds_menu', ['MENU_ID', 'MENU_NAME'], menuRows),
  gfn_openMenu(id) { return 'opened ' + id; }};
window.nexacro = {getApplication: () => APP};
setTimeout(() => { menuRows.push(['AS470', 'Actual Sales'], ['DB4009', 'Daily Sell-out']); }, 900);
setTimeout(() => { form.ds_late = ds('ds_late', ['MARKET', 'UNITS'], lateRows); }, 700);
setTimeout(() => { lateRows.push(['AE', 12], ['SA', 0]); }, 1300);
</script></head><body><div id="mainframe.VFrameSet.WorkFrame0.form.grd" style="width:300px;height:40px">grid</div></body></html>"""

MENU = {"ROOT": [{"id": "S", "name": "01.Sales"}],
        "S": {"id": "S", "name": "01.Sales", "children": [{"id": "SC1", "name": "Weekly Sell-out"}]}}
OBJECTS: dict[str, dict[str, Any]] = {
    "SC1": {"id": "SC1", "name": "Weekly Sell-out (menu)", "type": 18, "subtype": 4608,
            "target": {"id": "RPT1", "name": "Weekly Sell-out", "type": 3, "subtype": 768}},
    "RPT1": {"id": "RPT1", "name": "Weekly Sell-out", "type": 3, "subtype": 768},
    "RPT2": {"id": "RPT2", "name": "Sell-out by week", "type": 3, "subtype": 768},
    "RPTE": {"id": "RPTE", "name": "Returns", "type": 3, "subtype": 768},
    "RPTZ": {"id": "RPTZ", "name": "Open orders", "type": 3, "subtype": 768},
    "RPTP": {"id": "RPTP", "name": "Sell-out by market", "type": 3, "subtype": 768},
    "RPTA": {"id": "RPTA", "name": "Slow report", "type": 3, "subtype": 768},
    "RPTX": {"id": "RPTX", "name": "Broken report", "type": 3, "subtype": 768},
    "DOS1": {"id": "DOS1", "name": "Sales dossier", "type": 55, "subtype": 14081},
    "FOLD": {"id": "FOLD", "name": "Sales", "type": 8, "subtype": 2048},
}
ROWS = {"RPT1": [["AE", 120], ["SA", 340]], "RPT2": [["AE", 77]], "RPTE": [], "RPTZ": [["AE", 0]],
        "RPTP": [["AE", 1], ["SA", 2], ["KW", 3], ["QA", 4], ["BH", 5]], "RPTA": [["AE", 9]], "DOS1": [["AE", 55], ["SA", 66]]}
PROMPTS = [{"key": "K1", "id": "PR1", "name": "Week", "title": "Week", "type": "VALUE", "required": True},
           {"key": "K2", "id": "PR2", "name": "Market", "type": "ELEMENTS", "isRequired": False,
            "defaultAnswer": [{"id": "AE", "name": "UAE"}]}]
DEFINITION = {"id": "DOS1", "name": "Sales dossier", "chapters": [{"key": "C1", "name": "Overview", "pages": [
    {"key": "P1", "name": "Summary", "visualizations": [
        {"key": "V1", "name": "Units by market", "visualizationType": "Grid"},
        {"key": "V2", "name": "Trend", "visualizationType": "LineChart"}]}]}]}


def grid(rows: list[list[Any]], offset: int = 0, limit: int = 1000) -> dict[str, Any]:
    """A v2 grid: the attribute Market on the rows, the metric Units on the columns, one page of it."""
    part = rows[offset:offset + limit]
    return {"definition": {"grid": {"rows": [{"name": "Market", "type": "attribute",
                                              "elements": [{"formValues": [r[0]]} for r in part]}],
                                    "columns": [{"type": "templateMetrics", "elements": [{"name": "Units"}]}]}},
            "data": {"paging": {"total": len(rows), "current": len(part), "offset": offset, "limit": limit},
                     "headers": {"rows": [[i] for i in range(len(part))]},
                     "metricValues": {"raw": [[r[1]] for r in part]}}}


class Sim(BaseHTTPRequestHandler):
    hits: list[str] = []
    shell = "ready"       # ready | delayed | never | sign_in
    token = "T1" + "k" * 46
    menu = "ok"           # ok | denied
    flaky = 0             # /flaky answers "not ready" this many more times
    pending = 0           # the slow report answers 202 this many more times
    created: dict[str, int] = {}
    answers: list[Any] = []

    @classmethod
    def reset(cls) -> None:
        cls.shell, cls.menu, cls.flaky, cls.pending, cls.token = "ready", "ok", 0, 0, "T1" + "k" * 46
        cls.hits.clear()
        cls.created.clear()
        cls.answers.clear()

    def log_message(self, *args: Any) -> None:
        pass

    def reply(self, body: Any, kind: str = "text/html", status: int = 200, headers: dict[str, str] | None = None) -> None:
        if not isinstance(body, str | bytes):
            body, kind = json.dumps(body), "application/json"
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if status != 204:
            self.wfile.write(data)

    def shell_page(self) -> str:
        script = GLOBALS.replace("__T__", self.token)
        if self.shell == "sign_in":
            return SIGN_IN
        if self.shell == "never":
            return SHELL % ""
        return SHELL % (f"setTimeout(() => {{ {script} }}, 1200);" if self.shell == "delayed" else script)

    def api(self, method: str, path: str, query: dict[str, list[str]], body: str) -> None:
        if path == "/status":
            return self.reply({"webVersion": "11.3.0", "iServerVersion": "11.3.0"})
        if path == "/auth/token":
            return self.reply("", status=204, headers={"X-MSTR-AuthToken": REST_TOKEN})
        if self.headers.get("X-MSTR-AuthToken") != REST_TOKEN:
            return self.reply({"code": "ERR009", "message": "The user's session has expired, please reauthenticate"}, status=401)
        if path == "/projects":
            return self.reply([{"id": "P1", "name": "Sales"}])
        parts = path.strip("/").split("/")
        if parts[0] == "expired-with-200":  # an application error inside a reply whose HTTP status is 200
            return self.reply({"code": "ERR009", "message": "The user's session has expired, please reauthenticate"})
        if parts[0] == "objects":
            found = OBJECTS.get(parts[1])
            if found is None or str(found["type"]) != query.get("type", [""])[0]:
                return self.reply({"code": "ERR004", "message": "The object was not found"}, status=404)
            return self.reply(found)
        if parts[0] == "v2" and parts[1] == "dossiers" and parts[-1] == "definition":
            return self.reply(DEFINITION)
        if parts[0] == "dossiers" and parts[-1] == "instances":
            Sim.created[parts[1]] = Sim.created.get(parts[1], 0) + 1
            return self.reply({"mid": "M-DOS1", "status": 1})
        if parts[0] == "v2" and parts[1] == "dossiers" and "visualizations" in parts:
            return self.reply({"key": parts[-1], "name": "Units by market", **grid(ROWS["DOS1"])})
        if parts[0] in ("reports", "documents") and parts[-1] == "prompts":
            return self.reply({"prompts": PROMPTS} if parts[1] == "RPT2" else [])
        if parts[0] == "reports" and parts[-1] == "objects":
            return self.reply({"objects": [{"id": "AE", "name": "UAE"}, {"id": "SA", "name": "Saudi Arabia"}], "totalItems": 2})
        if parts[0] == "reports" and parts[-1] == "answers":
            Sim.answers.append(json.loads(body))
            week = next((p.get("answers") for p in Sim.answers[-1]["prompts"] if p["key"] == "K1"), None)
            if week == "BAD":
                return self.reply({"code": "ERR006", "message": "Invalid answer for prompt Week"}, status=400)
            return self.reply("", status=204)
        if parts[:2] == ["v2", "reports"]:
            report = parts[2]
            offset, limit = int(query.get("offset", ["0"])[0]), int(query.get("limit", ["1000"])[0])
            if method == "POST":
                Sim.created[report] = Sim.created.get(report, 0) + 1
                if report == "RPTX":
                    return self.reply({"code": "ERR001", "message": "Report execution failed: analytical engine error"})
                if report == "RPT2":
                    return self.reply({"instanceId": "I-RPT2", "status": 2})
                if report == "RPTA":
                    return self.reply({"instanceId": "I-RPTA"}, status=202)
                if report == "RPTZ":  # another version's name for the execution
                    return self.reply({"instance": {"id": "I-RPTZ"}, "status": 1, **grid(ROWS[report], offset, limit)})
                return self.reply({"instanceId": f"I-{report}", "status": 1, **grid(ROWS[report], offset, limit)})
            if report == "RPTA" and Sim.pending > 0:
                Sim.pending -= 1
                return self.reply({"instanceId": "I-RPTA", "status": 3}, status=202)
            return self.reply({"instanceId": parts[4], "status": 1, **grid(ROWS[report], offset, limit)})
        return self.reply({"code": "ERR004", "message": "Not found"}, status=404)

    def handle_any(self, method: str) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode() if method != "GET" else ""
        address = urlsplit(self.path)
        self.hits.append(f"{method} {address.path}")
        if address.path.startswith("/MicroStrategyLibrary/api/"):
            return self.api(method, address.path[len("/MicroStrategyLibrary/api"):], parse_qs(address.query), body)
        if address.path == "/mstr/menuInfo.do":
            if self.menu == "denied":
                return self.reply({"errorCode": 403, "data": None})
            if f"authToken={self.token}" not in body:
                return self.reply({"errorCode": 401, "data": None})
            folder = parse_qs(address.query)["folderId"][0]
            return self.reply({"errorCode": 0, "data": json.dumps(MENU[folder])})
        if address.path == "/flaky":
            if Sim.flaky > 0:
                Sim.flaky -= 1
                return self.reply({"error": "the reporting session is unavailable"})
            return self.reply([{"MARKET": "AE", "UNITS": 5}])
        pages = {"/asap": self.shell_page(), "/asap/light": LIGHT, "/robots.txt": "User-agent: *", "/gscm": NEXACRO,
                 "/sign-in-page": SIGN_IN}
        if address.path in pages:
            return self.reply(pages[address.path], "text/plain" if address.path.endswith(".txt") else "text/html")
        self.reply("<title>Not found</title>", status=404)

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self.handle_any("GET")

    def do_POST(self) -> None:  # noqa: N802
        self.handle_any("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self.handle_any("PUT")


@pytest.fixture(scope="module")
def portal_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Sim)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()


@pytest.fixture
def setup(portal_url: str) -> Iterator[tuple[Any, Any]]:
    """A person's own Wizard browser, new for each test: nothing a test left (a page, a readiness, a cache) is there."""
    Sim.reset()
    TEST_TMP.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="reporting-", dir=TEST_TMP))
    settings = settings_from({"WIZARD_PORTAL_ASAP_URL": portal_url + "asap", "WIZARD_PORTAL_GSCM_URL": portal_url + "gscm",
                              "WIZARD_BROWSER_EXECUTABLE": BROWSER, "WIZARD_PORTAL_KEEP_SIGNED_IN_H": "0"})
    assert settings is not None
    services = build_services()
    services.portals = PortalBrowsers(settings, lambda user_id: root / user_id)
    yield services, build_registry(services)
    services.portals.shutdown()
    shutil.rmtree(root, ignore_errors=True)


def call(setup: tuple[Any, Any], steps: list[dict[str, Any]], recorder: MemoryRecorder | None = None, system: str = "asap",
         **args: Any) -> Any:
    services, registry = setup
    identity = Identity(id="owner", email="owner@example.com", name="Owner", role="Owner",
                        entitlements={s: SystemRights(reports=["*"], markets=["*"]) for s in ("gscm", "asap")})
    context = ToolContext(identity=identity, run_id="run_t", recorder=recorder or MemoryRecorder(), services=services)
    return registry.execute("portal_run", {"system": system, "steps": steps, **args}, context)


def js(script: str, **step: Any) -> dict[str, Any]:
    return {"action": "evaluate", "script": script, **step}


def browser(setup: tuple[Any, Any]) -> Any:
    return setup[0].portals.for_user("owner")


def loads(path: str) -> int:
    return Sim.hits.count(f"GET {path}")


MENU_READ = js("return await W.mstr.reports();")
# What a saved script of the knowledge repository does today: it reads the bare globals and gives up in its own words.
LEGACY = js("if (typeof _COMMON_INFO === 'undefined' || !W.mstr.session()) throw new Error('ASAP is signed in but the "
            "MicroStrategy reporting session is unavailable.'); return await W.mstr.reports();")


# ASAP: the reporting session ----------------------------------------------------------------------------------------------
def test_a_signed_in_portal_whose_reporting_application_is_not_on_the_page_is_started_before_the_read(setup):
    # The browser is on a signed-in page of ASAP that does not carry the reporting application (what a data request
    # or another read leaves behind). The read used to fail there and the run left ASAP.
    assert call(setup, [{"action": "goto", "url": "/asap/light"}, {"action": "look"}], intent="metadata").ok
    assert loads("/asap") == 0
    outcome = call(setup, [LEGACY])
    assert outcome.ok, outcome.error_message
    assert [(json.loads(path), found) for path, found in outcome.data["outputs"][0]["rows"]] == [(["Sales", "Weekly Sell-out"], "SC1")]
    assert outcome.data["execution"]["status"] == "SUCCESS" and loads("/asap") == 1, "Wizard opened the start page itself"
    ready = browser(setup).readiness_state("asap")
    assert ready["state"] == "reporting_session_ready" and ready["verified_by"] == "menu"
    assert any("opened the portal's start page" in t.get("why", "") for t in ready["transitions"])
    assert browser(setup).sign_in_state(["asap"])["needed"] == [], "nobody is asked to sign in for an application that had not started"


def test_a_start_page_whose_application_finishes_late_is_waited_for(setup):
    Sim.shell = "delayed"
    outcome = call(setup, [{"action": "goto", "url": "/asap"},
                           js("return {menu: _COMMON_INFO.MSTR_MAIN_MENU_ID, reports: (await W.mstr.reports()).length};")])
    assert outcome.ok, outcome.error_message  # the bare global is there: "_COMMON_INFO is not defined" is gone
    assert outcome.data["outputs"][-1]["value"] == {"menu": "ROOT", "reports": 1}
    assert outcome.data["execution"]["execution_ok"] and "recovered" not in outcome.data


def test_a_read_that_failed_because_the_application_was_not_ready_is_recovered_and_run_again(setup):
    assert call(setup, [{"action": "goto", "url": "/asap"}, MENU_READ]).ok
    Sim.flaky = 1  # the next reply says, as data, that the reporting session is unavailable
    opened = loads("/asap")
    outcome = call(setup, [{"action": "request", "url": "/flaky"}])
    assert outcome.ok, outcome.error_message
    assert outcome.data["outputs"][0]["rows"] == [["AE", 5]] and outcome.data["execution"]["status"] == "SUCCESS"
    assert "its reporting application was not ready" in outcome.data["recovered"]
    actions = [(a["action"], a["outcome"]) for a in outcome.data["execution"]["recovery"]]
    assert actions == [("establish_reporting", "recovered")] and outcome.data["execution"]["recovery_attempts"] == 1
    assert loads("/asap") == opened + 1 and Sim.hits.count("GET /flaky") == 2
    event, _ = tool_event("c1", "portal_run", outcome)
    assert event["ok"] is True and event["recovery_attempts"] == 1 and "recovered by Wizard" in event["summary"]


def test_the_same_failure_again_stops_within_the_budget_and_is_not_a_sign_in_request(setup):
    Sim.shell = "never"  # signed in, and the reporting application never starts
    outcome = call(setup, [LEGACY])
    assert not outcome.ok and outcome.error_code == "step_failed"
    assert "reporting session is unavailable" in outcome.error_message
    assert "It is not a sign-in problem: do not ask the person to sign in" in outcome.error_message
    result = outcome.data["execution"]
    assert result["status"] == "FAILED" and result["failure_code"] == "REPORTING_SESSION_UNAVAILABLE"
    assert result["transport_ok"] and result["retryable"] and result["recovery_attempts"] == 1 and result["failed_step"] == 1
    assert loads("/asap") <= 3, f"bounded: {loads('/asap')} loads of the start page"
    assert outcome.data["readiness"]["state"] == "portal_authenticated"
    assert browser(setup).sign_in_state(["asap"])["needed"] == []
    assert outcome.failure.kind == "incomplete_execution" and outcome.failure.retry == "once"


def test_an_expired_reporting_session_gets_a_new_one_from_the_start_page(setup):
    assert call(setup, [{"action": "goto", "url": "/asap"}, MENU_READ]).ok
    Sim.token = "T2" + "k" * 46                         # the server ended the session the page holds
    browser(setup)._readiness["asap"].verified_at = 0  # and the last check is no longer recent
    opened = loads("/asap")
    outcome = call(setup, [js("return await W.mstr.menu('S', 1, {fresh: true});")], intent="metadata")
    assert outcome.ok, outcome.error_message
    assert outcome.data["outputs"][0]["value"]["children"][0]["id"] == "SC1"
    assert loads("/asap") == opened + 1, "the start page once more, for a new session"
    states = [t["state"] for t in browser(setup).readiness_state("asap")["transitions"]]
    assert "reporting_session_expired" in states and states[-1] == "reporting_session_ready"
    assert Sim.token not in json.dumps(outcome.data)


def test_a_healthy_session_is_reused_without_a_reload_or_another_check(setup):
    assert call(setup, [{"action": "goto", "url": "/asap"}, MENU_READ]).ok
    assert call(setup, [MENU_READ]).ok  # the first read without a goto checks the session once
    opened, checked = loads("/asap"), Sim.hits.count("POST /mstr/menuInfo.do")
    for _ in range(3):
        outcome = call(setup, [MENU_READ])
        assert outcome.ok and outcome.data["execution"]["status"] == "SUCCESS"
    assert loads("/asap") == opened, "a working session is not reloaded"
    assert Sim.hits.count("POST /mstr/menuInfo.do") == checked, "nor checked again while it is fresh: the menu comes from this tab's cache"
    assert browser(setup).readiness_state("asap")["state"] == "reporting_session_ready"
    # Leaving the page ends that readiness by itself: the next read checks again.
    assert call(setup, [{"action": "goto", "url": "/asap/light"}, {"action": "look"}], intent="metadata").ok
    assert call(setup, [MENU_READ]).ok and loads("/asap") == opened + 1


def test_a_genuine_sign_in_requirement_asks_the_person_and_nothing_is_retried(setup):
    Sim.shell = "sign_in"
    outcome = call(setup, [MENU_READ])
    assert not outcome.ok and outcome.error_code == "sign_in_required", outcome.error_message
    result = outcome.data["execution"]
    assert result["status"] == "BLOCKED" and result["failure_code"] == "AUTHENTICATION_REQUIRED" and not result["retryable"]
    assert [a["action"] for a in result.get("recovery", [])] == ["renew_sign_in"], "the supported renewal, once; no other recovery"
    assert browser(setup).sign_in_state(["asap"])["needed"] == ["asap"]
    assert tool_event("c1", "portal_run", outcome)[0]["ok"] is False


def test_access_denied_while_signed_in_is_blocked_not_a_sign_in_and_not_retried(setup):
    Sim.menu = "denied"
    outcome = call(setup, [MENU_READ])
    assert not outcome.ok and outcome.error_code == "access_denied", outcome.error_message
    assert "Signing in again does not change that" in outcome.error_message
    result = outcome.data["execution"]
    assert result["status"] == "BLOCKED" and result["failure_code"] == "ACCESS_DENIED" and not result["retryable"]
    assert result["recovery_attempts"] == 0 and loads("/asap") == 1
    assert browser(setup).readiness_state("asap")["state"] == "report_access_denied"
    assert browser(setup).sign_in_state(["asap"])["needed"] == []


def test_a_report_frame_that_was_replaced_or_is_not_there(setup):
    made = js("for (const n of [1, 2]) { const f = document.createElement('iframe'); f.id = 'content-frame'; f.name = 'content-frame';"
              " document.body.appendChild(f); } document.querySelector('iframe#content-frame').remove();"
              "return {stage: W.mstr.state().stage, live: !!W.mstr.contentWindow()};")
    outcome = call(setup, [{"action": "goto", "url": "/asap"}, made], intent="metadata")
    assert outcome.ok and outcome.data["outputs"][-1]["value"] == {"stage": "report", "live": True}, "the newest live frame is the report"
    gone = call(setup, [js("document.querySelectorAll('iframe').forEach(f => f.remove()); return 1;"),
                        js("return document.title;", frame="content-frame")])
    assert gone.ok and gone.data["stopped"]["code"] == "frame_not_found"
    result = gone.data["execution"]
    assert result["status"] == "FAILED" and result["failure_code"] == "TARGET_NOT_FOUND" and result["failed_step"] == 2
    assert result["completed_steps"] == 1 and result["recovery_attempts"] == 0, "a frame that is gone is not waited for or reloaded"


def test_ensure_reporting_ready_on_its_own_and_a_step_that_acted_is_not_run_twice(setup):
    portal = browser(setup).settings.portal("asap")
    found = browser(setup).ensure_reporting_ready(portal, "inspect_prompts", target="RPT2")
    assert found["state"] == "reporting_session_ready" and found["operation"] == "inspect_prompts" and found["target"] == "RPT2"
    assert browser(setup).ensure_reporting_ready(portal)["reused"] is True
    # A step before the failed one already acted (a script ran): the steps are not sent a second time.
    acted = call(setup, [js("await fetch('/flaky?first'); return 1;"),
                         js("throw new Error('[REPORTING_SESSION_UNAVAILABLE] gone');")])
    assert acted.ok and acted.data["execution"]["status"] == "FAILED" and acted.data["execution"]["recovery_attempts"] == 0
    assert Sim.hits.count("GET /flaky") == 1


# MicroStrategy: one execution layer ---------------------------------------------------------------------------------------
def read(target: str, options: str = "{}") -> dict[str, Any]:
    return js(f"return await W.mstr.read('{target}', {options});")


def test_a_menu_shortcut_resolves_to_what_it_opens_and_a_report_is_read_by_either_id(setup):
    recorder = MemoryRecorder()
    resolved = call(setup, [{"action": "goto", "url": "/asap"}, js("return await W.mstr.resolve('SC1');")], intent="metadata")
    assert resolved.ok, resolved.error_message
    target = resolved.data["outputs"][-1]["value"]
    assert target == {**target, "id": "RPT1", "kind": "report", "project": "P1"} and target["via"]["shortcut"] == "SC1"
    for asked in ("SC1", "RPT1"):
        outcome = call(setup, [read(asked)], recorder)
        assert outcome.ok, outcome.error_message
        table = outcome.data["outputs"][0]
        assert table["columns"] == ["Market", "Units"] and table["rows"] == [["AE", 120], ["SA", 340]]
        assert outcome.data["execution"] == {**outcome.data["execution"], "status": "SUCCESS", "validated": True, "rows": 2}
        assert table["read"]["report"] == {**table["read"]["report"], "id": "RPT1", "kind": "report"}
        assert table["read"]["paging"] == {"total": 2, "fetched": 2, "complete": True}
    assert outcome.data["outputs"][0]["read"]["report"].get("via_shortcut") is None
    assert REST_TOKEN not in json.dumps(resolved.data) + json.dumps(outcome.data) + json.dumps(recorder.evidence)
    folder = call(setup, [read("FOLD")])
    assert folder.data["execution"]["failure_code"] == "TARGET_TYPE_MISMATCH"
    missing = call(setup, [read("NOPE")])
    assert missing.data["execution"]["failure_code"] == "TARGET_NOT_FOUND" and "not always an object id" in missing.error_message


def test_a_dossier_is_read_one_grid_at_a_time_and_its_layout_is_not_data(setup):
    recorder = MemoryRecorder()
    outcome = call(setup, [{"action": "goto", "url": "/asap"}, read("DOS1")], recorder)
    assert outcome.ok, outcome.error_message
    table = outcome.data["outputs"][-1]
    assert table["rows"] == [["AE", 55], ["SA", 66]] and table["read"]["report"]["visualization"] == "Units by market"
    assert "/dossiers/DOS1/instances" in " ".join(Sim.hits) and Sim.created["DOS1"] == 1, "its execution is a mid, not an instanceId"
    named = call(setup, [read("DOS1", "{visualization: 'trend'}")])
    assert named.ok and named.data["outputs"][0]["read"]["report"]["visualization"] == "Trend"
    absent = call(setup, [read("DOS1", "{visualization: 'Margin'}")])
    assert absent.data["execution"]["failure_code"] == "TARGET_NOT_FOUND" and "Units by market" in absent.error_message
    layout = call(setup, [js("return await W.mstr.inspect('DOS1');")], recorder)
    assert layout.ok and layout.data["execution"]["status"] == "METADATA_ONLY", "visualization names are not business data"
    assert any("not business rows" in w for w in recorder.evidence[-1]["warnings"])
    assert call(setup, [js("return await W.mstr.inspect('DOS1');")], intent="metadata").data["execution"]["status"] == "SUCCESS"


def test_prompts_are_inspected_and_answered_with_defaults_and_wrong_answers_are_refused(setup):
    listed = call(setup, [{"action": "goto", "url": "/asap"}, js("return await W.mstr.prompts('RPT2');")], intent="metadata")
    assert listed.ok, listed.error_message
    prompts = listed.data["outputs"][-1]["value"]["prompts"]
    assert [(p["name"], p["required"], p["has_default"]) for p in prompts] == [("Week", True, False), ("Market", False, True)]
    offered = call(setup, [js("return (await W.mstr.values('RPT2', 'PR2')).values;")], intent="metadata")
    assert offered.data["outputs"][0]["rows"] == [["AE", "UAE"], ["SA", "Saudi Arabia"]]
    without = call(setup, [read("RPT2")])
    assert not without.ok and without.data["execution"]["failure_code"] == "MISSING_PARAMETERS"
    assert "required prompt(s) without an answer: Week" in without.error_message and not without.data["execution"]["retryable"]
    assert without.failure.kind == "missing_parameters"
    outcome = call(setup, [read("RPT2", "{answers: {week: '202640'}}")])
    assert outcome.ok, outcome.error_message
    assert outcome.data["outputs"][0]["rows"] == [["AE", 77]]
    sent = {p["key"]: p for p in Sim.answers[-1]["prompts"]}
    assert sent["K1"]["answers"] == "202640" and sent["K2"] == {"key": "K2", "id": "PR2", "type": "ELEMENTS", "useDefault": True}
    assert outcome.data["outputs"][0]["read"]["answered"] == [{"prompt": "Week", "answer": "202640"},
                                                              {"prompt": "Market", "answer": "(its default)"}]
    wrong = call(setup, [read("RPT2", "{answers: {Week: 'BAD'}}")])
    assert wrong.data["execution"]["failure_code"] == "INVALID_PARAMETERS" and "Invalid answer for prompt Week" in wrong.error_message
    unknown = call(setup, [read("RPT2", "{answers: {Week: '202640', Region: 'MENA'}}")])
    assert unknown.data["execution"]["failure_code"] == "INVALID_PARAMETERS", "a filter that was asked for is never dropped silently"
    assert "no prompt named Region" in unknown.error_message and "Week, Market" in unknown.error_message


def test_grids_empty_zero_paged_and_an_error_with_status_200(setup):
    recorder = MemoryRecorder()
    zero = call(setup, [{"action": "goto", "url": "/asap"}, read("RPTZ")], recorder)
    assert zero.ok and zero.data["outputs"][-1]["rows"] == [["AE", 0]]
    assert zero.data["execution"]["status"] == "SUCCESS", "a zero is a value, not an empty result"
    empty = call(setup, [read("RPTE")], recorder)
    assert empty.ok and empty.data["execution"] == {**empty.data["execution"], "status": "EMPTY", "failure_code": "EMPTY_RESULT",
                                                    "execution_ok": True}
    part = call(setup, [read("RPTP", "{limit: 2}")], recorder)
    assert part.ok and part.data["outputs"][0]["total_rows"] == 5 and len(part.data["outputs"][0]["rows"]) == 2
    assert part.data["execution"]["status"] == "PARTIAL_SUCCESS" and part.data["execution"]["failure_code"] == "PAGINATION_INCOMPLETE"
    assert any("Part of the result" in w for w in recorder.evidence[-1]["warnings"])
    whole = call(setup, [read("RPTP", "{page: 2}")], recorder)
    assert whole.data["outputs"][0]["rows"] == ROWS["RPTP"] and whole.data["execution"]["status"] == "SUCCESS"
    assert whole.data["outputs"][0]["read"]["paging"] == {"total": 5, "fetched": 5, "complete": True}
    kept = len(recorder.evidence)
    broken = call(setup, [read("RPTX")], recorder)
    assert not broken.ok and broken.data["execution"]["failure_code"] == "REPORT_EXECUTION_FAILED"
    assert "analytical engine error" in broken.error_message
    refusal = call(setup, [{"action": "request", "url": "/MicroStrategyLibrary/api/expired-with-200",
                            "headers": {"X-MSTR-AuthToken": REST_TOKEN}}], recorder)
    assert refusal.ok and refusal.data["execution"]["status"] == "FAILED"
    assert refusal.data["execution"]["failure_code"] == "SESSION_EXPIRED" and "evidence_id" not in refusal.data["outputs"][0]
    page = call(setup, [{"action": "request", "url": "/sign-in-page"}], recorder)
    assert page.data["execution"]["failure_code"] == "SESSION_EXPIRED" and "a sign-in page came back" in page.data["retrieval"]["why"]
    assert len(recorder.evidence) == kept, "neither the error nor the sign-in page became evidence"


def test_a_report_that_runs_for_a_while_is_asked_for_again_and_never_started_twice(setup):
    Sim.pending = 2
    outcome = call(setup, [{"action": "goto", "url": "/asap"}, read("RPTA")])
    assert outcome.ok, outcome.error_message
    assert outcome.data["outputs"][-1]["rows"] == [["AE", 9]] and Sim.created["RPTA"] == 1
    assert Sim.hits.count("GET /MicroStrategyLibrary/api/v2/reports/RPTA/instances/I-RPTA") == 3
    # Still running when the time is up: the execution comes back to be asked for again, not started again.
    Sim.pending = 99
    waiting = call(setup, [read("RPTA", "{timeout: 600}")])
    assert waiting.ok and waiting.data["execution"]["status"] == "PENDING"
    assert waiting.data["execution"]["failure_code"] == "REPORT_EXECUTION_PENDING" and Sim.created["RPTA"] == 2
    instance = waiting.data["outputs"][0]["value"]["instance"]
    assert instance["id"] == "I-RPTA" and instance["target"]["id"] == "RPTA"
    Sim.pending = 1
    later = call(setup, [js("return await W.mstr.read(P.target, {instance: JSON.parse(P.instance)});")],
                 params=[{"name": "target", "value": "RPTA"}, {"name": "instance", "value": json.dumps(instance)}])
    assert later.ok and later.data["outputs"][0]["rows"] == [["AE", 9]] and later.data["execution"]["status"] == "SUCCESS"
    assert Sim.created["RPTA"] == 2, "the recovery asked for the same execution: no third report was started"


def test_a_portal_without_the_rest_api_says_so_with_a_code(setup):
    outcome = call(setup, [{"action": "goto", "url": "/asap"},
                           js("return await W.mstr.rest.base('/nowhere-else').catch(e => e.code);")], intent="metadata")
    assert outcome.ok, outcome.error_message  # this server has it at /MicroStrategyLibrary: found after the given path
    assert outcome.data["outputs"][-1]["value"].endswith("/MicroStrategyLibrary")


# Nexacro: the application before its menu and its data ---------------------------------------------------------------------
def test_a_nexacro_client_is_ready_before_its_menu_and_its_report_data(setup):
    early = call(setup, [{"action": "goto", "url": "/gscm"}, js("return W.nexacro.state();")], system="gscm", intent="metadata")
    assert early.ok, early.error_message
    # The step after the load waited for the client; without asking for the menu it may still be loading.
    assert early.data["outputs"][-1]["value"]["stage"] in ("menu_loading", "ready")
    ready = call(setup, [{"action": "goto", "url": "/gscm", "reload": True},
                         js("const before = W.nexacro.state().stage; await W.nexacro.ready(8000, {menu: true});"
                            "return {before, rows: W.nexacro.menu().rows.length, after: W.nexacro.state().stage};")],
                 system="gscm", intent="metadata")
    assert ready.ok, ready.error_message
    assert ready.data["outputs"][-1]["value"] == {"before": "ready", "rows": 2, "after": "ready"}, (
        "after a page load Wizard itself waits until the menu has its rows")
    data = call(setup, [{"action": "goto", "url": "/gscm", "reload": True},
                        js("return await W.nexacro.waitData('ds_late', {ms: 8000, rows: 1});")], system="gscm")
    assert data.ok, data.error_message
    assert data.data["outputs"][-1]["rows"] == [["AE", 12], ["SA", 0]] and data.data["execution"]["status"] == "SUCCESS"
    never = call(setup, [js("return await W.nexacro.waitData('ds_never', {ms: 600});")], system="gscm")
    assert not never.ok and never.data["execution"]["failure_code"] == "APPLICATION_NOT_READY"
    assert "the Dataset ds_never was not there" in never.error_message
    assert never.data["execution"]["recovery_attempts"] <= 1 and Sim.hits.count("GET /gscm") == 3, "a Nexacro client is never reloaded by a recovery"
