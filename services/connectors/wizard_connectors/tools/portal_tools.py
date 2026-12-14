"""Gemini's tools for the company portals: read a portal's guide, run its own browser script in the person's signed-in
Wizard browser, and keep a script that worked for next time.

The scripts are Gemini's own, like its SQL: steps (open a page, click, fill, wait, read a table, look around) and
JavaScript evaluated in the page, where the portal's own data requests can be called with fetch() under the person's
session (W.* helpers carry what Metronome learned about ASAP's MicroStrategy and GSCM's Nexacro). The rules that keep
them read-only live in portals.py and portal_browser.py, inside the tool. Every table a script returns is evidence:
LIVE (never verified), with the script as its query.

The portal map (portal_map.py) is what Gemini learned exploring a portal: how it works, its shortcuts and, per report,
how to open it, its filters and the data requests that return its rows. portal_map reads it, portal_map_save adds to
it, so a later question goes straight to the data."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .. import execution, failures, mapping_health, portal_map, portal_readiness, portals, validation
from ..mapping_health import (
    AHEAD,
    BLOCKED_READ,
    COMPLETED,
    CONFLICT,
    EMPTY,
    FAILED,
    IN_SYNC,
    LOCAL_ONLY,
    NO_DATA,
    PARTIAL,
    SHARED_ONLY,
    STALE_COPY,
    SYNC_WORDS,
)
from ..portal_browser import PortalError
from .registry import UNTRUSTED_NOTICE, ToolContext, ToolError, ToolSpec

GUIDES = Path(__file__).resolve().parents[1] / "portal_guides"
SYSTEM = r"^[a-z][a-z0-9]{1,15}$"
SCRIPT_NAME = r"^[a-z0-9][a-z0-9-]{1,59}$"
MAX_VALUE_CHARS = 60_000
MAX_TABLE_CHARS = 120_000
MAX_SAVED = 500
MAX_CANDIDATES = 60
CANDIDATE = r"^c-[0-9a-f]{8}$"
# Rows of one portal read kept as evidence: enough for a check against a person's own export row by row, and for Check
# my data. What Gemini sees of them is bounded separately (max_rows, MAX_TABLE_CHARS).
MAX_EVIDENCE_ROWS = 50_000
# Portals where a question reads a report that has a saved script only through that script: Gemini's own evaluate
# steps on it are refused outside a mapping run (owner, 12 Nov 2026: the map's text alone did not hold twice).
SCRIPT_ONLY = frozenset({"gscm"})


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Step(Args):
    action: Literal["goto", "click", "fill", "select", "press", "wait", "evaluate", "read_table", "look", "back",
                    "use_page", "request"] = Field(description=(
        "goto: open url (a path on the portal, or a portal address). click / fill / select: the element named by "
        "selector, role (+ name) or text; fill and select take value. press: a key (value, e.g. Enter). wait: for the "
        "element to be visible (or value 'hidden'), or value 'load'/'networkidle', or timeout_ms alone. evaluate: run "
        "script, JavaScript in the page (an async function body ending in return; W helpers and P parameters are "
        "defined). read_table: an HTML table as rows (selector, default the first table). look: the page's controls, "
        "tables, frames and text, to explore. back: browser back. use_page: switch to open page number nth (popups). "
        "request: send one data request (url, method, body, headers) straight from the browser with the person's "
        "session cookies, without opening or waiting for a page: the fastest way to call a portal route the map "
        "knows. The reply is parsed (Nexacro SSV or XML, JSON); a reply with one dataset comes back as a table, else "
        "give script, a JavaScript body that gets R = {status, contentType, text, data} and returns a table."))
    url: str | None = Field(default=None, max_length=4000, description="goto / request: '/path?query' on the portal application the page is on, or a full portal address (portal_guide lists them; the Big Data Portal's information catalog and Superset have one each).")
    reload: bool | None = Field(default=None, description="goto: open the address even when the browser is already on it with GSCM's client running (Wizard keeps that page otherwise: a reload restarts the client and its sign-in, a minute or more). Only for a stuck client.")
    method: Literal["GET", "POST", "PUT"] | None = Field(default=None, description="request: the HTTP method (default POST with a body, else GET).")
    body: str | None = Field(default=None, max_length=200_000, description="request: the request body exactly as the portal sends it (a Nexacro SSV or XML body, form fields, JSON); {{name}} parameters are filled in.")
    headers: dict[str, str] | None = Field(default=None, description="request: headers the route needs, such as Content-Type (cookies are the browser's own).")
    selector: str | None = Field(default=None, max_length=500, description="Playwright selector: CSS ('[id=\"…btn_search\"]', '#content-frame'), 'text=Run', or 'role=button[name=\"Go\"]'.")
    role: str | None = Field(default=None, max_length=40, description="ARIA role, e.g. button, link, tab, menuitem, option.")
    name: str | None = Field(default=None, max_length=200, description="Accessible name with role.")
    text: str | None = Field(default=None, max_length=200, description="Exact visible text of the element.")
    frame: str | None = Field(default=None, max_length=200, description="Frame name (e.g. content-frame) or part of its address; default the page itself.")
    nth: int | None = Field(default=None, ge=0, le=50, description="Which match when several elements match (0 = first); for use_page, the page number.")
    value: str | None = Field(default=None, max_length=2000, description="Text to fill, option to select, key to press, or the wait condition.")
    script: str | None = Field(default=None, max_length=30_000, description="evaluate: JavaScript body, e.g. 'const d = W.nexacro.read(\"ds_list\"); return d;'. request: what to return from the reply R, e.g. 'return R.data.datasets.ds_out;'. Return a table as {columns, rows} or a list of objects to cite it.")
    timeout_ms: int | None = Field(default=None, ge=500, le=150_000, description="Limit for this step (default 30000).")
    limit: int | None = Field(default=None, ge=5, le=200, description="look: how many controls to list (default 60).")
    save_as: str | None = Field(default=None, max_length=60, description="A short name for this step's result.")

    @model_validator(mode="after")
    def complete(self) -> Step:
        if self.action in ("goto", "request") and not self.url:
            raise ValueError(f"{self.action} needs url")
        if self.action == "evaluate" and not (self.script or "").strip():
            raise ValueError("evaluate needs script")
        if self.action in ("click", "fill", "select") and not (self.selector or self.role or self.text):
            raise ValueError(f"{self.action} needs selector, role or text")
        return self


class Param(Args):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$", description="Parameter name, used as P.name in scripts and {{name}} in other fields.")
    value: str = Field(max_length=2000)


class RunArgs(Args):
    system: str = Field(pattern=SYSTEM, description="The portal: asap, gscm or bdp (portal_guide lists the ones this person has).")
    steps: list[Step] | None = Field(default=None, max_length=60, description="The steps to run, in order. Omit when running a saved script.")
    script: str | None = Field(default=None, pattern=SCRIPT_NAME, description="Run a script saved earlier with portal_save_script instead of steps.")
    params: list[Param] = Field(default_factory=list, max_length=60, description="Values for the script's parameters (P.name / {{name}}).")
    title: str | None = Field(default=None, max_length=160, description="What this reads, in business words, e.g. 'GSCM weekly sell-out by market, W40'. Names the evidence.")
    max_rows: int = Field(default=200, ge=1, le=500, description="Rows of each table returned to you (all rows are counted).")
    intent: Literal["data", "metadata"] = Field(default="data", description=(
        "What this call is for. data (the default): business rows; a call that read only a menu, prompts, a definition "
        "or a page's outline then ends METADATA_ONLY, not SUCCESS. metadata: you are inspecting (a menu, a report's "
        "prompts, its filter values, a screen); what you inspect is the result, and it is never counted as the data."))


class GuideArgs(Args):
    system: str = Field(pattern=SYSTEM, description="asap, gscm or bdp.")


class SaveArgs(Args):
    system: str = Field(pattern=SYSTEM)
    name: str = Field(pattern=SCRIPT_NAME, description="Short kebab-case name, e.g. weekly-sellout-by-market.")
    description: str = Field(min_length=10, max_length=600, description="What it returns and when to use it.")
    steps: list[Step] | None = Field(default=None, min_length=1, max_length=60, description="The steps, with the filter values as {{name}} / P.name parameters. Omit when saving a candidate as it is.")
    candidate: str | None = Field(default=None, pattern=CANDIDATE, description="A candidate id from portal_guide (a read of yours that returned rows), to save its steps instead of giving them again.")
    params: list[Param] = Field(default_factory=list, max_length=60, description="Parameters with an example value each.")

    @model_validator(mode="after")
    def complete(self) -> SaveArgs:
        if not self.steps and not self.candidate:
            raise ValueError("give steps, or the id of a candidate")
        return self


class ScriptSyncArgs(Args):
    system: str = Field(pattern=SYSTEM, description="The portal: asap, gscm or bdp.")
    name: str | None = Field(default=None, pattern=SCRIPT_NAME, description="With keep: the script whose two versions (this PC's and the shared map's) differ.")
    keep: Literal["this_pc", "shared"] | None = Field(default=None, description="Only in a mapping run or a task, for a script in conflict: this_pc promotes this PC's version to the shared map (it must have returned rows in a run first); shared takes the shared version on this PC.")

    @model_validator(mode="after")
    def complete(self) -> ScriptSyncArgs:
        if (self.name is None) != (self.keep is None):
            raise ValueError("give name and keep together, or neither to list the scripts")
        return self


class DiscoverArgs(Args):
    system: str = Field(pattern=SYSTEM, description="The portal: asap or gscm.")


MAP_ID = r"^[a-z0-9][a-z0-9_.-]{0,79}$"


class MapTopic(Args):
    id: str = Field(pattern=MAP_ID, description="Short stable id, e.g. open-report-by-menu-id, transactions, weeks.")
    title: str = Field(min_length=3, max_length=160)
    text: str = Field(min_length=10, max_length=200_000, description="What a later script needs: how it works, the exact calls, selectors, routes and formats, and the steps or JavaScript that proved it.")


class MapFilter(Args):
    name: str = Field(max_length=160, description="The filter's label on screen, e.g. Week, Market, Plan version.")
    component: str | None = Field(default=None, max_length=400, description="Its component path or selector.")
    kind: str | None = Field(default=None, max_length=60, description="Combo, MultiCombo, Calendar, Edit, Radio, CheckBox, popup...")
    values: str | None = Field(default=None, max_length=200_000, description="Its options (code = label, every one of them) or format (e.g. YYYYWW, Sunday-start weeks), and where the options come from (an inner dataset, a lookup request).")
    default: str | None = Field(default=None, max_length=400)
    required: bool | None = None
    param: str | None = Field(default=None, max_length=120, description="The request parameter or body field this filter sets.")
    notes: str | None = Field(default=None, max_length=2000)


class MapData(Args):
    dataset: str = Field(max_length=160, description="The dataset name, e.g. ds_list.")
    component: str | None = Field(default=None, max_length=400, description="The grid (or chart) showing it.")
    columns: list[str] = Field(default_factory=list, max_length=5000)
    labels: str | None = Field(default=None, max_length=200_000, description="Column ids with their screen headers and units, e.g. QTY = Sell-out units.")
    rows_seen: int | None = Field(default=None, ge=0)
    notes: str | None = Field(default=None, max_length=2000)


class MapRequest(Args):
    name: str = Field(max_length=120, description="What it does, e.g. search, combo-markets.")
    method: str = Field(default="POST", max_length=10)
    url: str = Field(max_length=2000, description="The route, as a path on the portal (e.g. /gscm/xyz/selectList.do).")
    body: str | None = Field(default=None, max_length=200_000, description="The body with the filter values as {{param}} placeholders, otherwise exactly as captured.")
    headers: dict[str, str] | None = Field(default=None, description="Headers it needs (Content-Type...).")
    params: list[str] = Field(default_factory=list, max_length=40, description="The {{param}} names in url and body, each matching a filter's param.")
    reply: str | None = Field(default=None, max_length=2000, description="What comes back: dataset names, columns, paging.")
    verified: bool = Field(default=False, description="Ignored here: only portal_prove_request marks a request verified, after Wizard itself sent it twice.")
    notes: str | None = Field(default=None, max_length=2000)


class MapView(Args):
    name: str = Field(max_length=160, description="The option as the screen names it: the grid's gear / Configuration (column chooser), a view or grouping switch, a measure or unit toggle, a layout tab.")
    component: str | None = Field(default=None, max_length=400, description="How to reach it: the control's component path, and the dialog it opens.")
    path: str | None = Field(default=None, max_length=600, description="The clicks from the open report to this choice, with the labels exactly as the screen shows them, e.g. 'Configuration > Sales > Sales > ORG Sales, then Apply'.")
    requires: str | None = Field(default=None, max_length=2000, description="What must be set before the choice works, and what the portal says otherwise, e.g. 'subsidiaries chosen one by one in the search area (all of them is fine; a region such as Middle East is refused: \"cannot select so much granularity\")'.")
    options: str | None = Field(default=None, max_length=200_000, description="Every choice it offers (each selectable column, grouping, measure...), the default ones marked, e.g. 'OrgSales (account), Country, Model (default off); Region (default on)'.")
    columns: list[str] = Field(default_factory=list, max_length=5000, description="The column ids the non-default choices add to the dataset, e.g. orgsales.")
    effect: str | None = Field(default=None, max_length=50_000, description="What choosing it changes, as proved: a new request parameter (name and values), another dataset or route, or only columns the dataset already had; and whether the choice stays saved for the person.")
    how: str | None = Field(default=None, max_length=50_000, description="The proven steps or request that read the report with these choices (e.g. open the gear, tick OrgSales, Apply, search; or the request with its parameter).")
    notes: str | None = Field(default=None, max_length=2000)


NOTE_ID = r"^[a-z0-9][a-z0-9-]{0,80}$"
TARGET = r"^([a-z][a-z0-9]{1,15}:)?[a-z0-9][a-z0-9_.-]{0,79}$"


class MapNotFor(Args):
    question: str = Field(min_length=3, max_length=300, description="A question this report looks right for but must not answer, e.g. 'retail sell-out share'.")
    use_instead: str | None = Field(default=None, pattern=TARGET, description="The report that does answer it: its id in this map, or 'portal:id' for another portal's map. Leave it out when no mapped report does.")


class MapRouting(Args):
    use_for: list[str] | None = Field(default=None, max_length=8, description="2-5 short phrases: the business questions and terms the report answers, in the words people use, with the acronyms in its name (e.g. 'MS' = market share): 'shipment market share by vendor', 'foldable share by price tier'.")
    not_for: list[MapNotFor] | None = Field(default=None, max_length=8, description="Near misses, above all a report that measures the same term differently (retail panel share vs shipment share, sell-in vs sell-out, plan vs actual).")
    definitions: list[str] | None = Field(default=None, max_length=8, description="Ids of the knowledge notes that define its terms (wizard_lookup_definitions / wizard_browse_knowledge), e.g. 'market-share'.")


class MapReport(MapRouting):
    id: str = Field(pattern=MAP_ID, description="Stable id: the menu id or a short kebab-case name, e.g. as470 or weekly-sellout.")
    name: str | None = Field(default=None, max_length=200)
    path: list[str] | None = Field(default=None, max_length=8, description="Menu path, top level first.")
    menu_id: str | None = Field(default=None, max_length=120)
    status: Literal["todo", "mapped", "partial", "failed", "skipped"] | None = Field(default=None, description="todo: listed, not mapped yet. mapped: open, filters, data, every option beyond the default view (views) and a proven fast route are known. partial: some of it. failed / skipped: say why in notes.")
    summary: str | None = Field(default=None, max_length=3000, description="What the report shows in business words: measures, grain, period, units.")
    open: str | None = Field(default=None, max_length=6000, description="The fastest proven way to open it (a call, steps or JavaScript), and how to tell it has loaded. In GSCM, one evaluate step without a goto: await W.nexacro.open('<the client's open function>', '<menu id>').")
    filters: list[MapFilter] | None = Field(default=None, max_length=300)
    data: list[MapData] | None = Field(default=None, max_length=200)
    views: list[MapView] | None = Field(default=None, max_length=300, description="Every option beyond the default view: the configuration gear's column chooser, view, grouping, measure and unit switches, with every choice and what it adds. An empty list says the report has none (explored); leaving it out means it was not explored yet.")
    requests: list[MapRequest] | None = Field(default=None, max_length=200)
    script: str | None = Field(default=None, pattern=SCRIPT_NAME, description="A saved script (portal_save_script) that reads it with parameters.")
    notes: str | None = Field(default=None, max_length=50_000, description="Pitfalls: waits, popups, paging, limits, why it failed.")


class MapRoute(MapRouting):
    id: str = Field(pattern=MAP_ID, description="The id of a report already in the map.")
    summary: str | None = Field(default=None, max_length=3000, description="What the report shows in business words: measures, grain, period, units. Kept only when the report has no summary yet.")
    routing_note: str | None = Field(default=None, max_length=600, description="Only when the map says too little to tell what the report is for: what is missing.")


class ProveArgs(Args):
    system: str = Field(pattern=SYSTEM, description="The portal: asap, gscm or bdp.")
    report: str = Field(pattern=MAP_ID, description="The report's id in the map, e.g. db4009.")
    request: MapRequest = Field(description="The data request as you will keep it: url and body with {{param}} placeholders for its filters, method, headers, params.")
    first: list[Param] = Field(min_length=1, max_length=60, description="Values for every {{param}}: the ones the screen used (or the person's own export).")
    second: list[Param] = Field(min_length=1, max_length=60, description="The same values with one changed, e.g. the date one day earlier or another subsidiary.")


class MapRouteArgs(Args):
    system: str = Field(pattern=SYSTEM)
    reports: list[MapRoute] = Field(min_length=1, max_length=50, description="Reports already in the map, each with its routing; what you give replaces its earlier routing.")
    note: str | None = Field(default=None, max_length=600, description="One line for the map's log.")


class MapArgs(Args):
    system: str = Field(pattern=SYSTEM, description="The portal: asap, gscm or bdp.")
    find: str | None = Field(default=None, max_length=300, description="Business words or a report name: returns the best matching reports in full.")
    report: str | None = Field(default=None, max_length=120, description="One report's id or menu id: returns it in full.")
    topic: str | None = Field(default=None, max_length=80, description="One topic's id: returns its full text.")
    todo: bool = Field(default=False, description="True: the reports still to map (todo, partial, failed), for exploring, the mapped reports whose options beyond the default view are still to explore (to_configure), and the mapped reports still to route (portal_map_route).")


class MapSaveArgs(Args):
    system: str = Field(pattern=SYSTEM)
    overview: str | None = Field(default=None, max_length=30_000, description="How the portal works as a whole (replaces the old overview): the client, frames, sign-in and session, how menus and reports open, the data request format, waits and popups.")
    topics: list[MapTopic] = Field(default_factory=list, max_length=100, description="Technical details and shortcuts, added or updated by id.")
    reports: list[MapReport] = Field(default_factory=list, max_length=300, description="Reports added or updated by id; only the fields you give change.")
    remove: list[str] = Field(default_factory=list, max_length=100, description="Report ids to drop (duplicates, entries that are not reports).")
    note: str | None = Field(default=None, max_length=600, description="One line for the map's log: what this save adds.")


def _portal(ctx: ToolContext, system: str) -> portals.Portal:
    browsers = ctx.services.portals
    if browsers is None:
        raise ToolError("portals_unavailable", "This Wizard has no company portals configured (Settings → Portals).")
    portal = browsers.settings.portal(system)
    if portal is None or not ctx.identity.can_use_system(system):
        names = ", ".join(p.id for p in browsers.settings.portals)
        raise ToolError("portal_not_available", f"'{system}' is not a portal this person has. Portals: {names}.")
    return portal


def _scripts_file(ctx: ToolContext) -> Path:
    assert ctx.services.portals is not None
    return ctx.services.portals.for_user(ctx.identity.id).root / "scripts.json"


def _saved(ctx: ToolContext) -> list[dict[str, Any]]:
    try:
        value = json.loads(_scripts_file(ctx).read_text(encoding="utf-8"))
        return value if isinstance(value, list) else []
    except (OSError, ValueError):
        return []


def _guide_text(system: str) -> str:
    parts = []
    for name in ("general", system):
        path = GUIDES / f"{name}.md"
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8"))
    return "\n\n".join(parts)


def guide(ctx: ToolContext, args: GuideArgs) -> dict[str, Any]:
    portal = _portal(ctx, args.system)
    browser = ctx.services.portals.for_user(ctx.identity.id)  # type: ignore[union-attr]
    status = browser.status()
    shared = {str(s["name"]): s for s in (ctx.services.portal_maps.load(portal.id).get("scripts") or []
                                           if ctx.services.portal_maps is not None else [])
              if isinstance(s, dict) and s.get("name")}
    saved = [{"name": s["name"], "description": s["description"], "params": s.get("params", []),
              "last_ok": s.get("last_ok"), **_script_standing(s, shared.get(str(s["name"]))),
              **({"consecutive_failures": s["consecutive_failures"], "failure_category": s.get("failure_category"),
                  "last_failure": (s.get("last_failure") or {}).get("at")} if s.get("consecutive_failures") else {})}
             for s in _saved(ctx) if s.get("system") == portal.id]
    mine = {s["name"] for s in saved}
    saved += [{"name": s["name"], "description": s.get("description"), "params": s.get("params", []), "from": "map",
               **_script_standing(None, s)} for name, s in shared.items() if name not in mine]
    candidates = [{"id": c["id"], "title": c.get("title"), "params": c.get("params", []), "times_it_worked": c.get("uses", 1),
                   "last": c.get("last"), "parameterized": bool(c.get("parameterized")), "rows": c.get("rows")}
                  for c in _candidates(ctx) if c.get("system") == portal.id]
    address = urlsplit(portal.url)
    start = (address.path or "/") + (f"?{address.query}" if address.query else "")
    data = {"system": portal.id, "name": portal.name, "start_page": start, "browser": status["browser"],
            "last_sign_in": status["last_sign_in"], "signing_in": status["signing_in"], "saved_scripts": saved,
            **({"candidates": candidates[:15],
                "candidates_note": "Reads of yours that returned rows and are saved as no script yet. Keep one that will "
                                   "be asked again with portal_save_script(candidate=<id>, name, description), its "
                                   "filter values as parameters; Wizard promotes it to the shared map once a run of "
                                   "the saved script returns rows."} if candidates else {}),
            "guide": _guide_text(portal.id),
            "note": "Steps run in the person's own Wizard browser, signed in as them, in the background. Wizard refuses "
                    "writes (save, delete, submit, upload, request access, sign out...) and any host outside the portals."}
    maps = ctx.services.portal_maps
    if maps is not None:
        data["map"] = {**maps.summary(portal.id),
                       "how_to_use": "What Wizard learned exploring this portal. Look here first: portal_map(find=...) "
                                     "returns a report's menu id, what it is for and not for (use_for, not_for with the "
                                     "report to use instead), how to open it, its filters and the data request with "
                                     "the filters as parameters, so one portal_run (a request step or the saved script) "
                                     "reads it. A report listed with a script or proven: in a question, read it that way "
                                     "(portal_map(report=...) has the script's params and the request), never by clicking "
                                     "through its screens. Add what you learn with portal_map_save."}
    if portal.id in portal_readiness.PLATFORM:
        reporting = browser.readiness_state(portal.id)
        if reporting["state"] != portal_readiness.UNKNOWN:
            data["reporting_application"] = {"state": reporting["state"], "said": reporting["said"]}
    if portal.parts:
        data["applications"] = [{"part": part.id, "name": part.label, "address": part.url} for part in portal.parts]
        data["start_page_note"] = ("This portal is several applications, each at its own address: goto one by its full "
                                   "address; a '/path' then stays on that application.")
    return data


def _fill(value: Any, params: dict[str, str]) -> Any:
    if isinstance(value, str):
        return re.sub(r"\{\{([a-z][a-z0-9_]{0,39})\}\}", lambda m: params.get(m.group(1), m.group(0)), value)
    if isinstance(value, dict):
        return {k: _fill(v, params) for k, v in value.items()}
    return value


def _script_copies(ctx: ToolContext, system: str, name: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """A script's two copies: this PC's own and the shared map's."""
    local = next((s for s in _saved(ctx) if s.get("system") == system and s.get("name") == name), None)
    shared = ctx.services.portal_maps.script(system, name) if ctx.services.portal_maps is not None else None
    return local, shared


