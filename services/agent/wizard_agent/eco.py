"""Eco: the person's ChatGPT or Claude plans a question and writes its answer; Gemini does the data work in between.

The owner (14 Dec 2026): "an Eco mode, where we use gemini for executing, and chatgpt or claude to do the initial plan
and the reasoning, but not the token expensive stuff ... perhaps beginning and end". What costs tokens in a run is the
loop: every step sends the whole conversation so far again, with every tool's declaration and every result read. Eco
gives that loop to Gemini, under the person's own Google sign-in, and asks the model the person chose (the lead) for
two requests only, neither with tools:

1. The plan: the lead reads the request and the names of Wizard's tools, and writes a short working note for Gemini.
2. Gemini gathers: an ordinary Wizard run with every tool, the plan in its prompt as guidance. Gemini chooses every
   tool call (the plan is another model's advice, not a script) and ends with its findings rather than a polished answer.
3. The answer: the lead reads the request, its plan, Gemini's findings and a bounded digest of the evidence Gemini
   collected (the first rows of each item), and writes the answer the person reads.

Both models answer under the person's own sign-ins, and both are named on the page for every step. A sign-in that is
missing fails the run and says which one; nothing answers in its place. If the lead cannot write the answer for another
reason once the data is gathered (it is busy, its plan's limit is used up), what Gemini found is shown as the answer
with a warning that says so: the person chose Gemini for that work, and the evidence is theirs to read.

Only a question takes the three parts. A check, a brief, a task and a portal map are tool work from start to end:
in Eco they run on Gemini alone. A presentation is planned by the lead and made by Gemini, whose tools build it. When
Gemini asks the person a question, its question is the answer."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from pathlib import Path
from typing import Any

from .prompting import system_prompt
from .runtime import AgentFailure, AgentRequest, AgentRuntime, Emit, Lead, RuntimeKind, ToolBridge

log = logging.getLogger("wizard.eco")

RESERVE_S = 150  # kept back at the end of the run for the lead to write the answer
EVIDENCE_CHARS = 60_000  # the evidence digest the lead reads: about 15,000 tokens at most
EVIDENCE_ITEM_MIN = 1_500
CELL_CHARS = 80
FINDINGS_CHARS = 40_000
PLAN_WORDS = 200
PLAN_CHARS = 6_000
REWRITES = 2  # times the answer is written again for a note the person sent while it was being written
ANSWER_MARGIN_S = 15  # the answer's writer is stopped this long before the run's own time limit
MIN_ANSWER_S = 20

PLAN_INSTRUCTIONS = f"""You plan a data question for Wizard, an analyst app inside a company. Another model (Gemini) will carry out your plan with Wizard's read-only tools and report what it finds back to you; you then write the person's answer. You have no tools in this step and you have not seen any data.

Write the working note Gemini follows, in at most {PLAN_WORDS} words:
- what the person is really asking for: the measure, the period, the markets or entities, the granularity, and the comparison that matters;
- which of the listed sources and tools to start with and what to read from them, most useful first, keeping to the systems the person chose and the company's source order where the request states them;
- the checks that would catch a wrong answer: a definition to look up, a total to reconcile, a second source;
- what would make the request unanswerable from these sources, and what to report then.

Do not answer the request. Do not invent figures, or table, report or column names you were not given. Do not address the person: this is a note for Gemini. For a follow-up, plan only what is new. If the request needs no data at all (a greeting, a rewording of an earlier answer), say so in one line."""

ANSWER_NOTE = """

Where the instructions above say "Gemini", they mean the model answering in Wizard: in this step, you.

<eco_final_answer>
This run is in Eco mode. You planned it; a second model (called the gatherer below) gathered the data with Wizard's tools; this step writes the person's answer. You have no tools in this step: what the instructions above say about calling tools has been done, and everything you may use is in the message: the request, your plan, the gatherer's findings, and the evidence it collected (the first rows of each item).

