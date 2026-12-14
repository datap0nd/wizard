"""Run manager: one agent run per question, executed in the background with every observed action streamed and stored.

What the timeline shows is what actually happened: model text as it streams, each tool call Wizard executed (with its
evidence id), warnings and failures. It never shows private chain of thought and never invents steps. Tool execution
always goes through the registry with the run's own identity, whichever runtime asked for it."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from wizard_agent.prompting import STOPPED, compose, left_to_do, squeeze, steer_text, step_words, systems_changed_text
from wizard_agent.runtime import AgentFailure, AgentRequest, AgentRuntime, Turn, redact
from wizard_connectors import execution
from wizard_connectors.attachment_tables import index as table_index
from wizard_connectors.entitlements import Identity
from wizard_connectors.tools import Services, ToolContext, ToolError, ToolOutcome, ToolRegistry
from wizard_connectors.tools.kb_tools import TASK_ONLY
from wizard_connectors.tools.systems import ASK_FOR_SYSTEM, SystemChoice, offered, system_of
from wizard_connectors.tools.task_tools import TASK_FILE_NAMES

from . import run_outcome, source_order
from . import usage as usage_guard
from .attachments import AttachmentError, Attachments
from .attachments import public as public_attachment
from .awake import KeepAwake
from .config import Settings
from .security import run_token
from .settings_pane import installed_build
from .store import Store, new_id, now
from .systems import sources as data_sources

log = logging.getLogger("wizard.runs")
# The headline data mode of an answer is its weakest source: a user's file ranks above synthetic data, below approved ones.
DATA_MODE_RANK = {"SYNTHETIC": 0, "USER_PROVIDED": 1, "LIVE": 2, "DATED_APPROVED_SNAPSHOT": 3, "LIVE_VERIFIED": 4}
CITATION = re.compile(r"\[(E\d{1,4})\]")
VISUAL = re.compile(r"\[(V\d{1,4})\]")
DECK = re.compile(r"\[(D\d{1,4})\]")
# Loop check. Tools are read-only, so an identical call returns what it returned before: a second try is allowed (a view
# being refreshed can time out once), a third is refused, and after LOOP_STOP refusals the run stops researching.
REPEAT_LIMIT = 2
LOOP_STOP = 3
RESEARCH = ("source", "knowledge")  # tool categories that gather more; calculating and presenting stay open to the end
WORK_LINES = 15  # steps of an earlier answer a follow-up prompt carries: what was read, so a correction has its context
# Mapping a portal (owner, 30 Oct 2026): Gemini explores in rounds of at most this many tool calls, each a fresh session
# that continues from the map, so a long exploration never outgrows the model's context. Rounds follow one another
# until nothing is left to map, a round makes no progress twice, the person stops it, or EXPLORE_ROUNDS have run.
EXPLORE_TOOL_CALLS = 80
EXPLORE_ROUNDS = 30
MAP_WRITES = ("portal_map_save", "portal_map_route", "portal_prove_request")  # allowed once a round's budget is used
# Runs that go on in the background beside a question, one of each per person, and what a second one is told.
LANES = {"explore": "Wizard is already mapping a portal for you. Stop it in Settings → Portals first.",
         "task": "A task is already running for you. Wait for it or stop it in its conversation."}
# A question from the person's prompt queue (prompt_queue.py) runs in a lane of its own, so they can still ask theirs.
PROMPTS_LANE = "prompts"
PROMPTS_BUSY = "Your prompt queue is already running a question. Wait for it or stop the queue in Settings."
EXPLORE_STALLS = 2
# A task that goes through every file of a folder (owner, 1 Nov 2026: "digests the whole thing") runs in rounds the same
# way: each round a fresh session of at most TASK_ROUND_TOOL_CALLS tool calls that continues from the files marked done,
# until none is left, two rounds in a row mark nothing done, the person stops it, or TASK_ROUNDS have run.
TASK_ROUND_TOOL_CALLS = 100
TASK_ROUNDS = 60
TASK_STALLS = 2
TASK_WRITES = ("wizard_kb_save_notes", "wizard_kb_note_source", "wizard_task_files_done", "wizard_quiz_save")  # still allowed to save a round's work
# In a task these read what the task itself changes (the files left, a note it saved), so the same call can answer anew.
TASK_REREADS = frozenset({"wizard_task_files", "wizard_kb_note_source", "wizard_browse_knowledge"})
# Why a run could not run at all: a task's rounds stop at once instead of trying the next round.
CANNOT_RUN = ("gemini_signin_required", "chatgpt_signin_required", "claude_signin_required",
              "claude_code_signin_required", "runtime_unavailable",
              "model_quota", "model_permission_denied", "gemini_project_unresolved", "usage_guard")
# A new chat's name from Gemini (owner, 30 Oct 2026): asked beside the first answer; the answer waits at most this long
# for it before it is shown finished, so the chat list it refreshes already has the name.
TITLE_WAIT_S = 5.0
# Gemini asks the person one question before a long route (owner, 3 Nov 2026: "ASKING the user for more info before
# proceeding ... like a prompt helper"): only in a question, once, and the run then stops gathering data.
ASK_PERSON = "wizard_ask_person"
# Which story a presentation tells (deck_tools.py): a question for the person like wizard_ask_person, sharing its one per
# request, and only where someone is waiting to answer.
ASK_STORYLINES = "wizard_propose_storylines"
ASKING = (ASK_PERSON, ASK_STORYLINES)
DECK_NAMES = (ASK_STORYLINES, "wizard_make_presentation", "wizard_change_presentation", "wizard_read_presentation")
OUTPUTS = ("analysis", "presentation")
# Checking one read against another is mapping and task work (a portal's direct request against its own screen): offered
# in those runs only, so a question's every step does not carry its declaration.
COMPARE_EVIDENCE = "wizard_compare_evidence"


def wrap_up_s(timeout_s: int) -> int:
    """Time kept back at the end of a run for Gemini to write its answer instead of being cut off mid-research."""
    return min(240, timeout_s // 5)


def wrap_up_window(timeout_s: int, slowest_step_s: float) -> float:
    """The time kept back, grown for a run whose model steps are slow (owner's run, 4 Nov 2026: about two minutes a
    step, so the four minutes kept back held the step that read the refusal and none to write the answer): two of its
    slowest steps and a margin, at most a third of the limit."""
    return min(max(float(wrap_up_s(timeout_s)), 2 * slowest_step_s + 30), timeout_s / 3)


def last_step_window(timeout_s: int, slowest_step_s: float) -> float:
    """When the next step must be the answer: about one slow step's time is left."""
    return min(max(60.0, 1.25 * slowest_step_s + 30), wrap_up_window(timeout_s, slowest_step_s))


def call_signature(name: str, args: dict[str, Any]) -> str:
    """Same tool, same arguments; whitespace inside strings (a reformatted SQL statement) does not make a call new."""
    def squeeze(value: Any) -> Any:
        if isinstance(value, str):
            return " ".join(value.split())
        if isinstance(value, dict):
            return {k: squeeze(v) for k, v in value.items()}
        if isinstance(value, list):
            return [squeeze(v) for v in value]
        return value
    return name + json.dumps(squeeze(args), sort_keys=True, default=str)


# What a run that is not a typed question stands for in the conversation, the report and the next prompt. A Make
# recurring run's question already says it ("Make this recurring: every Monday").
KIND_TITLES = {"check": "Check my data"}


def run_title(kind: str, question: str) -> str:
    return KIND_TITLES.get(kind, question)


SUMMARY_KEYS = ("id", "system", "system_name", "report_id", "report_name", "folder_path", "data_mode", "as_of",
                "total_rows", "truncated", "warnings", "access_note", "run_id")


def evidence_summary(evidence: dict[str, Any]) -> dict[str, Any]:
    """One evidence item as the run card and the timeline show it; the drawer loads the rows. The SQL and the report's
    folders let the card name the real source (the table a query read, the module a report sits in), so fourteen
    queries on one table read as one source."""
    return {**{k: evidence.get(k) for k in SUMMARY_KEYS}, "sql": (evidence.get("request") or {}).get("sql")}


def public_schedule(schedule: dict[str, Any]) -> dict[str, Any]:
    """A recurring brief as the page shows it (who asked is the viewer; never their user id). The test run's rows stay
    on the server: the card loads the email preview on its own."""
    shown = {k: v for k, v in schedule.items() if k not in ("requested_by", "conversation_id")}
    preview = schedule.get("preview") or {}
    if "results" in preview:
        shown["preview"] = {"period": preview.get("period"), "read_at": preview.get("read_at"),
                            "rows": [len(result.get("rows") or []) for result in preview["results"]]}
    return {**shown, "requested_by": {"name": schedule.get("requested_by", {}).get("name")}}


def public_steer(steer: dict[str, Any]) -> dict[str, Any]:
    """A note as the page shows it: the person's words and what step it is about; not the wording Gemini reads."""
    return {k: steer.get(k) for k in ("id", "text", "reason", "about", "at", "state")}


def minutes(seconds: float) -> str:
    whole = round(seconds)
    return f"{whole // 60} min {whole % 60} s"


class Busy(Exception):
    pass


def encode_systems(choice: SystemChoice | None) -> str | None:
    """A run's systems as stored: the ids the person chose, or NULL for Auto (also Auto less the sources used only when
    asked: those come back from the setting)."""
    chosen = None if choice is None else choice.chosen()
    return None if chosen is None else json.dumps(chosen)


def decode_systems(stored: str | None) -> list[str] | None:
    return None if not stored else list(json.loads(stored))


def step_about(events: list[dict[str, Any]], call_id: str) -> dict[str, Any] | None:
    """One step of a run as a note about it names it: what it did, its SQL or report, its evidence id."""
    started = next((e["payload"] for e in events if e["type"] == "tool_started" and e["payload"].get("call_id") == call_id), None)
    if started is None:
        return None
    finished: dict[str, Any] = next((e["payload"] for e in events
                                     if e["type"] == "tool_finished" and e["payload"].get("call_id") == call_id), {})
    args = started.get("arguments") or {}
    detail = next((args[k] for k in ("sql", "report_id", "query", "title", "script", "dashboard", "find")
                   if isinstance(args.get(k), str) and args[k]), None)
    return {"call_id": call_id, "name": started.get("name"), "label": started.get("label"),
            "detail": squeeze(detail, 1000) if detail else None, "evidence_id": (finished.get("evidence") or {}).get("id")}


def work_log(events: list[dict[str, Any]]) -> list[str]:
    """What a run read, step by step (its SQL, report or search, the result and evidence id), and the notes the person
    sent it: the context a follow-up such as "you used the wrong table" needs."""
    started = {e["payload"].get("call_id"): e["payload"] for e in events if e["type"] == "tool_started"}
    lines = []
    for event in events:
        payload = event["payload"]
        if event["type"] == "tool_finished":
            call = started.get(payload.get("call_id"), {})
            if call.get("category") not in RESEARCH:
                continue
            args = call.get("arguments") or {}
            line = str(call.get("label") or payload.get("name"))
            if isinstance(args.get("sql"), str):
                line += f": {squeeze(args['sql'], 300)}"
            line += f" -> {payload.get('summary')}" if payload.get("ok") else f" -> failed: {payload.get('summary')}"
            evidence = (payload.get("evidence") or {}).get("id")
            lines.append(line + (f" [{evidence}]" if evidence else ""))
        elif event["type"] == "steer":
            steer = payload.get("steer") or {}
            about = f" about {step_words(steer['about'])}" if steer.get("about") else ""
            lines.append(f"The person's note{about}: {steer.get('text') or steer.get('reason') or ''}".rstrip(": "))
        elif event["type"] == "systems_changed":
            lines.append("The person switched the systems to " + (", ".join(payload.get("on") or []) or "Auto"))
    if len(lines) > WORK_LINES:
        lines = [f"({len(lines) - WORK_LINES + 1} earlier steps not shown)", *lines[-(WORK_LINES - 1):]]
    return lines