def _find_script(ctx: ToolContext, system: str, name: str) -> dict[str, Any] | None:
    """The version of a saved script that runs. This PC's own copy when it is the shared one, newer than it (a
    candidate waiting for its first good run) or the only one; the shared map's when this PC's copy is older or the
    two were changed apart (the shared map wins until a mapping run chooses, as the published map does)."""
    local, shared = _script_copies(ctx, system, name)
    if local is None and shared is None:
        return None
    return local if _runs_local(ctx, mapping_health.sync_state(local, shared)) else shared


def _runs_local(ctx: ToolContext, state: str) -> bool:
    """This PC's copy is the one that runs. Two versions changed apart: the shared one runs in a question; a mapping
    run or a task runs this PC's, which is how it gets the good run that lets it be promoted."""
    return state in (IN_SYNC, LOCAL_ONLY, AHEAD) or (state == CONFLICT and _mapping(ctx))


def _script_standing(local: dict[str, Any] | None, shared: dict[str, Any] | None) -> dict[str, Any]:
    """How a script stands: its version, how this PC's copy and the shared one compare, when Wizard last validated it
    and what its last run came to."""
    state = mapping_health.sync_state(local, shared)
    runs = local if state in (IN_SYNC, LOCAL_ONLY, AHEAD) else shared
    out: dict[str, Any] = {"sync": state, "version": int((runs or {}).get("version") or 1)}
    if state not in (IN_SYNC, SHARED_ONLY):
        out["sync_note"] = SYNC_WORDS[state]
    validated = (runs or {}).get("validated")
    if isinstance(validated, dict):
        out["validated"] = str(validated.get("at") or "")[:10]
    last = (local or {}).get("last_run")
    if isinstance(last, dict):
        out["last_run"] = last
    return out


