"""How well Wizard knows each platform: what every mapping is proven to be, what its reads came to, and what is left.

Owner request (14 December 2026, docs/decisions/2026-12-14-mapping-maturity-and-recovery.md). Three things live here,
shared by the portals (ASAP on MicroStrategy, GSCM on Nexacro, the Big Data Portal), the AI Team Database
(PostgreSQL) and the knowledge base:

- **Maturity.** A mapping is discovered, identified, inspected, executable or verified, and stale or blocked when the
  evidence says so. The state is worked out from what Wizard itself recorded (the menu entry, the filters and columns
  read, a script it ran, a request it proved, a read that failed), never from a status a model wrote. A failed attempt
  never lowers a state: only evidence about the mapping itself (other columns than mapped, a target that is gone, a
  right that is missing) marks it stale or blocked, and a later good read lifts that again.
- **The ledger.** One small file on this PC with what each read of a mapped target came to (rows, no rows, stopped,
  refused) and the approaches tried: counts, dates, failure kinds. No rows, no values, no SQL text, nobody's name.
- **Health.** Per platform: coverage, the last verification, whether it can be reached, how often reads succeed, how
  complete the mappings are and which failures are still open."""
from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import failures

DISCOVERED, IDENTIFIED, INSPECTED, EXECUTABLE, VERIFIED, STALE, BLOCKED = (
    "discovered", "identified", "inspected", "executable", "verified", "stale", "blocked")
MATURITY = (DISCOVERED, IDENTIFIED, INSPECTED, EXECUTABLE, VERIFIED, STALE, BLOCKED)
LADDER = (DISCOVERED, IDENTIFIED, INSPECTED, EXECUTABLE, VERIFIED)
# What moves a mapping one step up, as the map tells Gemini.
NEXT = {
    DISCOVERED: "Say what it is: a business summary and what it is used for (use_for).",
    IDENTIFIED: "Inspect it: its filters and their values, its datasets and columns, its options beyond the default view.",
    INSPECTED: "Make it executable: capture its data request with the filters as {{params}}, or save a script that reads "
               "it and run that script once.",
    EXECUTABLE: "Verify it: portal_prove_request sends the request twice (the screen's values, then one changed).",
    VERIFIED: "",
    STALE: "Read it again and compare what it returns now with the mapping; prove the request again when it changed.",
    BLOCKED: "This person cannot read it: note what access it needs. It is not a mapping fault.",
}
# A verified mapping nobody read successfully for this long is stale until it is read or proven again.
STALE_AFTER_DAYS = 90
# Failure kinds that say something about the mapping itself. A sign-in that ended, a timeout or a portal out of reach
# say nothing about it and never change its state.
MAPPING_FAULTS = frozenset({failures.SCHEMA_CHANGE, failures.INVALID_TARGET})

# What a read came to, apart from whether the tool call itself ran (portal_tools.run, core_tools.query_postgresql).
COMPLETED, PARTIAL, EMPTY, NO_DATA, FAILED, BLOCKED_READ = "completed", "partial", "empty", "no_data", "failed", "blocked"
OUTCOMES = (COMPLETED, PARTIAL, EMPTY, NO_DATA, FAILED, BLOCKED_READ)

MAX_TARGETS = 3000   # per platform
MAX_ATTEMPTS = 8     # kept per target
OPEN_FAILURES = 12   # listed per platform


def stamp(moment: datetime | None = None) -> str:
    return (moment or datetime.now()).strftime("%Y-%m-%dT%H:%M:%S")


def _when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)[:19]) if value else None
    except ValueError:
        return None


# Saved scripts: a version is its steps and parameter names -----------------------------------------------------------
def script_digest(script: dict[str, Any]) -> str:
    """What a script does, as a digest: its steps and the names of its parameters. Its description, dates and example
    values are not part of it, so a reworded script is the same version."""
    names = sorted(str(p.get("name")) for p in script.get("params") or [] if isinstance(p, dict) and p.get("name"))
    body = json.dumps({"steps": script.get("steps") or [], "params": names}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:20]


IN_SYNC, LOCAL_ONLY, SHARED_ONLY, AHEAD, STALE_COPY, CONFLICT = (
    "in_sync", "candidate", "shared_only", "ahead", "stale", "conflict")