@dataclass
class Exploration:
    """A portal being mapped for one person: its rounds run one after another in one conversation."""
    system: str
    name: str
    conversation_id: str
    started_at: str
    round: int = 0
    run_id: str | None = None
    state: str = "running"  # running | finished | stopped | failed
    message: str = ""
    stalls: int = 0
    before: dict[str, int] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {"system": self.system, "conversation_id": self.conversation_id, "started_at": self.started_at,
                "round": self.round, "run_id": self.run_id, "state": self.state, "message": self.message}


@dataclass
class TaskRounds:
    """A task going through every file of a folder, or one that repeats until done (work["max_runs"]), for one person:
    its rounds (runs) follow one another in one conversation."""
    work: dict[str, Any]  # Task.work(path): id, title, body, input, path, every_file, max_runs
    conversation_id: str
    round: int = 0
    run_id: str | None = None
    state: str = "running"  # running | done | stopped | failed
    message: str = ""
    stalls: int = 0
    done_before: int = 0
    left: int | None = None  # what the last run of a repeating task said is left (its Left line)
    failures: int = 0  # failed runs in a row of a repeating task: the first is tried once more (owner, 2 Nov 2026)

    @property
    def unit(self) -> str:
        return "round" if self.work.get("every_file") else "run"


@dataclass
class ActiveRun:
    id: str
    identity: Identity
    conversation_id: str
    kind: str
    question: str
    parent_run_id: str | None
    runtime_kind: str
    # Whose model answers this run: the sign-in and model the person chose in Account when the run started (it keeps
    # them to its end, whatever they choose meanwhile). None only in tests that build a run by hand.
    agent: AgentRuntime | None = None
    choice: SystemChoice | None = None  # the systems the person chose; None = Auto
    # Systems whose tools Gemini has been offered in this run (None: all). It only grows: a system switched off mid-run
    # keeps its tools in the list, and the gate refuses them, so earlier calls in the conversation stay valid.
    ever_on: frozenset[str] | None = None
    offers_ask: bool = False  # wizard_ask_for_system is in the list (some system was off)
    lane: str = "ask"  # ask | explore | task | prompts: one run per lane per person
    queued: bool = False  # a question from the prompt queue: nobody is waiting to answer a question of Gemini's
    asked: bool = False  # Gemini asked the person a question (wizard_ask_person, a storyline): it ends its turn with it
    output: str = "analysis"  # what the person asked for (the composer's Output): analysis | presentation
    steers: list[dict[str, Any]] = field(default_factory=list)  # the person's notes, and system changes, for Gemini
    rejected: list[str] = field(default_factory=list)  # evidence the person marked Not this
    seq: int = 0
    subscribers: list[asyncio.Queue[dict[str, Any]]] = field(default_factory=list)
    cancelled: bool = False
    tool_calls: int = 0
    started: float = 0.0  # time.monotonic() when the agent started; 0 until then
    slowest_step: float = 0.0  # the longest model step so far, Google's waits included (the runtime reports each)
    answer_due: str | None = None  # Gemini was told to stop gathering data: its next step writes the answer, no tools
    calls_seen: dict[str, int] = field(default_factory=dict)
    repeats_refused: int = 0
    segment: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    visual_ids: list[str] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    session: dict[str, Any] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)
    # What this run's model steps used, by provider (the runtimes' model_usage events): model, input, cached, output,
    # units, steps and, where the provider says it, cost_usd.
    usage: dict[str, dict[str, Any]] = field(default_factory=dict)
    paid: str | None = None  # the provider whose usage the guard watches in this run (ChatGPT, Claude); None: Gemini only
    budget: int | None = None  # the units this answer may use of it before it must be written (the person's usage guard)
    budget_said: bool = False
    turn: dict[str, Any] = field(default_factory=dict)  # who is working now in an Eco run (the model_turn event)
    last_tool: str = ""    # the last tool call and how it ended, for Error details
    last_status: str = ""  # the last status line the stage showed, for Error details
    waits: int = 0         # times Wizard waited for Gemini (not shown on the stage), for Error details
    waited_s: float = 0.0
    files_made: list[str] = field(default_factory=list)  # edited copies made in this run, announced to the page
    explore: dict[str, Any] | None = None  # a mapping round: {system, name, round}
    work: dict[str, Any] | None = None  # a task from Settings → Tasks: Task.work(), plus round and counts in rounds
    maps_changed: set[str] = field(default_factory=set)  # portals whose map this run added to (published after it)
    kb_saves: int = 0  # knowledge-base saves that committed in this run (a task that repeats needs progress to go on)
    needs_sign_in: bool = False  # a portal asked for a sign-in during this run
    # What this run's reads came to (run_outcome.py): failed calls not worth sending again, approaches tried, and
    # whether the request ends completed, partly completed or blocked.
    reads: run_outcome.Reads = field(default_factory=run_outcome.Reads)
    cut_short: str | None = None  # why a read Gemini asked for was refused (time, usage, repeats): the outcome says so
    ended: bool = False  # run_finished or run_failed was sent: nothing more is announced for this run
    task: asyncio.Task[None] | None = None
    title_task: asyncio.Task[None] | None = None  # Gemini naming a new chat, beside the answer


class Recorder:
    """Conversation-scoped evidence (E1, E2... stay valid across follow-ups) with run attribution, and the files attached
    to the conversation (F1, F2...)."""

    def __init__(self, store: Store, run: ActiveRun, files: Attachments | None = None):
        self.store, self.run, self.files = store, run, files

    def attachments(self) -> list[dict[str, Any]]:
        return [a for a in self.store.conversation_attachments(self.run.conversation_id) if a["user_id"] == self.run.identity.id]

    def attachment(self, label: str) -> tuple[dict[str, Any], str] | None:
        row = next((a for a in self.attachments() if a["label"] == label), None)
        if row is None or self.files is None:
            return None
        return row, self.files.text(row)

    def edit_attachment(self, label: str, operations: list[dict[str, Any]], name: str | None) -> dict[str, Any]:
        row = next((a for a in self.attachments() if a["label"] == label), None)
        if row is None or self.files is None:
            labels = ", ".join(f"{a['label']} {a['filename']}" for a in self.attachments()) or "none"
            raise ToolError("unknown_file", f"No attached file {label} in this conversation. Attached files: {labels}.")
        try:
            edited = self.files.edit(self.run.identity, self.run.conversation_id, self.run.id, row, operations, name)
        except AttachmentError as error:
            raise ToolError("edit_failed", error.message) from None
        self.run.files_made.append(edited["id"])
        return edited

    def add_evidence(self, payload: dict[str, Any]) -> str:
        evidence_id = self.store.add_evidence(self.run.conversation_id, self.run.id, self.run.identity.id, payload)
        self.run.evidence_ids.append(evidence_id)
        return evidence_id

    def get_evidence(self, evidence_id: str) -> dict[str, Any] | None:
        found = self.store.evidence(self.run.conversation_id, evidence_id)
        return found[0] if found else None

    def all_evidence(self) -> list[dict[str, Any]]:
        return self.store.evidence(self.run.conversation_id)

    def add_visual(self, payload: dict[str, Any]) -> str:
        visual_id = self.store.add_visual(self.run.conversation_id, self.run.id, payload)
        self.run.visual_ids.append(visual_id)
        return visual_id

    def all_visuals(self) -> list[dict[str, Any]]:
        return self.store.visuals(self.run.conversation_id)

    def add_deck(self, payload: dict[str, Any]) -> str:
        return self.store.add_deck(self.run.conversation_id, self.run.id, payload)

    def all_decks(self) -> list[dict[str, Any]]:
        return self.store.decks(self.run.conversation_id)

    def add_check(self, payload: dict[str, Any]) -> None:
        self.store.add_check(self.run.id, payload)
        self.run.checks.append(payload)

    def add_schedule(self, payload: dict[str, Any]) -> str:
        _, label = self.store.add_schedule(self.run.conversation_id, self.run.id, self.run.identity.id, payload)
        return label


