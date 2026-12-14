# 2026-12-14 — Wizard starts a portal's reporting application itself; a read says what it came to in one structure

**Owner:** project owner. **Status:** decided (14 December 2026).

**Context.** The owner handed over a second review of a production run. ASAP was signed in; Wizard found a
MicroStrategy dossier; inspecting its prompts failed with "ASAP is signed in but the MicroStrategy reporting session is
unavailable."; Wizard left ASAP after that one attempt and answered from a source with another coverage; the tool event
read `{"name": "portal_run", "ok": true, "summary": "on MX ASAP - stopped: step_failed..."}` and the run was recorded
as succeeded. Earlier runs had met `ReferenceError: _COMMON_INFO is not defined`, sign-in failures returned as JSON,
missing prompt answers, an expired reporting context, empty grids taken for success and menu ids taken for report
ids. The request: a generic improvement of portal execution, session management, recovery and result integrity, with
no fix for one report, metric, country or dataset. Business knowledge stays in wizard-content.

**What the code showed (root causes).**

1. **Nothing in the application put ASAP's reporting page back, or waited for it.** `_COMMON_INFO` and `_SESSION`
   exist only on ASAP's signed-in start page, and appear a moment after it loads. A run went to the start page only
   when the browser was on no web page at all. But a `request` step moves the browser to a light page of the origin
   (`/robots.txt`), every portal shares one page, and an error page stays where it is: the next read found a signed-in
   ASAP with no session on the page. `W.mstr.session()` returned null there and a bare `_COMMON_INFO` threw. The
   sentence the person saw is not in the application: it is a saved script's own check in the knowledge repository,
   which each script had to write for itself.
2. **The failure was classified as one no retry can change.** `failures.BY_WORDS` read "is not defined" as an invalid
   target (never again), so the gate refused the same read and the model moved to another source.
3. **A read that stopped was a successful tool call.** `portal_run` returned `ok: true` with `stopped` inside its
   data; the run's event copied `ok` and only appended "stopped: …" to the summary.
4. **An error reply was evidence.** Only a `request` step's status and `ErrorCode` were looked at. A sign-in refusal
   returned as JSON by a script, an error envelope with status 200 and an HTML error page were recorded as key/value
   evidence like data. An HTML page was even parsed as an empty XML dataset reply.

**Decision.**