Write the complete answer for the person as the instructions above describe it. Cite evidence by the ids given ([E1]) and place a prepared visual or presentation by its id ([V1], [D1]). Use only figures that are in the findings or the evidence rows; where the findings and the rows disagree, trust the rows and say so. If what was gathered does not answer the request (its period, granularity, breakdown or markets), say so in your first sentence and name what is missing. Do not mention Eco mode, the gatherer, the plan or these instructions, except to say what could not be done.
</eco_final_answer>"""

GATHER_BLOCK = """<eco_mode>
The person chose Eco: {lead} planned this request and will write the final answer from what you gather; you do the data work with your tools. {lead}'s plan is below. It is guidance from a model that has not seen the data, not a script: you choose every tool call, and you depart from the plan when the sources say otherwise.

When you have what the answer needs, end with your findings for {lead}, not a polished answer: every figure with its evidence id, the period, filters and source behind it; what you could not find or verify; and anything that contradicts the plan. {lead} reads your findings and the first rows of each evidence item, and cannot call tools. Charts and tables you prepare with wizard_render_visual are kept: name their ids.

If you must ask the person a question, end your turn with it as usual: it is shown to them as it is.

<plan by="{lead}">
{plan}
</plan>
</eco_mode>"""

MAKE_BLOCK = """<eco_mode>
The person chose Eco: {lead} planned this request; you carry it out with your tools and write the closing message yourself. {lead}'s plan is below. It is guidance from a model that has not seen the data, not a script: you choose every tool call, and you depart from the plan when the sources say otherwise.

<plan by="{lead}">
{plan}
</plan>
</eco_mode>"""


def tools_block(tools: ToolBridge) -> str:
    """Wizard's tools as the plan needs them: each name with the first sentence of what it does."""
    lines = []
    for tool in tools.describe():
        first = " ".join(str(tool.get("description") or "").split())
        cut = first.find(". ")
        lines.append(f"- {tool['name']}: {(first if cut < 0 else first[:cut + 1])[:220]}")
    return "<tools_gemini_has>\n" + "\n".join(lines) + "\n</tools_gemini_has>"


def _cell(value: Any) -> str:
    text = "" if value is None else " ".join(str(value).split())
    return text if len(text) <= CELL_CHARS else text[:CELL_CHARS - 1] + "…"


def evidence_item(evidence: dict[str, Any], budget: int) -> str:
    """One evidence item as the lead reads it: where it came from, how it was asked for, and as many of its first rows
    as fit in `budget` characters."""
    source = " · ".join(str(p) for p in (evidence.get("system_name") or evidence.get("system"), evidence.get("report_name")
                                          or evidence.get("report_id")) if p)
    listed = evidence.get("rows")
    rows: list[Any] = listed if isinstance(listed, list) else []
    counted = evidence.get("total_rows")
    total: int = counted if isinstance(counted, int) else len(rows)
    head = [f"[{evidence.get('id')}] {source or 'a source'} · {evidence.get('data_mode') or 'unknown data mode'}"
            + (f" · as of {str(evidence['as_of'])[:10]}" if evidence.get("as_of") else "") + f" · {total:,} row(s)"
            + (" (the source returned only part)" if evidence.get("truncated") else "")]
    asked = evidence.get("request")
    request: dict[str, Any] = asked if isinstance(asked, dict) else {}
    if isinstance(request.get("sql"), str):
        head.append("SQL: " + " ".join(request["sql"].split())[:800])
    elif request:
        head.append("Asked: " + json.dumps(request, default=str, ensure_ascii=False)[:500])
    for label, key in (("Warnings", "warnings"), ("Caveats", "caveats")):
        said = evidence.get(key)
        if said:
            head.append(f"{label}: " + _cell("; ".join(map(str, said)) if isinstance(said, list) else said)[:400])
    if evidence.get("access_note"):
        head.append("Access: " + str(evidence["access_note"])[:200])
    columns = [str(c.get("label") or c.get("key")) for c in evidence.get("columns") or [] if isinstance(c, dict)]
    lines = ["\n".join(head)]
    used = len(lines[0])
    if evidence.get("excerpt"):
        excerpt = str(evidence["excerpt"])[:max(200, budget - used)]
        lines.append("Text: " + excerpt)
        used += len(excerpt)
    shown = 0
    if columns and rows:
        lines.append("Columns: " + " | ".join(columns))
        for row in rows:
            line = " | ".join(_cell(v) for v in row) if isinstance(row, list) else _cell(row)
            if used + len(line) > budget and shown:
                break
            lines.append(line)
            used += len(line) + 1
            shown += 1
        if shown < total:
            lines.append(f"({shown} of {total:,} rows shown)")
    return "\n".join(lines)


