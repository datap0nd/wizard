"""Eco and the usage guard through the whole of Wizard (the owner, 14 Dec 2026: "an Eco mode, where we use gemini for
executing, and chatgpt or claude to do the initial plan and the reasoning", and "a safeguard against using a lot of
tokens").

ChatGPT is a scripted fake at the runtime's HTTP transport, signed in to as a person does; Gemini is a scripted runtime
that calls Wizard's real tools. Nothing here reaches a model."""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from tests.helpers import HEADERS, ask, login, make_settings, wait_run
from tests.integration.test_model_providers import ACCESS, jwt, provider, sign_in_with_chatgpt

from wizard_agent import eco, openai_oauth
from wizard_agent.runtime import AgentRequest, Emit, ToolBridge
from wizard_api import runs, usage
from wizard_api.app import create_app

QUESTION = "Which market spent most on marketing in Q3?"
REPORT = {"report_id": "nerp-mkt-spend-quarterly", "filters": [{"field": "fiscal_quarter", "values": ["2026-Q3"]}],
          "group_by": ["market"], "measures": ["spend_usd"]}
PLAN = "Read NERP marketing spend by market for 2026-Q3; reconcile the total; say if a market has no posted spend."
FINDINGS = "EG 1.5M USD in 2026-Q3 [E1]; no posted spend for MA. SYNTHETIC data."
ANSWER = "Egypt spent most on marketing in 2026-Q3: $1.5M [E1]. Morocco has no posted spend. SYNTHETIC data."


class Gemini:
    """Gemini as a script: it calls Wizard's real tools through the run, reports its tokens and writes what it found."""
    kind = "code-assist"
    name = "Gemini"
    model = "gemini-scripted"
    steering = True

    def __init__(self) -> None:
        self.requests: list[AgentRequest] = []
        self.signed_in = True

    def label(self) -> str:
        return "Gemini · gemini-scripted"

    async def readiness(self, user_home: Path, user_email: str) -> dict[str, Any]:
        return {"ready": True, "reason": None} if self.signed_in else {
            "ready": False, "reason": "Link your Google account in Your account.", "code": "gemini_signin_required"}

    async def run(self, request: AgentRequest, emit: Emit, tools: ToolBridge, cancelled: Any) -> None:
        self.requests.append(request)
        await emit("agent_session", {"session_id": "g-1", "model": self.model})
        ok, _ = await tools.call("nerp_run_report", REPORT)
        assert ok
        await emit("model_usage", {"provider": "gemini", "model": self.model, "input": 60_000, "cached": 0, "output": 900})
        await emit("text_delta", {"text": FINDINGS, "delta": True})


