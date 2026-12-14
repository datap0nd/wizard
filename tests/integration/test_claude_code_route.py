"""Claude Code as the model that answers, through the whole of Wizard: the person at their own PC chooses it, Wizard
starts the program with Wizard's tools only, the tools run through Wizard's MCP server with its rights and evidence.

Two programs stand in for a signed-in Claude Code talking to Anthropic, and neither uses a real sign-in or calls a model:
- a stand-in `claude` (tests/claude_code_fakes.py), everywhere;
- the real Claude Code (marker `claude_code`: WIZARD_TEST_CLAUDE_CODE, .tools/, or PATH) pointed at a scripted Messages
  API on a loopback port with a dummy key. Skipped (reported, not passed) when it is not installed."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from tests.claude_code_fakes import DUMMY_KEY, ScriptedMessages, write_stub
from tests.helpers import free_port, make_settings

from wizard_agent.claude_code import ClaudeCodeConfig, ClaudeCodeRuntime
from wizard_agent.runtime import AgentFailure, AgentRequest
from wizard_api.app import create_app

ROOT = Path(__file__).resolve().parents[2]
QUESTION = "Which market spent most on marketing in Q3?"
SEARCH = {"query": "marketing spend quarter"}
REPORT = {"report_id": "nerp-mkt-spend-quarterly", "filters": [{"field": "fiscal_quarter", "values": ["2026-Q3"]}],
          "group_by": ["market"], "measures": ["spend_usd"]}
ANSWER = "EG spent $1.5M in 2026-Q3 [E1]; MA has no posted spend. SYNTHETIC data."


def real_cli() -> str | None:
    local = ROOT / ".tools" / "node_modules" / ".bin" / ("claude.cmd" if sys.platform == "win32" else "claude")
    return next((c for c in (os.environ.get("WIZARD_TEST_CLAUDE_CODE"), str(local) if local.is_file() else None,
                             shutil.which("claude")) if c), None)


@pytest.fixture
def wizard(tmp_path):
    """Wizard on a real loopback port (the MCP server calls back in), as the person at their own PC."""
    servers: list[Any] = []

    def start(cli: str, env: dict[str, str], **overrides: str) -> tuple[Any, httpx.Client]:
        port = free_port()
        settings = make_settings(tmp_path, WIZARD_PORT=str(port), WIZARD_AGENT_RUNTIME="code-assist", WIZARD_CLAUDE_CODE=cli,
                                 WIZARD_LOCAL_USER_EMAIL="owner@wizard.test", **overrides)
        app = create_app(settings, claude_code_env=env)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        deadline = time.time() + 20
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        servers.append(server)
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"X-Wizard-Request": "1"}, timeout=60, trust_env=False)
        return app, client

    yield start
    for server in servers:
        server.should_exit = True


def sign_in(client: httpx.Client, user: str = "local-owner") -> None:
    client.post("/api/v1/session/login", json={"user_id": user}).raise_for_status()


def ask(client: httpx.Client, question: str = QUESTION) -> dict:
    started = client.post("/api/v1/runs", json={"question": question})
    assert started.status_code == 200, started.text
    deadline = time.time() + 180
    while time.time() < deadline:
        run = client.get(f"/api/v1/runs/{started.json()['run_id']}").json()
        if run["status"] in ("succeeded", "failed", "cancelled"):
            return dict(run)
        time.sleep(0.2)
    raise AssertionError("the run did not finish")


def provider(status: dict, name: str) -> dict:
    return next(p for p in status["providers"] if p["id"] == name)


stub_only = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in program is a shell script")


@stub_only
def test_the_person_at_their_pc_chooses_claude_code_and_it_answers_with_wizards_tools(wizard, tmp_path):
    plan = {"email": "owner@corp.test", "org": "Corp", "plan": "enterprise", "answer": ANSWER,
            "calls": [{"name": "wizard_search_catalog", "input": SEARCH}, {"name": "nerp_run_report", "input": REPORT}]}
    launcher, env, seen = write_stub(tmp_path / "bin", plan)
    app, client = wizard(str(launcher), env)
    sign_in(client)
    status = client.get("/api/v1/account/models").json()
    code = provider(status, "claude-code")
    assert code["installed"] and code["signed_in"] and code["account"] == "owner@corp.test" and code["detail"] == "Corp · enterprise"
    assert [m["id"] for m in code["models"]] == ["default", "fable", "opus", "sonnet", "haiku"]
    assert status["provider"] == "gemini", "being signed in to Claude Code is not asking Wizard to use it"
    put = client.put("/api/v1/account/models", json={"provider": "claude-code", "model": "opus"})
    assert put.status_code == 200, put.text
    chosen = put.json()
    assert (chosen["provider"], chosen["model"]) == ("claude-code", "opus")
    boot = client.get("/api/v1/bootstrap").json()
    assert boot["runtime"]["kind"] == "claude-code" and boot["runtime"]["ready"] and boot["runtime"]["label"] == "Claude Code · opus"

    run = ask(client)
    assert run["status"] == "succeeded", (run.get("error_code"), run.get("error_message"))
    assert run["runtime_label"] == "Claude Code · opus" and run["answer"] == ANSWER and run["data_mode"] == "SYNTHETIC"
    finished = [e["payload"] for e in run["events"] if e["type"] == "tool_finished"]
    assert [f["name"] for f in finished] == ["wizard_search_catalog", "nerp_run_report"] and finished[1]["evidence"]["id"] == "E1"
    told = json.loads(seen.read_text())
    assert told["args"][told["args"].index("--model") + 1] == "opus" and QUESTION in told["stdin"]
    events = json.dumps(app.state.store.events(run["id"]))
    assert "WIZARD_RUN_TOKEN" not in events and DUMMY_KEY not in events


@stub_only
def test_claude_code_is_only_for_the_person_at_the_pc_and_a_company_can_switch_it_off(wizard, tmp_path):
    launcher, env, _ = write_stub(tmp_path / "bin", {})
    _, client = wizard(str(launcher), env)
    sign_in(client, "u-ceo")  # someone else who reaches this Wizard: the PC's Claude Code sign-in is not theirs
    status = client.get("/api/v1/account/models").json()
    assert "claude-code" not in [p["id"] for p in status["providers"]]
    assert client.put("/api/v1/account/models", json={"provider": "claude-code"}).status_code == 400
    _, only_gemini = wizard(str(launcher), env, WIZARD_MODEL_PROVIDERS="gemini")
    sign_in(only_gemini)
    assert [p["id"] for p in only_gemini.get("/api/v1/account/models").json()["providers"]] == ["gemini"]


@stub_only
def test_a_claude_code_that_is_signed_out_is_said_and_nothing_else_answers(wizard, tmp_path):
    launcher, env, seen = write_stub(tmp_path / "bin", {"signed_in": True})
    _, client = wizard(str(launcher), env)
    sign_in(client)
    client.put("/api/v1/account/models", json={"provider": "claude-code"}).raise_for_status()
    (tmp_path / "bin" / "plan.json").write_text(json.dumps({"signed_in": False}))
    status = client.get("/api/v1/account/models", params={"fresh": "true"}).json()
    assert provider(status, "claude-code")["signed_in"] is False and status["provider"] == "claude-code"
    boot = client.get("/api/v1/bootstrap").json()
    assert boot["runtime"]["ready"] is False and boot["runtime"]["code"] == "claude_code_signin_required"
    assert "claude auth login" in boot["runtime"]["reason"]
    run = ask(client)
    assert run["status"] == "failed" and run["error_code"] == "claude_code_signin_required"
    assert "claude auth login" in run["error_message"] and not seen.exists(), "nothing was asked, of Claude or of Gemini"


@stub_only
def test_a_used_up_plan_ends_the_run_with_claude_codes_own_words(wizard, tmp_path):
    launcher, env, _ = write_stub(tmp_path / "bin", {"mode": "limit"})
    _, client = wizard(str(launcher), env)
    sign_in(client)
    client.put("/api/v1/account/models", json={"provider": "claude-code"}).raise_for_status()
    run = ask(client)
    assert run["status"] == "failed" and run["error_code"] == "model_quota" and "resets 3pm" in run["error_message"]


@pytest.mark.claude_code
@pytest.mark.skipif(real_cli() is None, reason="BLOCKED: Claude Code is not installed "
                    "(npm --prefix .tools install @anthropic-ai/claude-code, or set WIZARD_TEST_CLAUDE_CODE)")
def test_the_real_claude_code_offers_only_wizards_tools_and_calls_them_through_mcp(wizard):
    model = ScriptedMessages([
        [{"type": "text", "text": "I'll look for marketing spend first. "},
         {"type": "tool_use", "id": "toolu_1", "name": "mcp__wizard__wizard_search_catalog", "input": SEARCH}],
        [{"type": "tool_use", "id": "toolu_2", "name": "mcp__wizard__nerp_run_report", "input": REPORT}],
        [{"type": "text", "text": ANSWER}]])
    try:
        app, client = wizard(real_cli(), model.env())
        sign_in(client)
        status = client.get("/api/v1/account/models").json()
        assert provider(status, "claude-code")["installed"] and provider(status, "claude-code")["signed_in"]
        client.put("/api/v1/account/models", json={"provider": "claude-code", "model": "opus"}).raise_for_status()
        run = ask(client)
    finally:
        model.close()
    assert run["status"] == "succeeded", (run.get("error_code"), run.get("error_message"))
    assert run["runtime_label"] == "Claude Code · opus" and run["session_id"]
    assert run["answer"].endswith(ANSWER) and run["data_mode"] == "SYNTHETIC"
    finished = [e["payload"] for e in run["events"] if e["type"] == "tool_finished"]
    assert [f["name"] for f in finished] == ["wizard_search_catalog", "nerp_run_report"] and finished[1]["evidence"]["id"] == "E1"
    traces = [e["payload"] for e in app.state.store.events(run["id"]) if e["type"] == "model_tool_trace"]
    assert [t["name"] for t in traces if t["phase"] == "use"] == ["wizard_search_catalog", "nerp_run_report"]
    # What the program really sent to the model: Wizard's tools and instructions, nothing of a coding agent's.
    first = model.requests[0]
    names = [t["name"] for t in first["tools"]]
    assert names and all(n.startswith("mcp__wizard__") or n == "DeferredToolPlaceholder" for n in names), names
    assert not {"Bash", "Read", "Write", "Edit", "WebFetch", "WebSearch", "Task", "Agent"} & set(names)
    system = json.dumps(first["system"])
    assert "mcp__wizard__" in system and "Wizard" in system
    assert QUESTION in json.dumps(first["messages"])
    assert first["model"].startswith("claude-opus") and first["output_config"]["effort"] == "high"
    assert model.headers[0].get("x-api-key") == DUMMY_KEY, "the stand-in key, to the stand-in model only"
    diagnostic = next(e["payload"] for e in run["events"] if e["type"] == "diagnostic")
    assert diagnostic["outcome"] == "ok" and diagnostic["exit_code"] == 0 and "Claude Code" in diagnostic["setup"]["cli"]
    assert "WIZARD_RUN_TOKEN" not in json.dumps(diagnostic)


@pytest.mark.claude_code
@pytest.mark.skipif(real_cli() is None, reason="BLOCKED: Claude Code is not installed "
                    "(npm --prefix .tools install @anthropic-ai/claude-code, or set WIZARD_TEST_CLAUDE_CODE)")
def test_the_real_claude_code_writes_an_eco_step_with_no_tool_at_all_and_stops_at_its_budget(tmp_path):
    """An Eco run's plan and answer, and the person's monthly budget, as the real program does them (14 Dec 2026)."""
    def think(model: ScriptedMessages, budget: float | None) -> tuple[Any, list[tuple[str, dict]]]:
        runtime = ClaudeCodeRuntime(ClaudeCodeConfig(cli=real_cli(), extra_env=model.env(), timeout_s=120, model="opus"))
        request = AgentRequest(run_id="run_1", user_id="local-owner", user_email="owner@wizard.test", user_home=tmp_path / "home",
                               prompt="q", question="q", kind="ask", budget_usd=budget)
        events: list[tuple[str, dict]] = []

        async def emit(kind: str, payload: dict) -> None:
            events.append((kind, payload))

        try:
            return asyncio.run(runtime.think(request, "You plan for Wizard.", "The request and the tool names.", emit,
                                             lambda: False, part="plan", effort="medium", stream=False)), events
        except AgentFailure as failure:
            return failure, events
        finally:
            model.close()

    model = ScriptedMessages([[{"type": "text", "text": "Read NERP first, then reconcile."}]])
    text, events = think(model, None)
    assert text == "Read NERP first, then reconcile."
    first = model.requests[0]
    assert not first.get("tools"), "no tool is declared: not Wizard's, not Claude Code's own"
    assert "You plan for Wizard." in json.dumps(first["system"]) and first["output_config"]["effort"] == "medium"
    assert "The request and the tool names." in json.dumps(first["messages"])
    assert model.headers[0].get("x-api-key") == DUMMY_KEY, "the stand-in key, to the stand-in model only"
    used = [payload for kind, payload in events if kind == "model_usage"]
    assert used[0] == {"provider": "claude-code", "model": "claude-opus-5-5", "input": 100, "cached": 0, "output": 30}
    assert used[-1]["input"] == 0 and used[-1]["cost_usd"] > 0, "each request counted once; the run adds what it cost"
    assert "text_delta" not in [kind for kind, _ in events]

    # A budget smaller than one request costs: the program stops itself and says so; the answer it wrote is kept.
    model = ScriptedMessages([[{"type": "text", "text": "Read NERP first."}]], input_tokens=9_000_000)
    text, events = think(model, 0.01)
    assert text == "Read NERP first.", text
    assert [payload["message"] for kind, payload in events if kind == "warning"] == [
        "This answer used up what was left of the monthly Claude budget you set (about $0.01)."]
    assert [payload for kind, payload in events if kind == "model_usage"][-1]["cost_usd"] > 1
