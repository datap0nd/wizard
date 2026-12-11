"""Sign in with Claude and the Claude runtime, against a scripted fake of Anthropic's API (no network).

The runtime calls Anthropic through its own SDK; the fake answers at the SDK's HTTP transport (httpx2), so what is
checked here is what would go over the wire: the person's own credential, the request, and the conversation sent back."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest

from wizard_agent import claude, claude_oauth
from wizard_agent.claude import ClaudeRuntime
from wizard_agent.runtime import AgentFailure, AgentRequest
from wizard_agent.secret_box import SecretBox

KEY = "sk-ant-api03-test-key-0000000000000000"


def stream(blocks: list[dict], stop_reason: str = "end_turn", model: str = "claude-opus-5-5", stop_details: dict | None = None
           ) -> httpx2.Response:
    """A Messages response as Anthropic streams it: each block opened, filled and closed."""
    events: list[dict] = [{"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None,
        "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 1, "cache_read_input_tokens": 50}}}]
    for index, block in enumerate(blocks):
        if block["type"] == "text":
            start, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": block["text"]}
        elif block["type"] == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
            delta = {"type": "signature_delta", "signature": block["signature"]}
        else:
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": block.get("json", json.dumps(block["input"]))}
        events += [{"type": "content_block_start", "index": index, "content_block": start},
                   {"type": "content_block_delta", "index": index, "delta": delta},
                   {"type": "content_block_stop", "index": index}]
    events += [{"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None,
                                                   **({"stop_details": stop_details} if stop_details else {})},
                "usage": {"output_tokens": 20}}, {"type": "message_stop"}]
    text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx2.Response(200, text=text, headers={"content-type": "text/event-stream"})


def refused(status: int, kind: str, message: str) -> httpx2.Response:
    return httpx2.Response(status, json={"type": "error", "error": {"type": kind, "message": message}},
                           headers={"retry-after-ms": "1"})  # the SDK's own retries do not slow the tests


class FakeAnthropic:
    def __init__(self, turns: list[httpx2.Response]):
        self.turns = turns
        self.requests: list[dict] = []
        self.headers: list[httpx2.Headers] = []
        self.model_checks = 0

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.headers.append(request.headers)
        if request.method == "GET" and "/v1/models/" in str(request.url):
            self.model_checks += 1
            if request.headers.get("authorization") != f"Bearer {KEY}":
                return refused(401, "authentication_error", "invalid x-api-key")
            return httpx2.Response(200, json={"id": "claude-opus-5-5", "type": "model", "display_name": "Claude Opus 5.5",
                                              "created_at": "2026-09-01T00:00:00Z"})
        assert str(request.url).startswith("https://api.anthropic.com/v1/messages"), str(request.url)
        self.requests.append(json.loads(request.content))
        return self.turns[len(self.requests) - 1]


class FakeConsole:
    """Anthropic's OAuth token endpoint."""

    def __init__(self, accept: bool = True):
        self.accept = accept
        self.requests: list[tuple[httpx.Headers, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == claude_oauth.TOKEN_ENDPOINT
        form = (json.loads(request.content) if request.headers["content-type"].startswith("application/json")
                else {k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        self.requests.append((request.headers, form))
        if not self.accept:
            return httpx.Response(400, json={"error": "invalid_grant"})
        body = {"access_token": f"sk-ant-oat01-access-{len(self.requests)}", "expires_in": 3600, "token_type": "Bearer",
                "refresh_token": f"sk-ant-ort01-refresh-{len(self.requests) + 1}"}
        if form["grant_type"] == "authorization_code":
            body.update(account={"uuid": "a1", "email_address": "ceo@wizard.test"},
                        organization={"uuid": "o1", "name": "Wizard Test Org"}, workspace={"id": "wrkspc_1", "name": "Default"})
        return httpx.Response(200, json=body)


class Bridge:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.steers: list[str] = []
        self.on_call = None
        self.due: str | None = None
        self.steps: list[float] = []

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        if self.on_call:
            self.on_call(name)
        return True, json.dumps({"evidence_id": "E1", "rows": [["EG", 1500000]]})

    def steers_waiting(self):
        return bool(self.steers)

    async def take_steers(self):
        taken, self.steers = self.steers, []
        return taken

    def answer_now(self):
        return self.due

    def step_took(self, seconds):
        self.steps.append(seconds)

    def describe(self):
        return [{"name": "nerp_run_report", "description": "d", "inputSchema": {
            "type": "object", "properties": {"report_id": {"type": "string"}}, "required": ["report_id"],
            "additionalProperties": False}}]

    def evidence_index(self):
        return []


def make(tmp_path: Path, fake: FakeAnthropic, *, signed_in: claude_oauth.Tokens | None = None, console: FakeConsole | None = None
         ) -> tuple[ClaudeRuntime, AgentRequest, SecretBox]:
    box = SecretBox(force_plain=True)
    home = tmp_path / "users" / "a"
    if signed_in:
        box.write(ClaudeRuntime.token_path(home), signed_in.dumps())
    else:
        box.write(ClaudeRuntime.key_path(home), KEY)
    runtime = ClaudeRuntime("claude-opus-5-5", box, transport=httpx2.MockTransport(fake),
                            oauth_transport=httpx.MockTransport(console) if console else None)
    request = AgentRequest(run_id="run_1", user_id="u-ceo", user_email="ceo@wizard.test", user_home=home,
                           prompt="Which market?", question="Which market?", kind="ask")
    return runtime, request, box


def run(runtime: ClaudeRuntime, request: AgentRequest, bridge: Bridge) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []

    async def emit(kind, payload):
        events.append((kind, payload))

    asyncio.run(runtime.run(request, emit, bridge, lambda: False))
    return events


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    waits: list[float] = []

    async def instant(seconds):
        waits.append(seconds)

    monkeypatch.setattr(claude, "sleep", instant)
    return waits


CALL = {"type": "tool_use", "id": "toolu_1", "name": "nerp_run_report", "input": {"report_id": "nerp-mkt-spend-quarterly"}}
THOUGHT = {"type": "thinking", "signature": "sig-abc"}


def test_sign_in_address_is_the_console_flow_of_anthropics_cli():
    url, state, verifier = claude_oauth.start_link()
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert url.startswith("https://platform.claude.com/oauth/authorize?")
    assert query["client_id"] == claude_oauth.ANT_CLI_CLIENT_ID and query["redirect_uri"] == claude_oauth.CODE_PAGE
    assert query["code_challenge_method"] == "S256" and query["state"] == state and verifier not in url
    assert "user:inference" in query["scope"]
    assert claude_oauth.pasted_code(" the-code#the-state ") == ("the-code", "the-state")
    assert claude_oauth.pasted_code("the-code") == ("the-code", None)


def test_code_exchange_is_form_encoded_with_the_state_and_keeps_who_signed_in():
    console = FakeConsole()

    async def exchange():
        async with httpx.AsyncClient(transport=httpx.MockTransport(console)) as http:
            return await claude_oauth.exchange_code(http, "the-code", "the-state", "the-verifier")

    tokens = asyncio.run(exchange())
    headers, form = console.requests[0]
    assert headers["content-type"].startswith("application/x-www-form-urlencoded") and "anthropic-beta" not in headers
    assert form == {"grant_type": "authorization_code", "code": "the-code", "code_verifier": "the-verifier",
                    "client_id": claude_oauth.ANT_CLI_CLIENT_ID, "redirect_uri": claude_oauth.CODE_PAGE, "state": "the-state"}
    assert (tokens.email, tokens.organization, tokens.workspace, tokens.workspace_id) == (
        "ceo@wizard.test", "Wizard Test Org", "Default", "wrkspc_1")
    assert claude_oauth.Tokens.loads(tokens.dumps()) == tokens


def test_agent_loop_runs_tool_calls_and_sends_thinking_back_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-someone-elses-key")  # never the service's own environment
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.invalid")
    fake = FakeAnthropic([stream([THOUGHT, {"type": "text", "text": "Checking NERP."}, CALL], "tool_use"),
                          stream([{"type": "text", "text": "EG spent $1.5M [E1]."}])])
    runtime, request, _ = make(tmp_path, fake)
    bridge = Bridge()
    events = run(runtime, request, bridge)
    assert bridge.calls == [("nerp_run_report", {"report_id": "nerp-mkt-spend-quarterly"})]
    first, second = fake.requests
    assert first["model"] == "claude-opus-5-5" and first["stream"] is True and first["max_tokens"] == 64000
    assert first["thinking"] == {"type": "adaptive"} and first["output_config"] == {"effort": "high"}
    assert first["fallbacks"] == "default" and first["tool_choice"] == {"type": "auto"}
    assert first["cache_control"] == {"type": "ephemeral"} and "temperature" not in first
    assert first["tools"] == [{"name": "nerp_run_report", "description": "d", "eager_input_streaming": True,
                               "input_schema": bridge.describe()[0]["inputSchema"]}]
    assert first["messages"] == [{"role": "user", "content": [{"type": "text", "text": "Which market?"}]}]
    assistant, results = second["messages"][1], second["messages"][2]
    assert assistant["role"] == "assistant" and assistant["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig-abc"}
    assert assistant["content"][2]["id"] == "toolu_1" and assistant["content"][2]["input"] == CALL["input"]
    assert results["role"] == "user" and results["content"][0]["tool_use_id"] == "toolu_1"
    assert json.loads(results["content"][0]["content"])["evidence_id"] == "E1"
    headers = fake.headers[0]
    assert headers["authorization"] == f"Bearer {KEY}", "the person's own key, not the environment's"
    assert "server-side-fallback-2026-07-01" in headers["anthropic-beta"]
    assert ("agent_session", {"session_id": "run_1", "model": "claude-opus-5-5"}) in events
    assert [p["text"] for k, p in events if k == "text_delta"] == ["Checking NERP.", "EG spent $1.5M [E1]."]
    assert events[-1] == ("agent_stats", {"stats": {"tool_calls": 1, "input_tokens": 300, "output_tokens": 40}})


def test_a_console_sign_in_answers_with_its_own_token_and_workspace_and_is_refreshed(tmp_path):
    console = FakeConsole()
    fake = FakeAnthropic([stream([{"type": "text", "text": "Done."}])])
    tokens = claude_oauth.Tokens("sk-ant-oat01-old", "sk-ant-ort01-refresh-1", time.time() + 10, "ceo@wizard.test",
                                 "Wizard Test Org", "Default", "wrkspc_1")
    runtime, request, box = make(tmp_path, fake, signed_in=tokens, console=console)
    run(runtime, request, Bridge())
    headers, form = console.requests[0]
    assert headers["anthropic-beta"] == "oauth-2025-04-20" and headers["content-type"].startswith("application/json")
    assert form == {"grant_type": "refresh_token", "refresh_token": "sk-ant-ort01-refresh-1",
                    "client_id": claude_oauth.ANT_CLI_CLIENT_ID}
    sent = fake.headers[0]
    assert sent["authorization"] == "Bearer sk-ant-oat01-access-1"
    assert "oauth-2025-04-20" in sent["anthropic-beta"] and sent["anthropic-workspace-id"] == "wrkspc_1"
    stored = claude_oauth.Tokens.loads(box.read(ClaudeRuntime.token_path(request.user_home)))
    assert stored and stored.refresh_token == "sk-ant-ort01-refresh-2" and stored.workspace_id == "wrkspc_1"


def test_a_sign_in_that_has_run_out_asks_for_a_new_one(tmp_path):
    fake = FakeAnthropic([])
    tokens = claude_oauth.Tokens("sk-ant-oat01-old", "sk-ant-ort01-gone", time.time() - 10)
    runtime, request, _ = make(tmp_path, fake, signed_in=tokens, console=FakeConsole(accept=False))
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "claude_signin_required" and not fake.requests


def test_without_a_sign_in_or_key_nothing_is_asked(tmp_path):
    fake = FakeAnthropic([])
    runtime = ClaudeRuntime("claude-opus-5-5", SecretBox(force_plain=True), transport=httpx2.MockTransport(fake))
    home = tmp_path / "users" / "nobody"
    ready = asyncio.run(runtime.readiness(home, "x@wizard.test"))
    assert ready["ready"] is False and ready["code"] == "claude_signin_required"
    request = AgentRequest(run_id="run_1", user_id="u", user_email="x@wizard.test", user_home=home, prompt="?",
                           question="?", kind="ask")
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "claude_signin_required" and not fake.requests


def test_a_request_anthropic_declines_ends_the_run_and_runs_none_of_its_tools(tmp_path):
    fake = FakeAnthropic([stream([CALL], "refusal", stop_details={"type": "refusal", "category": "cyber"})])
    runtime, request, _ = make(tmp_path, fake)
    bridge = Bridge()
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, bridge)
    assert failure.value.code == "model_refused" and "cyber" in failure.value.message and not bridge.calls


def test_the_model_that_answered_is_recorded_when_anthropic_fell_back(tmp_path):
    fake = FakeAnthropic([stream([{"type": "text", "text": "Done."}], model="claude-opus-5")])
    runtime, request, _ = make(tmp_path, fake)
    events = run(runtime, request, Bridge())
    assert [p["model"] for k, p in events if k == "agent_session"] == ["claude-opus-5-5", "claude-opus-5"]


def test_when_the_answer_is_due_tools_are_off_and_why_is_a_system_message(tmp_path):
    second_call = {**CALL, "id": "toolu_2"}
    fake = FakeAnthropic([stream([CALL], "tool_use"), stream([second_call], "tool_use"),
                          stream([{"type": "text", "text": "Weekly only [E1]."}])])
    runtime, request, _ = make(tmp_path, fake)
    bridge = Bridge()
    bridge.on_call = lambda name: setattr(bridge, "due", "About 2 minute(s) remain. Write your answer now.")
    events = run(runtime, request, bridge)
    assert len(bridge.calls) == 1, "the call written after tools went off was not run"
    first, second, third = fake.requests
    assert first["tool_choice"] == {"type": "auto"} and second["tool_choice"] == {"type": "none"}
    assert second["messages"][-1] == {"role": "system", "content": "About 2 minute(s) remain. Write your answer now."}
    assert second["system"] == first["system"], "the system prompt itself never changes within a run"
    assert second["messages"][:3] == third["messages"][:3], "history is only appended to"
    last = third["messages"][-1]["content"][0]
    assert last["is_error"] is True and "write your answer now" in last["content"]
    assert ("status", {"message": "Writing the answer with what Wizard has found"}) in events


def test_a_note_sent_while_a_step_runs_is_read_before_the_remaining_calls(tmp_path):
    fake = FakeAnthropic([stream([CALL, {**CALL, "id": "toolu_2"}], "tool_use"),
                          stream([{"type": "text", "text": "Only Egypt then."}])])
    runtime, request, _ = make(tmp_path, fake)
    bridge = Bridge()
    bridge.on_call = lambda name: bridge.steers.append("Only Egypt, please.")
    run(runtime, request, bridge)
    assert len(bridge.calls) == 1
    content = fake.requests[1]["messages"][-1]["content"]
    assert [c["type"] for c in content] == ["tool_result", "tool_result", "text"]
    assert content[1]["is_error"] is True and "Not run" in content[1]["content"] and content[2]["text"] == "Only Egypt, please."


def test_a_reply_cut_off_at_the_output_limit_never_runs_its_half_written_call(tmp_path):
    cut = {"type": "tool_use", "id": "toolu_1", "name": "nerp_run_report", "input": {}, "json": "{\"report_id\": \"ner"}
    fake = FakeAnthropic([stream([cut], "max_tokens"), stream([{"type": "text", "text": "Done."}])])
    runtime, request, _ = make(tmp_path, fake)
    bridge = Bridge()
    run(runtime, request, bridge)
    assert not bridge.calls
    assert "output limit" in fake.requests[1]["messages"][-1]["content"][0]["content"]


def test_a_refused_key_and_an_empty_balance_are_said_as_what_they_are(tmp_path):
    fake = FakeAnthropic([refused(401, "authentication_error", "invalid x-api-key")])
    runtime, request, _ = make(tmp_path, fake)
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "claude_signin_required" and KEY not in json.dumps(failure.value.details)

    fake = FakeAnthropic([refused(400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API.")])
    runtime, request, _ = make(tmp_path / "b", fake)
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "model_quota" and "no API credits" in failure.value.message
    assert "credit balance" in failure.value.details["Anthropic's reply"]


def test_a_busy_api_is_waited_for_quietly_and_then_answers(tmp_path, no_waiting):
    busy = refused(529, "overloaded_error", "Overloaded")
    fake = FakeAnthropic([busy, busy, busy, stream([{"type": "text", "text": "Done."}])])  # the SDK tries three times itself
    runtime, request, _ = make(tmp_path, fake)
    events = run(runtime, request, Bridge())
    waits = [p for k, p in events if k == "model_wait"]
    assert len(waits) == 1 and waits[0]["reason"] == "busy" and len(no_waiting) == 1
    assert [p["text"] for k, p in events if k == "text_delta"] == ["Done."]


def test_a_key_is_checked_with_one_free_request(tmp_path):
    fake = FakeAnthropic([])
    runtime, request, box = make(tmp_path, fake)
    asyncio.run(runtime.check(request.user_home))
    assert fake.model_checks == 1 and not fake.requests
    box.write(ClaudeRuntime.key_path(request.user_home), "sk-ant-api03-mistyped-0000000000000000")
    with pytest.raises(AgentFailure) as failure:
        asyncio.run(runtime.check(request.user_home))
    assert failure.value.code == "claude_signin_required"


def test_a_new_chat_is_named_in_one_small_request(tmp_path):
    reply = httpx2.Response(200, json={"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                                       "content": [{"type": "text", "text": "Egypt marketing return, Q3"}],
                                       "stop_reason": "end_turn", "stop_sequence": None,
                                       "usage": {"input_tokens": 30, "output_tokens": 8}})
    fake = FakeAnthropic([reply])
    runtime, request, _ = make(tmp_path, fake)
    title = asyncio.run(runtime.title(request.user_home, "u-ceo", "run_1", "Which market gave the best return?"))
    assert title == "Egypt marketing return, Q3"
    assert fake.requests[0]["output_config"] == {"effort": "low"} and "tools" not in fake.requests[0]