class ChatGPT:
    """OpenAI's sign-in and the Codex backend. It plans, writes an Eco answer, or runs a tool loop of its own, by what
    it is asked; `step` is what each of its requests says it used (input, cached, output tokens)."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.step = (4_000, 0, 200)
        self.keeps_calling = False
        self.fail_answer = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == openai_oauth.TOKEN_ENDPOINT:
            assert parse_qs(request.content.decode())["grant_type"]
            return httpx.Response(200, json={"access_token": ACCESS, "refresh_token": "refresh-1", "expires_in": 3600,
                                             "id_token": jwt({"email": "ceo@wizard.test"})})
        if request.method == "GET":
            return httpx.Response(503)  # the account's own model list: not needed here
        assert request.headers["authorization"] == f"Bearer {ACCESS}"
        body = json.loads(request.content)
        self.requests.append(body)
        sent = json.dumps(body["input"])
        if body["instructions"] == eco.PLAN_INSTRUCTIONS:
            return self.reply(text=PLAN)
        if "<eco_final_answer>" in body["instructions"]:
            return httpx.Response(429, json={"error": {"type": "usage_limit_reached", "message": "limit reached"}}) if self.fail_answer else self.reply(text=ANSWER)
        if "Name this analysis" in sent:
            return self.reply(text="Marketing spend by market")
        told = "usage budget" in sent or body.get("tool_choice") == "none"
        if body.get("tools") and (self.keeps_calling or not told) and (self.keeps_calling or "function_call_output" not in sent
                                                                       or self.long):
            return self.reply(call=REPORT)
        return self.reply(text=ANSWER)

    long = False  # a run that keeps reading until it is told to stop

    def reply(self, text: str | None = None, call: dict[str, Any] | None = None) -> httpx.Response:
        events: list[dict[str, Any]] = []
        if text is not None:
            events += [{"type": "response.output_text.delta", "delta": text},
                       {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant",
                                                                      "content": [{"type": "output_text", "text": text}]}}]
        if call is not None:
            events.append({"type": "response.output_item.done", "item": {
                "type": "function_call", "id": f"fc_{len(self.requests)}", "call_id": f"call_{len(self.requests)}",
                "name": "nerp_run_report", "arguments": json.dumps(call)}})
        read, cached, written = self.step
        events.append({"type": "response.completed", "response": {"usage": {
            "input_tokens": read, "input_tokens_details": {"cached_tokens": cached}, "output_tokens": written}}})
        return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events),
                              headers={"content-type": "text/event-stream", "x-codex-primary-used-percent": "37",
                                       "x-codex-primary-window-minutes": "300"})

    def asked(self, what: str) -> list[dict[str, Any]]:
        marks = {"plan": lambda b: b["instructions"] == eco.PLAN_INSTRUCTIONS,
                 "answer": lambda b: "<eco_final_answer>" in b["instructions"],
                 "loop": lambda b: bool(b.get("tools"))}
        return [body for body in self.requests if marks[what](body)]


@pytest.fixture
def wizard(tmp_path: Path) -> Iterator[tuple[TestClient, Any, ChatGPT, Gemini]]:
    chatgpt, gemini = ChatGPT(), Gemini()
    app = create_app(make_settings(tmp_path), runtime=gemini, chatgpt_transport=httpx.MockTransport(chatgpt))  # type: ignore[arg-type]
    with TestClient(app) as client:
        login(client, "u-ceo")
        yield client, app, chatgpt, gemini


def choose(client: TestClient, **body: Any) -> httpx.Response:
    return client.put("/api/v1/account/models", json=body, headers=HEADERS)


def with_chatgpt_and_google(client: TestClient, app: Any) -> None:
    sign_in_with_chatgpt(client)
    app.state.store.save_link("u-ceo", "ceo@wizard.test", "project-1", "oauth")
    assert choose(client, provider="chatgpt", model="gpt-6.2-sol").status_code == 200


def of(run: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [e["payload"] for e in run["events"] if e["type"] == kind]


def test_eco_the_chosen_model_plans_and_writes_and_gemini_gathers(wizard):
    client, app, chatgpt, gemini = wizard
    with_chatgpt_and_google(client, app)
    status = client.get("/api/v1/account/models").json()
    assert status["eco"] == {"on": False, "wanted": False, "available": True, "reason": None,
                             "worker": {"name": "Gemini", "model": "gemini-scripted"}}, "off until the person switches it on"
    put = choose(client, eco=True)
    assert put.status_code == 200 and put.json()["eco"]["on"] is True
    assert (put.json()["provider"], put.json()["model"]) == ("chatgpt", "gpt-6.2-sol"), "the choice of model is kept"
    boot = client.get("/api/v1/bootstrap").json()["runtime"]
    assert boot["kind"] == "eco" and boot["ready"] and boot["name"] == "ChatGPT" and boot["model"] == "gpt-6.2-sol"
    assert boot["label"] == "Eco · ChatGPT sign-in · gpt-6.2-sol plans and writes · Gemini · gemini-scripted gathers"

    run = ask(client, QUESTION)
    assert run["status"] == "succeeded", (run.get("error_code"), run.get("error_message"))
    assert run["answer"] == ANSWER and run["runtime"] == "eco" and run["model"] == "gpt-6.2-sol"
    started = of(run, "run_started")[0]
    assert started["name"] == "ChatGPT" and started["eco"] == {"lead": {"name": "ChatGPT", "model": "gpt-6.2-sol"},
                                                               "worker": {"name": "Gemini", "model": "gemini-scripted"}}
    notes = of(run, "note")
    assert [(n.get("role"), n.get("by")) for n in notes] == [("plan", "ChatGPT"), ("findings", "Gemini")]
    assert notes[0]["text"] == PLAN and notes[1]["text"] == FINDINGS, "both are on the page, each under its model's name"
    assert [f["name"] for f in of(run, "tool_finished")] == ["nerp_run_report"] and run["evidence"][0]["id"] == "E1"

    events = app.state.store.events(run["id"])
    turns = [(e["payload"]["phase"], e["payload"]["by"]) for e in events if e["type"] == "model_turn"]
    assert turns == [("plan", "ChatGPT"), ("gather", "Gemini"), ("answer", "ChatGPT")]
    assert "findings" not in [e["type"] for e in events], "Gemini's findings are a note, never a second answer"

    # ChatGPT was asked twice, with no tools either time: the loop, with every tool and every result, was Gemini's.
    assert len(chatgpt.asked("plan")) == 1 and len(chatgpt.asked("answer")) == 1 and chatgpt.asked("loop") == []
    plan = chatgpt.asked("plan")[0]
    assert QUESTION in json.dumps(plan["input"]) and "- nerp_run_report:" in json.dumps(plan["input"])
    answer = json.dumps(chatgpt.asked("answer")[0]["input"])
    assert PLAN in answer and "EG 1.5M USD" in answer and "[E1] " in answer and "SYNTHETIC" in answer
    assert "<eco_mode>" in gemini.requests[0].prompt and PLAN in gemini.requests[0].prompt

    used = run["stats"]["usage"]
    assert used["chatgpt"] == {"model": "gpt-6.2-sol", "input": 8_000, "cached": 0, "output": 400, "units": 10_000, "steps": 2}
    assert used["gemini"]["input"] == 60_000 and used["gemini"]["steps"] == 1
    assert of(run, "run_finished")[0]["usage"] == used
    today = client.get("/api/v1/account/models").json()["usage"]["today"]
    assert today["chatgpt"]["units"] == 10_000 and today["gemini"]["of_day"] is None
    assert client.get("/api/v1/account/models").json()["usage"]["limits"]["chatgpt"]["primary"]["used_percent"] == 37.0


def test_eco_needs_both_sign_ins_and_nothing_answers_in_place_of_a_missing_one(wizard):
    client, app, chatgpt, gemini = wizard
    sign_in_with_chatgpt(client)
    assert choose(client, provider="chatgpt").status_code == 200
    refused = choose(client, eco=True)
    assert refused.status_code == 400 and "Link your Google account first" in refused.json()["error"]
    assert client.get("/api/v1/account/models").json()["eco"]["on"] is False

    app.state.store.save_link("u-ceo", "ceo@wizard.test", "project-1", "oauth")
    assert choose(client, eco=True).status_code == 200
    gemini.signed_in = False  # the Google sign-in is gone by the time a question is asked
    run = ask(client, QUESTION)
    assert run["status"] == "failed" and run["error_code"] == "gemini_signin_required"
    assert chatgpt.requests == [] and gemini.requests == [], "not planned by ChatGPT alone, not answered by anything else"

    gemini.signed_in = True
    assert choose(client, provider="gemini").status_code == 200
    state = client.get("/api/v1/account/models").json()["eco"]
    assert state["on"] is False and state["wanted"] is True and "Gemini already does all the work" in state["reason"]
    run = ask(client, QUESTION)  # Gemini answers by itself: Eco has nothing to save there
    assert run["status"] == "succeeded" and run["runtime"] == "code-assist" and chatgpt.requests == []
    assert choose(client, eco=False).status_code == 200 and choose(client, eco=True).status_code == 400


def test_when_the_lead_cannot_write_the_answer_what_gemini_found_is_shown_and_the_page_says_so(wizard):
    client, app, chatgpt, _ = wizard
    with_chatgpt_and_google(client, app)
    assert choose(client, eco=True).status_code == 200
    chatgpt.fail_answer = True
    run = ask(client, QUESTION)
    assert run["status"] == "succeeded", (run.get("error_code"), run.get("error_message"))
    assert run["answer"] == FINDINGS
    assert any("ChatGPT could not write the final answer" in w["message"] and "What Gemini found is shown instead" in w["message"]
               for w in of(run, "warning"))


def test_an_answer_that_reaches_its_usage_budget_stops_gathering_and_is_written(wizard):
    client, app, chatgpt, _ = wizard
    with_chatgpt_and_google(client, app)
    assert choose(client, guard="careful").json()["usage"]["guard"] == "careful"  # 400k weighted tokens an answer
    chatgpt.step, chatgpt.long = (300_000, 0, 0), True
    run = ask(client, QUESTION)
    assert run["status"] == "succeeded", (run.get("error_code"), run.get("error_message"))
    assert run["answer"] == ANSWER
    finished = of(run, "tool_finished")
    assert [f["ok"] for f in finished] == [True, False] and finished[1]["error_code"] == "usage_budget_reached"
    warned = [w["message"] for w in of(run, "warning") if "usage budget" in w["message"]]
    assert len(warned) == 1 and "ChatGPT" in warned[0] and "Careful" in warned[0] and "400k" in warned[0]
    assert len(chatgpt.asked("loop")) == 3, "two steps of reading, then the answer: not one step more"
    assert chatgpt.asked("loop")[-1]["tool_choice"] == "none", "no tool can be called once the answer is due"
    assert run["stats"]["usage"]["chatgpt"]["units"] == 900_000


def test_a_model_that_keeps_going_past_twice_its_budget_is_stopped(tmp_path):
    """A runtime that runs its own loop (Claude Code) can ignore the gate: the run manager stops it."""
    class Runaway(Gemini):
        kind = "chatgpt"  # counted as the person's ChatGPT
        name = "ChatGPT"
        steps = 0

        async def run(self, request, emit, tools, cancelled) -> None:
            for _ in range(50):
                self.steps += 1
                await emit("model_usage", {"provider": "chatgpt", "model": self.model, "input": 300_000, "cached": 0, "output": 0})

    runaway = Runaway()
    app = create_app(make_settings(tmp_path, WIZARD_USAGE_GUARD="careful"), runtime=runaway)  # type: ignore[arg-type]
    with TestClient(app) as client:
        login(client, "u-ceo")
        run = ask(client, QUESTION)
    assert run["status"] == "failed" and run["error_code"] == "usage_guard"
    assert "twice its usage budget of ChatGPT" in run["error_message"] and "Eco" in run["error_message"]
    assert runaway.steps == 4, "300k, 600k, 900k (over twice 400k: the step that crossed is kept), stopped at the next"
    assert "Used of ChatGPT" in of(run, "run_failed")[0]["details"]
    assert "usage_guard" in runs.CANNOT_RUN, "a task round or a prompt queue stops there instead of trying the next item"


def test_a_runtimes_cost_only_report_never_stops_a_finished_answer(tmp_path):
    """Claude Code reports a run's cost after its answer: that report is not a step to stop (found in review)."""
    class Costed(Gemini):
        kind = "claude-code"
        name = "Claude"

        async def run(self, request, emit, tools, cancelled) -> None:
            for _ in range(3):  # 300k, 600k, 900k: the answer's own step crossed twice the budget
                await emit("model_usage", {"provider": "claude-code", "model": self.model, "input": 300_000, "cached": 0, "output": 0})
            await emit("text_delta", {"text": ANSWER, "delta": True})
            await emit("model_usage", {"provider": "claude-code", "model": self.model, "input": 0, "cached": 0, "output": 0,
                                       "cost_usd": 3.6})

    app = create_app(make_settings(tmp_path, WIZARD_USAGE_GUARD="careful"), runtime=Costed())  # type: ignore[arg-type]
    with TestClient(app) as client:
        login(client, "u-ceo")
        run = ask(client, QUESTION)
        assert run["status"] == "succeeded", (run.get("error_code"), run.get("error_message"))
        assert run["answer"] == ANSWER
        used = run["stats"]["usage"]["claude-code"]
        assert used["steps"] == 3 and used["cost_usd"] == 3.6
        assert client.get("/api/v1/account/models").json()["usage"]["month"]["claude-code"]["cost_usd"] == 3.6


