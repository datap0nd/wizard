"""What a run's reads came to: which failed calls are not worth sending again, the approaches already tried, and
whether the request ended completed, partly completed or blocked.

Owner request (14 December 2026, docs/decisions/2026-12-14-mapping-maturity-and-recovery.md). Three things a run could
not say before: a call that failed for a reason a retry cannot change was sent again; nothing listed what had been
tried on a source; and an answer written after a source could not be read looked the same as one written from
everything asked for.

Wizard works this out from what the tools returned, the way it works out the data mode. It chooses no source and no
route for Gemini, and it is not a verifier: the outcome says what was read, not whether the answer is right."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from wizard_connectors import execution, failures
from wizard_connectors.mapping_health import BLOCKED_READ, COMPLETED, EMPTY, FAILED, NO_DATA, PARTIAL
from wizard_connectors.tools import ToolOutcome

DONE, PARTLY, BLOCKED = "completed", "partial", "blocked"
READ_TOOLS = frozenset({"portal_run", "wizard_query_postgresql", "wizard_query_attachment", "wizard_read_attachment",
                        "wizard_read_dashboard", "wizard_task_read_file"})
CANNOT_REACH = frozenset({failures.AUTHENTICATION, failures.AUTHORIZATION, failures.UNREACHABLE})
MAX_TRIED = 6
FALLBACK_TOOL = "wizard_declare_fallback"
# What a run can be asked to deliver besides its answer: said apart in the outcome, so a presentation that was made
# does not stand for the data it needed (owner, 14 Dec 2026).
RETRIEVE = "retrieve the data"
DELIVERABLES = {"deck_id": "create the presentation", "visual_id": "draw the chart", "attachment_id": "edit the file"}
SAID = {DONE: "Completed", PARTLY: "Partly completed", BLOCKED: "Blocked"}


def is_read(name: str) -> bool:
    """The tools that fetch data (a search, a schema, a guide and a map describe; they are not reads)."""
    return name in READ_TOOLS or name.endswith("_run_report")


def approach(name: str, args: dict[str, Any]) -> str:
    """The way a read went about it, in a few words: what later attempts are compared with."""
    if name == "portal_run":
        if args.get("script"):
            return f"saved script {args['script']}"
        actions = [str(s.get("action")) for s in args.get("steps") or [] if isinstance(s, dict)]
        return "a direct request" if actions and set(actions) == {"request"} else f"own steps ({', '.join(dict.fromkeys(actions)) or 'none'})"
    if name == "wizard_query_postgresql":
        return "SQL: " + " ".join(str(args.get("sql") or "").split())[:90]
    if name.endswith("_run_report"):
        fields = [str(f.get("field")) for f in args.get("filters") or [] if isinstance(f, dict)]
        return f"report {args.get('report_id')}" + (f" filtered on {', '.join(fields)}" if fields else "")
    return name


@dataclass
class Reads:
    """One run's reads, by system, in the order they happened."""
    by_system: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Calls that failed for a reason the same call cannot change, by signature: {system, kind, code, message}.
    failed: dict[str, dict[str, Any]] = field(default_factory=dict)
    # What the run made besides its answer (a presentation, a chart, an edited file), each once.
    made: list[str] = field(default_factory=list)
    # What Gemini declared a fallback source covers (wizard_declare_fallback), the last declaration per failed source.
    fallbacks: dict[str, dict[str, Any]] = field(default_factory=dict)
    recovery_attempts: int = 0  # what Wizard did by itself about failed reads in this run (recovery.py)

    def note(self, name: str, args: dict[str, Any], category: str | None, system: str | None, signature: str,
             outcome: ToolOutcome) -> None:
        """Keep what one executed call came to (a call the gate refused never reaches here)."""
        key = system or name
        own = outcome.data.get("execution")
        if isinstance(own, dict):
            self.recovery_attempts += int(own.get("recovery_attempts") or 0)
        if outcome.ok:
            if name == FALLBACK_TOOL and isinstance(outcome.data.get("fallback"), dict):
                self.fallbacks[str(outcome.data["fallback"]["instead_of"])] = outcome.data["fallback"]
                return
            for field_name, objective in DELIVERABLES.items():
                if field_name in outcome.data and objective not in self.made:
                    self.made.append(objective)
            if name.startswith("portal_"):  # the portal's page moved on: a call that failed before may differ now
                self.failed = {s: f for s, f in self.failed.items() if f["system"] != key}
            if category != "source":
                return
            if isinstance(own, dict) and own.get("intent") == execution.DESCRIBE and own.get("status") == execution.SUCCESS:
                return  # an inspection that was asked for as one: it is not a read of the data, good or bad
            retrieval = outcome.data.get("retrieval")
            if isinstance(retrieval, dict) and retrieval.get("outcome"):
                self._add(key, name, args, str(retrieval["outcome"]), retrieval.get("kind"), None)
            elif name.endswith("_run_report"):
                rows = outcome.data.get("row_count")
                self._add(key, name, args, EMPTY if rows == 0 else COMPLETED, failures.EMPTY_DATASET if rows == 0 else None, None)
            elif is_read(name) and (outcome.data.get("evidence_id") or outcome.data.get("evidence_ids")):
                self._add(key, name, args, COMPLETED, None, None)
            return
        kind = failures.kind_of(outcome.error_code, outcome.error_message)
        if not failures.retryable(kind):
            self.failed[signature] = {"system": key, "kind": kind, "code": outcome.error_code,
                                      "message": str(outcome.error_message or "")}
        if category == "source" and (is_read(name) or kind in CANNOT_REACH):
            self._add(key, name, args, BLOCKED_READ if kind == failures.AUTHORIZATION else FAILED, kind, outcome.error_code)

    def _add(self, system: str, name: str, args: dict[str, Any], outcome: str, kind: Any, code: str | None) -> None:
        self.by_system.setdefault(system, []).append({"outcome": outcome, **({"kind": str(kind)} if kind else {}),
                                                      **({"code": code} if code else {}), "approach": approach(name, args)})

    def failed_before(self, signature: str) -> ToolOutcome | None:
        """The refusal for a call that already failed in this run for a reason sending it again cannot change."""
        found = self.failed.get(signature)
        if found is None:
            return None
        tried = self.tried(found["system"])
        return ToolOutcome(False, {}, 0, "failed_before", (
            f"This exact call already failed in this run with {found['code']} ({found['kind'].replace('_', ' ')}): "
            f"{found['message'][:400]} The same call ends the same way. {failures.RECOVERY[found['kind']]}"
            + (f" Tried so far on this source: {tried}." if tried else "")))

    def tried(self, system: str) -> str:
        """The approaches that did not return data on a source in this run, each once, with how it ended."""
        seen: dict[str, str] = {}
        for call in self.by_system.get(system, []):
            if call["outcome"] not in (COMPLETED, PARTIAL):
                seen[call["approach"]] = failures.SAID.get(call.get("kind", ""), "it failed")
        return "; ".join(f"{how} ({ended})" for how, ended in list(seen.items())[-MAX_TRIED:])

    def with_tried(self, system: str | None, name: str, outcome: ToolOutcome) -> ToolOutcome:
        """A failed read's error, with the other approaches already tried on that source in this run (a portal read
        says its own, from the mapping ledger)."""
        if outcome.ok or name == "portal_run" or not is_read(name):
            return outcome
        calls = self.by_system.get(system or name, [])
        earlier = {c["approach"] for c in calls[:-1] if c["outcome"] not in (COMPLETED, PARTIAL)} - {calls[-1]["approach"]} if calls else set()
        if not earlier:
            return outcome
        return ToolOutcome(False, outcome.data, outcome.duration_ms, outcome.error_code,
                           f"{outcome.error_message} Tried so far on this source in this run: {self.tried(system or name)}. "
                           "Do not send one of these again unchanged.")

    def outcome(self, names: dict[str, str], stopped: str | None = None) -> dict[str, Any]:
        """Completed, partly completed or blocked, with each source read and why.

        Blocked: sources were tried and none returned data. Partly: some data came back, and the last read of a source
        did not return its data, or the run was told to stop gathering before it finished. Completed otherwise; a
        source that only answered with no rows is named, since no rows can be the answer."""
        sources = []
        for system, calls in self.by_system.items():
            got = sum(1 for c in calls if c["outcome"] in (COMPLETED, PARTIAL))
            last = calls[-1]
            entry: dict[str, Any] = {"system": system, "name": names.get(system, system), "reads": len(calls),
                                     "returned_data": got, "last": last["outcome"]}
            if last["outcome"] not in (COMPLETED,):
                entry["kind"] = last.get("kind") or (failures.INCOMPLETE if last["outcome"] == PARTIAL else failures.OTHER)
                if last.get("code"):
                    entry["code"] = last["code"]
                tried = self.tried(system)
                if tried:
                    entry["tried"] = tried
            sources.append(entry)
        returned = {s["system"] for s in sources if s["returned_data"] and s["last"] in (COMPLETED, PARTIAL, EMPTY)}
        open_ = []
        for source in sources:
            if source["last"] not in (FAILED, BLOCKED_READ, PARTIAL, NO_DATA):
                continue
            fallback = self.fallbacks.get(source["system"])
            if fallback is not None and fallback["used"] in returned:
                source["fallback"] = {**fallback, "used_name": names.get(fallback["used"], fallback["used"])}
                if fallback["coverage"] == "equivalent" and not source["returned_data"]:
                    continue  # the same data came from another source: nothing asked for is missing
            open_.append(source)
        any_data = any(s["returned_data"] for s in sources)
        state = BLOCKED if open_ and not any_data else PARTLY if open_ or (stopped and sources) else DONE
        why = []
        for source in open_:
            said = f"{source['name']}: {failures.SAID.get(source['kind'], 'it failed')}"
            fallback = source.get("fallback")
            if fallback:
                said += f"; answered from {fallback['used_name']} instead ({fallback['coverage'].replace('_', ' ')}: {fallback['differs']})"
            why.append(said)
        if stopped and state != DONE:
            why.append(stopped)
        empty = [s["name"] for s in sources if s["last"] == EMPTY and not s["returned_data"]]
        covered = [f"{s['name']} could not be read; {s['fallback']['used_name']} holds the same data ({s['fallback']['differs']})"
                   for s in sources if s.get("fallback") and s not in open_]
        # Each thing the request was for, apart: making a presentation is not reading the data it needed.
        objectives = [{"objective": RETRIEVE, "state": state}] if sources else []
        objectives += [{"objective": made, "state": DONE, **({"qualified": "the data it needed was not all read"}
                                                             if state != DONE and sources else {})} for made in self.made]
        said = SAID[state]
        if self.made and state != DONE and sources:
            said += ": " + " and ".join(m.split(" ", 1)[1] for m in self.made) + (" was" if len(self.made) == 1 else " were") + \
                " made, and not all the data needed was read"
        return {"state": state, "said": said, "why": why, "sources": sources,
                **({"no_rows_from": empty} if empty else {}), **({"covered_by_another_source": covered} if covered else {}),
                **({"objectives": objectives} if self.made else {}),
                **({"recovery_attempts": self.recovery_attempts} if self.recovery_attempts else {})}
