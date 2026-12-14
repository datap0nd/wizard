"""The database's own catalog against the dataset notes that document it.

Owner request (14 December 2026, docs/decisions/2026-12-14-mapping-maturity-and-recovery.md): the AI Team Database has
no report entries; Gemini reads the dataset notes (knowledge standard, section 10) and writes its own SQL. A note that
names a column the view no longer has, a view nobody documented and a note for a relation this account cannot read
were each found one failed query at a time. Reconciling compares the two lists in one read of the catalog: which
relations are documented, which documented columns are gone, which columns and relations are new, which notes point at
nothing. Each dataset gets the same maturity states as a portal report.

The database is the source of truth for structure (the standard says so): reconciling changes nothing in it and
nothing in the notes. It says what differs; a task writes the notes."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import failures, mapping_health
from .knowledge import Note, split_sections
from .mapping_health import BLOCKED, COMPLETED, DISCOVERED, EXECUTABLE, IDENTIFIED, INSPECTED, STALE, VERIFIED

QUALIFIED = re.compile(r'^"?([A-Za-z_][\w$]*)"?\."?([A-Za-z_][\w$ -]*?)"?$')
TITLE = re.compile(r'^\s*`?"?([A-Za-z_][\w$]*)"?\."?([A-Za-z_][\w$]*)"?`?\s*:')
ROW = re.compile(r"^\s*\|(.+)\|\s*$")
LISTED = 60  # entries of each list returned to Gemini; the counts say how many there are


@dataclass(frozen=True)
class Documented:
    note: str
    relation: tuple[str, str] | None  # (schema, name), lower case; None when the note names none Wizard can read
    columns: tuple[str, ...]
    reviewed: str
    status: str


def _plain(cell: str) -> str:
    return cell.strip().strip("`").strip('"').strip()


def note_relation(note: Note) -> tuple[str, str] | None:
    """The relation a dataset note documents: the `schema.object` its title starts with, else an alias of that form."""
    found = TITLE.match(note.title)
    if found:
        return found.group(1).lower(), found.group(2).lower()
    for alias in note.aliases:
        found = QUALIFIED.match(alias.strip().strip("`"))
        if found and " " not in found.group(2):
            return found.group(1).lower(), found.group(2).lower()
    return None


def note_columns(note: Note) -> tuple[str, ...]:
    """The columns a dataset note's `## Columns` table lists: the first cell of each row under its header."""
    for section in split_sections(note):
        if section.heading.strip().lower() != "columns":
            continue
        names, header = [], True
        for line in section.text.splitlines():
            found = ROW.match(line)
            if not found:
                continue
            cells = [c.strip() for c in found.group(1).split("|")]
            if set(cells[0]) <= set("-: "):  # the separator under the header
                header = False
                continue
            if header:
                continue
            name = _plain(cells[0])
            if name and name.upper() != "UNKNOWN":
                names.append(name)
        return tuple(dict.fromkeys(names))
    return ()


def documented(notes: list[Note]) -> list[Documented]:
    return [Documented(n.id, note_relation(n), note_columns(n), n.reviewed, n.status) for n in notes if n.type == "dataset"]


def reconcile(catalog: list[dict[str, Any]], docs: list[Documented], reads: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Each relation and each dataset note with its maturity and what differs. `reads`: the ledger's entries for this
    database's relations (`relation:schema.name`), so a relation that was queried with rows counts as executable."""
    reads = reads or {}
    by_name = {(str(r["schema"]).lower(), str(r["name"]).lower()): r for r in catalog}
    noted: dict[tuple[str, str], Documented] = {}
    unresolved = []
    for doc in docs:
        if doc.relation is None:
            unresolved.append(doc.note)
        else:
            noted.setdefault(doc.relation, doc)
    datasets = []
    for key in sorted(set(by_name) | set(noted)):
        relation, note = by_name.get(key), noted.get(key)
        name = f"{key[0]}.{key[1]}"
        health = reads.get(f"relation:{name}") or {}
        ok = int(health.get("ok") or 0)
        last = health.get("last") if isinstance(health.get("last"), dict) else {}
        entry: dict[str, Any] = {"relation": name, **({"note": note.note} if note else {}),
                                 **({"kind": relation["kind"]} if relation else {})}
        evidence = []
        if relation is None:
            state = BLOCKED
            evidence.append("its note names it, and the catalog lists no such relation in the schemas Wizard may query "
                            "(renamed, dropped, or in another database of the server)")
        elif not relation["readable"]:
            state = BLOCKED
            evidence.append("it exists and this account may not SELECT from it")
        elif note is None:
            state = DISCOVERED
            evidence.append(f"in the catalog with {len(relation['columns'])} column(s); no dataset note documents it")
            if ok:
                entry["read_without_a_note"] = ok
                evidence.append(f"queried with rows {ok} time(s): a candidate for a dataset note")
        else:
            actual = {str(c["name"]).lower(): str(c["name"]) for c in relation["columns"]}
            written = {c.lower(): c for c in note.columns}
            gone = [written[c] for c in written if c not in actual]
            new = [actual[c] for c in actual if c not in written]
            state = IDENTIFIED
            evidence.append(f"documented by note {note.note}")
            if note.columns and not gone:
                state = INSPECTED
                evidence.append(f"every documented column ({len(note.columns)}) is in the catalog")
            if gone:
                state = STALE
                entry["columns_gone"] = gone[:40]
                evidence.append(f"{len(gone)} documented column(s) are not in the catalog any more")
            if new and note.columns:
                entry["columns_not_documented"] = new[:40]
            if state == INSPECTED and ok:
                state = EXECUTABLE
                evidence.append(f"queried with rows {ok} time(s), last {str(health.get('last_ok') or '')[:10]}")
                if note.reviewed:
                    state = VERIFIED
                    evidence.append(f"its note was confirmed by an expert on {note.reviewed}")
            if (state in (INSPECTED, EXECUTABLE, VERIFIED) and last and last.get("outcome") != COMPLETED
                    and last.get("kind") in mapping_health.MAPPING_FAULTS):
                state = STALE
                evidence.append(f"its last query ended in {str(last.get('kind')).replace('_', ' ')} on {str(last.get('at') or '')[:10]}")
        if last and last.get("outcome") != COMPLETED and last.get("kind") == failures.AUTHORIZATION:
            state = BLOCKED
            evidence.append(f"a query of it was refused on {str(last.get('at') or '')[:10]}")
        datasets.append({**entry, "maturity": state, "evidence": evidence})
    counts = mapping_health.count_states(d["maturity"] for d in datasets)
    with_note = [d for d in datasets if d.get("note")]

    def some(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return found[:LISTED]

    return {
        "relations_in_catalog": len(by_name), "dataset_notes": len(docs), "maturity": counts,
        "documented_share": round(sum(1 for k in by_name if k in noted) / len(by_name), 3) if by_name else None,
        "not_documented": some([d for d in datasets if d["maturity"] == DISCOVERED]),
        "not_documented_total": counts[DISCOVERED],
        "notes_out_of_date": some([d for d in with_note if d.get("columns_gone")]),
        "notes_missing_columns": some([d for d in with_note if d.get("columns_not_documented") and not d.get("columns_gone")]),
        "notes_for_nothing_readable": some([d for d in with_note if d["maturity"] == BLOCKED]),
        "notes_naming_no_relation": unresolved[:LISTED],
        "in_order": some([{"relation": d["relation"], "note": d["note"], "maturity": d["maturity"]} for d in with_note
                          if d["maturity"] in (INSPECTED, EXECUTABLE, VERIFIED)]),
    }