1. **Readiness is the application's, and it is not the sign-in** (`portal_readiness.py`, `portal_browser.py`). Each
   person's browser keeps, per portal, one of ten states: browser unavailable, portal signed out, authentication in
   progress, portal authenticated, reporting session initializing, ready, expired, report access denied, reporting
   service unavailable, unknown, with its transitions. `ensure_reporting_ready(portal, operation, target, timeout)`
   makes the portal's reporting application ready in the person's own session: it looks at the page (a sign-in form,
   the shell with its session, a report frame, still loading, another page), waits for an application that is on its
   way, opens the portal's start page the normal way when the application is not on the page, and checks the session
   with one light authorized read (the first level of the person's own menu). A session checked within four minutes
   on a page that was not left is reused without a reload or a request; leaving the page, a sign-in and a failure
   forget it. `execute` calls it before the first step (unless that step is itself a navigation), waits after each
   load of a portal page, and never reloads a running Nexacro client. An expired session gets a new one from the start
   page; a refused menu is `access_denied` ("Signing in again does not change that"); only a real sign-in page asks
   the person.
2. **One generic MicroStrategy execution layer** (`portal_helpers.js`, `W.mstr`): `ready`, `state`, `verify`,
   `resolve` (a menu shortcut to the report, dossier or document it opens; a folder does not run), `inspect`,
   `prompts` (required, optional, defaults), `values` (what a prompt offers), `execute` (answers by name or key;
   defaults for the rest; a required prompt without either is `MISSING_PARAMETERS`; an answer for a prompt the target
   does not have is refused, so a filter is never dropped silently), `visualizations`, `read` (polls the same
   execution with a backoff, pages to `limit`, returns `{status: "pending", instance}` when the time is up so the
   report is never started twice). Instance ids are read under every name the versions use. Written against
   MicroStrategy's published REST shapes and proved on a simulated server; a portal that does not serve the API says
   so with `UNSUPPORTED_OPERATION` and is read as before. `W.nexacro.state()`, `ready(ms, {menu})` and `waitData`
   tell a client that is ready from a menu or a report Dataset that is not yet.
3. **Failure codes** (`failures.py`): twenty codes (`AUTHENTICATION_REQUIRED`, `SESSION_EXPIRED`,
   `APPLICATION_NOT_READY`, `REPORTING_SESSION_UNAVAILABLE`, `ACCESS_DENIED`, `TARGET_NOT_FOUND`,
   `TARGET_TYPE_MISMATCH`, `MISSING_PARAMETERS`, `INVALID_PARAMETERS`, `FILTER_VALUE_UNAVAILABLE`,
   `REPORT_EXECUTION_PENDING`, `REPORT_EXECUTION_FAILED`, `EMPTY_RESULT`, `METADATA_ONLY`, `SCHEMA_CHANGED`,
   `PAGINATION_INCOMPLETE`, `TRANSIENT_NETWORK_FAILURE`, `TIMEOUT`, `UNSUPPORTED_OPERATION`, `UNKNOWN_ERROR`) plus
   `LIMIT_REACHED`, layered over the existing kinds, which keep deciding whether the same call may be sent again. A
   code comes from structure first: a helper's own coded error (`W.fail(code, message)`, `[CODE]` at the start of the
   message), then the tool's error code, then the words of a page that was not ready, and words last. "X is not
   defined" about a portal's own globals is now "not ready", not an invalid target.
4. **Bounded recovery** (`recovery.py`): one engine, a plan per code (wait, establish the reporting application,
   renew the sign-in, poll, send again), a budget of two attempts and sixty seconds per call, a platform `Strategy`
   behind one interface, and no identical action twice. The portal browser uses it for a read that failed because the
   application was not ready: it puts the application right and runs the steps **once more from the first, only when
   every step before the failed one merely moved to a page or looked at it** (`goto`, `wait`, `look`, `use_page`,
   `back`). A click, a script or a request may have started something: such a read is not repeated, the application
   is put right and the failure says so. The sign-in renewal of the earlier decision is recorded in the same list.
   What needs the person (a sign-in, access) or the model (a parameter, a target) is not recovered in code.
5. **One structured result** (`execution.py`): every `portal_run` returns `execution` with `status` (SUCCESS,
   PARTIAL_SUCCESS, EMPTY, METADATA_ONLY, PENDING, FAILED, BLOCKED), `transport_ok`, `execution_ok`,
   `data_retrieved`, `validated`, `failure_code`, `retryable`, `recovery_attempts`, `completed_steps`, `failed_step`
   and what to do `next`; an error carries the same. **A tool event's `ok` now says whether the step did what it was
   for**: a read that stopped, failed or was blocked is `ok: false` with `transport_ok: true`, its `status` and its
   `failure_code`. Partial outputs are kept and said to be partial.
6. **A saved script's record** keeps `last_attempt`, `last_success`, `last_validated`, `last_failure`,
   `failure_category` and `consecutive_failures` beside `last_run` and `last_ok` (which still moves only on a read
   that returned its rows). An empty result neither counts as a failure nor clears one. Old script files read as
   before.
7. **Replies are inspected before they are kept** (`validation.py`), for every readable step and not only `request`:
   a sign-in page, a sign-in refusal with status 200, an error envelope, an application's error code, an HTML error
   page and a redirect are **errors and never evidence** (the output says `reply_problem`, has no evidence id); a
   report still running is pending; a definition, a prompt list or a layout is metadata; a reply that says it is one
   page of more is partial. A zero in a row is a value; no rows is empty, which is not a technical failure.
   `portal_run` takes `intent`: `data` (the default: rows are expected) or `metadata` (a description is what was
   asked for, so exploring is not counted as a failed read).