class Bridge:
    def __init__(self, manager: RunManager, run: ActiveRun):
        self.manager, self.run = manager, run

    async def call(self, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        outcome = await self.manager.execute_tool(self.run.id, name, arguments)
        return outcome.ok, outcome.as_text()

    def describe(self) -> list[dict[str, Any]]:
        return self.manager.describe(self.run)

    def evidence_index(self) -> list[dict[str, Any]]:
        return [{"id": e["id"], "report_id": e.get("report_id")} for e in self.manager.store.evidence(self.run.conversation_id)]

    def steers_waiting(self) -> bool:
        return any(s["state"] == "waiting" for s in self.run.steers)

    async def take_steers(self) -> list[str]:
        return await self.manager.take_steers(self.run)

    def answer_now(self) -> str | None:
        return self.manager.answer_now(self.run)

    def step_took(self, seconds: float) -> None:
        self.run.slowest_step = max(self.run.slowest_step, seconds)

    def seconds_left(self) -> float:
        return self.manager.settings.run_timeout_s - (time.monotonic() - self.run.started)

    def handover(self) -> dict[str, Any]:
        run, store = self.run, self.manager.store
        mine = set(run.evidence_ids)
        return {"findings": "".join(run.segment).strip() or (run.notes[-1] if run.notes else ""), "asked": run.asked,
                "evidence": [e for e in store.evidence(run.conversation_id) if e["id"] in mine and e["id"] not in run.rejected],
                "visuals": store.visuals(run.conversation_id, run.id), "decks": store.decks(run.conversation_id, run.id),
                "notes": [str(s.get("text") or "") for s in run.steers if s["kind"] == "note" and s.get("text")],
                "rejected": list(run.rejected)}


def portal_name(services: Services, system: Any) -> str:
    portal = services.portals.settings.portal(str(system)) if services.portals else None
    return portal.name if portal else str(system or "the portal").upper()


def tool_label(name: str, args: dict[str, Any], services: Services) -> str:
    if name == "portal_run":
        what = args.get("title") or (f"saved script {args['script']}" if args.get("script") else "")
        return f"Read {portal_name(services, args.get('system'))} in your browser" + (f": {what}" if what else "")
    if name == "portal_guide":
        return f"Read Wizard's guide to {portal_name(services, args.get('system'))}"
    if name == "portal_save_script":
        return f"Kept a {portal_name(services, args.get('system'))} script: {args.get('name', '')}"
    if name == "portal_map":
        what = args.get("find") or args.get("report") or args.get("topic") or ("what is left to map" if args.get("todo") else "")
        return f"Read Wizard's map of {portal_name(services, args.get('system'))}" + (f": {what}" if what else "")
    if name == "portal_map_save":
        reports = [r for r in args.get("reports") or [] if isinstance(r, dict)]
        what = (str(reports[0].get("name") or reports[0].get("id")) if len(reports) == 1 else
                f"{len(reports)} reports" if reports else "how it works")
        return f"Added to Wizard's map of {portal_name(services, args.get('system'))}: {what}"
    if name in ("wizard_dashboards", "wizard_read_dashboard", "wizard_dashboard_files", "wizard_dashboard_read_file"):
        team = services.dashboards
        system = team.name if team else "Dashboards"
        if name == "wizard_dashboards":
            return f"Listed the {system}" + (f" for “{args['find']}”" if args.get("find") else "") + (
                f" in {args['repository']}" if args.get("repository") else "")
        if name == "wizard_dashboard_files":
            return (f"Listed the files of {args['repository']}" if args.get("repository") else
                    f"Listed the {system}' repositories") + (f" for “{args['find']}”" if args.get("find") else "")
        if name == "wizard_dashboard_read_file":
            return f"Read {args.get('repository') or 'a repository'} · {args.get('path') or 'a file'}"
        key = str(args.get("dashboard") or "")
        title = (team.title_of(key) if team else None) or key
        part = f" · {args['part']}" if args.get("part") else ""
        return f"Read {system} · {title}{part}"
    if name == "wizard_kb_save_notes":
        count = len([n for n in args.get("notes") or [] if isinstance(n, dict)])
        moves = len([m for m in args.get("moves") or [] if isinstance(m, dict)])
        removes = len([r for r in args.get("removes") or [] if isinstance(r, str)])
        if not (moves or removes):
            return f"Saved {count} note(s) to the company knowledge base"
        done = ([f"saved {count}"] if count else []) + ([f"moved or renamed {moves}"] if moves else []) + (
            [f"removed {removes}"] if removes else [])
        return f"Changed the company knowledge base: {', '.join(done)} note(s)"
    if name == "wizard_quiz_save":
        count = len([q for q in args.get("questions") or [] if isinstance(q, dict)])
        section = {"bi": "Business intelligence", "business": "Business"}.get(str(args.get("section")), "the quiz")
        return f"Published {count} quiz question(s) to the Cases site: {section}"
    if name == "wizard_kb_note_source":
        return "Read knowledge notes as files: " + ", ".join(str(i) for i in args.get("ids") or [])
    if name == "wizard_kb_standard":
        return "Read the knowledge standard"
    if name == "portal_map_route":
        count = len([r for r in args.get("reports") or [] if isinstance(r, dict)])
        return f"Said what {count} report(s) in Wizard's map of {portal_name(services, args.get('system'))} are for"
    system = name.split("_", 1)[0].upper()
    if name.endswith("_search_reports"):
        return f"Searched {system} reports for “{args.get('query', '')}”"
    if name == "wizard_search_catalog":
        return f"Searched all sources for “{args.get('query', '')}”"
    if name.endswith("_get_report_schema") or name.endswith("_run_report"):
        found = services.catalog.report(str(args.get("report_id", "")))
        title = found[1].name if found else str(args.get("report_id", "a report"))
        verb = "Inspected" if name.endswith("_get_report_schema") else "Read"
        filters = ", ".join(f"{f.get('field')}={'/'.join(map(str, f.get('values', [])))}" for f in args.get("filters", [])
                            if isinstance(f, dict))
        return f"{verb} {system} · {title}" + (f" ({filters})" if filters and verb == "Read" else "")
    return {"wizard_list_sources": "Listed the sources you can use",
            "wizard_lookup_definitions": f"Looked up “{args.get('query', '')}”",
            "wizard_browse_knowledge": f"Browsed the knowledge base{' · ' + str(args['area']) if args.get('area') else ''}",
            "wizard_read_knowledge": f"Read {', '.join(map(str, args.get('ids', [])))}",
            "wizard_read_attachment": f"Read attached file {args.get('file', '')}" + (f" · {args['part']}" if args.get("part") else ""),
            "wizard_edit_attachment": f"Edited a copy of {args.get('file', '')}: {len(args.get('operations', []))} change(s)",
            "wizard_query_attachment": f"Queried attached file {args.get('file', '')}" + (f" · {args['sheet']}" if args.get("sheet") else ""),
            "wizard_query_postgresql": f"Queried the {services.postgres_name}",
            "wizard_calculate": f"Calculated {str(args.get('expression', ''))[:80]}",
            "wizard_render_visual": f"Prepared a {args.get('kind', 'visual')}: {args.get('title', '')}",
            "wizard_schedule_brief": f"Prepared a recurring brief for Metronome: {args.get('title', '')}",
            ASK_FOR_SYSTEM: f"Asked you to switch on {args.get('system', 'a system')}",
            ASK_PERSON: f"Asked you: {str(args.get('question', ''))[:160]}",
            ASK_STORYLINES: "Asked you which story the presentation should tell",
            "wizard_make_presentation": f"Made a presentation: {str(args.get('title', ''))[:120]}"
                                        f" ({len(args.get('slides') or [])} slides)",
            "wizard_change_presentation": f"Changed presentation {args.get('deck', '')}: "
                                          f"{len(args.get('changes') or [])} change(s)",
            "wizard_read_presentation": f"Read presentation {args.get('deck', '')}",
            "wizard_check_my_data": f"Checked {len(args.get('claims', []))} figure(s) against the evidence"}.get(name, name)


def tool_summary(name: str, outcome: ToolOutcome) -> str:
    if not outcome.ok:
        return f"{outcome.error_code}: {outcome.error_message}"
    data = outcome.data
    if "schedule" in data:
        return f"{data['schedule']} waiting for your confirmation · {data['sends']}"
    if name == "portal_run":
        tables = [o for o in data.get("outputs", []) if "evidence_id" in o]
        page = (data.get("page") or {}).get("title") or ""
        text = (f"{len(tables)} table(s), {sum(o['total_rows'] for o in tables):,} rows" if tables
                else f"on {page}" if page else "done")
        stopped = data.get("stopped") or {}
        own = data.get("execution") or {}
        lead = "" if own.get("status") in (None, execution.SUCCESS) else (
            execution.SAID[own["status"]] + (f" ({own['failure_code']})" if own.get("failure_code") else "") + " · ")
        return lead + text + (f" · stopped: {stopped.get('code')}: {str(stopped.get('message') or '')[:240]}" if stopped else "") + (
            f" · {len(data['refused'])} request(s) refused" if data.get("refused") else "") + (
            " · recovered by Wizard" if data.get("recovered") else "")
    if name == "portal_guide":
        return f"{data.get('name')} guide · {len(data.get('saved_scripts', []))} saved script(s)"
    if name == "wizard_dashboards":
        shown = len(data.get("dashboards", []))
        return (f"{data.get('matching', shown):,} dashboard(s)" + (f" of {data['total']:,}" if data.get("matching") != data.get("total") else "")
                + (f" · {data['mapped']:,} mapped" if data.get("mapped") else ""))
    if name == "wizard_dashboard_files":
        if "files" in data:
            return f"{data.get('matching', 0):,} of {data.get('total', 0):,} file(s) in {data.get('repository')}"
        return f"{data.get('total', 0):,} repositories"
    if name == "wizard_dashboard_read_file":
        return f"{data.get('path')}: {data.get('chars', 0):,} of {data.get('total_chars', 0):,} characters"
    if name == "wizard_read_dashboard":
        as_of = f" · as of {str(data.get('as_of'))[:10]}" + (
            " (last commit)" if data.get("as_of_from") in ("the file's last commit", "the repository's last push") else "")
        if "tables_and_data" in data:
            parts = data["tables_and_data"]
            return (f"{data.get('title')}: {len(parts)} table(s) and chart data set(s), "
                    f"{(data.get('text') or {}).get('chars', 0):,} characters of text{as_of}")
        if "rows" in data:
            return f"{data.get('part')} {data.get('name')}: {len(data['rows']):,} of {data.get('total_rows', 0):,} rows{as_of}"
        return f"{data.get('title')} · {data.get('part')}: {data.get('chars', 0):,} characters{as_of}"
    if name == "wizard_edit_attachment":
        return f"{data['file']} {data['name']} ready to download · {len(data['changes'])} change(s)"
    if name == "portal_save_script":
        return f"saved {data.get('saved')}"
    if name == "portal_map_save":
        counts = data.get("counts") or {}
        return (f"{len(data.get('added', []))} added, {len(data.get('updated', []))} updated · map: {counts.get('mapped', 0)} "
                f"mapped, {counts.get('todo', 0)} to do")
    if name == "portal_map_route":
        return f"{len(data.get('routed', []))} routed · {data.get('left', 0)} still to route"
    if name == "portal_map":
        if "report" in data:
            return f"{data['report'].get('name') or data['report'].get('id')} ({data['report'].get('status')})"
        if "todo" in data:
            return f"{len(data['todo'])} report(s) still to map"
        if "reports" in data and "counts" not in data:
            return ", ".join(str(r.get("name") or r.get("id")) for r in data["reports"][:5]) or "nothing matches"
        counts = data.get("counts") or {}
        return f"{counts.get('mapped', 0)} report(s) mapped, {counts.get('todo', 0)} to do" if counts else "done"
    if name == ASK_FOR_SYSTEM:
        return f"waiting for you to switch on {data.get('name')}"
    if name == ASK_PERSON:
        return "waiting for your answer: " + " · ".join(str(o) for o in data.get("options") or [])
    if name == ASK_STORYLINES:
        return "waiting for your storyline: " + " · ".join(str(s.get("title")) for s in data.get("storylines") or [])
    if "deck_id" in data:
        warned = len(data.get("warnings") or [])
        return (f"{data['deck_id']}: {data['slides']} slides" + (f", version {data['version']}" if data.get("version", 1) > 1
                else "") + (f" · {warned} thing(s) to fix" if warned else ""))
    if name.endswith("_run_report"):
        extra = f" of {data['total_rows']}" if data.get("truncated") else ""
        as_of = f" · as of {str(data.get('as_of'))[:10]}" if data.get("as_of") else ""
        return f"{data.get('row_count', 0)}{extra} rows{as_of}"
    if "results" in data:
        return f"{len(data['results'])} report(s) found"
    if "row_count" in data:
        return f"{data['row_count']:,} row{'' if data['row_count'] == 1 else 's'}" + (" (more available)" if data.get("truncated") else "")
    if "definitions" in data:
        return ", ".join(str(d.get("title") or d.get("id")) for d in data["definitions"]) or "no definition found"
    if "notes" in data:
        if "areas" in data:
            return f"{len(data['notes'])} note(s) in {len(data['areas'])} area(s)"
        # Notes read whole carry a title; a note's file (wizard_kb_note_source) carries its id and path only.
        return ", ".join(str(n.get("title") or n.get("id") or n.get("path")) for n in data["notes"]) or "no note found"
    if "file" in data and "text" in data:
        return f"{data.get('name')}: {data.get('chars', 0):,} characters" + (" (more to read)" if data.get("next_offset") else "")
    if "result" in data:
        return f"= {data['result']:,.6g}"
    if "visual_id" in data:
        return f"{data['visual_id']} ready"
    if "overall" in data:
        return f"{data['overall']}: {data.get('summary', '')}"
    if "sources" in data:
        return f"{len(data['sources'])} source(s)"
    if "report_id" in data:
        return str(data.get("name", ""))
    return "done"


def tool_event(call_id: str, name: str, outcome: ToolOutcome) -> tuple[dict[str, Any], dict[str, Any]]:
    """A finished call's event and its structured result. `ok` says the step did what it was for; `transport_ok` says
    the tool answered. A read that stopped at a step, met an error or was refused its data is not ok though the tool
    ran, and one that is partial, empty, still running or only a description is ok with its `status` saying which."""
    structured = execution.of_outcome(name, outcome.ok, outcome.data, outcome.error_code, outcome.error_message)
    step_ok = outcome.ok and structured["status"] not in execution.NOT_OK
    finished: dict[str, Any] = {"call_id": call_id, "name": name, "ok": step_ok, "duration_ms": outcome.duration_ms,
                                "summary": tool_summary(name, outcome), **execution.event_fields(structured)}
    if not outcome.ok:
        finished["error_code"] = outcome.error_code
    elif not step_ok:
        finished["error_code"] = str((outcome.data.get("stopped") or {}).get("code") or structured.get("failure_code") or "failed")
    return finished, structured


def entitled_to(identity: Identity, evidence: dict[str, Any]) -> bool:
    system, report_id = evidence.get("system"), evidence.get("report_id")
    if system == "attachment":
        return True  # the user's own file in their own conversation (callers check the conversation owner)
    if not system or not report_id or not identity.can_see_report(system, report_id):
        return False
    allowed = identity.allowed_markets(system)
    keys = [c["key"] for c in evidence.get("columns", [])]
    if allowed is None or "market" not in keys:
        return True
    index = keys.index("market")
    return {row[index] for row in evidence.get("rows", [])} <= allowed


class RunManager:
    def __init__(self, settings: Settings, store: Store, registry: ToolRegistry, services: Services, runtime: AgentRuntime):
        self.settings, self.store, self.registry, self.services, self.runtime = settings, store, registry, services, runtime
        # Whose model answers a person's runs (providers.py: Gemini, ChatGPT or Claude under their own sign-in, and the
        # model they chose); None: the one runtime above answers everyone.
        self.pick: Callable[[Identity], AgentRuntime] | None = None
        self.usage: usage_guard.UsageGuard | None = None  # set by the app: what answers use, and the person's limits
        self.active: dict[str, ActiveRun] = {}
        self._semaphore: asyncio.Semaphore | None = None
        self.attachments = Attachments(settings, store)
        self.awake = KeepAwake()
        self.explorations: dict[str, Exploration] = {}  # by person
        self.task_rounds: dict[str, TaskRounds] = {}  # by person
        self.task_board: Any = None  # tasks.TaskBoard, set by the app: records each round's run
        # Told when a task ended, after its last round or run: (person, task id, conversation, outcome, message), outcome
        # done | failed | stopped. The task queue (task_queue.py) starts the next task from it.
        self.on_task_end: Callable[[Identity, str, str, str, str], Awaitable[None]] | None = None
        self.task_queue: Any = None  # task_queue.TaskQueues, set by the app: a running queue keeps Wizard busy
        # Told when a question from the prompt queue ended (prompt_queue.py), with the run's row: the queue goes on.
        self.on_prompt_end: Callable[[Identity, dict[str, Any]], Awaitable[None]] | None = None
        self.prompt_queue: Any = None  # prompt_queue.PromptQueues, set by the app: a running queue keeps Wizard busy
        self.closing = False  # the service is shutting down: runs cancelled now were interrupted, not stopped by anyone

    @property
    def semaphore(self) -> asyncio.Semaphore:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.settings.max_concurrent_runs)
        return self._semaphore

    # Lifecycle ---------------------------------------------------------------------------------------------------------
    def start(self, identity: Identity, conversation_id: str, question: str, kind: str = "ask",
              parent_run_id: str | None = None, explore: dict[str, Any] | None = None,
              choice: SystemChoice | None = None, work: dict[str, Any] | None = None,
              queued: bool = False, output: str = "analysis") -> dict[str, Any]:
        # A question, a portal being mapped, a task and a question from the prompt queue run side by side: one of each
        # per person.
        lane = PROMPTS_LANE if queued else kind if kind in LANES else "ask"
        if any(r.identity.id == identity.id and r.lane == lane for r in self.active.values()):
            raise Busy(PROMPTS_BUSY if queued else LANES.get(lane, "A question is already running for you. Wait for it "
                                                                   "or cancel it."))
        if len(self.active) >= self.settings.max_concurrent_runs * 4:
            raise Busy("Wizard is busy. Try again in a minute.")
        run_id = new_id("run")
        agent = self.runtime_for(identity)
        if kind != "ask":
            # In Eco only a question is shared between two models. A check, a brief, a task and a portal map are tool
            # work from start to end: Gemini's run, recorded and named as Gemini's.
            agent = getattr(agent, "worker", agent)
        shown_output = output if kind == "ask" and output in OUTPUTS else "analysis"
        row = {"id": run_id, "conversation_id": conversation_id, "user_id": identity.id, "kind": kind,
               "question": question, "status": "queued", "runtime": agent.kind, "runtime_label": agent.label(),
               "model": agent.model, "check_status": "NOT_CHECKED", "parent_run_id": parent_run_id,
               "created_at": now(), "systems": encode_systems(choice),
               "output": shown_output}
        self.store.create_run(row)
        self.store.touch_conversation(conversation_id, question[:80] if kind == "ask" else None)
        run = ActiveRun(run_id, identity, conversation_id, kind, question, parent_run_id, agent.kind, agent=agent,
                        explore=explore,
                        work=work, choice=choice, ever_on=None if choice is None else choice.on,
                        offers_ask=bool(choice and choice.off()), lane=lane, queued=queued, output=shown_output)
        self.active[run_id] = run
        loop = asyncio.get_running_loop()
        if kind == "ask" and hasattr(agent, "title") and len(self.store.runs(conversation_id)) == 1:
            run.title_task = loop.create_task(self._title(run, question[:80]))
        run.task = loop.create_task(self._execute(run))
        return row

    async def _title(self, run: ActiveRun, fallback: str) -> None:
        """The model names a new chat from its first question (the runtimes Wizard runs the loop of; the others keep the
        question).
        The name replaces the question only while the chat still carries it: a name the person gave it stays."""
        try:
            title = await self.agent(run).title(self.settings.user_home(run.identity.id), run.identity.id,  # type: ignore[attr-defined]
                                                run.id, run.question)
            if title and title != fallback:
                self.store.retitle_conversation(run.identity.id, run.conversation_id, fallback, title)
        except Exception:  # noqa: BLE001 - a missing name never touches the answer
            log.exception("run %s: naming the chat failed", run.id)

    def runtime_for(self, identity: Identity) -> AgentRuntime:
        """Whose model answers this person's next run."""
        return self.pick(identity) if self.pick else self.runtime

    def agent(self, run: ActiveRun) -> AgentRuntime:
        return run.agent or self.runtime

    def who(self, run: ActiveRun) -> str:
        """Whose model is working in this run, as the person reads it (Gemini, ChatGPT, Claude): in an Eco run, the
        one at work now."""
        return str(run.turn.get("by") or getattr(self.agent(run), "name", "Gemini"))

    @staticmethod
    def paid_provider(agent: AgentRuntime, kind: str) -> str | None:
        """The provider whose usage the guard watches for a run: the person's ChatGPT or Claude. In Eco that is the
        model that plans and writes, and only a question uses it (everything else runs on Gemini alone)."""
        lead = getattr(agent, "lead", None)
        if lead is not None:
            return usage_guard.provider_of(lead.kind) if kind == "ask" else None
        provider = usage_guard.provider_of(agent.kind)
        return provider if provider in usage_guard.PAID else None

    def cancel(self, user_id: str, run_id: str) -> bool:
        run = self.active.get(run_id)
        if not run or run.identity.id != user_id:
            return False
        run.cancelled = True
        if run.task:
            run.task.cancel()
        return True

    async def finished(self, run_id: str, timeout: float = 20) -> None:
        """Wait for a run's task to end (after a cancel), so the person's next question is not refused as busy."""
        run = self.active.get(run_id)
        if run and run.task:
            await asyncio.wait({run.task}, timeout=timeout)

    # The person steering a run ------------------------------------------------------------------------------------------
    def steer(self, user_id: str, run_id: str, text: str, call_id: str | None = None,
              reason: str | None = None) -> dict[str, Any] | None:
        """A note the person sends while the run works. Gemini reads it before its next step (take_steers); a note about
        one step names that step, and its evidence is left out of the answer. None: no such active run."""
        run = self.active.get(run_id)
        if not run or run.identity.id != user_id:
            return None
        about = step_about(self.store.events(run.id), call_id) if call_id else None
        steer = {"id": f"s{sum(1 for s in run.steers if s['kind'] == 'note') + 1}", "kind": "note", "text": text,
                 "reason": reason if about else None, "about": about, "at": now(), "state": "waiting",
                 "message": steer_text(text, about, reason, datetime.now().strftime("%H:%M"))}
        run.steers.append(steer)
        if about and about.get("evidence_id"):
            run.rejected.append(str(about["evidence_id"]))
        self._publish(run, "steer", {"steer": public_steer(steer)})
        return public_steer(steer)

    def change_systems(self, user_id: str, run_id: str, choice: SystemChoice | None) -> bool:
        """The person changed the systems picker while the run works: the gate follows at once, newly switched-on
        systems bring their tools at Gemini's next step, and Gemini is told what changed."""
        run = self.active.get(run_id)
        if not run or run.identity.id != user_id:
            return False
        before = run.choice
        if (before is None or before.auto) and (choice is None or choice.auto) and \
                (before.on if before else None) == (choice.on if choice else None):
            return True
        names = (choice or before).names  # type: ignore[union-attr]
        was = before.on if before else frozenset(names)
        now_on = choice.on if choice else frozenset(names)
        run.choice = choice
        run.ever_on = None if choice is None or run.ever_on is None else run.ever_on | choice.on
        run.offers_ask = run.offers_ask or bool(choice and choice.off())
        self.store.update_run(run.id, systems=encode_systems(choice))
        on = [names[s] for s in names if s in now_on]
        off = [names[s] for s in names if s not in now_on]
        chosen = None if choice is None else choice.chosen()
        self._publish(run, "systems_changed", {"systems": chosen, "on": on if chosen is not None else [], "off": off})
        run.steers.append({"id": f"x{len(run.steers) + 1}", "kind": "systems", "state": "waiting", "message": systems_changed_text(
            on if chosen is not None else [], off, [names[s] for s in names if s in now_on - was],
            [names[s] for s in names if s in was - now_on])})
        return True

    async def take_steers(self, run: ActiveRun) -> list[str]:
        """The person's notes Gemini has not read: marked read on the page as they are handed over."""
        messages = []
        for steer in run.steers:
            if steer["state"] != "waiting":
                continue
            steer["state"] = "read"
            messages.append(steer["message"])
            if steer["kind"] == "note":
                await self.emit(run, "steer_read", {"steer_id": steer["id"]})
        return messages

    def describe(self, run: ActiveRun, scope: str | None = None) -> list[dict[str, Any]]:
        """The tools Gemini is offered in this run: those of the systems that are (or were) on, and Wizard's own."""
        catalogs = [s.id for s in self.services.catalog.systems]
        portals = [p.id for p in self.services.portals.settings.portals] if self.services.portals else []
        shown = None if run.choice is None or run.ever_on is None else SystemChoice(run.ever_on, run.choice.names)
        reads_path = run.kind == "task" and bool((run.work or {}).get("path"))
        return [t for t in self.registry.describe(scope)
                if (run.offers_ask if t["name"] == ASK_FOR_SYSTEM else offered(t["name"], shown, catalogs, portals))
                and (reads_path or t["name"] not in TASK_FILE_NAMES)
                and ((run.kind == "ask" and not run.queued) or t["name"] not in ASKING)
                and (run.kind not in ("task", "explore") or t["name"] not in DECK_NAMES)
                and (run.kind in ("task", "explore") or t["name"] != COMPARE_EVIDENCE)]

    def subscribe(self, run_id: str) -> asyncio.Queue[dict[str, Any]] | None:
        run = self.active.get(run_id)
        if run is None:
            return None
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        run.subscribers.append(queue)
        return queue

    def unsubscribe(self, run_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        run = self.active.get(run_id)
        if run and queue in run.subscribers:
            run.subscribers.remove(queue)

    def busy(self) -> bool:
        """Something is running or about to start its next run by itself: a run, a task's rounds, or a task queue. The
        desktop app restarts its service only when this is False (app.py)."""
        return (bool(self.active) or any(r.state == "running" for r in self.task_rounds.values())
                or bool(self.task_queue is not None and self.task_queue.running())
                or bool(self.prompt_queue is not None and self.prompt_queue.running()))

    async def shutdown(self) -> None:
        self.closing = True
        for run in list(self.active.values()):
            self.cancel(run.identity.id, run.id)
        tasks = [r.task for r in self.active.values() if r.task]
        if tasks:
            await asyncio.wait(tasks, timeout=20)

    # Events ------------------------------------------------------------------------------------------------------------
    async def emit(self, run: ActiveRun, kind: str, payload: dict[str, Any]) -> None:
        if kind == "text_delta":
            run.segment.append(str(payload.get("text", "")))
        # A note the person sent is read before Gemini goes on: what it wrote until then is an interim note, not the answer.
        cli = getattr(getattr(self.agent(run), "worker", None), "kind", run.runtime_kind) == "gemini-cli"
        boundary = kind == "steer_read" or ((kind == "model_tool_trace" and payload.get("phase") == "use")
                                            if cli else kind == "tool_started")
        if boundary and "".join(run.segment).strip():
            text = "".join(run.segment).strip()
            run.segment.clear()
            run.notes.append(text)
            self._publish(run, "note", {"text": text})
        elif boundary:
            run.segment.clear()
        if kind == "findings":
            # An Eco run: what Gemini wrote last is its findings for the model that writes the answer, not the answer.
            text = "".join(run.segment).strip()
            run.segment.clear()
            if text:
                self._publish(run, "note", {"text": text, "role": "findings", "by": payload.get("by")})
            return
        if kind == "eco_answer_failed":
            run.segment.clear()  # what the lead had written of its answer is dropped: Gemini's findings follow
        elif kind == "model_turn":
            run.turn = dict(payload)
        elif kind == "model_usage":
            before = int(run.usage.get(run.paid or "", {}).get("units") or 0)
            payload = self._spent(run, payload)
        if kind == "agent_session":
            run.session = payload
            self.store.update_run(run.id, session_id=payload.get("session_id"), model=payload.get("model") or self.agent(run).model)
        elif kind == "agent_stats":
            run.stats = dict(payload.get("stats") or {})
        elif kind == "warning":
            run.warnings.append(str(payload.get("message", ""))[:500])
        elif kind == "status":
            run.last_status = str(payload.get("message", ""))[:500]
        elif kind == "model_wait":
            run.waits += 1
            run.waited_s += float(payload.get("seconds") or 0)
        self._publish(run, kind, payload)
        if kind == "model_usage" and run.budget and run.paid and not run.ended:
            used = int(run.usage.get(run.paid, {}).get("units") or 0)
            a_step = bool(payload.get("input") or payload.get("output"))  # not a runtime's cost-only report at its end
            if before >= usage_guard.HARD_STOP * run.budget and payload.get("provider") == run.paid and a_step:
                # The model was told to write its answer at the budget and kept going (a runtime that runs its own
                # loop): the run stops here rather than use the plan up. The step that crossed the line is not the one
                # stopped (it may have been the answer): the one after it is.
                raise AgentFailure("usage_guard", f"Wizard stopped this run: it used twice its usage budget of "
                                   f"{usage_guard.NAMES[run.paid]} ({usage_guard.short(used)} weighted tokens; the guard "
                                   f"allows about {usage_guard.short(run.budget)} an answer). Ask a narrower question, "
                                   "switch on Eco, or change the guard in the model menu beside the question box.")

    def _spent(self, run: ActiveRun, payload: dict[str, Any]) -> dict[str, Any]:
        """One model step's tokens: added to the run's own count and the person's day, and sent on with the run's total
        so the page can show it."""
        provider = str(payload.get("provider") or "gemini")
        kept = run.usage.setdefault(provider, {"model": payload.get("model"), "input": 0, "cached": 0, "output": 0,
                                               "units": 0, "steps": 0})
        for key in ("input", "cached", "output"):
            kept[key] += int(payload.get(key) or 0)
        kept["steps"] += 1 if payload.get("input") or payload.get("output") else 0  # a cost-only report is not a step
        kept["model"] = payload.get("model") or kept["model"]
        kept["units"] = usage_guard.units(kept["input"], kept["cached"], kept["output"])
        if isinstance(payload.get("cost_usd"), int | float):
            kept["cost_usd"] = round(float(kept.get("cost_usd") or 0.0) + float(payload["cost_usd"]), 6)
        if self.usage is not None:
            with contextlib.suppress(Exception):  # counting never stops an answer
                self.usage.record(run.identity.id, payload)
        return {**payload, "units": kept["units"], "budget": run.budget if provider == run.paid else None}

    def _over_budget(self, run: ActiveRun) -> str | None:
        """Why this run must stop gathering data, when it has used its answer budget; None while it has not."""
        if not run.budget or not run.paid:
            return None
        used = int(run.usage.get(run.paid, {}).get("units") or 0)
        if used < run.budget:
            return None
        if not run.budget_said:
            run.budget_said = True
            level = self.usage.level(run.identity.id).name if self.usage else "Standard"
            message = (f"Wizard stopped gathering data: this answer reached its usage budget of "
                       f"{usage_guard.NAMES[run.paid]} (guard: {level}, about {usage_guard.short(run.budget)} weighted "
                       "tokens an answer). The answer is written from what was found. The guard is in the model menu "
                       "beside the question box.")
            run.warnings.append(message)
            self._publish(run, "warning", {"message": message})
        return "This run has used its usage budget."

    def _left(self, run: ActiveRun) -> float:
        """Seconds this run's model may still work: its time limit, less what an Eco run keeps for the answer's writer."""
        reserve = float(getattr(self.agent(run), "reserve_s", 0)) if run.kind == "ask" else 0.0
        reserve = min(reserve, self.settings.run_timeout_s / 4)  # a short time limit still leaves most of it for the data
        return self.settings.run_timeout_s - reserve - (time.monotonic() - run.started)

    def _publish(self, run: ActiveRun, kind: str, payload: dict[str, Any]) -> None:
        run.seq += 1
        stamp = self.store.add_event(run.id, run.seq, kind, payload)
        event = {"seq": run.seq, "type": kind, "ts": stamp, "payload": payload}
        for queue in list(run.subscribers):
            queue.put_nowait(event)

    # Tools -------------------------------------------------------------------------------------------------------------
    async def execute_tool(self, run_id: str, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        run = self.active.get(run_id)
        if run is None or run.cancelled:
            return ToolOutcome(False, {}, 0, "run_not_active", "This run is no longer active.")
        run.tool_calls += 1
        call_id = f"c{run.tool_calls}"
        args = arguments if isinstance(arguments, dict) else {}
        spec = self.registry.specs.get(name)
        encoded = json.dumps(args, default=str)
        shown = json.loads(encoded) if len(encoded) <= 4000 else {"truncated": True}
        await self.emit(run, "tool_started", {"call_id": call_id, "name": name, "label": tool_label(name, args, self.services),
                                              "category": spec.category if spec else "unknown", "arguments": shown})
        outcome = self._bound(run, name, args, spec.category if spec else None)
        if outcome is None:
            context = ToolContext(identity=run.identity, run_id=run.id, recorder=Recorder(self.store, run, self.attachments),
                                  services=self.services, choice=run.choice, task=run.work if run.kind == "task" else None,
                                  kind=run.kind)
            outcome = await asyncio.to_thread(self.registry.execute, name, args, context)
            system = system_of(name, args)
            run.reads.note(name, args, spec.category if spec else None, system, call_signature(name, args), outcome)
            outcome = run.reads.with_tried(system, name, outcome)
        if spec and spec.category == "source":
            self.store.audit(run.identity.id, f"tool:{name}", run_id=run.id,
                             system=str(args.get("system")) if name.startswith("portal_") else name.split("_", 1)[0],
                             report_id=str(args.get("report_id")) if args.get("report_id") else None,
                             outcome="ok" if outcome.ok else str(outcome.error_code),
                             detail={"filters": [f.get("field") for f in args.get("filters", []) if isinstance(f, dict)],
                                     "group_by": args.get("group_by")})
        # What the call came to, apart from whether it ran (execution.py): a read that stopped at a step, met an error
        # or read nothing it was for is not an `ok` step, though the tool answered (owner, 14 Dec 2026: a read that
        # stopped at its second step was recorded `ok: true`).
        finished, structured = tool_event(call_id, name, outcome)
        step_ok = bool(finished["ok"])
        run.last_tool = f"{name} at {datetime.now().strftime('%H:%M:%S')}: " + (
            "ok" if step_ok else f"{finished['error_code']}: {outcome.error_message or structured.get('failure_code') or ''}".strip(": "))
        if self.settings.diagnostics and spec and spec.category == "source" and (
                structured["status"] != execution.SUCCESS or structured.get("recovery_attempts") or outcome.data.get("recovered")):
            # For the developer view and the run's history: what the read chose, what it met and what Wizard did about
            # it. Structured and redacted by the tool; never a session, a token or a row.
            retrieval = outcome.data.get("retrieval") if isinstance(outcome.data.get("retrieval"), dict) else {}
            await self.emit(run, "diagnostic", {
                "source": "read", "call_id": call_id, "tool": name, "system": system_of(name, args),
                "outcome": structured["status"], "execution": structured,
                **({"approach": run_outcome.approach(name, args)} if run_outcome.is_read(name) else {}),
                **({"readiness": outcome.data["readiness"]} if outcome.data.get("readiness") else {}),
                **({"recovered": outcome.data["recovered"]} if outcome.data.get("recovered") else {}),
                **({"retrieval": {k: retrieval[k] for k in ("outcome", "rows", "tables", "kind", "why", "tried") if k in retrieval}}
                   if retrieval else {})})
        first = outcome.data.get("evidence_id") or (outcome.data.get("evidence_ids") or [None])[0] if outcome.ok else None
        if first:  # a brief's test run reads several queries; the step shows its first
            evidence = self.store.evidence(run.conversation_id, first)[0]
            finished["evidence"] = evidence_summary(evidence)
        await self.emit(run, "tool_finished", finished)
        if outcome.ok and "visual_id" in outcome.data:
            visual = self.store.visuals(run.conversation_id, run.id)[-1]
            await self.emit(run, "visual_added", {"visual": visual})
        if outcome.ok and "schedule" in outcome.data:
            schedule = next(s for s in self.store.schedules(run.conversation_id, run.id) if s["label"] == outcome.data["schedule"])
            await self.emit(run, "schedule_proposed", {"schedule": public_schedule(schedule)})
        if outcome.ok and ((name in MAP_WRITES and outcome.data.get("proven", True)) or
                           (name == "portal_save_script" and outcome.data.get("in_map")) or
                           # a validated script promoted, the portal's menu merged in, a script conflict settled
                           outcome.data.get("map_changed")):
            run.maps_changed.add(str(outcome.data.get("system")))
        if outcome.ok and name == "wizard_kb_save_notes":
            run.kb_saves += 1
        if not outcome.ok and outcome.error_code == "sign_in_required":
            run.needs_sign_in = True
            await self._sign_in_needed(run, system_of(name, args))
        if outcome.ok and "deck_id" in outcome.data:
            deck = next(d for d in self.store.decks(run.conversation_id, run.id) if d["id"] == outcome.data["deck_id"])
            await self.emit(run, "deck_added", {"deck": deck})
        if outcome.ok and name == ASK_STORYLINES:
            run.asked = True
            await self.emit(run, "storylines_proposed", {"question": outcome.data["question"],
                                                         "storylines": outcome.data["storylines"],
                                                         "why": outcome.data.get("why")})
        if outcome.ok and name == ASK_PERSON:
            run.asked = True
            await self.emit(run, "person_asked", {"question": outcome.data["question"], "options": outcome.data["options"],
                                                  "why": outcome.data.get("why")})
        if outcome.ok and name == ASK_FOR_SYSTEM:
            await self.emit(run, "system_requested", {"system": outcome.data["system"], "name": outcome.data["name"],
                                                      "reason": outcome.data["reason"]})
        if outcome.ok and name == "wizard_edit_attachment":
            made = next((a for a in self.store.conversation_attachments(run.conversation_id) if a["id"] == outcome.data["attachment_id"]), None)
            if made is not None:
                await self.emit(run, "file_made", {"attachment": public_attachment(made)})
        if outcome.ok and name == "wizard_check_my_data":
            await self.emit(run, "check_result", {"overall": outcome.data["overall"], "summary": outcome.data["summary"],
                                                  "claims": outcome.data["claims"], "replays": outcome.data["replays"]})
        return outcome

    def _bound(self, run: ActiveRun, name: str, args: dict[str, Any], category: str | None) -> ToolOutcome | None:
        """Stop a run from spinning without choosing its route: refuse an identical repeat, and once the run keeps
        repeating or nears its time limit, refuse further research so Gemini answers with what it has. A refusal is a
        tool error Gemini reads; the run goes on. None means the call may run."""
        in_rounds = run.kind == "task" and bool((run.work or {}).get("every_file"))
        limit = (min(EXPLORE_TOOL_CALLS, self.settings.max_tool_calls) if run.kind == "explore" else
                 min(TASK_ROUND_TOOL_CALLS, self.settings.max_tool_calls) if in_rounds else self.settings.max_tool_calls)
        if run.tool_calls > limit and not ((run.kind == "explore" and name in MAP_WRITES) or (in_rounds and name in TASK_WRITES)):
            run.cut_short = run.cut_short or f"The run reached its limit of {limit} tool calls."
            return ToolOutcome(False, {}, 0, "tool_budget_exhausted",
                               f"This run reached its limit of {limit} tool calls. " + (
                                   "Save what you learned with portal_map_save if you have not, then summarise this round; "
                                   "Wizard starts the next round." if run.kind == "explore" else
                                   "Save what you have with wizard_kb_save_notes, mark the files you finished with "
                                   "wizard_task_files_done, then summarise this round; Wizard starts the next round with "
                                   "the files left." if in_rounds else
                                   "Answer with what you have and say what is missing."))
        if name in ASKING and (run.kind != "ask" or run.queued):
            return ToolOutcome(False, {}, 0, "no_one_to_ask",
                               "Nobody is waiting to answer a question in this run: decide yourself, and say what you "
                               "assumed in your summary." + (" Choose the storyline the evidence supports best and make "
                                                             "the presentation with it." if name == ASK_STORYLINES else ""))
        if name in ASKING and run.asked:
            return ToolOutcome(False, {}, 0, "already_asked", "You already asked the person a question in this run: end "
                                                              "your turn with it.")
        if run.asked and (category in RESEARCH or name in MAP_WRITES):
            return ToolOutcome(False, {}, 0, "asked_person",
                               "You asked the person a question: end your turn now with it. Their choice comes as their "
                               "next message.")
        if name in TASK_ONLY and run.kind != "task":
            return ToolOutcome(False, {}, 0, "task_only",
                               f"{name} changes the company knowledge base or its site, so it runs only in a task from "
                               "Settings → Tasks. Answer the question without it.")
        if name in TASK_FILE_NAMES and not (run.kind == "task" and (run.work or {}).get("path")):
            return ToolOutcome(False, {}, 0, "task_only",
                               f"{name} reads the folder or file the person chose for a task in Settings → Tasks; this run "
                               "has none. To read a file the person attached, use wizard_read_attachment.")
        system = system_of(name, args)
        if run.choice is not None and system and not run.choice.allows(system):
            on = ", ".join(run.choice.name(s) for s in run.choice.names if s in run.choice.on)
            return ToolOutcome(False, {}, 0, "system_off",
                               f"{run.choice.why_off(system)}: " + ("use the other systems" if run.choice.auto else
                                                                    f"the person chose {on}. Use those") +
                               f", or call {ASK_FOR_SYSTEM} if the answer needs {run.choice.name(system)}.")
        signature = call_signature(name, args)
        run.calls_seen[signature] = seen = run.calls_seen.get(signature, 0) + 1
        if seen > REPEAT_LIMIT and not (run.kind == "task" and name in TASK_REREADS):
            run.repeats_refused += 1
            log.warning("run %s: Gemini repeated an identical %s call (%d times); refused", run.id, name, seen)
            return ToolOutcome(False, {}, 0, "repeated_call",
                               f"You already made this exact call {REPEAT_LIMIT} times in this run; the tools are read-only, "
                               "so it returns the same result. Use that result, change the call, or answer with what you have.")
        again = run.reads.failed_before(signature)
        if again is not None:  # it failed for a reason the same call cannot change: inspect the error, do not resend
            run.repeats_refused += 1
            log.warning("run %s: Gemini sent again a %s call that had failed (%s); refused", run.id, name,
                        run.reads.failed[signature]["code"])
            return again
        if category is not None and category not in RESEARCH:
            return None
        if run.repeats_refused >= LOOP_STOP:
            self._answer_due(run, "This run kept repeating calls.")
            run.cut_short = run.cut_short or "The run kept repeating calls and was held to its answer."
            return ToolOutcome(False, {}, 0, "loop_stopped",
                               "This run keeps repeating calls. Stop gathering data and write your answer now with what you "
                               "have; say what is missing.")
        over = self._over_budget(run)
        if over:
            self._answer_due(run, over)
            run.cut_short = run.cut_short or over  # a read Gemini asked for was refused: the outcome says so
            return ToolOutcome(False, {}, 0, "usage_budget_reached",
                               f"{over} Stop gathering data and write your answer now with what you have; say what is "
                               "missing, and that the person can ask for the rest in a follow-up." + (
                                   " Save what you have first." if run.kind in ("task", "explore") else ""))
        left = self._left(run)
        if run.started and left < wrap_up_window(self.settings.run_timeout_s, run.slowest_step):
            self._answer_due(run, f"About {max(1, round(left / 60))} minute(s) remain before this run's time limit.")
            run.cut_short = run.cut_short or "The run reached its time limit before every read it wanted."
            return ToolOutcome(False, {}, 0, "time_nearly_up",
                               f"About {max(1, round(left / 60))} minute(s) remain before this run's time limit. Stop "
                               "gathering data and write your answer now with what you have; say what is missing. If what "
                               "you have does not answer what was asked (its period, granularity, breakdown or markets), "
                               "say so in your first sentence and name the source that holds it.")
        return None

    def _answer_due(self, run: ActiveRun, why: str) -> None:
        """A question's next step writes the answer once Gemini is told to stop gathering data. A task or a mapping round
        may still save what it learned (map and note writes stay open), so only its last step is held to the answer."""
        if run.kind not in ("task", "explore") and run.answer_due is None:
            run.answer_due = why

    def answer_now(self, run: ActiveRun) -> str | None:
        """Why Gemini's next step must be its answer, with tools off (the Code Assist route asks before each step, and
        puts this in that step's system instruction): it was told to stop gathering data, or about one of its slow
        steps is left before the time limit. None otherwise; asking the person alone does not make it due."""
        if not run.started:
            return None
        left = self._left(run)
        if run.answer_due is None:
            over = self._over_budget(run)
            if over:
                self._answer_due(run, over)
        why = run.answer_due
        if left < last_step_window(self.settings.run_timeout_s, run.slowest_step):
            why = f"About {max(1, round(left / 60))} minute(s) remain before this run's time limit."
        if why is None:
            return None
        if run.asked:  # it ends its turn with its question by itself; only the time limit holds it to that
            return f"{why} You asked the person a question: end your turn with it now. No more tools in this run."
        if run.kind == "task":
            return (f"{why} No more tools in this run: write your final message now, as the task asks (what you did, "
                    "what you proved, what is left and why, and its last line).")
        if run.kind == "explore":
            return f"{why} No more tools in this round: summarise what you mapped and what is left now."
        return (f"{why} No more tools in this run: write your answer now from the evidence you have, citing it. If it does "
                "not answer what was asked (its period, granularity, breakdown or markets), say so in your first sentence "
                "and name the source that holds it.")

    def _database(self, run: ActiveRun) -> tuple[str, list[str]] | None:
        """The database's name and the schemas Gemini may query, when the company limits them and this run may query it."""
        postgres = self.services.postgres
        if postgres is None or not postgres.settings.schemas or run.kind == "explore":
            return None
        if run.choice is not None and not run.choice.allows("postgresql"):
            return None
        return self.services.postgres_name, list(postgres.settings.schemas)

    # Execution ---------------------------------------------------------------------------------------------------------
    def history(self, run: ActiveRun) -> list[Turn]:
        """The conversation so far: each answer with what Wizard read for it, and answers the person stopped (often to
        send a note), so a follow-up such as "you used the wrong table" knows which table."""
        turns = []
        for previous in self.store.runs(run.conversation_id):
            if previous["id"] == run.id:
                continue
            if previous["status"] == "succeeded" and previous.get("answer"):
                answer = previous["answer"]
            elif previous["status"] == "cancelled":
                answer = STOPPED
            else:
                continue
            # A mapping round continues from the portal map, a task's round from the files marked done and a task's
            # next run from the knowledge base it changed, not from the earlier rounds' steps.
            rounds = run.kind == "explore" or (run.kind == "task" and bool((run.work or {}).get("every_file")
                                                                           or (run.work or {}).get("max_runs")))
            work = [] if rounds else work_log(self.store.events(previous["id"]))
            turns.append(Turn(run_title(previous["kind"], previous["question"]), answer, work))
        return turns

    async def _execute(self, run: ActiveRun) -> None:
        with self.awake:  # a sleeping PC would stop the answer half-way: it stays awake until the run ends
            await self._answer(run)
        for system in sorted(run.maps_changed):
            await self._publish_map(system)
        if run.kind == "explore":
            await self._next_round(run)
        if run.kind == "task":
            ended: tuple[str, str, str] | None
            try:
                ended = self._next_task_round(run)
            except Exception:  # noqa: BLE001 - a task's rounds must end in a state the person sees, never stay "running"
                log.exception("task round after run %s", run.id)
                ended = (str((run.work or {}).get("id")), "failed", "Wizard could not go on after this run.")
                rounds = self.task_rounds.get(run.identity.id)
                if rounds is not None and rounds.state == "running":
                    rounds.state, rounds.message = "failed", (f"Wizard could not start the next {rounds.unit}: press "
                                                              f"{'Continue' if rounds.unit == 'round' else 'Run again'}.")
                    ended = (rounds.work["id"], rounds.state, rounds.message)
                    if self.task_board is not None:
                        self.task_board.ended(rounds.work["id"], rounds.run_id or run.id, rounds.state, rounds.message)
            if ended is not None and self.on_task_end is not None:
                try:
                    await self.on_task_end(run.identity, ended[0], run.conversation_id, ended[1], ended[2])
                except Exception:  # noqa: BLE001 - the queue says what went wrong itself; the run is over either way
                    log.exception("task end after run %s", run.id)
        if run.queued and self.on_prompt_end is not None:
            try:
                await self.on_prompt_end(run.identity, self.store.run(run.identity.id, run.id) or {"id": run.id})
            except Exception:  # noqa: BLE001 - the queue says what went wrong itself; the run is over either way
                log.exception("prompt queue after run %s", run.id)

    # Portal maps -------------------------------------------------------------------------------------------------------
    async def _publish_map(self, system: str) -> None:
        maps = self.services.portal_maps
        if maps is None or maps.writer is None:
            return
        result = await asyncio.to_thread(maps.publish, system)
        (log.info if result.outcome in ("published", "unchanged") else log.warning)(
            "portal map %s: %s %s", system, result.outcome, result.message)

    def start_exploration(self, identity: Identity, system: str, name: str) -> Exploration:
        """Map a portal: the first round now, the next ones as each round ends (_next_round)."""
        current = self.explorations.get(identity.id)
        if current is not None and current.state == "running":
            raise Busy(f"Wizard is already mapping {current.name} for you.")
        conversation_id = self.store.create_conversation(identity.id, f"Map {name}")
        exploration = Exploration(system, name, conversation_id, now())
        self.explorations[identity.id] = exploration
        try:
            self._round(identity, exploration)
        except Busy:
            del self.explorations[identity.id]
            raise
        return exploration

    def _round(self, identity: Identity, exploration: Exploration) -> None:
        maps = self.services.portal_maps
        exploration.before = maps.counts(maps.load(exploration.system)) if maps else {}
        exploration.round += 1
        question = f"Map {exploration.name}" + (f" (round {exploration.round})" if exploration.round > 1 else "")
        row = self.start(identity, exploration.conversation_id, question, kind="explore",
                         explore={"system": exploration.system, "name": exploration.name, "round": exploration.round})
        exploration.run_id = row["id"]
        exploration.message = f"Round {exploration.round} is running."

    def stop_exploration(self, user_id: str) -> Exploration | None:
        exploration = self.explorations.get(user_id)
        if exploration is None or exploration.state != "running":
            return exploration
        exploration.state, exploration.message = "stopped", f"Stopped by you during round {exploration.round}."
        if exploration.run_id:
            self.cancel(user_id, exploration.run_id)
        return exploration

    async def _next_round(self, run: ActiveRun) -> None:
        exploration = self.explorations.get(run.identity.id)
        if exploration is None or exploration.run_id != run.id or exploration.state != "running":
            return
        maps = self.services.portal_maps
        data = maps.load(exploration.system) if maps else None
        after = maps.counts(data) if maps and data else {}
        finished = self.store.run(run.identity.id, run.id) or {}
        status, code = finished.get("status"), finished.get("error_code")
        progressed = after != exploration.before or bool(run.maps_changed)
        exploration.stalls = 0 if progressed else exploration.stalls + 1
        waiting = after.get("todo", 0) + after.get("partial", 0)
        to_route = len(maps.unrouted(data)) if maps and data else 0  # mapped before the map kept business routing
        waiting += len(maps.unviewed(data)) if maps and data else 0  # mapped before the map kept every option (views)
        if status == "cancelled":
            exploration.state, exploration.message = "stopped", f"Round {exploration.round} was cancelled."
        elif code in CANNOT_RUN:
            exploration.state = "failed"
            exploration.message = f"Round {exploration.round} could not run: {finished.get('error_message') or code}"
        elif run.needs_sign_in and not progressed:
            exploration.state = "failed"
            exploration.message = (f"{exploration.name} asks for a sign-in: press Sign in to the portals, sign in in the "
                                   "window that opens and close it, then Continue mapping.")
        elif data is not None and data.get("overview") and data["reports"] and not waiting and not to_route:
            exploration.state = "finished"
            exploration.message = f"Mapped: {after.get('mapped', 0)} report(s), {after.get('failed', 0)} failed."
        elif exploration.stalls >= EXPLORE_STALLS:
            exploration.state = "failed"
            exploration.message = (f"Stopped after round {exploration.round}: {EXPLORE_STALLS} rounds in a row added nothing "
                                   "to the map. Open the Map conversation to see why.")
        elif exploration.round >= EXPLORE_ROUNDS:
            exploration.state = "finished"
            exploration.message = (f"Paused after {EXPLORE_ROUNDS} rounds with {waiting} report(s) still to map"
                                   + (f" and {to_route} to route" if to_route else "") + ": press Continue mapping to go on.")
        if exploration.state != "running":
            log.info("portal map %s for %s: %s", exploration.system, run.identity.id, exploration.message)
            return
        try:
            self._round(run.identity, exploration)
        except Busy as busy:
            exploration.state, exploration.message = "failed", str(busy)

    # Tasks ---------------------------------------------------------------------------------------------------------------
    def start_task(self, identity: Identity, conversation_id: str, work: dict[str, Any]) -> dict[str, Any]:
        """Run a task: once; when it goes through every file of a folder, in rounds until each file is done; when it
        repeats until done (max_runs), again while its last run says work is left and changed something."""
        if not work.get("every_file") and not work.get("max_runs"):
            row = self.start(identity, conversation_id, f"Task: {work['title']}", kind="task", work=work)
            if self.task_board is not None:
                self.task_board.started(work["id"], row["id"], conversation_id, work.get("path"))
            return row
        current = self.task_rounds.get(identity.id)
        if current is not None and current.state == "running":
            raise Busy(LANES["task"])
        rounds = TaskRounds(work, conversation_id)
        self.task_rounds[identity.id] = rounds
        try:
            return self._task_round(identity, rounds)
        except Exception:  # Busy, or the folder could not be counted: no rounds left "running" to keep Wizard busy
            del self.task_rounds[identity.id]
            raise

    def _task_counts(self, work: dict[str, Any]) -> dict[str, int]:
        files = self.services.task_files
        return files.counts(str(work["id"]), Path(str(work["path"]))) if files else {"total": 0, "done": 0, "left": 0}

    def stop_task(self, user_id: str, conversation_id: str) -> bool:
        """Stop a task's run in that conversation, and its next rounds or runs. False: nothing of it was running."""
        stopped = False
        rounds = self.task_rounds.get(user_id)
        if rounds is not None and rounds.conversation_id == conversation_id and rounds.state == "running":
            rounds.state, rounds.message = "stopped", f"Stopped by you during {rounds.unit} {rounds.round}."
            stopped = True
        for run in list(self.active.values()):
            if run.identity.id == user_id and run.kind == "task" and run.conversation_id == conversation_id:
                stopped = self.cancel(user_id, run.id) or stopped
        return stopped

    def _task_round(self, identity: Identity, rounds: TaskRounds) -> dict[str, Any]:
        if not rounds.work.get("every_file"):  # a task that repeats until done: its next run
            rounds.round += 1
            title = f"Task: {rounds.work['title']}" + (f" (run {rounds.round})" if rounds.round > 1 else "")
            row = self.start(identity, rounds.conversation_id, title, kind="task", work={**rounds.work, "round": rounds.round})
            rounds.run_id = row["id"]
            rounds.message = f"Run {rounds.round} of up to {rounds.work['max_runs']}" + (
                f": run {rounds.round - 1} failed, so Wizard tries once more." if rounds.failures else
                f": {rounds.left} left after run {rounds.round - 1}." if rounds.left is not None else ".")
            if self.task_board is not None:
                self.task_board.started(rounds.work["id"], row["id"], rounds.conversation_id, rounds.work.get("path"),
                                        rounds.round)
            return row
        counts = self._task_counts(rounds.work)
        rounds.done_before = counts["done"]
        rounds.round += 1
        title = f"Task: {rounds.work['title']}" + (f" (round {rounds.round})" if rounds.round > 1 else "")
        row = self.start(identity, rounds.conversation_id, title, kind="task",
                         work={**rounds.work, "round": rounds.round, **counts})
        rounds.run_id = row["id"]
        rounds.message = f"Round {rounds.round}: {counts['done']} of {counts['total']} files done."
        if self.task_board is not None:
            self.task_board.started(rounds.work["id"], row["id"], rounds.conversation_id, rounds.work.get("path"), rounds.round)
        return row

    def _next_task_round(self, run: ActiveRun) -> tuple[str, str, str] | None:
        """After a task's run: start its next round or run, or say how the task ended, as (task id, outcome, message),
        outcome done | failed | stopped. None: its next round or run started."""
        rounds = self.task_rounds.get(run.identity.id)
        finished = self.store.run(run.identity.id, run.id) or {}
        status, code = finished.get("status"), finished.get("error_code")
        if rounds is None or rounds.run_id != run.id:  # a task that runs once
            task_id = str((run.work or {}).get("id"))
            if status == "succeeded":
                return task_id, "done", ""
            if status == "cancelled":
                return task_id, "stopped", "Wizard restarted while it ran." if self.closing else "Its run was stopped."
            return task_id, "failed", str(finished.get("error_message") or code or "Its run failed.")
        if rounds.state == "running" and not rounds.work.get("every_file"):
            self._next_task_run(run, rounds, finished)
        elif rounds.state == "running":
            self._next_file_round(run, rounds, finished)
        if rounds.state == "running":
            try:
                self._task_round(run.identity, rounds)
                return None
            except Busy as busy:
                rounds.state, rounds.message = "failed", str(busy)
        log.info("task %s for %s: %s", rounds.work["id"], run.identity.id, rounds.message)
        if self.task_board is not None:
            self.task_board.ended(rounds.work["id"], run.id, rounds.state, rounds.message)
        return rounds.work["id"], rounds.state, rounds.message

    def _next_task_run(self, run: ActiveRun, rounds: TaskRounds, finished: dict[str, Any]) -> None:
        """A task that repeats until done: run it again while its summary's Left line is above 0, the run saved a note
        or a map change, and max_runs is not reached. A summary without a Left line counts as done. A failed run is
        tried once more (a busy Gemini, a lost file): the task fails only when the run after it fails too, so a queue
        left running unattended does not stop at the first hiccup (owner, 2 Nov 2026: "the task is not retrying by
        itself")."""
        status, number, limit = finished.get("status"), rounds.round, int(rounds.work["max_runs"])
        runs = f"{number} run{'s' if number != 1 else ''}"
        if status == "cancelled":
            rounds.state = "stopped"
            rounds.message = f"Wizard restarted during run {number}." if self.closing else f"Stopped during run {number}."
            return
        if status != "succeeded":
            reason = finished.get("error_message") or finished.get("error_code") or "no reason given"
            if not rounds.failures and number < limit:
                rounds.failures = 1
                log.warning("task %s run %d failed (%s); trying once more", rounds.work["id"], number, reason)
                return  # still running: _task_round starts the next run
            again = " again" if rounds.failures else ""
            rounds.state, rounds.message = "failed", f"Run {number} failed{again}: {reason}"
            return
        rounds.failures = 0
        rounds.left = left = left_to_do(str(finished.get("answer") or ""))
        progressed = run.kb_saves > 0 or bool(run.maps_changed)
        if left is None:
            rounds.state, rounds.message = "done", f"Done in {runs} (the last run did not say what is left)."
        elif left == 0:
            rounds.state, rounds.message = "done", f"Done in {runs}: nothing left."
        elif not progressed:
            rounds.state = "done"
            rounds.message = f"Run {number} changed nothing with {left} left, so Wizard did not run it again."
        elif number >= limit:
            rounds.state, rounds.message = "done", f"Ran {number} times, its limit, with {left} left: run it again to go on."

    def _next_file_round(self, run: ActiveRun, rounds: TaskRounds, finished: dict[str, Any]) -> None:
        """A task that goes through every file: the next round while files are left and rounds mark files done."""
        status, code = finished.get("status"), finished.get("error_code")
        try:
            counts = self._task_counts(rounds.work)
        except OSError as error:
            counts, status, code = {"total": 0, "done": 0, "left": 0}, "failed", "path_gone"
            finished["error_message"] = f"the folder could not be read: {error}"
        progressed = counts["done"] > rounds.done_before
        rounds.stalls = 0 if progressed else rounds.stalls + 1
        if status == "cancelled":
            rounds.state = "stopped"
            rounds.message = (f"{'Wizard restarted' if self.closing else 'Stopped'} during round {rounds.round}: "
                              f"{counts['done']} of {counts['total']} files done.")
        elif code in (*CANNOT_RUN, "path_gone"):
            rounds.state = "failed"
            rounds.message = f"Round {rounds.round} could not run: {finished.get('error_message') or code}"
        elif counts["left"] == 0:
            rounds.state, rounds.message = "done", f"All {counts['total']} files done in {rounds.round} round(s)."
        elif rounds.stalls >= TASK_STALLS:
            rounds.state = "failed"
            rounds.message = (f"Stopped after round {rounds.round}: {TASK_STALLS} rounds in a row marked no file done "
                              f"({counts['left']} left). Open the conversation to see why.")
        elif rounds.round >= TASK_ROUNDS:
            rounds.state = "done"
            rounds.message = f"Paused after {TASK_ROUNDS} rounds with {counts['left']} file(s) left: press Continue to go on."

    async def _answer(self, run: ActiveRun) -> None:
        try:
            async with self.semaphore:
                self.store.update_run(run.id, status="running")
                agent = self.agent(run)
                parts = getattr(agent, "parts", None)
                await self.emit(run, "run_started", {"run_id": run.id, "kind": run.kind, "runtime": agent.kind,
                                                     "runtime_label": agent.label(), "model": agent.model,
                                                     "name": getattr(agent, "name", "Gemini"),
                                                     "eco": parts() if parts else None})
                home = self.settings.user_home(run.identity.id)
                ready = await agent.readiness(home, run.identity.email)
                if not ready.get("ready"):  # never another person's sign-in: the run says which one is missing
                    code = ready.get("code") or ("gemini_signin_required" if "Link" in str(ready.get("reason"))
                                                 else "runtime_unavailable")
                    raise AgentFailure(str(code), str(ready.get("reason")))
                # The person's usage guard: a provider whose day's budget is used does not start another run, and this
                # answer gets its own budget (the tool gate stops the gathering there).
                run.paid = self.paid_provider(agent, run.kind)
                budget_usd = None
                if self.usage is not None and run.paid:
                    refused = self.usage.refusal(run.identity.id, run.paid)
                    if refused:
                        raise AgentFailure("usage_guard", refused)
                    run.budget = self.usage.answer_budget(run.identity.id, run.paid)
                    budget_usd = self.usage.claude_left(run.identity.id) if run.paid == "claude-code" else None
                today = datetime.now().astimezone().date()  # the server's local date: on Gulf time UTC is still yesterday until 04:00
                history = self.history(run)
                choice = run.choice
                systems = None if choice is None or choice.auto else ([choice.name(s) for s in choice.names if s in choice.on],
                                                                      [choice.name(s) for s in choice.off()])
                # The company's source order, limited to the sources this question may use (Settings → Source order).
                order = source_order.for_prompt(self.settings.source_order, data_sources(self.settings, self.services,
                                                                                         run.identity),
                                                None if choice is None else choice.on) if run.kind == "ask" else None
                request = AgentRequest(
                    run_id=run.id, user_id=run.identity.id, user_email=run.identity.email, user_home=home,
                    prompt=compose(run.question, history, run.kind, today,
                                   [{**a, "tables": table_index(Path(a["folder"]))}
                                    for a in self.store.conversation_attachments(run.conversation_id)], explore=run.explore,
                                   task=run.work, systems=systems, order=order,
                                   when_asked=[choice.name(s) for s in choice.off()] if choice and choice.auto else None,
                                   database=self._database(run), away=run.queued, output=run.output,
                                   visuals=self.store.visuals(run.conversation_id) if run.kind == "ask" else None,
                                   decks=self.store.decks(run.conversation_id) if run.kind == "ask" else None,
                                   remembered=[] if run.kind in LANES
                                   else [m["text"] for m in self.store.memories(run.identity.id)]),
                    question=run.question, kind=run.kind,  # type: ignore[arg-type]
                    history=history, internal_url=self.settings.internal_url, output=run.output, budget_usd=budget_usd,
                    run_token=run_token(self.settings.session_secret, run.id, run.identity.id, self.settings.run_timeout_s + 120))
                run.started = time.monotonic()
                await asyncio.wait_for(agent.run(request, lambda k, p: self.emit(run, k, p), Bridge(self, run),
                                                 lambda: run.cancelled),
                                       timeout=self.settings.run_timeout_s + 30)
            await self._finish(run)
        except AgentFailure as failure:
            if failure.code == "empty_answer" and run.notes:  # Gemini's last message stands in, with a warning
                await self._finish(run)
            else:
                await self._fail(run, failure.code, failure.message, details=failure.details)
        except TimeoutError:
            limit = minutes(self.settings.run_timeout_s).removesuffix(" 0 s")
            await self._fail(run, "timeout", f"The run did not finish within its time limit ({limit}).",
                             details={"Time limit": f"{limit} (Settings → Runs → Time limit per run)"})
        except asyncio.CancelledError:
            await self._fail(run, "cancelled", "The run was cancelled.", status="cancelled")
        except Exception as error:  # noqa: BLE001 - every failure must surface as a clear run state, never a hung spinner
            log.exception("run %s failed", run.id)
            if self.settings.diagnostics:
                with contextlib.suppress(Exception):
                    await self.emit(run, "diagnostic", {"source": "wizard", "outcome": "internal_error",
                                                        "error": f"{type(error).__name__}: {error}",
                                                        "traceback": traceback.format_exc()[-6000:]})
            where = traceback.extract_tb(error.__traceback__)[-1:]
            await self._fail(run, "internal_error", "Wizard hit an internal error. The failure was logged.", details={
                "Exception": f"{type(error).__name__}: {error}"[:1000],
                **({"Where": f"{Path(where[0].filename).name}, line {where[0].lineno}, in {where[0].name}"} if where else {})})
        finally:
            self.active.pop(run.id, None)

    async def _sign_in_needed(self, run: ActiveRun, system: str | None) -> None:
        """A read of a portal ended in sign_in_required: Wizard could not renew the sign-in by itself, so the person is
        asked, for that portal only (owner, 14 Dec 2026, docs/decisions/2026-12-14-portal-sign-in-by-itself.md). The
        page turns the bar at its top (and WizardBar's button) yellow and names the portal. No portal is checked
        before a question any more, and one this run never read never asks."""
        browsers = self.services.portals
        if browsers is None or run.ended or system not in {p.id for p in browsers.settings.portals}:
            return
        state = browsers.for_user(run.identity.id).sign_in_state()
        await self.emit(run, "portal_sign_in", state)

    async def _fail(self, run: ActiveRun, code: str, message: str, status: str = "failed",
                    details: dict[str, str] | None = None) -> None:
        log.warning("run %s %s: %s %s %s", run.id, status, code, message, details or "")
        run.ended = True
        with contextlib.suppress(Exception):
            self.store.update_run(run.id, status=status, error_code=code, error_message=message, finished_at=now(),
                                  stats=json.dumps({**run.stats, "usage": run.usage} if run.usage else run.stats))
            self._publish(run, "run_failed", {"code": code, "message": message, "status": status,
                                              "evidence_ids": run.evidence_ids,
                                              "details": self.failure_details(run, code, details or {})})

    def failure_details(self, run: ActiveRun, code: str, found: dict[str, str]) -> dict[str, str]:
        """What the run card's Error details shows: the runtime's account of the failure (Google's reason and words),
        then where the run had got to. Never the prompt, the answer or private reasoning; tokens are redacted."""
        details = {"Error code": code, **found}
        details.setdefault("Model", str(run.session.get("model") or self.agent(run).model))
        details["Connection"] = self.agent(run).label()
        if run.started:
            details["Ran for"] = minutes(time.monotonic() - run.started)
        if run.waits:
            gemini = run.runtime_kind in ("gemini-cli", "code-assist", "replay")
            details[f"Waited for {'Gemini' if gemini else 'the model'}"] = (
                f"{run.waits} time{'s' if run.waits != 1 else ''}, {minutes(run.waited_s)} in all "
                f"({'both models busy' if gemini else 'busy'} or rate-limited)")
        for provider, used in run.usage.items():
            cost = f", ${used['cost_usd']:.2f} by its own count" if used.get("cost_usd") else ""
            details[f"Used of {usage_guard.NAMES.get(provider, provider)}"] = (
                f"{used['input']:,} tokens read ({used['cached']:,} from its cache), {used['output']:,} written, in "
                f"{used['steps']} step{'s' if used['steps'] != 1 else ''}{cost}")
        details["Tool calls"] = str(run.tool_calls)
        if run.last_tool:
            details["Last tool call"] = run.last_tool
        if run.last_status:
            details["Last status"] = run.last_status
        details["Run"] = run.id
        build = installed_build()
        if build.get("version") or build.get("commit"):
            details["Wizard build"] = " ".join(str(build[k])[:12] for k in ("version", "commit") if build.get(k))
        return {label: redact(str(value))[:2000] for label, value in details.items()}

    async def _finish(self, run: ActiveRun) -> None:
        answer = "".join(run.segment).strip()
        if not answer and run.notes:
            answer = run.notes.pop()
            run.warnings.append(f"{self.who(run)} finished without a separate final answer; its last message is shown.")
        if not answer:
            who = self.who(run)
            await self._fail(run, "empty_answer", f"{who} finished without an answer.",
                             details={f"What {who} sent back": "no text after its last step, and no earlier message"})
            return
        conversation_evidence = {e["id"]: e for e in self.store.evidence(run.conversation_id)}
        cited = [c for c in dict.fromkeys(CITATION.findall(answer))]
        unknown = [c for c in cited if c not in conversation_evidence]
        if unknown:
            run.warnings.append(f"The answer cites evidence that does not exist: {', '.join(unknown)}.")
        visuals = self.store.visuals(run.conversation_id, run.id)
        missing_visuals = [v for v in VISUAL.findall(answer) if v not in {x["id"] for x in visuals}]
        if missing_visuals:
            run.warnings.append(f"The answer refers to visuals that were not prepared: {', '.join(missing_visuals)}.")
        missing_decks = [d for d in DECK.findall(answer) if d not in {x["id"] for x in self.store.decks(run.conversation_id)}]
        if missing_decks:
            run.warnings.append(f"The answer refers to presentations that were not made: {', '.join(missing_decks)}.")
        rejected = [c for c in cited if c in run.rejected]
        if rejected:
            run.warnings.append(f"The answer cites {', '.join(rejected)}, which you marked Not this.")
        evidence_ids = list(dict.fromkeys([*run.evidence_ids, *[c for c in cited if c in conversation_evidence]]))
        evidence = [conversation_evidence[e] for e in evidence_ids]
        modes = sorted({e["data_mode"] for e in evidence}, key=lambda m: DATA_MODE_RANK.get(m, -1))
        data_mode = modes[0] if modes else None
        statuses = {c["overall"] for c in run.checks}
        check_status = "DISCREPANCY" if "DISCREPANCY" in statuses else "CHECKED" if "CHECKED" in statuses else "NOT_CHECKED"
        check_summary = run.checks[-1]["summary"] if run.checks else None
        names = {p.id: p.name for p in (self.services.portals.settings.portals if self.services.portals is not None else ())}
        names.setdefault("postgresql", self.services.postgres_name)
        outcome = run.reads.outcome({"attachment": "your file", "dashboards": "Dashboards", "nerp": "N-ERP",
                                     "asap": "ASAP", "gscm": "GSCM", **names}, run.cut_short)
        report_id = new_id("rpt")
        created = now()
        timeline = [e for e in self.store.events(run.id) if e["type"] in ("tool_finished", "note", "warning", "check_result",
                                                                         "steer", "systems_changed")]
        report = {
            "id": report_id, "run_id": run.id, "conversation_id": run.conversation_id, "user_id": run.identity.id,
            "user": {"name": run.identity.name, "role": run.identity.role}, "created_at": created,
            "question": run_title(run.kind, run.question), "kind": run.kind,
            "parent_run_id": run.parent_run_id, "answer": answer, "notes": run.notes, "visuals": visuals,
            "evidence": evidence, "uncited_evidence": [e for e in run.evidence_ids if e not in cited],
            "data_mode": data_mode, "data_modes": modes,
            "runtime": {"kind": self.agent(run).kind, "label": self.agent(run).label(), "model": run.session.get("model")
                        or self.agent(run).model, "session_id": run.session.get("session_id"),
                        "name": getattr(self.agent(run), "name", "Gemini")},
            "check": {"status": check_status, "summary": check_summary}, "outcome": outcome,
            "systems": None if run.choice is None else run.choice.chosen(),
            "steers": [public_steer(s) for s in run.steers if s["kind"] == "note"], "rejected_evidence": run.rejected,
            "warnings": run.warnings, "stats": run.stats, "usage": run.usage,
            "timeline": [{"type": e["type"], "payload": e["payload"]} for e in timeline],
        }
        self.store.save_report(report, self.settings.report_retention_days)
        self.store.update_run(run.id, status="succeeded", answer=answer, report_id=report_id, data_mode=data_mode,
                              check_status=check_status, check_summary=check_summary, finished_at=now(),
                              stats=json.dumps({**run.stats, "usage": run.usage} if run.usage else run.stats))
        if run.kind == "check" and run.parent_run_id and run.checks:
            parent = self.store.run(run.identity.id, run.parent_run_id)
            if parent:
                self.store.update_run(parent["id"], check_status=check_status, check_summary=check_summary)
                if parent.get("report_id"):
                    self.store.update_report(parent["report_id"], check={"status": check_status, "summary": check_summary,
                                                                         "checked_by_run": run.id, "checked_at": created})
        if run.title_task and not run.title_task.done():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(run.title_task), TITLE_WAIT_S)
        run.ended = True
        self._publish(run, "run_finished", {"status": "succeeded", "report_id": report_id, "answer": answer,
                                            "data_mode": data_mode, "check_status": check_status,
                                            "check_summary": check_summary, "warnings": run.warnings,
                                            # Whether what was asked was read: completed, partial or blocked, and why.
                                            "outcome": outcome,
                                            "evidence_ids": evidence_ids, "stats": run.stats, "usage": run.usage,
                                            # Whose words the answer is: in Eco, the lead's, or Gemini's when it asked
                                            # the person, made a presentation, or the lead could not write.
                                            "written_by": self.who(run)})
