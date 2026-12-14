# How Wizard handles platforms and their reports

Each data platform (ASAP, GSCM, NERP, later others) is described in three layers. Gemini reaches all of them through
tools, so nothing has to fit in its prompt and the catalog can grow to hundreds of reports.

| Layer | Where | What it holds | How Gemini reaches it |
|---|---|---|---|
| **Platform guide** | `knowledge/platforms/<platform>.md` | Plain-language orientation: what the platform is, how it is organised (folders, reports vs dossiers, prompts), what lives there, pitfalls and terminology | `wizard_list_sources` names the guide; `wizard_lookup_definitions` returns it |
| **Report catalog** | `contracts/sources/<platform>.json` | Every approved report: folder, description, grain, dimensions, measures with units and aggregation rules, prompts, caveats, freshness, owner, sensitivity, and `row_access` (ROWS or NAVIGATION_ONLY) | `<platform>_search_reports` (search), `<platform>_get_report_schema` (one report in full), `wizard_search_catalog` (all platforms) |
| **Business definitions** | `knowledge/metrics/`, `calendar.md`, `markets-and-models.md` | Cross-platform meanings (sell-through, share gain, observed switchers, fiscal quarter, market codes) | `wizard_lookup_definitions` |

## One MCP server per platform

Gemini CLI connects to one MCP server per platform (`asap`, `gscm`, `nerp`) plus `wizard` for cross-platform tools
(catalog search, definitions, calculator, visuals, Check my data). Each platform server exposes the same three tools
(`search_reports`, `get_report_schema`, `run_report`), which Gemini sees as `mcp_asap_run_report`, and so on. They are
generated from the report catalog: **adding a report means adding a catalog entry, not code**. Adding a platform means
adding a catalog file, a platform guide and a live adapter for its API; the MCP server appears automatically.

## Navigation

- **People** browse the Sources tab: platform → folder → report → prompts, limited to what they may see. Each report
  shows "Rows" or "Navigation only", with "Ask about this report" and (live) "Open in <platform>".
- **Gemini** navigates the same catalog with tools: search with business words → read the schema → run with prompt
  filters → cite the evidence id. Rights are applied inside every tool, so Gemini only ever sees permitted reports and
  markets.

## Filling the catalogs with the real reports

Catalogs are for systems that are not portals and for portals Wizard has not mapped yet: once a portal's map has
mapped reports, its catalog is retired and the map is where Wizard finds its reports (below).

1. **ASAP (~50 candidates):** `scripts/import_asap_catalog.py` walks ASAP folders through Library REST and drafts
   catalog entries from ASAP's own metadata (names, attributes, metrics, prompts). It reads metadata only, no rows. The
   draft goes to `artifacts/catalog-drafts/` and is never loaded until reviewed.
2. **GSCM (~100 candidates), NERP and others:** start from whatever inventory IT VOC or the owners provide (an export of
   report names and descriptions, the Mosaic Q&As). Record one row per report in `docs/source-register.csv`.
3. **Owner review per report:** a business description, grain, units, aggregation rules (sum / period-end balance / rate),
   caveats, freshness and sensitivity. Then merge it into `contracts/sources/<platform>.json`
   ([source-onboarding.md](source-onboarding.md)).
4. **Platform knowledge:** put the platform's own documentation (e.g. Mosaic connectivity Q&As, GSCM help) into
   `knowledge/platforms/<platform>.md` as a short guide. Larger documents can be split into several notes with tags so
   `wizard_lookup_definitions` finds the relevant part.

Reports stay `NAVIGATION_ONLY` until a read path is approved and parity-tested. Gemini can still find them, tell the
user they exist and suggest opening them, but cannot read their numbers through the report tools.

## Live portal reads in the person's own browser

ASAP, GSCM and the Big Data Portal are read live a different way: in the person's own **Wizard browser** (Chrome or
Edge driven by Playwright, Wizard's own profile, signed in by the person once in a visible window; Wizard then keeps
the session alive and renews it by itself, see [the decision](decisions/2026-12-14-portal-sign-in-by-itself.md)). Gemini writes its
own steps and page scripts with `portal_run` after reading `portal_guide`, which carries what Metronome learned driving
each portal (`wizard_connectors/portal_guides/`, helpers in `portal_helpers.js`). It prefers the portals' own data
requests (MicroStrategy menu and report requests, Nexacro SSV transactions, Superset's API) to clicking through
screens, and keeps scripts that worked with `portal_save_script` (a candidate until a run of it returned rows, then a
version in the portal's shared map). Each mapped report has a maturity derived from evidence, each read says what it
came to (`retrieval`), and `wizard_mapping_health` reports coverage per platform
([decision](decisions/2026-12-14-mapping-maturity-and-recovery.md)). Signed in is not ready: before a read Wizard makes
the portal's reporting application ready itself (ASAP's MicroStrategy session, GSCM's Nexacro client), recovers once a
read that failed because it was not, and returns one `execution` result per read with a failure code; replies that are
sign-in pages or errors are never evidence
([decision](decisions/2026-12-14-reporting-sessions-and-execution-results.md), [live validation](live-validation.md)).
Writes, other hosts and forbidden clicks are refused
inside the tool; evidence is `LIVE` / `BROWSER_SESSION`. Configure the addresses in Settings → Portals
(`WIZARD_PORTAL_ASAP_URL`, `WIZARD_PORTAL_GSCM_URL`, and for the Big Data Portal both `WIZARD_PORTAL_BDP_CATALOG_URL`
and `WIZARD_PORTAL_BDP_URL`). [Decision](decisions/2026-10-23-portal-browser.md).

**Portal maps.** Settings → Portals → **Map GSCM** (or any configured portal) has Gemini explore the portal on its own,
in rounds, and keep a map: how the application works, the shortcuts it proved, and per report its menu id, filters,
datasets and data request. Questions read the map first (`portal_map`) and read a mapped report in one `portal_run`,
often one `request` step (the portal's own data request, sent from the browser with the person's session). With the
knowledge base's **Write token (PAT)**, the map is published to `portal-maps/` in the knowledge-base repository.
[Decision](decisions/2026-10-30-portal-maps.md).

**A mapped portal has no report catalog.** Once a portal's map has mapped reports (this PC's map or the published one),
Wizard retires that portal's catalog at start-up: no `<platform>_*` tools, none of its reports in
`wizard_search_catalog`, and `wizard_list_sources` points at `portal_map`. Systems that are not portals, portals with
no mapped report yet and the synthetic examples keep their catalogs.
[Decision](decisions/2026-11-02-retire-portal-catalogs.md).

PostgreSQL is different: it has no report entries. Gemini reads the dataset notes and queries the server directly
with `wizard_query_postgresql`
([documentation-guide.md](documentation-guide.md#postgresql-documentation-then-geminis-own-sql)).

The Big Data Portal (BDP) follows the PostgreSQL route, not the report-catalog one. It is two applications: the
**information catalog**, where people search for tables and request access to them, and **Superset**, where they query
the tables with SQL. Wizard reads both under each person's own sign-in, in the Wizard browser: Gemini finds tables in
the catalog and queries them through Superset (`W.superset.sql`, one SELECT at a time). Requesting access is the
person's own step: when an answer needs tables they cannot query, Gemini names them and the person requests access in
the catalog themselves; Wizard opens, fills and sends nothing
([decision](decisions/2026-11-13-bdp-access-self-service.md); how BDP was explored:
[decision](decisions/2026-10-12-bdp-superset.md), [two applications](decisions/2026-10-28-bdp-information-catalog.md)).