def test_in_eco_a_check_is_geminis_run_and_is_named_as_geminis(wizard):
    client, app, chatgpt, gemini = wizard
    with_chatgpt_and_google(client, app)
    assert choose(client, eco=True).status_code == 200
    answered = ask(client, QUESTION)
    assert answered["status"] == "succeeded" and of(answered, "run_finished")[0]["written_by"] == "ChatGPT"
    asked = len(chatgpt.requests)
    started = client.post(f"/api/v1/runs/{answered['id']}/check", headers=HEADERS)
    assert started.status_code == 200, started.text
    check = wait_run(client, started.json()["run_id"])
    assert check["kind"] == "check" and check["runtime"] == "code-assist" and check["model"] == "gemini-scripted"
    assert check["runtime_label"] == "Gemini · gemini-scripted"
    first = of(check, "run_started")[0]
    assert first["name"] == "Gemini" and first["eco"] is None, "ChatGPT made no request: the page does not say it did"
    assert len(chatgpt.requests) == asked and gemini.requests[-1].kind == "check"
    assert "<eco_mode>" not in gemini.requests[-1].prompt


def test_in_eco_the_page_says_when_the_words_are_geminis(wizard):
    client, app, chatgpt, _ = wizard
    with_chatgpt_and_google(client, app)
    assert choose(client, eco=True).status_code == 200
    chatgpt.fail_answer = True
    run = ask(client, QUESTION)
    assert run["status"] == "succeeded" and of(run, "run_finished")[0]["written_by"] == "Gemini"


