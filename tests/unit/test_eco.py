"""Eco: the person's ChatGPT or Claude plans a question and writes its answer; Gemini does the data work in between.

The owner (14 Dec 2026): "an Eco mode, where we use gemini for executing, and chatgpt or claude to do the initial plan
and the reasoning, but not the token expensive stuff ... perhaps beginning and end". Checked here with scripted models:
who is asked for what, in which order, with what in front of them, and what happens when one of them cannot."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from wizard_agent import eco
from wizard_agent.eco import EcoRuntime, answer_input, evidence_block, evidence_item, tools_block
from wizard_agent.runtime import AgentFailure, AgentRequest

EVIDENCE = {"id": "E1", "system": "nerp", "system_name": "NERP", "report_name": "Spend by market", "data_mode": "fixture",
            "as_of": "2026-09-30T00:00:00Z", "total_rows": 3, "request": {"report_id": "spend", "period": "2026-Q3"},
            "columns": [{"key": "market", "label": "Market"}, {"key": "spend", "label": "Spend"}],
            "rows": [["EG", 1_500_000], ["SA", 900_000], ["AE", 400_000]], "caveats": ["Fixture data"]}


class Lead:
    kind = "chatgpt"
    name = "ChatGPT"
    model = "gpt-6.2-sol"
    steering = True

    def __init__(self, plan: str = "Read NERP spend by market for Q3, then sell-out.", answer: str = "Egypt led [E1]."):
        self.plan, self.answer = plan, answer
        self.calls: list[dict[str, Any]] = []
        self.fail: dict[str, AgentFailure] = {}
        self.ready: dict[str, Any] = {"ready": True, "reason": None}
        self.on_answer = None

    def label(self) -> str:
        return "ChatGPT · gpt-6.2-sol"

    async def readiness(self, user_home, user_email):
        return self.ready

    async def think(self, request, instructions, text, emit, cancelled, *, part, effort=None, stream=True) -> str:
        self.calls.append({"part": part, "instructions": instructions, "text": text, "effort": effort, "stream": stream})
        if part in self.fail:
            raise self.fail[part]
        await emit("model_usage", {"provider": "chatgpt", "model": self.model, "input": 4000, "cached": 0, "output": 200})
        if part == "plan":
            return self.plan
        written = self.answer if len([c for c in self.calls if c["part"] == "answer"]) == 1 else self.answer + " Rewritten."
        await emit("text_delta", {"text": written, "delta": True})
        if self.on_answer:
            self.on_answer()
        return written


class Worker:
    kind = "code-assist"
    name = "Gemini"
    model = "gemini-3-pro"
    steering = True

    def __init__(self, findings: str = "Egypt 1.5M spend [E1]; Saudi 0.9M [E1]."):
        self.findings = findings
        self.requests: list[AgentRequest] = []
        self.ready: dict[str, Any] = {"ready": True, "reason": None}
        self.fail: AgentFailure | None = None

    def label(self) -> str:
        return "Gemini · gemini-3-pro"

    async def readiness(self, user_home, user_email):
        return self.ready

    async def title(self, user_home, user_id, run_id, question):
        return "Spend by market"

    async def run(self, request, emit, tools, cancelled) -> None:
        self.requests.append(request)
        if self.fail:
            raise self.fail
        await emit("agent_session", {"session_id": "s-1", "model": self.model})
        await tools.call("nerp_run_report", {"report_id": "spend"})
        await emit("model_usage", {"provider": "gemini", "model": self.model, "input": 30000, "cached": 0, "output": 500})
        await emit("text_delta", {"text": self.findings, "delta": True})


class Bridge:
    def __init__(self):
        self.calls: list[str] = []
        self.steers: list[str] = []
        self.handed: dict[str, Any] = {"findings": "", "asked": False, "evidence": [EVIDENCE], "visuals": [], "decks": [],
                                       "notes": [], "rejected": []}

    async def call(self, name, arguments):
        self.calls.append(name)
        return True, "{}"

    def describe(self):
        return [{"name": "nerp_run_report", "description": "Run one NERP report. It returns rows. More words."},
                {"name": "wizard_render_visual", "description": "Prepare a chart"}]

    def steers_waiting(self):
        return bool(self.steers)

    async def take_steers(self):
        taken, self.steers = self.steers, []
        return taken

    def handover(self):
        return self.handed


def request(kind: str = "ask", output: str = "analysis") -> AgentRequest:
    return AgentRequest(run_id="r1", user_id="u", user_email="ceo@wizard.test", user_home=Path("/nowhere"),
                        prompt="Which market led spend last quarter?", question="Which market led spend last quarter?",
                        kind=kind, output=output)  # type: ignore[arg-type]


def run(runtime: EcoRuntime, bridge: Bridge, asked: AgentRequest | None = None, cancelled=lambda: False) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    text: list[str] = []

    async def emit(kind: str, payload: dict) -> None:
        events.append((kind, payload))
        if kind == "text_delta":
            text.append(payload["text"])
            bridge.handed["findings"] = "".join(text)
        if kind in ("findings", "eco_answer_failed"):
            text.clear()

    asyncio.run(runtime.run(asked or request(), emit, bridge, cancelled))
    return events


def kinds(events: list[tuple[str, dict]], *wanted: str) -> list[Any]:
    return [(kind, payload.get("phase") or payload.get("role") or payload.get("provider")) for kind, payload in events
            if kind in wanted]


def test_the_lead_plans_gemini_gathers_and_the_lead_writes():
    lead, worker, bridge = Lead(), Worker(), Bridge()
    runtime = EcoRuntime(lead, worker)
    assert runtime.kind == "eco" and runtime.model == "gpt-6.2-sol" and runtime.name == "ChatGPT"
    assert runtime.label() == "Eco · ChatGPT · gpt-6.2-sol plans and writes · Gemini · gemini-3-pro gathers"
    assert runtime.parts() == {"lead": {"name": "ChatGPT", "model": "gpt-6.2-sol"},
                               "worker": {"name": "Gemini", "model": "gemini-3-pro"}}
    events = run(runtime, bridge)
    assert kinds(events, "model_turn", "note", "findings", "model_usage") == [
        ("model_turn", "plan"), ("model_usage", "chatgpt"), ("note", "plan"), ("model_turn", "gather"),
        ("model_usage", "gemini"), ("findings", None), ("model_turn", "answer"), ("model_usage", "chatgpt")]
    turns = [payload for kind, payload in events if kind == "model_turn"]
    assert [(t["by"], t["model"]) for t in turns] == [("ChatGPT", "gpt-6.2-sol"), ("Gemini", "gemini-3-pro"),
                                                     ("ChatGPT", "gpt-6.2-sol")]
    assert [c["part"] for c in lead.calls] == ["plan", "answer"], "the lead is asked twice, and never inside the loop"
    assert bridge.calls == ["nerp_run_report"], "the tools were Gemini's"
    session = next(payload for kind, payload in events if kind == "agent_session")
    assert session["model"] == "gpt-6.2-sol" and session["worker_model"] == "gemini-3-pro"
    assert events[-1] == ("text_delta", {"text": "Egypt led [E1].", "delta": True})


def test_the_plan_is_written_without_tools_or_data_and_reaches_gemini_as_guidance():
    lead, worker, bridge = Lead(), Worker(), Bridge()
    run(EcoRuntime(lead, worker), bridge)
    plan = lead.calls[0]
    assert plan["instructions"] == eco.PLAN_INSTRUCTIONS and plan["effort"] == "medium" and plan["stream"] is False
    assert plan["text"].startswith("Which market led spend last quarter?")
    assert "- nerp_run_report: Run one NERP report." in plan["text"] and "More words" not in plan["text"]
    assert "- wizard_render_visual: Prepare a chart" in plan["text"]
    prompt = worker.requests[0].prompt
    assert prompt.startswith("Which market led spend last quarter?\n\n<eco_mode>")
    assert '<plan by="ChatGPT">\nRead NERP spend by market for Q3, then sell-out.\n</plan>' in prompt
    assert "not a script: you choose every tool call" in prompt and "end with your findings for ChatGPT" in prompt


def test_the_answer_is_written_from_the_findings_and_a_digest_of_the_evidence():
    lead, worker, bridge = Lead(), Worker(), Bridge()
    bridge.handed.update(visuals=[{"id": "V1", "kind": "bar", "title": "Spend by market"}],
                         decks=[{"id": "D1", "title": "Q3 review"}], rejected=["E7"], notes=["Only the Gulf, please."])
    run(EcoRuntime(lead, worker), bridge)
    answer = lead.calls[1]
    assert answer["stream"] is True and answer["effort"] is None
    assert answer["instructions"].endswith(eco.ANSWER_NOTE) and len(answer["instructions"]) > len(eco.ANSWER_NOTE) + 5000
    text = answer["text"]
    assert text.startswith("Which market led spend last quarter?\n\n<your_plan>\nRead NERP spend")
    assert '<findings from="the gatherer (Gemini)">\nEgypt 1.5M spend [E1]; Saudi 0.9M [E1].\n</findings>' in text
    assert "[E1] NERP · Spend by market · fixture · as of 2026-09-30 · 3 row(s)" in text
    assert "Columns: Market | Spend\nEG | 1500000\nSA | 900000\nAE | 400000" in text and "Caveats: Fixture data" in text
    assert "V1: bar · Spend by market" in text and "D1: presentation · Q3 review" in text
    assert "do not cite it: E7" in text and "Only the Gulf, please." in text


def test_the_evidence_digest_is_bounded():
    wide = {**EVIDENCE, "total_rows": 50_000, "rows": [[f"M{i}", "x" * 500] for i in range(2000)], "truncated": True}
    item = evidence_item(wide, 3_000)
    assert len(item) < 4_000 and "of 50,000 rows shown)" in item and "(the source returned only part)" in item
    assert "x" * 81 not in item, "a long cell is cut"
    many = [{**wide, "id": f"E{i}"} for i in range(1, 201)]
    block = evidence_block(many)
    assert len(block) < eco.EVIDENCE_CHARS + 3_000
    assert "more evidence item(s) not shown: " in block and block.rstrip().endswith("</evidence_collected>")
    assert "collected no evidence" in evidence_block([])
    sql = evidence_item({"id": "E2", "system": "bigquery", "request": {"sql": "SELECT  a\nFROM t"}, "rows": [], "columns": []}, 2000)
    assert "SQL: SELECT a FROM t" in sql and "[E2] bigquery · unknown data mode · 0 row(s)" in sql
    text = evidence_item({"id": "E3", "system_name": "Docs", "excerpt": "Sell-through is sell-out over sell-in."}, 2000)
    assert "Text: Sell-through is sell-out over sell-in." in text
    assert "(none written)" in answer_input(request(), "p", {"findings": " "}, "Gemini")
    assert tools_block(Bridge()).startswith("<tools_gemini_has>\n- nerp_run_report")


def test_when_gemini_asks_the_person_its_question_is_the_answer():
    lead, worker, bridge = Lead(), Worker("Which quarter do you mean?"), Bridge()
    bridge.handed["asked"] = True
    events = run(EcoRuntime(lead, worker), bridge)
    assert [c["part"] for c in lead.calls] == ["plan"]
    assert "findings" not in [kind for kind, _ in events]
    assert events[-1][1]["text"] == "Which quarter do you mean?"


def test_a_presentation_is_planned_by_the_lead_and_made_by_gemini():
    lead, worker, bridge = Lead(), Worker("Your deck is ready [D1]."), Bridge()
    events = run(EcoRuntime(lead, worker), bridge, request(output="presentation"))
    assert [c["part"] for c in lead.calls] == ["plan"]
    prompt = worker.requests[0].prompt
    assert "write the closing message yourself" in prompt and "end with your findings" not in prompt
    assert events[-1][1]["text"] == "Your deck is ready [D1]."


@pytest.mark.parametrize("kind", ["check", "recurring", "task", "explore"])
def test_tool_work_runs_on_gemini_alone(kind):
    lead, worker, bridge = Lead(), Worker(), Bridge()
    asked = request(kind)
    events = run(EcoRuntime(lead, worker), bridge, asked)
    assert lead.calls == [] and worker.requests == [asked], "the request reaches Gemini as it is"
    assert events[0] == ("model_turn", {"phase": "gather", "by": "Gemini", "model": "gemini-3-pro", "alone": True})


def test_a_lead_that_cannot_plan_fails_the_run_before_gemini_starts():
    lead, worker, bridge = Lead(), Worker(), Bridge()
    lead.fail["plan"] = AgentFailure("model_quota", "ChatGPT's limit is reached.")
    with pytest.raises(AgentFailure) as failed:
        run(EcoRuntime(lead, worker), bridge)
    assert failed.value.code == "model_quota" and worker.requests == []


def test_a_gemini_failure_is_the_runs_failure():
    lead, worker, bridge = Lead(), Worker(), Bridge()
    worker.fail = AgentFailure("gemini_signin_required", "Link your Google account.")
    with pytest.raises(AgentFailure) as failed:
        run(EcoRuntime(lead, worker), bridge)
    assert failed.value.code == "gemini_signin_required" and [c["part"] for c in lead.calls] == ["plan"]


def test_when_the_lead_cannot_write_gemini_findings_are_shown_and_the_page_says_so():
    lead, worker, bridge = Lead(), Worker(), Bridge()
    lead.fail["answer"] = AgentFailure("model_quota", "ChatGPT's limit is reached.")
    events = run(EcoRuntime(lead, worker), bridge)
    tail = events[-4:]
    assert tail[0] == ("eco_answer_failed", {"by": "ChatGPT", "code": "model_quota"})
    assert tail[1] == ("model_turn", {"phase": "findings", "by": "Gemini", "model": "gemini-3-pro"}), "the words are Gemini's"
    assert tail[2] == ("text_delta", {"text": "Egypt 1.5M spend [E1]; Saudi 0.9M [E1].", "delta": True})
    assert tail[3][0] == "warning"
    assert tail[3][1]["message"] == ("ChatGPT could not write the final answer (ChatGPT's limit is reached). "
                                     "What Gemini found is shown instead.")


@pytest.mark.parametrize("code", ["chatgpt_signin_required", "claude_signin_required", "cancelled", "usage_guard"])
def test_a_missing_sign_in_a_cancel_or_the_guard_is_never_papered_over(code):
    lead, worker, bridge = Lead(), Worker(), Bridge()
    lead.fail["answer"] = AgentFailure(code, "No.")
    with pytest.raises(AgentFailure) as failed:
        run(EcoRuntime(lead, worker), bridge)
    assert failed.value.code == code


def test_a_cancel_between_the_parts_stops_the_run():
    lead, worker, bridge = Lead(), Worker(), Bridge()
    with pytest.raises(AgentFailure) as failed:
        run(EcoRuntime(lead, worker), bridge, cancelled=lambda: bool(lead.calls))
    assert failed.value.code == "cancelled" and worker.requests == []


def test_a_note_sent_while_the_answer_is_written_is_read_and_the_answer_written_again():
    lead, worker, bridge = Lead(), Worker(), Bridge()
    sent = iter(["Lead with Saudi.", "And keep it to two lines.", "A third note."])
    lead.on_answer = lambda: bridge.steers.append(next(sent))
    events = run(EcoRuntime(lead, worker), bridge)
    answers = [c for c in lead.calls if c["part"] == "answer"]
    assert len(answers) == 1 + eco.REWRITES, "written again for a note, a bounded number of times"
    assert "<note_from_the_person_while_you_wrote>\nLead with Saudi.\n" in answers[1]["text"]
    assert "No more data can be gathered in this run" in answers[1]["text"]
    assert "Lead with Saudi." in answers[2]["text"] and "And keep it to two lines." in answers[2]["text"]
    assert bridge.steers == ["A third note."], "a later note is left for the run manager to carry to the next question"
    assert events[-1][1]["text"].endswith("Rewritten.")


def test_both_sign_ins_are_needed_and_the_missing_one_is_said():
    lead, worker = Lead(), Worker()
    runtime = EcoRuntime(lead, worker)
    home = Path("/nowhere")
    assert asyncio.run(runtime.readiness(home, "a@b")) == {"ready": True, "reason": None}
    worker.ready = {"ready": False, "reason": "Link your Google account.", "code": "gemini_signin_required"}
    assert asyncio.run(runtime.readiness(home, "a@b"))["code"] == "gemini_signin_required"
    lead.ready = {"ready": False, "reason": "Sign in with ChatGPT.", "code": "chatgpt_signin_required"}
    assert asyncio.run(runtime.readiness(home, "a@b"))["code"] == "chatgpt_signin_required", "the lead's first"
    assert asyncio.run(runtime.title(home, "u", "r1", "q")) == "Spend by market", "a chat's name is Gemini's small work"
    assert runtime.reserve_s == 150 and runtime.steering is True


def test_a_lead_that_fails_with_nothing_gathered_to_show_fails_the_run_with_its_own_reason():
    lead, worker, bridge = Lead(), Worker(""), Bridge()
    lead.fail["answer"] = AgentFailure("model_quota", "ChatGPT's limit is reached.")
    with pytest.raises(AgentFailure) as failed:
        run(EcoRuntime(lead, worker), bridge)
    assert failed.value.code == "model_quota", "not an empty answer under ChatGPT's name"


def test_a_lead_that_is_slow_to_write_does_not_take_the_gathered_work_down_with_the_time_limit(monkeypatch):
    monkeypatch.setattr(eco, "MIN_ANSWER_S", 0.05)
    lead, worker, bridge = Lead(), Worker(), Bridge()
    bridge.seconds_left = lambda: 0.0  # the run's time is all but used when Gemini hands over
    waited: list[str] = []

    async def slow(request, instructions, text, emit, cancelled, *, part, effort=None, stream=True) -> str:
        if part == "plan":
            return "Read NERP."
        waited.append(part)
        await asyncio.sleep(30)
        return "never"

    lead.think = slow
    events = run(EcoRuntime(lead, worker), bridge)
    assert waited == ["answer"]
    assert ("eco_answer_failed", {"by": "ChatGPT", "code": "timeout"}) in events
    assert events[-2] == ("text_delta", {"text": "Egypt 1.5M spend [E1]; Saudi 0.9M [E1].", "delta": True})
    assert "did not finish writing in the time this run had left" in events[-1][1]["message"]