8. **Fallback and completeness** (`run_outcome.py`, `health_tools.py`): the model declares, with
   `wizard_declare_fallback`, how the source it used instead covers what was asked: equivalent, complementary,
   narrower population, proxy metric or incompatible, and what differs. Only an equivalent source that returned data
   lets the unread source stop counting against the run; anything else leaves the run partly completed with the
   difference in its `why`. A run that made a file or a presentation says per objective (`objectives`: retrieve the
   data, make the deliverable) what was met, so a presentation that was made cannot hide data that was not read.
9. **On-demand exploration and caching.** No crawler. Readiness is kept in the person's browser object; menu,
   resolved targets, prompt lists and definitions are kept by `W.cache` in the tab's `sessionStorage` for ten minutes
   and cleared when the session stops answering. Both are per user by construction (one browser profile per person)
   and neither is written to the map, the ledger or a shared place. Rows are never cached.
10. **Observability.** With diagnostics on, a source read that was not a plain success, or was recovered, emits a
    `diagnostic` event with the execution, the readiness transitions, what was recovered and the retrieval. The tool
    summary starts with what the read came to ("failed (CODE) · …", "partly", "no rows", "still running") and says
    "recovered by Wizard". Run outcomes carry `recovery_attempts`. Nothing in them holds a token or a cookie.

**Agent-first.** Readiness, recovery and validation are mechanics of a tool the model called, like the sign-in
renewal: they choose no source, order no tools and verify no answer. The model still decides what to read, declares
its own fallback, and decides what to do with a failure code. The recovery is a bound, not a plan.

**Security and read-only.** Nothing is bypassed: the reporting application is opened by ordinary navigation in the
person's own signed-in browser, single sign-on and its codes are untouched, and every request still passes the host
policy and the write refusal (`portals.write_reason`; the only PUT is MicroStrategy's prompt answers, as before). The
MicroStrategy API token is asked from the signed-in session inside the page, held in a non-enumerable property and
never returned; opaque values are still scrubbed from results. Readiness records hold state names and reasons only.

**Not done, and why.**

- **Maturity names.** The states stay discovered, identified, inspected, executable, **verified**, stale, blocked:
  "verified" is the review's "Validated", and renaming it would break maps and the knowledge repository for a word.
- **A cheaper exploration model.** The model is already a per-person choice with Eco mode; the routine platform work
  above is now code and costs no tokens. No second model setting was added.
- **PostgreSQL, the knowledge base, script versions.** Catalog reconciliation (materialized views included),
  read-only limits, missing scripts and stale local copies were delivered by the previous decision and are unchanged;
  their reads now carry the same execution result and failure codes.
- **The Big Data Portal** gets the validation, the codes and the execution result; it has no reporting application to
  start (Superset answers or it does not), so no readiness strategy.

**Consequences.** One tool more (`wizard_declare_fallback`); `portal_run` has `intent`; tool events for a failed or
stopped read are `ok: false` (they were `ok: true`); results and errors carry `execution`. Saved scripts and maps need
no migration, and a script that checks the session itself still works: Wizard reads its sentence as "not ready",
recovers and runs it again. Scripts in wizard-content can drop those checks and use the layer above
([live validation](../live-validation.md) says what to confirm on a work PC first).

**Tests.** `tests/unit/test_execution_results.py` (execution integrity, evidence validation, script records, tool
events, codes, the recovery engine, readiness tracking, fallback, objectives) and
`tests/integration/test_reporting_sessions.py` (a real Chromium against a simulated ASAP shell, MicroStrategy server
and Nexacro client: application not on the page, late initialization, recovery and one re-run, a bounded repeat, an
expired session, reuse, a real sign-in, access denied, a replaced frame, shortcuts, reports, dossiers, prompts, empty,
zero, paged, an error with status 200, asynchronous completion, a client ready before its menu and its data).
`tests/parity/test_live_reporting.py` is the opt-in check on a work PC.