def test_a_short_time_limit_still_leaves_gemini_most_of_it_in_eco(tmp_path):
    chatgpt, gemini = ChatGPT(), Gemini()
    app = create_app(make_settings(tmp_path, WIZARD_RUN_TIMEOUT_S="180"), runtime=gemini,  # type: ignore[arg-type]
                     chatgpt_transport=httpx.MockTransport(chatgpt))
    with TestClient(app) as client:
        login(client, "u-ceo")
        with_chatgpt_and_google(client, app)
        assert choose(client, eco=True).status_code == 200
        run = ask(client, QUESTION)  # with the whole 150 s kept back, every tool call would be refused as out of time
        assert run["status"] == "succeeded", (run.get("error_code"), run.get("error_message"))
        assert [f["ok"] for f in of(run, "tool_finished")] == [True] and run["answer"] == ANSWER


def test_a_days_budget_stops_the_next_run_before_it_asks_the_model(wizard):
    client, app, chatgpt, _ = wizard
    with_chatgpt_and_google(client, app)
    app.state.store.add_model_usage("u-ceo", usage.local_day().isoformat(), "chatgpt", 8_500_000, 0, 0)
    run = ask(client, QUESTION)
    assert run["status"] == "failed" and run["error_code"] == "usage_guard"
    assert "today's ChatGPT budget" in run["error_message"] and "Standard" in run["error_message"]
    assert chatgpt.asked("loop") == [], "nothing was asked of ChatGPT"

    assert choose(client, eco=True).status_code == 200  # Eco is one way on: it uses a fraction ...
    assert ask(client, QUESTION)["error_code"] == "usage_guard", "... but the day's budget is the day's budget"
    assert choose(client, eco=False, guard="generous").status_code == 200  # the person's own choice to raise it
    assert ask(client, QUESTION)["status"] == "succeeded"
    assert choose(client, provider="gemini").status_code == 200 and choose(client, guard="careful").status_code == 200
    assert ask(client, QUESTION)["status"] == "succeeded", "Gemini is not limited by the guard"