SYNC_WORDS = {
    IN_SYNC: "the same on this PC and in the shared map",
    LOCAL_ONLY: "only on this PC: a candidate, promoted to the shared map once a run of it returns rows",
    SHARED_ONLY: "in the shared map, run from there",
    AHEAD: "changed on this PC since the shared version: promoted once a run of it returns rows",
    STALE_COPY: "this PC's copy is older than the shared version, which runs instead",
    CONFLICT: "changed on this PC and in the shared map since they last agreed: the shared version runs until a mapping "
              "run chooses one (portal_script_sync)",
}


def sync_state(local: dict[str, Any] | None, shared: dict[str, Any] | None) -> str:
    """How this PC's copy of a script stands against the shared map's. `promoted` on the PC's copy is the digest the two
    last agreed on (set when Wizard promoted it or took the shared version); a copy from before versions were kept has
    none, and its save date against the shared copy's says which is older."""
    if local is None:
        return SHARED_ONLY
    if shared is None:
        return LOCAL_ONLY
    mine, theirs = script_digest(local), shared.get("digest") or script_digest(shared)
    if mine == theirs:
        return IN_SYNC
    agreed = local.get("promoted")
    if agreed is None:
        return STALE_COPY if str(shared.get("updated") or "")[:10] > str(local.get("saved") or "")[:10] else CONFLICT
    if agreed == theirs:
        return AHEAD
    if agreed == mine:
        return STALE_COPY
    return CONFLICT


# Maturity ------------------------------------------------------------------------------------------------------------
def report_maturity(report: dict[str, Any], scripts: Iterable[str] = (), health: dict[str, Any] | None = None,
                    now: datetime | None = None) -> dict[str, Any]:
    """A portal report's maturity from the evidence in its map entry, the scripts Wizard can run and what its reads came
    to (the ledger). Returns the state, the evidence for it and what moves it up."""
    now = now or datetime.now()
    health = health or {}
    known = set(scripts)
    evidence: list[str] = []
    state = DISCOVERED
    if report.get("name") or report.get("menu_id") or report.get("path"):
        evidence.append("listed in the portal's menu" + (f" (menu id {report['menu_id']})" if report.get("menu_id") else ""))
    if report.get("summary") or report.get("use_for"):
        state = IDENTIFIED
        evidence.append("what it is for is written down")
    inspected = [name for name, key in (("filters", "filters"), ("columns", "data"), ("options", "views")) if report.get(key)]
    if inspected:
        state = INSPECTED
        evidence.append(f"its {', '.join(inspected)} were read")
    requests = [q for q in report.get("requests") or [] if isinstance(q, dict)]
    script = str(report.get("script") or "")
    reads_ok = int(health.get("ok") or 0)
    if requests or (script and script in known) or reads_ok:
        state = EXECUTABLE
        if script and script in known:
            evidence.append(f"saved script {script}")
        elif script:
            evidence.append(f"names a script ({script}) that is saved nowhere")
        if requests:
            evidence.append(f"{len(requests)} data request(s) captured")
        if reads_ok:
            evidence.append(f"read with rows {reads_ok} time(s), last {str(health.get('last_ok') or '')[:10]}")
    proofs = [q["proven"] for q in requests if isinstance(q.get("proven"), dict)]
    check = report.get("reply_check") if isinstance(report.get("reply_check"), dict) else None
    proven_at = max((p.get("at") or "" for p in proofs), default="")
    if check and check.get("verdict") == "MATCH":
        proven_at = max(proven_at, str(check.get("at") or ""))
        evidence.append(f"its reply matched {check.get('against') or 'a reference'} on {str(check.get('at') or '')[:10]}")
    if proofs:
        evidence.append(f"a request proven by Wizard on {proven_at[:10]}")
    found = health.get("last")
    last: dict[str, Any] = found if isinstance(found, dict) else {}
    last_kind = str(last.get("kind") or "")
    failed_since = bool(last) and last.get("outcome") != COMPLETED
    if proven_at:
        state = VERIFIED
        fresh = max(proven_at, str(health.get("last_ok") or ""))
        seen = _when(fresh)
        if failed_since and last_kind in MAPPING_FAULTS and str(last.get("at") or "") > proven_at:
            state = STALE
            evidence.append(f"its last read ended in {last_kind.replace('_', ' ')} on {str(last.get('at') or '')[:10]}")
        elif seen is not None and now - seen > timedelta(days=STALE_AFTER_DAYS):
            state = STALE
            evidence.append(f"not read or proven since {fresh[:10]} (more than {STALE_AFTER_DAYS} days)")
    elif state == EXECUTABLE and failed_since and last_kind in MAPPING_FAULTS:
        state = STALE
        evidence.append(f"its last read ended in {last_kind.replace('_', ' ')} on {str(last.get('at') or '')[:10]}")
    if failed_since and last_kind == failures.AUTHORIZATION:
        state = BLOCKED
        evidence.append(f"this person was refused access on {str(last.get('at') or '')[:10]}")
    return {"state": state, "evidence": evidence, **({"next": NEXT[state]} if NEXT[state] else {})}