def _script_params(script: dict[str, Any]) -> list[dict[str, str]]:
    """A script's parameters, each with the value it was saved with."""
    return [{"name": str(p["name"]), "example": str(p.get("example") or "")}
            for p in script.get("params") or [] if isinstance(p, dict) and p.get("name")]


def _script_call(system: str, script: dict[str, Any]) -> str:
    """The portal_run call that runs a saved script, every parameter filled with the value it was saved with."""
    params = [{"name": p["name"], "value": p["example"] or "<value>"} for p in _script_params(script)]
    return (f"portal_run(system={json.dumps(system)}, script={json.dumps(script['name'])}, "
            f"params={json.dumps(params, ensure_ascii=False)})")


def _each_param(params: list[dict[str, str]]) -> str:
    return ", ".join(p["name"] + (f" (e.g. {p['example']})" if p["example"] else "") for p in params)


def _steps(ctx: ToolContext, args: RunArgs, portal: portals.Portal) -> tuple[list[dict[str, Any]], dict[str, str]]:
    params = {p.name: p.value for p in args.params}
    if args.script:
        found = _find_script(ctx, portal.id, args.script)
        if found is None:
            raise ToolError("script_not_found", f"No saved {portal.name} script named '{args.script}', on this PC or in "
                                                "the map. Read the report with its request or its open steps from the map "
                                                "instead, and save the steps that work with portal_save_script.")
        wanted = _script_params(found)
        missing = [p for p in wanted if p["name"] not in params]
        if missing:
            # The owner's review of a Q1 run (12 Nov 2026): Gemini left the script at this error and read the report
            # itself in 76 steps. The error says every parameter, the value it was saved with and the call to send.
            names = {p["name"] for p in wanted}
            unknown = [name for name in params if name not in names]
            raise ToolError("script_params_missing", (
                f"The script '{found['name']}' needs every one of its parameters. Missing: {_each_param(missing)}."
                + (f" It takes no parameter named {', '.join(unknown)}." if unknown else "")
                + (f" It reads: {found['description']}" if found.get("description") else "")
                + f" Run it again with all of them, each set to the question's value in the same format as its example: "
                f"{_script_call(portal.id, found)}. Keep to the script: it is this report's route."))
        raw = found["steps"]
    elif args.steps:
        raw = [s.model_dump(exclude_none=True) for s in args.steps]
    else:
        raise ToolError("invalid_arguments", "Give steps, or the name of a saved script.")
    steps = [{k: (v if k == "script" else _fill(v, params)) for k, v in step.items()} for step in raw]
    return steps, params


def _cap_value(value: Any) -> Any:
    value = portals.redact_json(value)
    encoded = portals.scrub(json.dumps(value, ensure_ascii=False, default=str))
    if len(encoded) <= MAX_VALUE_CHARS:
        try:
            return json.loads(encoded)
        except ValueError:  # a shortened value broke the JSON: send it as text
            return {"text": encoded}
    return {"truncated": True, "characters": len(encoded), "start": encoded[:MAX_VALUE_CHARS],
            "note": "The result was too large. Return less: filter or aggregate in the script, or return a table."}