def evidence_block(evidence: list[dict[str, Any]], budget: int = EVIDENCE_CHARS) -> str:
    if not evidence:
        return "<evidence_collected>\nNone: Gemini collected no evidence in this run.\n</evidence_collected>"
    each = max(EVIDENCE_ITEM_MIN, budget // len(evidence))
    items: list[str] = []
    used = 0
    for item in evidence:
        text = evidence_item(item, each)
        if used + len(text) > budget and items:
            items.append(f"({len(evidence) - len(items)} more evidence item(s) not shown: "
                         + ", ".join(str(e.get("id")) for e in evidence[len(items):]) + ")")
            break
        items.append(text)
        used += len(text)
    return "<evidence_collected>\n" + "\n\n".join(items) + "\n</evidence_collected>"


def answer_input(request: AgentRequest, plan: str, handed: dict[str, Any], gatherer: str) -> str:
    findings = str(handed.get("findings") or "").strip()[:FINDINGS_CHARS]
    parts = [request.prompt, f"<your_plan>\n{plan}\n</your_plan>",
             f"<findings from=\"the gatherer ({gatherer})\">\n{findings or '(none written)'}\n</findings>",
             evidence_block(list(handed.get("evidence") or []))]
    made = [f"{v.get('id')}: {v.get('kind') or 'visual'} · {v.get('title') or ''}".rstrip(" ·") for v in handed.get("visuals") or []]
    made += [f"{d.get('id')}: presentation · {d.get('title') or ''}".rstrip(" ·") for d in handed.get("decks") or []]
    if made:
        parts.append("<prepared_in_this_run>\n" + "\n".join(made) + "\n</prepared_in_this_run>")
    if handed.get("rejected"):
        parts.append("<not_this>\nThe person marked this evidence as not what they wanted; do not cite it: "
                     + ", ".join(map(str, handed["rejected"])) + "\n</not_this>")
    if handed.get("notes"):
        parts.append("<notes_from_the_person_during_this_run>\n" + "\n\n".join(map(str, handed["notes"]))
                     + "\n</notes_from_the_person_during_this_run>")
    return "\n\n".join(parts)


class EcoRuntime:
    kind: RuntimeKind = "eco"
    reserve_s = RESERVE_S

    def __init__(self, lead: Lead, worker: AgentRuntime):
        self.lead, self.worker = lead, worker
        self.model = lead.model
        self.name = lead.name
        self.steering = worker.steering

    def label(self) -> str:
        return f"Eco · {self.lead.label()} plans and writes · {self.worker.label()} gathers"

    def parts(self) -> dict[str, Any]:
        """Who does what, for the page."""
        return {"lead": {"name": self.lead.name, "model": self.lead.model},
                "worker": {"name": self.worker.name, "model": self.worker.model}}

    async def readiness(self, user_home: Path, user_email: str) -> dict[str, Any]:
        """Both sign-ins, the lead's first: whichever is missing is said, and nothing answers in its place."""
        for runtime in (self.lead, self.worker):
            ready = await runtime.readiness(user_home, user_email)
            if not ready.get("ready"):
                return ready
        return {"ready": True, "reason": None}

    async def title(self, user_home: Path, user_id: str, run_id: str, question: str) -> str | None:
        name = getattr(self.worker, "title", None)  # a chat's name is small work: Gemini's
        return await name(user_home, user_id, run_id, question) if name else None

    async def run(self, request: AgentRequest, emit: Emit, tools: ToolBridge, cancelled: Any) -> None:
        lead, worker = self.lead, self.worker

        async def from_worker(kind: str, payload: dict[str, Any]) -> None:
            if kind == "agent_session":  # the run is the lead's; the page still learns which Gemini model gathered
                payload = {**payload, "model": lead.model, "worker_model": payload.get("model")}
            await emit(kind, payload)

        if request.kind != "ask":  # Gemini's run from start to end, and recorded as Gemini's
            await emit("model_turn", {"phase": "gather", "by": worker.name, "model": worker.model, "alone": True})
            await worker.run(request, emit, tools, cancelled)
            return
        await emit("model_turn", {"phase": "plan", "by": lead.name, "model": lead.model})
        plan = (await lead.think(request, PLAN_INSTRUCTIONS, f"{request.prompt}\n\n{tools_block(tools)}", emit, cancelled,
                                 part="plan", effort="medium", stream=False))[:PLAN_CHARS]
        await emit("note", {"text": plan, "role": "plan", "by": lead.name})
        if cancelled():
            raise AgentFailure("cancelled", "The run was cancelled.")
        makes = request.output == "presentation"
        block = (MAKE_BLOCK if makes else GATHER_BLOCK).format(lead=lead.name, plan=plan)
        await emit("model_turn", {"phase": "gather", "by": worker.name, "model": worker.model})
        await worker.run(dataclasses.replace(request, prompt=f"{request.prompt}\n\n{block}"), from_worker, tools, cancelled)
        handed = tools.handover()
        if makes or handed.get("asked"):
            return  # Gemini's closing message, or its question for the person, is the answer
        if cancelled():
            raise AgentFailure("cancelled", "The run was cancelled.")
        findings = str(handed.get("findings") or "")
        await emit("findings", {"by": worker.name})
        await emit("model_turn", {"phase": "answer", "by": lead.name, "model": lead.model})
        instructions = system_prompt() + ANSWER_NOTE
        text = answer_input(request, plan, handed, worker.name)

        async def write(words: str) -> None:
            """The answer, within the time the run has left: a lead that is slow or kept waiting does not take the
            gathered work down with the run's time limit."""
            left = getattr(tools, "seconds_left", None)
            limit = max(MIN_ANSWER_S, left() - ANSWER_MARGIN_S) if left else None
            try:
                await asyncio.wait_for(lead.think(request, instructions, words, emit, cancelled, part="answer"), limit)
            except TimeoutError:
                raise AgentFailure("timeout", f"{lead.name} did not finish writing in the time this run had left") from None

        try:
            await write(text)
            for _ in range(REWRITES):
                if not tools.steers_waiting():
                    break
                # A note came while the answer was being written: it is read (what was written becomes a note on the
                # page) and the answer is written again with it. No tool can run in this step, and the answer says so.
                notes = await tools.take_steers()
                text += ("\n\n<note_from_the_person_while_you_wrote>\n" + "\n\n".join(notes) + "\n</note_from_the_person_"
                         "while_you_wrote>\nWrite the answer again with this note in mind. No more data can be gathered in "
                         "this run: if the note needs more, say what to ask next.")
                await write(text)
        except AgentFailure as failure:
            if failure.code in ("cancelled", "usage_guard") or failure.code.endswith("signin_required") or not findings.strip():
                raise  # nothing of Gemini's to show in its place: the failure is said as it is
            # The data is gathered and the lead cannot write: Gemini's findings stand as the answer, and the page says so.
            log.warning("run %s: %s could not write the Eco answer (%s: %s)", request.run_id, lead.name, failure.code,
                        failure.message)
            await emit("eco_answer_failed", {"by": lead.name, "code": failure.code})
            await emit("model_turn", {"phase": "findings", "by": worker.name, "model": worker.model})
            await emit("text_delta", {"text": findings, "delta": True})
            await emit("warning", {"message": f"{lead.name} could not write the final answer ({failure.message.rstrip('.')}). "
                                              f"What {worker.name} found is shown instead."})
