# Live validation of the reporting sessions

What the automated tests cannot show: they run a real Chromium against a **simulated** ASAP shell, MicroStrategy
server and Nexacro client. The real portals, their single sign-on and their timeouts are first met on a work PC. This
is the opt-in procedure for that PC ([decision](decisions/2026-12-14-reporting-sessions-and-execution-results.md)).

It uses the person's own Wizard browser, signed in as them. It gives no credential to anything, reads metadata only,
and changes nothing in a portal.

## The automated check (ten minutes)

On a work PC with the repository checked out and the portals configured in Wizard's settings:

1. Sign in to the portals in Wizard once (Settings → Portals → Sign in), then **close Wizard**: its browser profile
   opens in one process at a time.
2. Run, in PowerShell:

   ```powershell
   $env:WIZARD_LIVE_REPORTING = "asap,gscm"
   uv run python -m pytest tests/parity/test_live_reporting.py -m live -rs -s
   ```

3. Read the printed lines. They hold state names, reasons and counts, never a row or a token:
   - `asap: reporting_session_ready · … → reporting_session_ready (checked with a light read (menu))`
   - `asap: N report(s) in the person's menu · readiness reporting_session_ready · recovery [...]`
   - `asap REST layer: {rest: true, path: ..., projects: N}` or `{rest: false, code: "UNSUPPORTED_OPERATION"}`

Without `WIZARD_LIVE_REPORTING` the tests report BLOCKED, as the parity layer does.

## The checklist in Wizard itself

With developer mode on and **Diagnostics in the app** on (Settings → Runs), ask real questions and read the run's steps.

| # | Do | Expect |
|---|---|---|
| 1 | Ask an ASAP question right after a GSCM one (the browser is on another portal) | The ASAP read succeeds; its step does not say "reporting session is unavailable"; no sign-in bar |
| 2 | Ask an ASAP question whose saved script sends a data request, then another ASAP question | The second read succeeds without a visible reload loop; at most one start-page load before it |
| 3 | Leave Wizard idle past ASAP's session timeout, then ask again | The read succeeds; the diagnostic shows `reporting_session_expired` → `reporting_session_ready`, or a renewed sign-in |
| 4 | Ask three ASAP questions in a row | From the second on, no start-page load and no extra menu request (reuse) |
| 5 | Sign out of ASAP in the Wizard browser window, then ask | Wizard renews by single sign-on; only when it cannot, the yellow bar names ASAP alone |
| 6 | Ask for a report the person has no access to | "blocked" with access denied; no sign-in request |
| 7 | Ask for a dossier with a required prompt and no value in the question | The failure names the prompt (`MISSING_PARAMETERS`); Wizard asks or answers it, and does not switch source |
| 8 | Ask for a report that runs longer than two minutes | The step says "still running", the next call reads the same execution; ASAP shows one execution, not two |
| 9 | Ask a question whose ASAP read fails for good, so that Wizard uses another source | The answer's card says "Partly completed" and what differs, unless the other source is declared equivalent |
| 10 | Ask for a presentation while one source cannot be read | The presentation is made; the outcome says the data objective was not met |
| 11 | Ask a GSCM question right after Wizard starts | The client is waited for; no "getApplication() undefined"; the page is not reloaded |
| 12 | Open a failed read's step and its diagnostic | A failure code, the readiness transitions and the recovery; no token, cookie or password anywhere |

## What to send back

For each row: passed or failed, and for a failure the step's failure code and the diagnostic's readiness
transitions (they hold no data). Two findings decide the next change in wizard-content:

- whether **ASAP serves MicroStrategy's REST API** (the third printed line): if it does, saved scripts can use
  `W.mstr.read`; if not, they keep reading through the screen or the report's own data request;
- whether **the light read** (the first level of the menu) is refused for anyone who can otherwise read reports: it is
  what Wizard checks a session with.