def _mapped_routes(ctx: ToolContext, system: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The mapped reports Gemini's own steps name (by menu id or map id) that the map already reads in one call: a saved
    script or a request Wizard proved (owner's question run, 4 Nov 2026: it clicked through DB4009's Configuration for
    twenty minutes and ran out of time while the map held its script). Not for a mapping run (a task or Map)."""
    maps = ctx.services.portal_maps
    if maps is None or _mapping(ctx):
        return []
    text = json.dumps(steps, default=str)
    found = []
    for report in maps.load(system)["reports"]:
        names = {str(n) for n in (report.get("menu_id"), report.get("id")) if n and len(str(n)) >= 4}
        if not any(re.search(rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", text, re.IGNORECASE) for n in names):
            continue
        script = report.get("script") if report.get("script") and _script_known(ctx, system, str(report["script"])) else None
        proven = [q.get("name") or q.get("url") for q in report.get("requests") or [] if isinstance(q, dict) and q.get("proven")]
        if script or proven:
            found.append({"report": report["id"], "name": report.get("name"),
                          **({"script": script} if script else {}), **({"proven_requests": proven} if proven else {}),
                          **({"reply_check": report["reply_check"].get("verdict")}
                             if isinstance(report.get("reply_check"), dict) else {})})
    return found[:3]


def _mapping(ctx: ToolContext) -> bool:
    """A run that may open and click through any report: a task, or Map in Settings → Portals."""
    return ctx.task is not None or ctx.kind == "explore"


def _refuse_own_reads(ctx: ToolContext, portal: portals.Portal, steps: list[dict[str, Any]],
                      mapped: list[dict[str, Any]]) -> None:
    """In a question, Gemini's own evaluate steps on a GSCM report that has a saved script are refused: the script is
    the report's route. The owner's review of a Q1 run (12 Nov 2026): 76 steps and 23-28 minutes an answer, through
    the report's screens, while the map named its script: the map's text alone had not held, twice."""
    scripted = [m for m in mapped if m.get("script")]
    if portal.id not in SCRIPT_ONLY or not scripted or not any(s.get("action") == "evaluate" for s in steps):
        return
    routes = []
    for report in scripted:
        script = _find_script(ctx, portal.id, report["script"])
        if script is None:
            continue
        params = _each_param(_script_params(script))
        routes.append(f"{report['report']} ({report.get('name') or report['report']}): script '{script['name']}'"
                      + (f", parameters {params}" if params else "") + f". Run it as {_script_call(portal.id, script)}"
                      + (", or its proven request as one request step (portal_map(report=...) has it)"
                         if report.get("proven_requests") else "") + ".")
    if routes:
        raise ToolError("use_saved_script", (
            "Refused: in a question, a mapped report with a saved script is read only with that script, never with "
            "your own evaluate steps (its screens, its Configuration, its datasets). " + " ".join(routes)
            + " Set each parameter to the question's value, in the same format as its example. If the script fails, "
            "say what it answered in your answer: changing how a report is read is mapping work, for a task."))


MAPPED_NOTE = ("Already mapped: in a question, read these reports with their saved script (portal_run with script and the "
               "filters as params) or their proven request as one request step; portal_map(report=...) has both. "
               "Clicking through their screens or Configuration is mapping work and takes many slow steps.")


def _named_reports(ctx: ToolContext, system: str, steps: list[dict[str, Any]], script: str | None) -> list[dict[str, Any]]:
    """The mapped reports a read is of: the ones whose saved script it runs, or whose data request (its route) one of
    the steps sends. `mapped_route` says the read went the way the map keeps, so its outcome is evidence about the
    mapping; own steps that only name a report say nothing about its mapping."""
    maps = ctx.services.portal_maps
    if maps is None:
        return []
    sent = {str(step.get("url") or "").split("?")[0] for step in steps if step.get("action") == "request"}
    found = []
    for report in maps.load(system)["reports"]:
        routes = {str(q.get("url") or "").split("?")[0] for q in report.get("requests") or [] if isinstance(q, dict)}
        if (script and report.get("script") == script) or (sent & routes - {""}):
            found.append(report)
    return found


def _approach(args: RunArgs, steps: list[dict[str, Any]]) -> str:
    """How a read went about it, in a few words, for the list of approaches tried."""
    if args.script:
        return f"saved script {args.script}"
    actions = list(dict.fromkeys(str(step.get("action")) for step in steps))
    route = next((str(step["url"]).split("?")[0][-60:] for step in steps if step.get("action") == "request" and step.get("url")), "")
    return "own steps: " + ", ".join(actions[:5]) + (f" ({route})" if route else "")


def _reply_problem(value: Any) -> validation.Finding | None:
    """A reply that is not data although it arrived (validation.py): a portal's own refusal, a sign-in page or a
    sign-in refusal with status 200, an error envelope, an HTML error page. None for anything else."""
    found = validation.inspect(value)
    return found if found is not None and found.what == validation.ERROR else None


def _retrieval(result: dict[str, Any], tables: list[tuple[list[str], int]], values: int,
               problems: list[validation.Finding], expected: list[str] | None,
               qualified: list[validation.Finding] | None = None) -> dict[str, Any]:
    """What the read came to as business data, apart from whether the tool call ran: completed (rows came back),
    partial (some did: it stopped, a reply was an error, pages are missing, or columns are gone), empty (it ran and
    answered no rows), no_data (it read no table), failed or blocked. A call that ran is not a read that returned
    data. `failure_code` says what happened finely (failures.CODES). `problems`: replies that are errors; `qualified`:
    replies that are a description, a report still running, or one page of several."""
    rows = sum(total for _, total in tables)
    out: dict[str, Any] = {"tables": len(tables), "rows": rows}
    stopped = result.get("stopped")
    qualified = qualified or []

    def ended(outcome: str, kind: str | None, why: str, code: str | None = None) -> dict[str, Any]:
        return {"outcome": outcome, **out,
                **({"kind": kind, "recovery": failures.RECOVERY[kind]} if kind else {}),
                **({"failure_code": code or failures.CODE_OF_KIND[kind or failures.OTHER]} if kind or code else {}),
                "why": why}

    if stopped:
        kind = failures.kind_of(str(stopped.get("code")), str(stopped.get("message")))
        kind = failures.INCOMPLETE if kind == failures.OTHER else kind
        code = failures.code_of(str(stopped.get("code")), str(stopped.get("message")), kind)
        blocked = kind == failures.AUTHORIZATION
        return ended(BLOCKED_READ if blocked else PARTIAL if rows else FAILED, kind,
                     "The steps stopped part-way" + (": the rows above are from the steps before." if rows else
                                                     " before any rows were read."), code)
    if problems:
        first = problems[0]
        if not rows:
            return ended(BLOCKED_READ if first.kind == failures.AUTHORIZATION else FAILED, first.kind,
                         f"The request was sent and {first.said}.", first.code)
        return ended(PARTIAL, first.kind, f"Rows came back, and another reply was not data: {first.said}.", first.code)
    waiting = next((f for f in qualified if f.what == validation.PENDING), None)
    if waiting and not rows:
        return ended(FAILED, waiting.kind, "The report is still running: ask for the same execution again.", waiting.code)
    if not tables:
        described = next((f for f in qualified if f.what == validation.METADATA), None)
        return ended(NO_DATA, None, ("What was read describes the report and holds no rows (" + described.said + ")."
                                     if described else "The steps ran and read no table of rows" + (
                                         " (what they read is recorded as it is)." if values else ".")),
                     failures.METADATA_ONLY)
    if not rows:
        return ended(EMPTY, failures.EMPTY_DATASET, "It ran and answered with no rows for these values.")
    pages = next((f for f in qualified if f.what == validation.PARTIAL_PAGES), None)
    if pages:
        return ended(PARTIAL, pages.kind, f"Rows came back, and {pages.said}.", pages.code)
    if expected:
        got = {str(c).lower() for columns, _ in tables for c in columns}
        missing = [c for c in expected if str(c).lower() not in got]
        if missing:
            return {**ended(PARTIAL, failures.SCHEMA_CHANGE, "Rows came back without columns this script returned when "
                                                             "Wizard validated it: " + ", ".join(missing[:12]) + "."),
                    "missing_columns": missing[:40]}
    return ended(COMPLETED, None, "Rows came back.")


def _note_read(ctx: ToolContext, portal: portals.Portal, args: RunArgs, steps: list[dict[str, Any]],
               retrieval: dict[str, Any], code: str | None = None) -> None:
    """Keep what the read came to in this PC's ledger: for a saved script, and for each mapped report read by the way
    its map keeps. A report that own steps only looked at gets nothing here, except a refusal of access, which is
    about the person and not the route."""
    ledger = ctx.services.ledger
    if ledger is None:
        return
    outcome, kind = str(retrieval["outcome"]), retrieval.get("kind")
    approach = _approach(args, steps)
    if args.script:
        ledger.record(portal.id, f"script:{args.script}", outcome, kind, code, approach)
    for report in _named_reports(ctx, portal.id, steps, args.script):
        ledger.record(portal.id, f"report:{report['id']}", outcome, kind, code, approach)
    if not args.script and kind == failures.AUTHORIZATION:
        for found in _mapped_routes(ctx, portal.id, steps):
            ledger.record(portal.id, f"report:{found['report']}", outcome, kind, code, approach)


def _tried(ctx: ToolContext, portal: portals.Portal, args: RunArgs, steps: list[dict[str, Any]]) -> str:
    """The approaches already tried on what this read is of, from the ledger: said after a failure so the next try is
    another way, not the same one again."""
    ledger = ctx.services.ledger
    if ledger is None:
        return ""
    targets = ([f"script:{args.script}"] if args.script else []) + [
        f"report:{r['id']}" for r in _named_reports(ctx, portal.id, steps, args.script)]
    lines = []
    for target in targets:
        entry = ledger.entry(portal.id, target) or {}
        tried = [a for a in entry.get("attempts") or [] if isinstance(a, dict) and a.get("outcome") != COMPLETED][-4:]
        if len(tried) > 1:
            lines.append(f"{target.split(':', 1)[1]}: " + "; ".join(
                f"{a.get('approach')} → {a.get('kind') or a.get('outcome')} ({str(a.get('at') or '')[:10]})" for a in tried))
    return (" Tried so far, without rows: " + " | ".join(lines) + ". Choose a way that is not on this list.") if lines else ""


def run(ctx: ToolContext, args: RunArgs) -> dict[str, Any]:
    portal = _portal(ctx, args.system)
    steps, params = _steps(ctx, args, portal)
    mapped = [] if args.script else _mapped_routes(ctx, portal.id, steps)
    _refuse_own_reads(ctx, portal, steps, mapped)
    browser = ctx.services.portals.for_user(ctx.identity.id)  # type: ignore[union-attr]
    try:
        result = browser.execute(portal, steps, params)
    except PortalError as error:
        kind = failures.kind_of(error.code, error.message)
        failure_code = failures.code_of(error.code, error.message, kind)
        _note_read(ctx, portal, args, steps, {"outcome": BLOCKED_READ if kind == failures.AUTHORIZATION else FAILED,
                                              "kind": kind}, error.code)
        if args.script:
            _note_script_run(ctx, portal.id, args.script, {"outcome": FAILED, "kind": kind, "failure_code": failure_code},
                             [], error.code)
        detail = getattr(error, "detail", None) or {}
        done = detail.get("steps") or {}
        structured = {**execution.of_error(error.code, error.message, intent=args.intent, recovery=detail.get("recovery")),
                      "steps": len(steps), "completed_steps": int(done.get("completed") or 0),
                      **({"failed_step": done["failed"]} if done.get("failed") else {})}
        hint = (f" {MAPPED_NOTE} " + "; ".join(
            f"{m['report']}: " + (f"script {m['script']}" if m.get("script") else "its proven request") for m in mapped)
            if mapped else "") + _script_hint(ctx, portal, args) + _tried(ctx, portal, args, steps)
        raise ToolError(error.code, portals.scrub(error.message) + hint, {
            "execution": structured, **({"readiness": detail["readiness"]} if detail.get("readiness") else {})}) from None
    retrieved = ctx.services.now().isoformat()
    evidence_ids: list[str] = []
    shown_outputs = []
    tables: list[tuple[list[str], int]] = []
    problems: list[validation.Finding] = []
    qualified: list[validation.Finding] = []
    values = 0
    page = result.get("page", {})
    for output in result["outputs"]:
        value = output.pop("value", None)
        readable = output["action"] in ("evaluate", "read_table", "request")
        table = portals.table_from(value) if readable else None
        # What the reply is, before it is kept (validation.py): an error is never evidence; a description, a report
        # still running and one page of several are kept and said to be that.
        found = validation.inspect(value, table) if readable else None
        if found is not None and found.what == validation.ERROR:
            problems.append(found)
            output["reply_problem"] = found.said
            output["failure_code"] = found.code
            output["not_evidence"] = "This reply is an error, not data: it is not recorded as evidence and cannot be cited."
            if value is not None:
                output["value"] = _cap_value(portals.redact_json(value))
            shown_outputs.append(output)
            continue
        if found is not None:
            qualified.append(found)
            output["what"] = found.public()
        if table is None:
            if value is not None:
                output["value"] = _cap_value(value)
            # Anything else a script read is evidence too, as (key, value) rows, so it can be cited as it is.
            pairs = portals.key_values(portals.redact_json(value)) if readable and value is not None else None
            if pairs is not None:
                columns, rows, total = pairs
                values += 1
                rows = portals.redact_rows(columns, [[portals.plain_cell(c) for c in row] for row in rows])
                evidence_id = _record(ctx, portal, args, steps, output, page, columns, rows, total, retrieved,
                                      note=_evidence_note(found))
                evidence_ids.append(evidence_id)
                output.update({"evidence_id": evidence_id, "cite_as": f"[{evidence_id}]", "total_rows": total,
                               "evidence_note": "Recorded as evidence as it is (key/value rows): cite it, no need to "
                                                "return it again as a table."})
            shown_outputs.append(output)
            continue
        columns, rows, total = table
        tables.append((columns, total))
        rows = portals.redact_rows(columns, [[portals.plain_cell(c) for c in row] for row in rows])
        evidence_id = _record(ctx, portal, args, steps, output, page, columns, rows, total, retrieved,
                              note=_evidence_note(found))
        evidence_ids.append(evidence_id)
        shown = rows[:args.max_rows]
        while shown and len(json.dumps(shown, default=str)) > MAX_TABLE_CHARS:
            shown = shown[:max(1, len(shown) * 2 // 3)]
        output.update({"evidence_id": evidence_id, "cite_as": f"[{evidence_id}]", "columns": columns, "rows": shown,
                       "row_count": len(shown), "total_rows": total, "truncated": len(shown) < total})
        if isinstance(value, dict):  # what the read says it read: the object, the answers it was given, its pages
            said = {k: value[k] for k in ("report", "answered", "paging", "instance") if isinstance(value.get(k), dict | list)}
            if said:
                output["read"] = _cap_value(portals.redact_json(said))
        shown_outputs.append(output)
    script = _find_script(ctx, portal.id, args.script) if args.script else None
    validated = (script or {}).get("validated")
    expected = [str(c) for c in validated.get("columns") or []] if isinstance(validated, dict) else None
    retrieval = _retrieval(result, tables, values, problems, expected, qualified)
    code = str((result.get("stopped") or {}).get("code") or "") or None
    _note_read(ctx, portal, args, steps, retrieval, code)
    done = result.get("steps") or {}
    structured = execution.of_retrieval(
        retrieval, intent=args.intent, steps=int(done.get("total") or len(steps)),
        completed_steps=int(done["completed"]) if "completed" in done else None, failed_step=done.get("failed"),
        failure_code=retrieval.get("failure_code"), recovery=result.get("recovery"), described=values > 0)
    data: dict[str, Any] = {"system": portal.id, "data_mode": "LIVE", "execution": structured, "retrieval": retrieval,
                            "outputs": shown_outputs,
                            "page": page,
                            "requests": result["log"]["requests"], "refused": result["log"]["blocked"],
                            "dialogs": result["log"]["dialogs"], "console_errors": result["log"]["console_errors"],
                            "source_text_policy": UNTRUSTED_NOTICE}
    if result.get("recovered"):
        data["recovered"] = result["recovered"]
    if result.get("readiness") and (result.get("recovery") or structured["status"] != execution.SUCCESS):
        data["readiness"] = result["readiness"]
    if args.script:
        columns = list(dict.fromkeys(c for found, _ in tables for c in found))
        promoted = _note_script_run(ctx, portal.id, args.script, retrieval, columns, code)
        if promoted:
            data["script_promoted"] = promoted
            data["map_changed"] = True
    elif retrieval["outcome"] == COMPLETED and args.steps:
        candidate = _keep_candidate(ctx, portal, args, tables)
        if candidate:
            data["candidate"] = candidate
    if retrieval["outcome"] != COMPLETED:
        tried = _tried(ctx, portal, args, steps)
        if tried:
            retrieval["tried"] = tried.strip()
    if evidence_ids:
        data["evidence_id"] = evidence_ids[0]
        data["evidence_ids"] = evidence_ids
    if "stopped" in result:
        data["stopped"] = {**result["stopped"], "message": portals.scrub(result["stopped"]["message"])
                           + _script_hint(ctx, portal, args)}
    if mapped:
        data["mapped_reports"] = mapped
        data["mapped_note"] = MAPPED_NOTE
    data["dialogs"] = [portals.scrub(d) for d in data["dialogs"]]
    data["console_errors"] = [portals.scrub(c) for c in data["console_errors"]]
    return data


def _script_hint(ctx: ToolContext, portal: portals.Portal, args: RunArgs) -> str:
    """For a saved script that failed part-way: its parameters with the values it was saved with, so the next try
    corrects a value's format rather than leaving the script."""
    script = _find_script(ctx, portal.id, args.script) if args.script else None
    params = _each_param(_script_params(script)) if script else ""
    return (f" The script's parameters, with the values it was saved with: {params}. Check each value you gave has its "
            "example's format, then run the script again." if params else "")


def _evidence_note(found: validation.Finding | None) -> str | None:
    """What an evidence item is when it is not plain rows: said on the item itself, so a citation cannot pass a
    description or a part off as the data."""
    if found is None:
        return None
    return {validation.METADATA: "A description of the report (its definition, prompts or layout), not business rows.",
            validation.PENDING: "The report was still running: this is its status, not its rows.",
            validation.PARTIAL_PAGES: "Part of the result: " + found.said + "."}.get(found.what)


def _record(ctx: ToolContext, portal: portals.Portal, args: RunArgs, steps: list[dict[str, Any]], output: dict[str, Any],
            page: dict[str, Any], columns: list[str], rows: list[list[Any]], total: int, retrieved: str,
            note: str | None = None) -> str:
    kept = rows[:MAX_EVIDENCE_ROWS]
    request = {"steps": steps, "script_name": args.script, "params": {p.name: p.value for p in args.params},
               "page": page.get("url"), "page_title": page.get("title"), "step": output["step"]}
    digest = portals.digest({"request": request, "rows": kept})
    title = (args.title or output.get("name") or page.get("title") or f"{portal.name} page").strip()[:160]
    warnings = [f"{len(kept)} of {total} rows are kept as evidence."] if total > len(kept) else []
    if note:
        warnings.append(note)
    return ctx.recorder.add_evidence({
        "tool": "portal_run", "system": portal.id, "system_name": portal.name,
        "report_id": f"{portal.id}-web-{digest[:12]}", "report_name": title,
        "folder_path": [page.get("title")] if page.get("title") else [],
        "data_mode": "LIVE", "connector_status": "BROWSER_SESSION", "request": request,
        "columns": portals.column_types(columns, kept), "rows": kept, "total_rows": total, "truncated": total > len(kept),
        "as_of": retrieved, "retrieved_at": retrieved, "digest": digest, "warnings": warnings,
        "access_note": f"Read from {portal.name} in the person's own signed-in Wizard browser; not verified.",
        "caveats": [], "locator": {"system": portal.id, "report_id": f"{portal.id}-web-{digest[:12]}",
                                   "open_url": page.get("url")},
    })


def _note_script_run(ctx: ToolContext, system: str, name: str, retrieval: dict[str, Any], columns: list[str],
                     code: str | None = None) -> dict[str, Any] | None:
    """After a run of a saved script: what it came to is kept on this PC's copy (last_run), and last_ok moves only
    when the run returned its rows. The owner's audit (14 Dec 2026): last_ok used to move on every run that did not
    raise, also one that stopped part-way, met a sign-in page or answered an error, so a broken script looked healthy.
    A run that returned rows validates this version; a validated version that is new to the shared map (a candidate, or
    ahead of the shared one) is promoted to it. Returns what was promoted, or None."""
    saved = _saved(ctx)
    local = next((s for s in saved if s.get("system") == system and s.get("name") == name), None)
    maps = ctx.services.portal_maps
    shared = maps.script(system, name) if maps is not None else None
    state = mapping_health.sync_state(local, shared)
    ok = retrieval["outcome"] == COMPLETED
    moment = ctx.services.now().strftime("%Y-%m-%dT%H:%M:%S")
    promoted = None
    if local is not None and state == STALE_COPY and shared is not None:  # the shared version ran: this PC takes it
        saved = [s for s in saved if s is not local]
        saved.append({"system": system, **{k: shared[k] for k in ("name", "description", "steps", "params", "version",
                                                                  "validated") if k in shared},
                      "saved": moment[:10], "last_ok": moment[:10] if ok else None,
                      "promoted": shared.get("digest") or mapping_health.script_digest(shared)})
        _write(ctx, saved)
        return None
    if local is not None and _runs_local(ctx, state):  # this PC's copy is the one that ran
        local["last_run"] = {"at": moment, "outcome": retrieval["outcome"],
                             **({"kind": retrieval["kind"]} if retrieval.get("kind") else {}), **({"code": code} if code else {})}
        # An attempt, a success and a failure are three different dates (owner, 14 Dec 2026): a script that ran is not
        # a script that returned its rows. An empty answer is neither: it counts as no failure and resets nothing.
        local["last_attempt"] = moment
        if ok:
            local["last_success"] = local["last_validated"] = moment
            local["consecutive_failures"] = 0
            local.pop("failure_category", None)
        elif retrieval["outcome"] != EMPTY:
            category = str(retrieval.get("failure_code") or failures.CODE_OF_KIND.get(str(retrieval.get("kind")), failures.UNKNOWN_ERROR))
            local["last_failure"] = {"at": moment, "outcome": retrieval["outcome"], "failure_code": category}
            local["failure_category"] = category
            local["consecutive_failures"] = int(local.get("consecutive_failures") or 0) + 1
        if ok:
            digest = mapping_health.script_digest(local)
            local["last_ok"] = moment[:10]
            local["validated"] = {"at": moment, "digest": digest, "rows": retrieval.get("rows"), "columns": columns[:400]}
            if maps is not None and state in (LOCAL_ONLY, AHEAD):
                try:
                    entry = maps.keep_script(system, local, local["validated"])
                    local["promoted"], local["version"] = digest, entry["version"]
                    promoted = {"script": name, "version": entry["version"],
                                "note": f"This run returned rows, so version {entry['version']} of '{name}' is now in the "
                                        "shared map: every PC with the map runs it."}
                except portal_map.MapError:
                    pass
        _write(ctx, saved)
    return promoted


def _write(ctx: ToolContext, saved: list[dict[str, Any]]) -> None:
    _write_json(_scripts_file(ctx), saved)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


# Candidates: reads that worked, kept so they can become scripts ------------------------------------------------------
def _candidates_file(ctx: ToolContext) -> Path:
    assert ctx.services.portals is not None
    return ctx.services.portals.for_user(ctx.identity.id).root / "candidates.json"


def _candidates(ctx: ToolContext) -> list[dict[str, Any]]:
    try:
        value = json.loads(_candidates_file(ctx).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    found = [c for c in value if isinstance(c, dict) and c.get("id")] if isinstance(value, list) else []
    return sorted(found, key=lambda c: (-int(c.get("uses") or 1), str(c.get("last") or "")))


def _keep_candidate(ctx: ToolContext, portal: portals.Portal, args: RunArgs, tables: list[tuple[list[str], int]]) -> dict[str, Any] | None:
    """A read with the question's own steps returned rows: its steps are kept on this PC as a candidate, as they were
    given (with their {{name}} / P.name parameters, before the values were filled in), so the same read need not be
    worked out again. A candidate is not a script: it becomes one with portal_save_script, and reaches the shared map
    only after a run of that script returned rows. No rows are kept, only the steps, the columns and a count."""
    raw = [step.model_dump(exclude_none=True) for step in args.steps or []]
    if not any(step.get("action") in ("evaluate", "request", "read_table") for step in raw):
        return None
    text = json.dumps(raw, sort_keys=True, ensure_ascii=False)
    names = [p.name for p in args.params]
    used = [name for name in names if f"{{{{{name}}}}}" in text or re.search(rf"\bP\.{name}\b", text)]
    digest = portals.digest({"system": portal.id, "steps": raw})
    moment = ctx.services.now().strftime("%Y-%m-%dT%H:%M:%S")
    kept = _candidates(ctx)
    found = next((c for c in kept if c.get("digest") == digest), None)
    if found is None:
        found = {"id": f"c-{digest[:8]}", "digest": digest, "system": portal.id, "steps": portal_map.clean(raw),
                 "first": moment, "uses": 0}
        kept.append(found)
    found.update(title=(args.title or found.get("title") or "")[:160], uses=int(found.get("uses") or 0) + 1, last=moment,
                 params=[{"name": p.name, "example": p.value} for p in args.params if p.name in used],
                 parameterized=bool(used), columns=list(dict.fromkeys(c for columns, _ in tables for c in columns))[:200],
                 rows=sum(total for _, total in tables))
    kept.sort(key=lambda c: str(c.get("last") or ""), reverse=True)
    try:
        _write_json(_candidates_file(ctx), kept[:MAX_CANDIDATES])
    except OSError:
        return None
    return {"id": found["id"], "times_it_worked": found["uses"], "parameterized": found["parameterized"],
            "note": "This read returned rows; its steps are kept on this PC as a candidate. If it will be asked again, "
                    f"save it: portal_save_script(system='{portal.id}', candidate='{found['id']}', name=..., "
                    "description=...)" + ("." if used else ", after giving its filter values as {{name}} parameters "
                                          "(steps with the values as placeholders, params with an example each).")}


def save_script(ctx: ToolContext, args: SaveArgs) -> dict[str, Any]:
    portal = _portal(ctx, args.system)
    steps = [s.model_dump(exclude_none=True) for s in args.steps or []]
    params = [{"name": p.name, "example": p.value} for p in args.params]
    if not steps:
        found = next((c for c in _candidates(ctx) if c.get("id") == args.candidate and c.get("system") == portal.id), None)
        if found is None:
            raise ToolError("not_found", f"No candidate '{args.candidate}' for {portal.name} on this PC; portal_guide "
                                         "lists them. Give the steps instead.")
        steps = found["steps"]
        params = params or [p for p in found.get("params") or [] if isinstance(p, dict)]
    local, shared = _script_copies(ctx, portal.id, args.name)
    saved = [s for s in _saved(ctx) if not (s.get("system") == portal.id and s.get("name") == args.name)]
    if len(saved) >= MAX_SAVED:
        raise ToolError("too_many_scripts", f"{MAX_SAVED} scripts are saved already; reuse one.")
    entry: dict[str, Any] = {"system": portal.id, "name": args.name, "description": args.description, "steps": steps,
                             "params": params, "saved": time.strftime("%Y-%m-%d"), "last_ok": None}
    digest = mapping_health.script_digest(entry)
    shared_digest = (shared.get("digest") or mapping_health.script_digest(shared)) if shared else None
    if local is not None and mapping_health.script_digest(local) == digest:
        # Reworded, not changed: its version, its last good run and its validation stay.
        entry.update({k: local[k] for k in ("version", "promoted", "validated", "last_ok", "last_run", "last_attempt",
                                            "last_success", "last_validated", "last_failure", "failure_category",
                                            "consecutive_failures") if k in local})
    else:
        earlier = max(int((local or {}).get("version") or 0), int((shared or {}).get("version") or (1 if shared else 0)))
        entry["version"] = earlier + 1
        # What this version starts from: the shared version this PC had (so it is ahead of it), or the shared map's
        # as it is now when this PC had no copy.
        entry["promoted"] = (local or {}).get("promoted") if local is not None else shared_digest
    saved.append(entry)
    _write(ctx, saved)
    state = mapping_health.sync_state(entry, shared)
    note = {
        IN_SYNC: "It is the shared map's version too.",
        LOCAL_ONLY: "It is a candidate on this PC. Run it once with real values: when that run returns rows, Wizard "
                    "promotes it to the portal's shared map, which every PC reads.",
        AHEAD: f"It is ahead of the shared map's version {(shared or {}).get('version') or 1}. Run it once with real "
               "values: when that run returns rows, Wizard promotes it.",
        STALE_COPY: SYNC_WORDS[STALE_COPY] + ".",
        CONFLICT: "The shared map holds another version changed since this PC last had it, and that one runs. In a "
                  "mapping run or a task, choose with portal_script_sync(name, keep).",
    }[state]
    return {"saved": args.name, "system": portal.id, "version": entry["version"], "sync": state, "in_map": state == IN_SYNC,
            "note": f"Run it with portal_run(system='{portal.id}', script='{args.name}', params=[...]). {note}"}


def script_sync(ctx: ToolContext, args: ScriptSyncArgs) -> dict[str, Any]:
    """How every saved script of a portal stands on this PC against the shared map, and, in a mapping run, the choice
    between two versions that were changed apart."""
    portal = _portal(ctx, args.system)
    maps = _maps(ctx)
    if args.name and args.keep:
        return _resolve_script(ctx, portal, args.name, args.keep)
    shared = {str(s["name"]): s for s in maps.load(portal.id).get("scripts") or [] if isinstance(s, dict) and s.get("name")}
    local = {str(s["name"]): s for s in _saved(ctx) if s.get("system") == portal.id and s.get("name")}
    named = {str(r["script"]): r["id"] for r in maps.load(portal.id)["reports"] if r.get("script")}
    listed = [{"name": name, **_script_standing(local.get(name), shared.get(name)),
               **({"report": named[name]} if name in named else {})} for name in sorted(set(local) | set(shared))]
    missing = [{"name": name, "report": report} for name, report in sorted(named.items())
               if name not in local and name not in shared]
    counts: dict[str, int] = {}
    for item in listed:
        counts[item["sync"]] = counts.get(item["sync"], 0) + 1
    return {"system": portal.id, "scripts": listed, "counts": counts,
            "missing": missing,
            "missing_note": "Reports that name a script saved nowhere: save it under that name (portal_save_script) and "
                            "run it once, or read the report with its request." if missing else None,
            "what_the_states_mean": SYNC_WORDS}


def _resolve_script(ctx: ToolContext, portal: portals.Portal, name: str, keep: str) -> dict[str, Any]:
    if not _mapping(ctx):
        raise ToolError("task_only", "Choosing between two versions of a script is mapping work: it runs in a task or a "
                                     "Map run (Settings → Portals). In a question the shared version runs.")
    local, shared = _script_copies(ctx, portal.id, name)
    if local is None or shared is None:
        raise ToolError("not_found", f"'{name}' is not saved both on this PC and in the shared map: nothing to choose.")
    state = mapping_health.sync_state(local, shared)
    if state not in (CONFLICT, STALE_COPY):
        raise ToolError("invalid_arguments", f"'{name}' is {state}: {SYNC_WORDS[state]}. Nothing to choose.")
    saved = [s for s in _saved(ctx) if not (s.get("system") == portal.id and s.get("name") == name)]
    if keep == "shared":
        digest = shared.get("digest") or mapping_health.script_digest(shared)
        saved.append({"system": portal.id, **{k: shared[k] for k in ("name", "description", "steps", "params", "version",
                                                                     "validated") if k in shared},
                      "saved": time.strftime("%Y-%m-%d"), "last_ok": None, "promoted": digest})
        _write(ctx, saved)
        return {"system": portal.id, "script": name, "kept": "shared", "version": shared.get("version") or 1,
                "note": "This PC now has the shared map's version."}
    digest = mapping_health.script_digest(local)
    validated = local.get("validated")
    if not (isinstance(validated, dict) and validated.get("digest") == digest):
        raise ToolError("invalid_arguments", f"This PC's version of '{name}' has not returned rows in a run yet, so it "
                                             "is not promoted over the shared one. Run it once in this run "
                                             f"(portal_run(system='{portal.id}', script='{name}', params=[...])): a "
                                             "mapping run runs this PC's version. Then choose again.")
    entry = _maps(ctx).keep_script(portal.id, local, validated)
    local.update(promoted=digest, version=entry["version"])
    saved.append(local)
    _write(ctx, saved)
    return {"system": portal.id, "script": name, "kept": "this_pc", "version": entry["version"], "map_changed": True,
            "note": f"This PC's version is now version {entry['version']} in the shared map."}


def _maps(ctx: ToolContext) -> portal_map.PortalMaps:
    if ctx.services.portal_maps is None:
        raise ToolError("portals_unavailable", "This Wizard keeps no portal maps (no portals are configured).")
    return ctx.services.portal_maps


def read_map(ctx: ToolContext, args: MapArgs) -> dict[str, Any]:
    portal = _portal(ctx, args.system)
    maps = _maps(ctx)
    data: dict[str, Any] = {"system": portal.id, "source_text_policy": UNTRUSTED_NOTICE}
    if args.report:
        found = maps.report(portal.id, args.report)
        if found is None:
            raise ToolError("not_found", f"No report '{args.report}' in the {portal.name} map; portal_map(find=...) searches it.")
        data["report"] = _with_scripts(ctx, portal.id, [found], full=True)[0]
    elif args.topic:
        found = maps.topic(portal.id, args.topic)
        if found is None:
            raise ToolError("not_found", f"No topic '{args.topic}' in the {portal.name} map.")
        data["topic"] = found
    elif args.find:
        data["reports"] = _with_scripts(ctx, portal.id, maps.find(portal.id, args.find))
        if not data["reports"]:
            data["note"] = "Nothing in the map matches: explore the portal (portal_guide), then save what you find."
    elif args.todo:
        data["todo"] = maps.todo(portal.id)
        data["counts"] = maps.counts(maps.load(portal.id))
        mine = _local_script_names(ctx, portal.id)
        data["maturity"] = mapping_health.count_states(m["state"] for m in maps.maturities(portal.id, mine).values())
        data["frontier"] = maps.frontier(portal.id, scripts=mine)
        data["frontier_note"] = ("Where mapping goes on: the reports below verified, the nearest to it first, each with "
                                 "the step that moves it up. A maturity state is worked out from what Wizard recorded "
                                 "(what was read, run and proven), not from a status you write.")
        unrouted = len(maps.unrouted(maps.load(portal.id)))
        unviewed = len(maps.unviewed(maps.load(portal.id)))
        if unviewed:
            data["to_configure"] = maps.to_configure(portal.id)
            data["to_configure_left"] = unviewed
            data["to_configure_note"] = ("Mapped reports whose options beyond the default view were never explored. Open "
                                         "each, explore its configuration gear and every other option, and save its "
                                         "views with portal_map_save (an empty list when it has none).")
        if unrouted:
            data["to_route"] = maps.to_route(portal.id)
            data["to_route_left"] = unrouted
            data["to_route_note"] = ("Mapped reports that do not say yet what they are for. Route them first with "
                                     "portal_map_route, a batch at a time; it changes nothing else in the map.")
    else:
        data.update(maps.summary(portal.id))
    return data


def _script_known(ctx: ToolContext, system: str, name: str) -> bool:
    return _find_script(ctx, system, name) is not None


def _local_script_names(ctx: ToolContext, system: str) -> set[str]:
    return {str(s["name"]) for s in _saved(ctx) if s.get("system") == system and s.get("name")}


def _with_scripts(ctx: ToolContext, system: str, reports: list[dict[str, Any]], full: bool = False) -> list[dict[str, Any]]:
    """Reports as a question reads them: each with its maturity (the state, and with `full` the evidence for it), and
    one whose script is saved neither on this PC nor in the map says so, so the question reads it with its request or
    open steps instead of trying the script."""
    out = []
    mine = _local_script_names(ctx, system)
    for report in reports:
        maturity = _maps(ctx).maturity(system, report, mine)
        report = {**report, "maturity": maturity if full else maturity["state"]}
        name = report.get("script")
        if name and not _script_known(ctx, system, str(name)):
            report = {**report, "script_missing": f"The script '{name}' is not saved on this PC or in the map: read this "
                                                  "report with its request or open steps, and save the steps that work "
                                                  "with portal_save_script under that name."}
        out.append(report)
    return out


def _check_definitions(ctx: ToolContext, reports: list[MapReport] | list[MapRoute]) -> None:
    unknown = sorted({d for r in reports for d in r.definitions or [] if d not in ctx.services.knowledge.by_id})
    if unknown:
        raise ToolError("unknown_note", f"No knowledge note with id {', '.join(unknown)}. Find note ids with "
                                        "wizard_lookup_definitions or wizard_browse_knowledge, or leave definitions out.")


# A sentence saying a report lacks something: refused in the map (owner's task run of 3 Nov 2026 wrote that the daily
# sell-out report had no account breakdown, which it has three levels deep in its Configuration). What was not found
# is unknown; a sentence that says what it needs ("only after", "until") is a description, not a claim of absence.
ABSENCE = re.compile(r"\b(does not|doesn't|do not|don't|cannot|can't|can not|has no|have no|lacks?|without|missing|"
                     r"no)\b[^.;\n]{0,60}?\b(breakdown|dimension|account|operator|customer|retailer|carrier|orgsales|"
                     r"org sales)s?\b", re.IGNORECASE)
# A sentence that says what a choice needs, what was not found yet, or how rows look describes; it claims no absence.
CONDITIONAL = re.compile(r"\b(until|unless|only (when|after|if|once)|before|first|by default|default view|not yet|"
                         r"found yet|rows?)\b", re.IGNORECASE)


def _absence_claims(value: Any) -> list[str]:
    """Sentences in a report's map entry that say it lacks a breakdown."""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, str):
            for sentence in re.split(r"(?<=[.;!?])\s+|\n", node):
                if ABSENCE.search(sentence) and not CONDITIONAL.search(sentence):
                    found.append(sentence.strip()[:200])
        elif isinstance(node, dict):
            for key, child in node.items():
                if key not in ("url", "body", "headers", "open", "script", "id", "menu_id", "path", "requests", "requires"):
                    walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(value)
    return found


def _refuse_absence(reports: list[dict[str, Any]]) -> None:
    claims = [f"{r['id']}: \"{c}\"" for r in reports for c in _absence_claims(r)]
    if claims:
        raise ToolError("unproven_absence",
                        "The map does not keep that a report lacks a breakdown: a choice nobody found is unknown, not "
                        "absent (a report's Configuration can hold it several levels deep). Write what you looked at and "
                        "did not find yet (\"no account found yet in Configuration > Sales after opening every group\"), "
                        "or leave it out. Refused: " + "; ".join(claims[:5]))


def _unproven(ctx: ToolContext, system: str, reports: list[dict[str, Any]]) -> list[str]:
    """Keep proof Wizard's own: a request keeps verified only when it is the one portal_prove_request proved; a report
    is mapped only with a proven request (else it is saved as partial). Returns the warnings."""
    maps = _maps(ctx)
    warnings = []
    for report in reports:
        proven = {(q.get("url"), q.get("method") or "POST", q.get("body")): q for q in maps.proven(system, report["id"])}
        requests = report.get("requests")
        if requests is not None:
            kept = []
            for request in requests:
                key = (request.get("url"), request.get("method") or "POST", request.get("body"))
                if key in proven:
                    kept.append({**request, "verified": True, "proven": proven[key]["proven"]})
                else:
                    if request.get("verified"):
                        warnings.append(f"{report['id']}: request {request.get('name')} kept as not verified: prove it "
                                        "with portal_prove_request")
                    kept.append({**request, "verified": False})
            # Proven requests stay unless they are given again: a save never drops Wizard's proof.
            given = {(q.get("url"), q.get("method") or "POST", q.get("body")) for q in kept}
            kept += [q for key, q in proven.items() if key not in given]
            report["requests"] = kept
        if report.get("status") == "mapped" and not (proven or any(q.get("proven") for q in report.get("requests") or [])):
            report["status"] = "partial"
            warnings.append(f"{report['id']}: saved as partial: a report is mapped once Wizard proved one of its data "
                            "requests (portal_prove_request)")
    return warnings


def save_map(ctx: ToolContext, args: MapSaveArgs) -> dict[str, Any]:
    portal = _portal(ctx, args.system)
    if args.overview is None and not (args.topics or args.reports or args.remove):
        raise ToolError("invalid_arguments", "Give an overview, topics, reports or report ids to remove.")
    _check_definitions(ctx, args.reports)
    reports = [r.model_dump(exclude_none=True) for r in args.reports]
    _refuse_absence(reports)
    proof_warnings = _unproven(ctx, portal.id, reports)
    try:
        result = _maps(ctx).save(portal.id, overview=args.overview, topics=[t.model_dump() for t in args.topics],
                                 reports=reports, remove=args.remove, note=args.note)
    except portal_map.MapError as error:
        raise ToolError("map_full", str(error)) from None
    unsaved = sorted({r.script for r in args.reports if r.script and not _script_known(ctx, portal.id, r.script)})
    waiting = sorted({r.script for r in args.reports if r.script and r.script not in unsaved
                      and _maps(ctx).script(portal.id, r.script) is None})
    kept = result.pop("kept_verified", [])
    warnings = proof_warnings + ([f"Not saved as scripts yet: {', '.join(unsaved)}. Save each with portal_save_script "
                                  "under that name, or the report names a script no PC can run."] if unsaved else []) + (
        [f"Only on this PC so far: {', '.join(waiting)}. Run each once with real values: Wizard promotes a script to "
         "the shared map when a run of it returns rows."] if waiting else []) + (
        ["Wizard verified these, so this save did not lower them: " + "; ".join(kept) + ". A verified report goes stale "
         "by itself when its reads stop working; it is not removed or marked failed by a save."] if kept else [])
    return {"system": portal.id, **result,
            **({"warning": " ".join(warnings)} if warnings else {}),
            "note": f"Saved in the {portal.name} map on this PC; Wizard publishes it to the knowledge base after this run "
                    "when this PC has the knowledge base's write token."}


def route_map(ctx: ToolContext, args: MapRouteArgs) -> dict[str, Any]:
    portal = _portal(ctx, args.system)
    _check_definitions(ctx, args.reports)
    _refuse_absence([r.model_dump(exclude_none=True) for r in args.reports])
    try:
        result = _maps(ctx).route(portal.id, [r.model_dump(exclude_none=True) for r in args.reports], note=args.note)
    except portal_map.MapError as error:
        raise ToolError("invalid_arguments", str(error)) from None
    return {"system": portal.id, **result,
            "note": "Only the routing changed: use_for, not_for, definitions, and a summary where there was none."
                    + (" These kept their own summary: " + ", ".join(result["summary_kept"]) + "." if result["summary_kept"] else "")}


# A request step's reply, summed up for a proof: every dataset with its columns and row count, the portal's own error
# code and message, and the biggest dataset's rows (kept as evidence, to cite and to check against an export).
PROOF_SCRIPT = """
const d = (R.data && typeof R.data === 'object') ? R.data : {};
const p = d.parameters || {};
const sets = {};
if (d.datasets) for (const [n, t] of Object.entries(d.datasets)) sets[n] = t;
else {
  const src = d.json && typeof d.json === 'object' ? d.json : d;
  const found = Array.isArray(src) ? [['rows', src]] : Object.entries(src);
  for (const [k, v] of found) if (Array.isArray(v) && v.length && v[0] && typeof v[0] === 'object') {
    const cols = Object.keys(v[0]); sets[k] = {columns: cols, rows: v.map(o => cols.map(c => o[c]))}; }
}
const name = c => (typeof c === 'string' ? c : (c && (c.id || c.name || c.key)) || String(c));
const summary = Object.entries(sets).map(([n, t]) => ({name: n, columns: (t.columns || []).map(name), rows: (t.rows || []).length}));
const big = summary.slice().sort((a, b) => b.rows - a.rows)[0];
return {status: R.status, error_code: p.ErrorCode === undefined ? null : p.ErrorCode, error_msg: p.ErrorMsg || null,
        datasets: summary, dataset: big ? big.name : null, columns: big ? big.columns : [],
        rows: big ? sets[big.name].rows : [], total_rows: big ? big.rows : 0};
"""


def prove_request(ctx: ToolContext, args: ProveArgs) -> dict[str, Any]:
    """Wizard itself sends the request twice, with the values given and with one changed, and keeps it as proven only
    when both answers are clean and alike in shape (the same datasets and columns) and the changed value changed the
    rows. Gemini's own account of a request never marks it verified."""
    portal = _portal(ctx, args.system)
    maps = _maps(ctx)
    template = args.request.model_dump(exclude_none=True)
    template.pop("verified", None)
    first, second = ({p.name: p.value for p in values} for values in (args.first, args.second))
    if first == second:
        raise ToolError("invalid_arguments", "first and second must differ in at least one value.")
    steps = []
    for values in (first, second):
        url, body = _fill(template["url"], values), _fill(template.get("body") or "", values) or None
        left = sorted(set(re.findall(r"\{\{([a-z][a-z0-9_]{0,39})\}\}", f"{url} {body or ''}")))
        if left:
            raise ToolError("invalid_arguments", f"No value for {', '.join(left)}: give it in first and second.")
        step = {"action": "request", "url": url, "method": template.get("method") or ("POST" if body else "GET"),
                "script": PROOF_SCRIPT, "timeout_ms": 120_000}
        if body:
            step["body"] = body
        if template.get("headers"):
            step["headers"] = template["headers"]
        steps.append(step)
    browser = ctx.services.portals.for_user(ctx.identity.id)  # type: ignore[union-attr]
    try:
        result = browser.execute(portal, steps, {})
    except PortalError as error:
        raise ToolError(error.code, error.message) from None
    replies = [o.get("value") for o in result.get("outputs", [])]
    problems = []
    if "stopped" in result or len(replies) < 2 or not all(isinstance(r, dict) for r in replies):
        problems.append(str((result.get("stopped") or {}).get("message") or "a request did not answer"))
    else:
        for label, reply in zip(("first", "second"), replies, strict=True):
            if reply.get("status") != 200:
                problems.append(f"the {label} reply's status is {reply.get('status')}")
            try:
                failed = reply.get("error_code") is not None and int(reply["error_code"]) < 0
            except (TypeError, ValueError):
                failed = False
            if failed:
                problems.append(f"the portal refused the {label} request: {reply.get('error_code')} {reply.get('error_msg') or ''}".strip())
        shapes = [[(d["name"], tuple(d["columns"])) for d in r.get("datasets") or []] for r in replies]
        if not problems and shapes[0] != shapes[1]:
            problems.append("the two replies hold different datasets or columns")
        if not problems and not replies[0].get("total_rows"):
            problems.append("the first reply has no rows: use values that have data (the ones the screen showed)")
        if not problems and portals.digest(replies[0].get("rows")) == portals.digest(replies[1].get("rows")):
            problems.append("the changed value did not change the rows: it may not be the filter, or both values hold the "
                            "same data")
    retrieved = ctx.services.now().isoformat()
    evidence = []
    run_args = RunArgs(system=portal.id, title=f"{args.report}: {template.get('name')}")
    for index, reply in enumerate(replies):
        if isinstance(reply, dict) and reply.get("columns"):
            columns = [str(c) for c in reply["columns"]][:portals.MAX_TABLE_COLUMNS]
            rows = portals.redact_rows(columns, [[portals.plain_cell(c) for c in (row[:len(columns)] if isinstance(row, list) else [])]
                                                 for row in reply.get("rows") or []])
            output = {"step": index + 1, "action": "request"}
            evidence.append(_record(ctx, portal, run_args, [steps[index]], output, result.get("page", {}), columns, rows,
                                    int(reply.get("total_rows") or len(rows)), retrieved))
    summary = [{"values": values, "status": r.get("status") if isinstance(r, dict) else None,
                "datasets": r.get("datasets") if isinstance(r, dict) else None,
                "rows": r.get("total_rows") if isinstance(r, dict) else None}
               for values, r in zip((first, second), replies + [None] * (2 - len(replies)), strict=False)]
    if problems:
        return {"system": portal.id, "report": args.report, "proven": False, "problems": problems, "replies": summary,
                "evidence_ids": evidence,
                "note": "Not kept as proven. Fix the request (its body, a parameter, the values) and prove it again."}
    proof = {"at": retrieved, "first": first, "second": second, "datasets": replies[0].get("datasets"),
             "rows_first": replies[0].get("total_rows"), "rows_second": replies[1].get("total_rows")}
    if maps.report(portal.id, args.report) is None:  # proved before it was saved: the proof starts its entry
        maps.save(portal.id, reports=[{"id": args.report, "status": "partial"}], note=f"{args.report}: a request proven")
    try:
        maps.prove(portal.id, args.report, template, proof)
    except portal_map.MapError as error:
        raise ToolError("not_found", str(error)) from None
    return {"system": portal.id, "report": args.report, "proven": True, "replies": summary, "evidence_ids": evidence,
            "cite_as": [f"[{e}]" for e in evidence],
            "note": f"Kept in the map as proven: request {template.get('name')} of {args.report}. The first reply is "
                    f"evidence {evidence[0] if evidence else '-'}."}


# What lists a portal's reports without clicking through its menus: each platform's own helper (portal_helpers.js).
DISCOVER = {"gscm": ("Nexacro", "return W.nexacro.menu();"),
            "asap": ("MicroStrategy", "return await W.mstr.reports();")}
MENU_ID = re.compile(r"^(menu_?id|pgm_?id|program_?id|scrn_?id|screen_?id|prog_?id|id)$", re.IGNORECASE)
MENU_NAME = re.compile(r"^(menu_?(nm|name)|pgm_?(nm|name)|program_?(nm|name)|scrn_?(nm|name)|name|title)$", re.IGNORECASE)
MENU_PARENT = re.compile(r"^((up|upper|parent|prnt|high|hi|p)_?(menu|pgm)?_?id|menu_?group_?id)$", re.IGNORECASE)
MENU_PAGE = re.compile(r"(url|path|form|page|xfdl)", re.IGNORECASE)


def _map_id(value: Any) -> str | None:
    text = re.sub(r"[^a-z0-9_.-]+", "-", str(value or "").strip().lower()).strip("-.")[:80]
    return text if re.match(MAP_ID, text) else None


def _menu_entries(system: str, value: Any) -> tuple[list[dict[str, Any]], str | None]:
    """A platform's menu, as its helper returned it, as report entries: (entries, why none could be read)."""
    if system == "asap":
        entries = []
        for item in value if isinstance(value, list) else []:
            if not (isinstance(item, dict) and item.get("id") and isinstance(item.get("path"), list) and _map_id(item["id"])):
                continue
            path = [str(part)[:200] for part in item["path"]][:8]
            entries.append({"id": _map_id(item["id"]), "menu_id": str(item["id"])[:120], "name": path[-1], "path": path})
        return entries, None if entries else "the menu request returned no reports"
    table = portals.table_from(value)
    if table is None:
        return [], "the menu helper returned no table"
    columns, rows, _ = table

    def column(pattern: re.Pattern[str]) -> int | None:
        return next((i for i, c in enumerate(columns) if pattern.match(str(c))), None)

    at_id, at_name, at_parent = column(MENU_ID), column(MENU_NAME), column(MENU_PARENT)
    at_page = next((i for i, c in enumerate(columns) if MENU_PAGE.search(str(c)) and i not in (at_id, at_name, at_parent)), None)
    if at_id is None or at_name is None:
        return [], ("Wizard could not tell which of the menu's columns hold the menu id and the name (" +
                    ", ".join(str(c) for c in columns[:30]) + "): list the reports with portal_map_save instead")
    by_id = {str(row[at_id]): row for row in rows if row[at_id] not in (None, "")}
    parents = {str(row[at_parent]) for row in rows if at_parent is not None and row[at_parent] not in (None, "")}
    entries = []
    for key, row in by_id.items():
        # A report is a menu entry that opens a page, or, without that column, one that is nobody's parent.
        leaf = bool(str(row[at_page] or "").strip()) if at_page is not None else key not in parents
        map_id = _map_id(key)
        if not leaf or map_id is None or not str(row[at_name] or "").strip():
            continue
        trail: list[str] = []
        seen: set[int] = set()
        current: list[Any] | None = row
        while current is not None and len(trail) < 8 and id(current) not in seen:
            seen.add(id(current))
            trail.insert(0, str(current[at_name] or "")[:200])
            current = by_id.get(str(current[at_parent])) if at_parent is not None else None
        entries.append({"id": map_id, "menu_id": key[:120], "name": trail[-1], "path": [p for p in trail if p]})
    return entries, None if entries else "the menu holds no entry that opens a report"


def discover(ctx: ToolContext, args: DiscoverArgs) -> dict[str, Any]:
    """List a portal's reports with the platform's own helper and add the ones the map does not hold yet."""
    portal = _portal(ctx, args.system)
    maps = _maps(ctx)
    if portal.id not in DISCOVER:
        raise ToolError("invalid_arguments", f"{portal.name} has no menu of reports to list this way. Its tables are "
                                             "found in the information catalog (portal_guide says how).")
    platform, script = DISCOVER[portal.id]
    browser = ctx.services.portals.for_user(ctx.identity.id)  # type: ignore[union-attr]
    steps = [{"action": "evaluate", "script": script, "timeout_ms": 120_000}]
    try:
        result = browser.execute(portal, steps, {})
    except PortalError as error:
        raise ToolError(error.code, portals.scrub(error.message)) from None
    outputs = result.get("outputs") or []
    value = outputs[0].get("value") if outputs else None
    if "stopped" in result or value is None:
        stopped = result.get("stopped") or {}
        raise ToolError(str(stopped.get("code") or "step_failed"), portals.scrub(str(
            stopped.get("message") or f"{portal.name}'s menu could not be read")) + " Open the portal's start page first "
            "(portal_run with a goto), then discover again. Nothing in the map was changed.")
    entries, problem = _menu_entries(portal.id, value)
    if not entries:
        return {"system": portal.id, "platform": platform, "discovered": 0, "note": f"Nothing was added: {problem}."}
    try:
        merged = maps.discover(portal.id, entries)
    except portal_map.MapError as error:
        raise ToolError("map_full", str(error)) from None
    table = portals.table_from([{"id": e["id"], "menu_id": e["menu_id"], "name": e["name"], "path": " > ".join(e["path"])}
                                for e in entries])
    evidence_id = None
    if table is not None:
        columns, rows, total = table
        evidence_id = _record(ctx, portal, RunArgs(system=portal.id, title=f"{portal.name} menu: its reports"), steps,
                              {"step": 1, "action": "evaluate"}, result.get("page", {}), columns, rows, total,
                              ctx.services.now().isoformat())
    return {"system": portal.id, "platform": platform, "listed": len(entries), "added": merged["added"][:60],
            "added_total": len(merged["added"]), "already_in_the_map": merged["known"],
            "details_filled_in": merged["filled"][:60], "no_longer_listed": merged["not_listed"][:40],
            "map_changed": bool(merged["added"] or merged["filled"]),
            **({"evidence_id": evidence_id, "cite_as": f"[{evidence_id}]"} if evidence_id else {}),
            "note": "New reports are in the map as discovered (status todo); what the map already held was left as it "
                    "is. A report the menu no longer lists is not removed: it may be outside this person's menu. "
                    "portal_map(todo=true) lists where mapping goes on."}


PORTAL_TOOLS = [
    ToolSpec("portal_guide",
             "How a company portal (ASAP, GSCM, the Big Data Portal: its information catalog, where tables are found, "
             "and Superset, where they are queried) works and how to read it with portal_run: its applications and "
             "addresses, its structure, where its data really comes from, the background data requests to call instead "
             "of clicking, the W.* JavaScript helpers, pitfalls, and the scripts saved for it on this PC. Read it "
             "before writing steps for a portal.", GuideArgs, guide, "portal", "knowledge"),
    ToolSpec("portal_run",
             "Read a company portal live, in the person's own signed-in Wizard browser (Chrome, in the background): "
             "your own steps (open pages, click, fill, wait, look around, read tables) and JavaScript evaluated in the "
             "page, where W.* helpers read Nexacro datasets, walk ASAP's menu, replay the portal's own data requests "
             "(W.requests, W.replay), search the Big Data Portal's information catalog and query Superset, and request "
             "steps that send a portal's data request straight from the browser with the person's session. Prefer the "
             "portal's data requests over clicking through screens, and the map's (portal_map) routes and saved scripts "
             "over exploring. Everything a step reads is recorded as evidence with an id such as E3 (a table, a "
             "{columns, rows} object or a list of objects, as its rows; anything else as key/value rows): cite it "
             "next to its numbers and lists. The "
             "result also lists the data requests the page made, with secrets removed. Wizard refuses saves, deletes, "
             "submissions, uploads, access requests, sign-outs and other hosts.", RunArgs, run, "portal", "source"),
    ToolSpec("portal_save_script",
             "Keep steps that worked as a named script for this person's portal, with parameters, so a later question "
             "runs it with portal_run(script=...) instead of exploring again (give the steps, or the id of a candidate "
             "portal_guide lists). It is saved on this PC as a new version and is a candidate until a run of it returns "
             "rows: Wizard then promotes that version to the portal's shared map. It changes nothing in the portal.",
             SaveArgs, save_script, "portal", "present"),
    ToolSpec("portal_script_sync",
             "How a portal's saved scripts stand on this PC against the shared map: each with its version and whether "
             "it is the same in both, a candidate only on this PC, ahead of the shared version, older than it, or in "
             "conflict (changed in both), plus the scripts that reports name and nobody saved. In a mapping run or a "
             "task, name and keep choose between two versions in conflict. It changes nothing in the portal.",
             ScriptSyncArgs, script_sync, "portal", "knowledge"),
    ToolSpec("portal_discover",
             "List every report of a portal from its own menu, without clicking through it (GSCM: the Nexacro menu "
             "dataset; ASAP: MicroStrategy's menu requests), and add the ones the map does not hold yet as discovered. "
             "What the map already holds is never changed or removed. Use it when a map lists no reports yet, or to "
             "find reports added to the portal since. Same read-only rules as portal_run.",
             DiscoverArgs, discover, "portal", "source"),
    ToolSpec("portal_map",
             "The map Wizard keeps of a company portal (GSCM, ASAP, the Big Data Portal): what Gemini learned exploring "
             "it. Without arguments: how the portal works, its proven shortcuts, and the index of mapped reports. find: "
             "the reports that match business words, in full: what each is for (use_for) and not for (not_for, with "
             "the report to use instead), the knowledge notes defining its terms, menu path and id, how to open it "
             "fastest, its filters and their values, the datasets and columns, and the data requests that return its "
             "rows with the filters as parameters. Read it before exploring a portal: a mapped report is read in one "
             "portal_run.",
             MapArgs, read_map, "portal", "knowledge"),
    ToolSpec("portal_map_save",
             "Add what you learned about a portal to its map, so later questions go straight to the data: the "
             "overview, topics (technical details and shortcuts you proved), and reports by id (menu path and id, a "
             "business summary, what it is for and not for, how to open it, filters and their values, datasets and "
             "columns, data requests with {{param}} placeholders, status). Only the fields you give change. Metadata "
             "only: never data rows or secrets. Saved on this PC and published to the knowledge base when this PC can "
             "write to it; it changes nothing in the portal.",
             MapSaveArgs, save_map, "portal", "present"),
    ToolSpec("portal_prove_request",
             "Prove a report's data request: Wizard sends it twice from the person's browser, with the values given "
             "(first) and with one changed (second), and keeps it in the map as proven only when both answers are clean "
             "(no error from the portal), hold the same datasets and columns, and the changed value changed the rows. "
             "Only this marks a request verified, and a report is mapped only once one of its requests is proven. Each "
             "reply is evidence to cite and to check against the person's own export. Same read-only rules as "
             "portal_run.", ProveArgs, prove_request, "portal", "source"),
    ToolSpec("portal_map_route",
             "Say what reports already in a portal's map are for: use_for (the business questions and terms each "
             "answers), not_for (near misses, with the report to use instead) and definitions (the knowledge notes for "
             "its terms), plus a business summary where a report has none. It changes nothing else: not the menu path, "
             "how to open it, filters, data, requests, script or status, and it adds or removes no report. Use it for "
             "the reports portal_map(todo=true) lists under to_route.",
             MapRouteArgs, route_map, "portal", "present"),
]