def test_the_persons_choices_are_set_one_at_a_time_and_checked(wizard):
    client, app, _, _ = wizard
    with_chatgpt_and_google(client, app)
    shown = choose(client, guard="generous", claude_month_usd=45).json()
    assert shown["usage"]["guard"] == "generous" and shown["usage"]["claude_month_usd"] == 45.0
    assert shown["usage"]["default"] == "standard" and len(shown["usage"]["levels"]) == 4
    assert (shown["provider"], shown["model"]) == ("chatgpt", "gpt-6.2-sol")
    after = choose(client, provider="chatgpt", model="gpt-6.1-terra").json()
    assert after["usage"]["guard"] == "generous" and after["usage"]["claude_month_usd"] == 45.0, "choosing a model keeps them"
    assert choose(client, claude_month_usd=0).json()["usage"]["claude_month_usd"] is None
    assert choose(client, guard="reckless").status_code == 400 and choose(client, claude_month_usd=-1).status_code == 400
    assert choose(client, model="gpt-6.2-sol").status_code == 400, "a model needs its provider"

    login(client, "u-cfo")  # another person: their own guard, their own counts, no Eco
    other = client.get("/api/v1/account/models").json()
    assert other["usage"]["guard"] == "standard" and other["usage"]["today"] == {} and other["eco"]["wanted"] is False


def test_replay_mode_has_nothing_to_choose(tmp_path):
    with TestClient(create_app(make_settings(tmp_path))) as client:
        login(client, "u-ceo")
        status = client.get("/api/v1/account/models").json()
        assert status["enabled"] is False and status["eco"]["on"] is False and status["eco"]["available"] is False
        assert choose(client, eco=True).status_code == 400 and choose(client, guard="careful").status_code == 400
        assert client.get("/api/v1/bootstrap").json()["runtime"]["name"] == "Gemini"
        assert provider(status, "gemini")["id"] == "gemini"
