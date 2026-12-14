# 2026-12-14 — Mappings have a maturity proven by evidence; a read says what it came to; failures have kinds

**Owner:** project owner. **Status:** decided (14 December 2026).

**Context.** The owner had another model review a Wizard run and handed over its list: improve platform mapping,
autonomous exploration, retrieval reliability and continuous learning for ASAP (MicroStrategy), GSCM (Nexacro), the AI
Team Database (PostgreSQL) and the knowledge base, keeping the read-only rules, permissions, sign-ins and verified
mappings. Thirteen requirements; this record says how each was met and why. Business-specific identifiers, rules and
domain knowledge stay in wizard-content; what is here is platform behaviour.

What the review of the code found first:

- `portal_tools.py` set a saved script's `last_ok` after **every run that did not raise**: a run that stopped
  part-way, one that returned an empty grid, one whose request the portal answered with its own error. A broken
  script looked healthy, and nothing told a tool call that ran from a read that returned data.
- A report was `todo`, `partial` or `mapped` because Gemini said so; only a proven request had evidence behind it.
- A failure was a code and a sentence. The gate refused the third identical call whatever the first two came to.
- A saved script was copied to the shared map the moment it was saved, run or not, and the newest save won.
- A map save replaced a report's lists, so a round that saw less could erase what an earlier round proved.

**Decision.**

1. **Maturity states** (`mapping_health.py`): discovered, identified, inspected, executable, verified, stale,
   blocked. They are **derived from evidence, never written**: the report's own entry (a summary; filters, columns or
   options read; a captured request or a script that exists; a request Wizard proved or a reply check that matched)
   and a per-PC ledger of what reads came to (`data/mapping-health.json`, metadata only). Stale: verified, then its
   last read ended in a schema change or an invalid target, or nothing read or proved it for 90 days. Blocked: the
   last read was refused access. `todo/partial/mapped` stay as the mapping workflow's own status.
2. **A call that ran is not a read that returned data.** `portal_run` returns `retrieval`: completed, partial, empty,
   no_data, failed or blocked, with the failure kind. `last_ok` and a script's validation move **only on completed**;
   `last_run` records every run. The database query says the same.
3. **Resumable, incremental exploration.** A mapping round starts from the map's *frontier*: the reports below
   verified, nearest first, each with the step that moves it up. Nothing verified is done again.
4. **Platform discovery with the existing helpers.** `portal_discover` lists a portal's reports with
   `W.nexacro.menu()` (GSCM) or `W.mstr.reports()` (ASAP) and merges them; the database's is its catalog (10).
5. **Verified mappings are kept.** Saves merge filters, columns, options and requests by name. For a report Wizard
   verified, a save cannot lower its status, an empty value erases nothing, a proven request is never replaced by an
   unproven one of the same name (the new one is kept beside it), and `remove` leaves it (`kept_verified` says so).
   Discovery only adds reports and fills what is missing. A failed read writes nothing to the map.
6. **Failure kinds** (`failures.py`): authentication, authorization, missing parameters, invalid target, empty
   dataset, timeout, schema change, incomplete execution, plus unreachable, refused, invalid request and budget. Every
   tool error carries its kind, whether the same call may be sent again, and what to do instead.
7. **Bounded recovery.** The run gate refuses a call that already failed in this run for a reason the same call
   cannot change (`failed_before`), with the error it got and the approaches tried so far on that source. A timeout, an
   unreachable source and an ended sign-in may be sent once more. A portal step that worked clears the portal's failed
   calls, because its page moved on. The ledger keeps the last approaches per target across runs.
8. **Saved scripts have versions.** A version is the digest of a script's steps and parameter names. This PC's copy
   against the shared map's is one of: in sync, candidate (only here), shared only, ahead, stale, conflict.
   **Controlled promotion:** a script reaches the shared map only when a run of it returned rows. In a question the
   shared version runs when the two were changed apart; a mapping run or a task chooses with `portal_script_sync`,
   and this PC's version must have returned rows first. The map keeps each script's version history.
9. **Candidates.** A read with Gemini's own steps that returned rows is kept on the PC as a candidate (its steps with
   their `{{name}}` parameters, the columns, a count; no rows). `portal_save_script(candidate=…)` makes it a script;
   promotion follows 8.
10. **Catalog reconciliation.** `wizard_reconcile_database` reads the database's catalog once (read-only, rolled
    back, no rows) and compares it with the dataset notes: relations no note documents, notes whose columns are gone,
    columns the notes leave out, notes for relations that are gone or not readable. It changes neither side.
11. **Health and coverage.** `wizard_mapping_health` and `GET /api/v1/mapping/health` (Settings → Mapping health, in
    developer mode) give, per portal, the database and the knowledge base: coverage by state, the last verification,
    accessibility, how often reads returned rows, completeness and the open failures with what was tried.
12. **Completed, partly completed, blocked.** Wizard works out from the reads which sources returned data and which
    could not be read, puts `outcome` on the finished run and its report, and the answer's card says "Partly
    completed" or "Blocked" with why. The prompt asks Gemini to say the same in its first sentence.
13. **Regression tests** for each of these (below).

**Agent-first.** None of this chooses a source, orders tools or verifies an answer. The states, the outcome and the
health are descriptions computed like the data mode. The one new refusal (7) is a bound of the same kind as the
repeated-call bound; the model decides what to do next. `outcome` says what was read, never that the answer is right.

**Consequences.** Four tools more (`portal_discover`, `portal_script_sync`, `wizard_mapping_health`,
`wizard_reconcile_database`), all read-only towards the portals and the database. A script saved by Gemini no longer
appears in the shared map until it worked once; scripts already in a map stay and count as version 1. A report can be
`mapped` in status and only `executable` in maturity: the second is what Wizard can prove.

**Evidence.** `tests/unit/test_mapping_maturity.py` (kinds; the state ladder; stale and blocked; a save and a failed
read never lower a verified report; `last_ok` only on rows, through an empty grid, a part-way stop, a sign-in and a
refused reply; a schema change; candidates and promotion; versions, stale and conflicting scripts and the mapping
run's choice; menu discovery for Nexacro and MicroStrategy with a report held under its menu shortcut; the ledger;
health). `tests/unit/test_run_outcome.py` (completed, partial, blocked; the calls not sent again; the gate;
reconciliation; the query's outcome; the endpoint). `tests/integration/test_portal_browser.py` (an expired session,
a lost browser context). **Not verified:** the helpers against the real GSCM and ASAP menus, and the catalog query
on the real database: both need the work PC.