def count_states(states: Iterable[str]) -> dict[str, int]:
    counts = dict.fromkeys(MATURITY, 0)
    for state in states:
        counts[state] = counts.get(state, 0) + 1
    return counts


# The ledger ----------------------------------------------------------------------------------------------------------
class MappingLedger:
    """What reads of mapped targets came to, on this PC. `record` is called by the tools after each read; everything
    else reads. A missing or unreadable file is an empty ledger: the ledger never stops a read."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()

    def _load(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"format": 1, "platforms": {}}
        if not isinstance(value, dict) or not isinstance(value.get("platforms"), dict):
            return {"format": 1, "platforms": {}}
        return value

    def _save(self, data: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.path)
        except OSError:
            pass  # a ledger that cannot be written never fails the read it describes

    def _platform(self, data: dict[str, Any], platform: str) -> dict[str, Any]:
        found = data["platforms"].setdefault(platform, {})
        found.setdefault("targets", {})
        return found

    def record(self, platform: str, target: str, outcome: str, kind: str | None = None, code: str | None = None,
               approach: str | None = None, at: str | None = None) -> dict[str, Any]:
        """One read of a target: what it came to, the failure kind when it did not return its rows, and the approach
        used (a script's name, "own steps", "request", a table read), kept with the last few."""
        moment = at or stamp()
        with self._lock:
            data = self._load()
            targets = self._platform(data, platform)["targets"]
            entry = targets.get(target) or {"ok": 0, "failed": 0}
            if outcome == COMPLETED:
                entry["ok"] = int(entry.get("ok") or 0) + 1
                entry["last_ok"] = moment
            else:
                entry["failed"] = int(entry.get("failed") or 0) + 1
                entry["last_failed"] = moment
            entry["last"] = {"at": moment, "outcome": outcome, **({"kind": kind} if kind else {}),
                             **({"code": code} if code else {})}
            if approach:
                tried = [a for a in entry.get("attempts") or [] if isinstance(a, dict)]
                tried.append({"at": moment, "approach": approach[:160], "outcome": outcome, **({"kind": kind} if kind else {})})
                entry["attempts"] = tried[-MAX_ATTEMPTS:]
            targets[target] = entry
            if len(targets) > MAX_TARGETS:  # the ones read longest ago go first
                oldest = sorted(targets, key=lambda k: str((targets[k].get("last") or {}).get("at") or ""))
                for key in oldest[:len(targets) - MAX_TARGETS]:
                    del targets[key]
            self._save(data)
            return dict(entry)

    def entry(self, platform: str, target: str) -> dict[str, Any] | None:
        found = self._load()["platforms"].get(platform, {}).get("targets", {}).get(target)
        return dict(found) if isinstance(found, dict) else None

    def targets(self, platform: str) -> dict[str, dict[str, Any]]:
        found = self._load()["platforms"].get(platform, {}).get("targets", {})
        return {str(k): dict(v) for k, v in found.items() if isinstance(v, dict)} if isinstance(found, dict) else {}

    def keep(self, platform: str, key: str, value: Any) -> None:
        """A platform-wide fact Wizard worked out (the last reconciliation of the database against its notes)."""
        with self._lock:
            data = self._load()
            self._platform(data, platform)[key] = value
            self._save(data)

    def kept(self, platform: str, key: str) -> Any:
        return self._load()["platforms"].get(platform, {}).get(key)

    def forget(self, platform: str, target: str) -> None:
        with self._lock:
            data = self._load()
            if self._platform(data, platform)["targets"].pop(target, None) is not None:
                self._save(data)


# Health --------------------------------------------------------------------------------------------------------------
def execution(targets: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """How reads went: totals, the share that returned their rows, and the targets whose last read did not."""
    ok = sum(int(t.get("ok") or 0) for t in targets.values())
    failed = sum(int(t.get("failed") or 0) for t in targets.values())
    open_failures = sorted(
        ({"target": name, **{k: v for k, v in (t.get("last") or {}).items() if k in ("at", "outcome", "kind", "code")},
          "times_failed": int(t.get("failed") or 0),
          "tried": [a.get("approach") for a in t.get("attempts") or [] if isinstance(a, dict)][-3:]}
         for name, t in targets.items()
         if isinstance(t.get("last"), dict) and t["last"].get("outcome") not in (COMPLETED, None)),
        key=lambda item: str(item.get("at") or ""), reverse=True)
    last_ok = max((str(t.get("last_ok") or "") for t in targets.values()), default="")
    return {"reads": ok + failed, "returned_rows": ok, "did_not": failed,
            "success_rate": round(ok / (ok + failed), 3) if ok + failed else None,
            "last_good_read": last_ok or None, "open_failures": open_failures[:OPEN_FAILURES],
            "open_failures_total": len(open_failures)}


def portal_health(system: str, name: str, data: dict[str, Any], states: dict[str, dict[str, Any]],
                  targets: dict[str, dict[str, Any]], sign_in: str | None = None,
                  scripts: dict[str, int] | None = None) -> dict[str, Any]:
    """One portal's mapping health from its map, each report's maturity, the ledger and how its sign-in stands."""
    reports = [r for r in data.get("reports") or [] if isinstance(r, dict) and r.get("status") != "skipped"]
    counts = count_states(states[r["id"]]["state"] for r in reports if r["id"] in states)
    total = len(reports)
    readable = counts[EXECUTABLE] + counts[VERIFIED]
    worked = [r for r in reports if states.get(r["id"], {}).get("state") in (INSPECTED, EXECUTABLE, VERIFIED, STALE)]

    def share(key: str) -> float | None:
        return round(sum(1 for r in worked if isinstance(r.get(key), list) and (r[key] or key == "views")) / len(worked), 3) \
            if worked else None

    verified = [str(q["proven"].get("at") or "") for r in reports for q in r.get("requests") or []
                if isinstance(q, dict) and isinstance(q.get("proven"), dict)]
    return {"platform": system, "name": name, "kind": "portal",
            "accessibility": {"sign_in": sign_in or "unknown", "blocked_reports": counts[BLOCKED]},
            "coverage": {"reports": total, **counts, "readable": readable,
                         "readable_share": round(readable / total, 3) if total else None,
                         "verified_share": round(counts[VERIFIED] / total, 3) if total else None},
            "last_verification": max(verified) if verified else None,
            "completeness": {"reports_worked_on": len(worked), "with_filters": share("filters"), "with_columns": share("data"),
                             "with_options_explored": share("views"),
                             "with_business_routing": round(sum(1 for r in worked if r.get("routed")) / len(worked), 3)
                             if worked else None},
            "execution": execution(targets),
            **({"scripts": scripts} if scripts else {}),
            "map_updated": data.get("updated")}


def knowledge_health(notes: Iterable[Any], today: datetime | None = None) -> dict[str, Any]:
    """The knowledge base as a platform: how many notes of each kind, how many an expert confirmed and when, and the
    links between notes that lead nowhere."""
    notes = list(notes)
    ids = {n.id for n in notes}
    by_type: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for note in notes:
        by_type[note.type or "untyped"] = by_type.get(note.type or "untyped", 0) + 1
        by_status[note.status or "none"] = by_status.get(note.status or "none", 0) + 1
    reviewed = sorted(n.reviewed for n in notes if n.reviewed)
    broken = sorted({f"{n.id} → {r}" for n in notes for r in n.related if r not in ids})
    return {"platform": "knowledge", "name": "Knowledge base", "kind": "knowledge",
            "coverage": {"notes": len(notes), "by_type": dict(sorted(by_type.items())), "by_status": dict(sorted(by_status.items())),
                         "reviewed": len(reviewed),
                         "reviewed_share": round(len(reviewed) / len(notes), 3) if notes else None},
            "last_verification": reviewed[-1] if reviewed else None,
            "completeness": {"without_summary": sum(1 for n in notes if not n.summary),
                             "without_sources": sum(1 for n in notes if not n.sources),
                             "never_reviewed": len(notes) - len(reviewed)},
            "outstanding": {"links_to_missing_notes": broken[:OPEN_FAILURES], "links_to_missing_notes_total": len(broken)}}
