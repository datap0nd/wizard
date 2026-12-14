"""The Claude Code runtime against a stand-in `claude` program (tests/claude_code_fakes.py): what Wizard starts it with,
how its stream is read, and how its failures are said. The real program is exercised in
tests/integration/test_claude_code_real.py."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
import time
from pathlib import Path

import pytest
from tests.claude_code_fakes import write_stub

from wizard_agent import claude_code
from wizard_agent.claude_code import ClaudeCodeConfig, ClaudeCodeRuntime, classify
from wizard_agent.runtime import AgentFailure, AgentRequest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in program is a shell script")


def make(tmp_path: Path, plan: dict, **config) -> tuple[ClaudeCodeRuntime, AgentRequest, Path]:
    launcher, env, seen = write_stub(tmp_path / "bin", plan)
    runtime = ClaudeCodeRuntime(ClaudeCodeConfig(cli=str(launcher), extra_env=env, timeout_s=30, **config))
    request = AgentRequest(run_id="run_1", user_id="local-owner", user_email="o@wizard.test", user_home=tmp_path / "home",
                           prompt="Which market spent most?", question="Which market spent most?", kind="ask",
                           run_token="run-token-secret", internal_url="http://127.0.0.1:9")
    return runtime, request, seen


def run(runtime: ClaudeCodeRuntime, request: AgentRequest) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []

    async def emit(kind, payload):
        events.append((kind, payload))

    asyncio.run(runtime.run(request, emit, None, lambda: False))  # type: ignore[arg-type]
    return events


def test_claude_code_is_started_with_wizards_tools_only_and_nothing_of_the_persons_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-the-services-environment")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-from-the-services-environment")
    runtime, request, seen = make(tmp_path, {"mode": "nomcp"}, model="opus", thinking="low")
    with pytest.raises(AgentFailure):  # the stand-in records how it was started, then reports no tools (no backend here)
        run(runtime, request)
    told = json.loads(seen.read_text())
    args = told["args"]
    assert args[0] == "-p" and args[args.index("--output-format") + 1] == "stream-json"
    assert args[args.index("--tools") + 1] == "", "every built-in tool is off"
    assert "--strict-mcp-config" in args and args[args.index("--allowedTools") + 1] == "mcp__wizard"
    assert args[args.index("--permission-mode") + 1] == "dontAsk" and args[args.index("--setting-sources") + 1] == ""
    assert "--disable-slash-commands" in args and "--no-session-persistence" in args
    assert args[args.index("--model") + 1] == "opus" and args[args.index("--effort") + 1] == "low"
    assert told["stdin"] == "Which market spent most?\n" and "Which market" not in " ".join(args), "the question is not in argv"
    assert "mcp__wizard__" in told["system"] and "run-token-secret" not in " ".join(args)
    # The service's own Anthropic credentials are not handed on: the person's Claude Code sign-in answers.
    assert not [k for k in told["env"] if k.startswith("ANTHROPIC") or k == "CLAUDE_CODE_OAUTH_TOKEN"]
    assert {"WIZARD_INTERNAL_URL", "WIZARD_RUN_TOKEN"} <= set(told["env"])
    workdir = request.user_home / "runs" / "run_1"
    assert not (workdir / "wizard-mcp.json").exists() and not (workdir / "wizard-system.md").exists()


def test_the_plans_own_model_is_left_to_claude_code(tmp_path):
    runtime, _, _ = make(tmp_path, {})
    assert "--model" not in runtime.command("claude", tmp_path) and runtime.label() == "Claude Code · your plan’s model"
    runtime.prepare(tmp_path / "w")
    server = json.loads((tmp_path / "w" / "wizard-mcp.json").read_text())["mcpServers"]["wizard"]
    assert server["args"][-2:] == ["--scope", "all"]
    assert server["env"] == {"WIZARD_RUN_TOKEN": "${WIZARD_RUN_TOKEN}", "WIZARD_INTERNAL_URL": "${WIZARD_INTERNAL_URL}"}


def test_tools_that_did_not_start_end_the_run_before_claude_answers(tmp_path):
    runtime, request, _ = make(tmp_path, {"mode": "nomcp"})
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request)
    assert failure.value.code == "runtime_unavailable" and "Wizard's tools" in failure.value.message


def test_a_sign_in_claude_code_no_longer_has_is_said_at_once(tmp_path):
    runtime, request, _ = make(tmp_path, {"mode": "auth"})  # the stand-in then "retries" for a minute, as the real one does
    started = time.monotonic()
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request)
    assert failure.value.code == "claude_code_signin_required" and "claude auth login" in failure.value.message
    assert time.monotonic() - started < 20, "Wizard does not wait out Claude Code's retries"


async def _events(runtime: ClaudeCodeRuntime, *events: dict) -> list[tuple[str, dict]]:
    emitted: list[tuple[str, dict]] = []

    async def emit(kind, payload):
        emitted.append((kind, payload))

    seen = claude_code._Seen()
    for event in events:
        await runtime._event(event, seen, emit)
    return emitted


def test_the_stream_is_read_as_what_claude_is_doing(tmp_path):
    runtime, _, _ = make(tmp_path, {})
    init = {"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-opus-5-5",
            "tools": ["mcp__wizard__nerp_run_report"], "mcp_servers": [{"name": "wizard", "status": "connected"}]}
    emitted = asyncio.run(_events(
        runtime, init,
        {"type": "system", "subtype": "api_retry", "attempt": 2, "retry_delay_ms": 1500, "error_status": 529, "error": "overloaded"},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning"}},
        {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "EG "}}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "EG "}, {
            "type": "tool_use", "id": "toolu_1", "name": "mcp__wizard__nerp_run_report", "input": {"report_id": "r"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": []}]}}))
    assert emitted == [
        ("agent_session", {"session_id": "s1", "model": "claude-opus-5-5"}),
        ("model_wait", {"seconds": 1.5, "reason": "Anthropic is busy", "models": ["claude-opus-5-5"], "round": 2}),
        ("warning", {"message": "Your Claude plan's usage limit is close."}),
        ("text_delta", {"text": "EG ", "delta": True}),
        ("model_tool_trace", {"phase": "use", "tool_id": "toolu_1", "name": "nerp_run_report", "parameters": {"report_id": "r"}}),
        ("model_tool_trace", {"phase": "result", "tool_id": "toolu_1", "status": "success", "error": None})]


def test_a_claude_code_that_still_has_its_own_tools_is_not_used(tmp_path):
    runtime, _, _ = make(tmp_path, {})
    with pytest.raises(AgentFailure) as failure:
        asyncio.run(_events(runtime, {"type": "system", "subtype": "init", "tools": ["mcp__wizard__x", "Bash", "WebFetch"],
                                      "mcp_servers": [{"name": "wizard", "status": "connected"}]}))
    assert failure.value.code == "runtime_unavailable" and "Bash" in failure.value.message


def test_failures_are_said_as_what_they_are():
    assert classify("You've hit your session limit · resets 3pm", 429)[0] == "model_quota"
    assert "resets 3pm" in classify("You've hit your session limit · resets 3pm", 429)[1]
    assert classify("Invalid API key · Please run /login", None)[0] == "claude_code_signin_required"
    assert classify("There's an issue with the selected model (nope). It may not exist", 404)[0] == "model_not_found"
    assert classify("Overloaded", 529)[0] == "model_capacity" and classify("", None)[0] == "model_error"


def test_status_is_claude_codes_own_answer_and_is_kept_for_a_minute(tmp_path):
    runtime, _, _ = make(tmp_path, {"email": "o@corp.test", "org": "Corp", "plan": "enterprise"})
    status = runtime.status()
    assert status == {"installed": True, "signed_in": True, "account": "o@corp.test", "detail": "Corp · enterprise",
                      "method": "claude.ai"}
    (tmp_path / "bin" / "plan.json").write_text(json.dumps({"signed_in": False}))
    assert runtime.status()["signed_in"] is True, "kept"
    assert runtime.status(fresh=True)["signed_in"] is False
    ready = asyncio.run(runtime.readiness(tmp_path, "o@corp.test"))
    assert ready["ready"] is False and ready["code"] == "claude_code_signin_required"


def test_a_pc_without_claude_code_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_code, "find_cli", lambda explicit=None: None)
    runtime = ClaudeCodeRuntime(ClaudeCodeConfig())
    assert runtime.status(fresh=True)["installed"] is False
    ready = asyncio.run(runtime.readiness(tmp_path, "o@corp.test"))
    assert ready["ready"] is False and ready["code"] == "runtime_unavailable" and "not installed" in ready["reason"]


# What each request used (the usage guard), the person's own monthly budget, and the tool-less steps of an Eco run ---------
def test_a_step_without_tools_starts_claude_code_with_no_tool_and_no_mcp_server(tmp_path):
    runtime, request, seen = make(tmp_path, {"answer": "Read NERP first."})
    events: list[tuple[str, dict]] = []

    async def emit(kind, payload):
        events.append((kind, payload))

    text = asyncio.run(runtime.think(request, "You plan.", "The request and the tools.", emit, lambda: False,
                                     part="plan", effort="medium", stream=False))
    assert text == "Read NERP first."
    told = json.loads(seen.read_text())
    args = told["args"]
    assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args and "--allowedTools" not in args
    assert args[args.index("--effort") + 1] == "medium" and args[args.index("--permission-mode") + 1] == "dontAsk"
    assert told["system"] == "You plan." and told["stdin"] == "The request and the tools.\n"
    assert not [k for k in told["env"] if k.startswith("WIZARD_RUN") or k == "WIZARD_INTERNAL_URL"], "no way back into Wizard"
    kinds = [kind for kind, _ in events]
    assert "text_delta" not in kinds and "agent_session" not in kinds and "agent_stats" not in kinds
    assert "model_usage" in kinds

    events.clear()
    written = asyncio.run(runtime.think(request, "You write.", "Findings.", emit, lambda: False, part="answer"))
    assert written == "Read NERP first." and "".join(p["text"] for k, p in events if k == "text_delta") == written
    runtime.prepare(tmp_path / "w", "You plan.", bare=True)
    assert json.loads((tmp_path / "w" / "wizard-mcp.json").read_text()) == {"mcpServers": {}}
    assert (tmp_path / "w" / "wizard-system.md").read_text() == "You plan."


def test_nothing_written_for_a_step_is_a_failure(tmp_path):
    runtime, request, _ = make(tmp_path, {"answer": ""})
    with pytest.raises(AgentFailure) as failure:
        asyncio.run(runtime.think(request, "You plan.", "The request.", _quiet, lambda: False, part="plan"))
    assert failure.value.code == "empty_answer" and "for the plan" in failure.value.message


async def _quiet(kind, payload):
    return None


def used(events: list[tuple[str, dict]]) -> list[dict]:
    return [payload for kind, payload in events if kind == "model_usage"]


def test_each_request_claude_code_makes_is_counted_and_the_run_adds_its_own_cost(tmp_path):
    requests = [{"input_tokens": 2_000, "cache_read_input_tokens": 20_000, "cache_creation_input_tokens": 1_000, "output_tokens": 150},
                {"input_tokens": 3_000, "cache_read_input_tokens": 23_000, "output_tokens": 400}]
    total = {"input_tokens": 5_000, "cache_read_input_tokens": 43_000, "cache_creation_input_tokens": 1_000, "output_tokens": 550}
    runtime, request, _ = make(tmp_path, {"mode": "bare", "answer": "Egypt led.", "requests": requests,
                                          "result": {"usage": total, "total_cost_usd": 0.4321}})
    events: list[tuple[str, dict]] = []

    async def emit(kind, payload):
        events.append((kind, payload))

    asyncio.run(runtime.think(request, "You write.", "Findings.", emit, lambda: False, part="answer"))
    assert used(events) == [
        {"provider": "claude-code", "model": "claude-opus-5-5", "input": 23_000, "cached": 20_000, "output": 150},
        {"provider": "claude-code", "model": "claude-opus-5-5", "input": 26_000, "cached": 23_000, "output": 400},
        # The end of the run: nothing the stream had not shown, and what Claude Code says the run cost at list prices.
        {"provider": "claude-code", "model": "claude-opus-5-5", "input": 0, "cached": 0, "output": 0, "cost_usd": 0.4321}]


def test_a_claude_code_that_streams_no_usage_is_counted_from_its_result(tmp_path):
    runtime, request, _ = make(tmp_path, {"answer": "Egypt led.", "result": {"total_cost_usd": 0.02}})
    events: list[tuple[str, dict]] = []

    async def emit(kind, payload):
        events.append((kind, payload))

    asyncio.run(runtime.think(request, "You write.", "Findings.", emit, lambda: False, part="answer"))
    assert used(events) == [{"provider": "claude-code", "model": "claude-opus-5-5", "input": 150, "cached": 50, "output": 20,
                             "cost_usd": 0.02}]


def test_the_persons_monthly_budget_is_claude_codes_own_limit_for_the_run(tmp_path):
    runtime, request, seen = make(tmp_path, {"answer": "Egypt led."})
    assert "--max-budget-usd" not in runtime.command("claude", tmp_path)
    args = runtime.command("claude", tmp_path, budget_usd=14.756)
    assert args[args.index("--max-budget-usd") + 1] == "14.76"
    assert runtime.command("claude", tmp_path, budget_usd=0.001)[-1] == "0.01", "never a budget of nothing"
    asyncio.run(runtime.think(dataclasses.replace(request, budget_usd=3.5), "s", "t", _quiet, lambda: False, part="answer"))
    told = json.loads(seen.read_text())["args"]
    assert told[told.index("--max-budget-usd") + 1] == "3.50"


def test_a_budget_that_runs_out_stops_the_run_unless_the_answer_was_already_whole(tmp_path):
    out = {"subtype": "error_max_budget_usd", "is_error": True, "terminal_reason": "budget_exhausted", "result": None,
           "errors": ["Reached maximum budget ($3.50)"], "total_cost_usd": 3.61}
    runtime, request, _ = make(tmp_path, {"answer": "Egypt led.", "result": out})
    request = dataclasses.replace(request, budget_usd=3.5)
    events: list[tuple[str, dict]] = []

    async def emit(kind, payload):
        events.append((kind, payload))

    with pytest.raises(AgentFailure) as failure:  # stopped between two requests: there is no answer
        asyncio.run(runtime.think(request, "s", "t", emit, lambda: False, part="answer"))
    assert failure.value.code == "usage_guard" and "$3.50" in failure.value.message
    assert used(events)[-1]["cost_usd"] == 3.61, "what it cost is counted all the same"

    runtime, _, _ = make(tmp_path, {"answer": "Egypt led.", "result": {**out, "stop_reason": "end_turn"}})
    events.clear()
    text = asyncio.run(runtime.think(request, "s", "t", emit, lambda: False, part="answer"))
    assert text == "Egypt led.", "the budget ran out on the request that wrote the answer: the answer is kept"
    assert ("warning", {"message": "This answer used up what was left of the monthly Claude budget you set (about $3.50)."}) in events


def test_extra_usage_is_said_once(tmp_path):
    runtime, _, _ = make(tmp_path, {})
    over = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "isUsingOverage": True}}
    emitted = asyncio.run(_events(runtime, over, over))
    assert emitted == [("warning", {"message": "Your Claude plan's included usage is used up: Claude Code says this answer "
                                               "is running on extra usage, which is billed."})]
