"""Sign in with ChatGPT and the ChatGPT runtime, against a scripted fake of OpenAI's endpoints (no network)."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from wizard_agent import chatgpt, openai_oauth
from wizard_agent.chatgpt import ChatGPTRuntime
from wizard_agent.runtime import AgentFailure, AgentRequest, redact
from wizard_agent.secret_box import SecretBox


def jwt(claims: dict) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'none'})}.{part(claims)}.signature-part"


ACCESS = jwt({openai_oauth.AUTH_CLAIM: {"chatgpt_account_id": "acct-1", "chatgpt_plan_type": "plus"}})
ID_TOKEN = jwt({"email": "ceo@wizard.test"})


def sse(*events: dict) -> httpx.Response:
    text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})


def said(text: str) -> list[dict]:
    return [{"type": "response.output_text.delta", "delta": text},
            {"type": "response.output_item.done", "item": {"type": "message", "id": "msg_1", "role": "assistant",
                                                           "content": [{"type": "output_text", "text": text}]}}]


def called(name: str, arguments: dict, call_id: str = "call_1") -> list[dict]:
    return [{"type": "response.output_item.done", "item": {"type": "reasoning", "id": "rs_1", "summary": [],
                                                           "encrypted_content": "enc-1"}},
            {"type": "response.output_item.done", "item": {"type": "function_call", "id": "fc_1", "call_id": call_id,
                                                           "name": name, "arguments": json.dumps(arguments)}}]


def done(input_tokens: int = 100, output_tokens: int = 20) -> dict:
    return {"type": "response.completed", "response": {"usage": {"input_tokens": input_tokens, "output_tokens": output_tokens}}}


class FakeOpenAI:
    """OpenAI's token endpoint and the Codex backend. `turns`: per model request, the SSE events or a ready response."""

    def __init__(self, turns: list):
        self.turns = turns
        self.requests: list[dict] = []
        self.headers: list[httpx.Headers] = []
        self.refreshes: list[str] = []
        self.token_forms: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == openai_oauth.TOKEN_ENDPOINT:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_forms.append(form)
            if form["grant_type"] == "refresh_token":
                self.refreshes.append(form["refresh_token"])
                if form["refresh_token"].startswith("revoked"):
                    return httpx.Response(401, json={"error": "invalid_grant"})
                return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3600,
                                                 "refresh_token": f"refresh-{len(self.refreshes) + 1}"})
            return httpx.Response(200, json={"access_token": ACCESS, "refresh_token": "refresh-1", "id_token": ID_TOKEN,
                                             "expires_in": 3600})
        assert url == f"{chatgpt.API_BASE}/responses", url
        self.headers.append(request.headers)
        self.requests.append(json.loads(request.content))
        turn = self.turns[len(self.requests) - 1]
        return turn if isinstance(turn, httpx.Response) else sse(*turn)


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


def make(tmp_path: Path, fake: FakeOpenAI, expires_in: float = 3600, refresh_token: str = "refresh-1"
         ) -> tuple[ChatGPTRuntime, AgentRequest, SecretBox]:
    box = SecretBox(force_plain=True)
    home = tmp_path / "users" / "a"
    tokens = openai_oauth.Tokens(ACCESS, refresh_token, time.time() + expires_in, "acct-1", "ceo@wizard.test", "plus")
    box.write(ChatGPTRuntime.token_path(home), tokens.dumps())
    runtime = ChatGPTRuntime("gpt-5.5", box, transport=httpx.MockTransport(fake), version="test")
    request = AgentRequest(run_id="run_1", user_id="u-ceo", user_email="ceo@wizard.test", user_home=home,
                           prompt="Which market?", question="Which market?", kind="ask")
    return runtime, request, box


def run(runtime: ChatGPTRuntime, request: AgentRequest, bridge: Bridge) -> list[tuple[str, dict]]:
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

    monkeypatch.setattr(chatgpt, "sleep", instant)
    return waits


def test_sign_in_address_is_codex_clis_flow_with_pkce_and_wizards_own_name():
    url, state, verifier = openai_oauth.start_link()
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert url.startswith("https://auth.openai.com/oauth/authorize?")
    assert query["client_id"] == openai_oauth.CODEX_CLI_CLIENT_ID and query["redirect_uri"] == "http://localhost:1455/auth/callback"
    assert query["code_challenge_method"] == "S256" and query["state"] == state and len(state) == 64
    assert verifier not in url and query["originator"] == "wizard" and "offline_access" in query["scope"]


def test_what_the_person_pastes_is_read_as_code_and_state():
    assert openai_oauth.pasted_code("http://localhost:1455/auth/callback?code=abc&state=s1") == ("abc", "s1")
    assert openai_oauth.pasted_code("?code=abc&state=s1") == ("abc", "s1")
    assert openai_oauth.pasted_code(" abc#s1 ") == ("abc", "s1")
    assert openai_oauth.pasted_code("abc") == ("abc", None)


def test_code_exchange_keeps_the_account_the_plan_and_the_email():
    fake = FakeOpenAI([])

    async def exchange():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
            return await openai_oauth.exchange_code(http, "the-code", "the-verifier")

    tokens = asyncio.run(exchange())
    assert (tokens.account_id, tokens.plan, tokens.email, tokens.refresh_token) == ("acct-1", "plus", "ceo@wizard.test", "refresh-1")
    form = fake.token_forms[0]
    assert form["grant_type"] == "authorization_code" and form["code_verifier"] == "the-verifier"
    assert form["redirect_uri"] == openai_oauth.REDIRECT_URI and "client_secret" not in form
    assert openai_oauth.Tokens.loads(tokens.dumps()) == tokens and openai_oauth.Tokens.loads("not json") is None


def test_agent_loop_runs_tool_calls_and_hands_reasoning_back_without_server_ids(tmp_path):
    fake = FakeOpenAI([[*called("nerp_run_report", {"report_id": "nerp-mkt-spend-quarterly"}), done()],
                       [*said("EG spent $1.5M [E1]."), done(300, 40)]])
    runtime, request, _ = make(tmp_path, fake)
    bridge = Bridge()
    events = run(runtime, request, bridge)
    assert bridge.calls == [("nerp_run_report", {"report_id": "nerp-mkt-spend-quarterly"})]
    first, second = fake.requests
    assert first["model"] == "gpt-5.5" and first["store"] is False and first["stream"] is True
    assert first["tool_choice"] == "auto" and first["tools"][0]["name"] == "nerp_run_report"
    assert first["reasoning"]["effort"] == "high" and first["include"] == ["reasoning.encrypted_content"]
    assert first["input"] == [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Which market?"}]}]
    assert second["input"][1] == {"type": "reasoning", "summary": [], "encrypted_content": "enc-1"}
    assert second["input"][2] == {"type": "function_call", "call_id": "call_1", "name": "nerp_run_report",
                                  "arguments": json.dumps({"report_id": "nerp-mkt-spend-quarterly"})}
    assert second["input"][3]["type"] == "function_call_output" and second["input"][3]["call_id"] == "call_1"
    assert json.loads(second["input"][3]["output"])["evidence_id"] == "E1"
    headers = fake.headers[0]
    assert headers["authorization"] == f"Bearer {ACCESS}" and headers["chatgpt-account-id"] == "acct-1"
    assert headers["originator"] == "wizard" and headers["user-agent"] == "wizard/test"
    assert ("agent_session", {"session_id": "run_1", "model": "gpt-5.5"}) in events
    assert [p["text"] for k, p in events if k == "text_delta"] == ["EG spent $1.5M [E1]."]
    assert events[-1] == ("agent_stats", {"stats": {"tool_calls": 1, "input_tokens": 400, "output_tokens": 60}})
    assert len(bridge.steps) == 2


def test_an_expired_access_token_is_refreshed_and_the_new_refresh_token_is_stored(tmp_path):
    fake = FakeOpenAI([[*said("Done."), done()], [*said("Again."), done()]])
    runtime, request, box = make(tmp_path, fake, expires_in=10)
    run(runtime, request, Bridge())
    stored = openai_oauth.Tokens.loads(box.read(ChatGPTRuntime.token_path(request.user_home)))
    assert fake.refreshes == ["refresh-1"] and stored and stored.refresh_token == "refresh-2"
    assert stored.account_id == "acct-1" and stored.email == "ceo@wizard.test", "what the refresh did not repeat is kept"
    run(runtime, request, Bridge())
    assert fake.refreshes == ["refresh-1"], "a fresh token is not refreshed again"


def test_a_refused_token_is_refreshed_once_then_the_person_signs_in_again(tmp_path):
    refused = httpx.Response(401, json={"error": {"message": "token expired"}})
    fake = FakeOpenAI([refused, [*said("Done."), done()]])
    runtime, request, _ = make(tmp_path, fake)
    run(runtime, request, Bridge())
    assert fake.refreshes == ["refresh-1"] and len(fake.requests) == 2

    fake = FakeOpenAI([refused, refused])
    runtime, request, _ = make(tmp_path / "b", fake)
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "chatgpt_signin_required" and "Sign in with ChatGPT again" in failure.value.message


def test_a_sign_in_openai_no_longer_refreshes_asks_for_a_new_one(tmp_path):
    fake = FakeOpenAI([])
    runtime, request, _ = make(tmp_path, fake, expires_in=10, refresh_token="revoked-1")
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "chatgpt_signin_required" and not fake.requests


def test_without_a_sign_in_nothing_is_asked_and_the_person_is_told(tmp_path):
    fake = FakeOpenAI([])
    runtime = ChatGPTRuntime("gpt-5.5", SecretBox(force_plain=True), transport=httpx.MockTransport(fake))
    home = tmp_path / "users" / "nobody"
    ready = asyncio.run(runtime.readiness(home, "x@wizard.test"))
    assert ready == {"ready": False, "reason": "Sign in with ChatGPT to ask questions.", "code": "chatgpt_signin_required"}
    request = AgentRequest(run_id="run_1", user_id="u", user_email="x@wizard.test", user_home=home, prompt="?",
                           question="?", kind="ask")
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "chatgpt_signin_required" and not fake.requests and not fake.token_forms


def test_a_plan_limit_is_said_at_once_and_not_waited_for(tmp_path, no_waiting):
    limit = httpx.Response(429, json={"error": {"type": "usage_limit_reached", "message": "The usage limit has been reached",
                                                "plan_type": "plus", "resets_in_seconds": 7200}})
    fake = FakeOpenAI([limit])
    runtime, request, _ = make(tmp_path, fake)
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "model_quota" and "back in about 2 h" in failure.value.message
    assert "usage limit" in failure.value.details["OpenAI's reply"] and not no_waiting


def test_a_busy_server_is_waited_for_quietly_and_then_answers(tmp_path, no_waiting):
    busy = httpx.Response(503, json={"error": {"message": "overloaded"}})
    fake = FakeOpenAI([busy, busy, [*said("Done."), done()]])
    runtime, request, _ = make(tmp_path, fake)
    events = run(runtime, request, Bridge())
    waits = [p for k, p in events if k == "model_wait"]
    assert len(waits) == 2 and waits[0]["reason"] == "busy" and waits[0]["models"] == ["gpt-5.5"] and len(no_waiting) == 2
    assert not [k for k, _ in events if k in ("status", "warning")], "the person is not told about a wait Wizard handles"


def test_a_server_that_stays_busy_ends_the_run_with_openais_words(tmp_path):
    fake = FakeOpenAI([httpx.Response(429, json={"error": {"message": "slow down"}})] * chatgpt.MAX_RETRIES)
    runtime, request, _ = make(tmp_path, fake)
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "model_capacity" and "slow down" in failure.value.details["OpenAI's reply"]


def test_a_failure_inside_the_stream_is_openais_own_error(tmp_path):
    fake = FakeOpenAI([[{"type": "response.failed", "response": {"error": {"code": "invalid_prompt", "message": "No."}}}]])
    runtime, request, _ = make(tmp_path, fake)
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "model_error" and "No." in failure.value.message


def test_when_the_answer_is_due_tools_are_off_and_a_call_written_anyway_is_not_run(tmp_path):
    fake = FakeOpenAI([[*called("nerp_run_report", {"report_id": "a"}), done()],
                       [*called("nerp_run_report", {"report_id": "b"}, "call_2"), done()],
                       [*said("Weekly only [E1]."), done()]])
    runtime, request, _ = make(tmp_path, fake)
    bridge = Bridge()
    bridge.on_call = lambda name: setattr(bridge, "due", "About 2 minute(s) remain. Write your answer now.")
    events = run(runtime, request, bridge)
    assert bridge.calls == [("nerp_run_report", {"report_id": "a"})], "the second call was not run"
    first, second, third = fake.requests
    assert first["tool_choice"] == "auto" and second["tool_choice"] == "none"
    assert "About 2 minute(s) remain" in second["instructions"] and "About 2 minute(s)" not in first["instructions"]
    assert json.loads(third["input"][-1]["output"])["error"]["code"] == "answer_now"
    assert ("status", {"message": "Writing the answer with what Wizard has found"}) in events


def test_a_note_sent_while_a_step_runs_is_read_before_the_remaining_calls(tmp_path):
    fake = FakeOpenAI([[*called("nerp_run_report", {"report_id": "a"}), *called("nerp_run_report", {"report_id": "b"}, "call_2"),
                        done()], [*said("Only Egypt then."), done()]])
    runtime, request, _ = make(tmp_path, fake)
    bridge = Bridge()
    bridge.on_call = lambda name: bridge.steers.append("Only Egypt, please.")
    run(runtime, request, bridge)
    assert len(bridge.calls) == 1
    items = fake.requests[1]["input"]
    outputs = [i for i in items if i["type"] == "function_call_output"]
    assert json.loads(outputs[1]["output"])["error"]["code"] == "not_run"
    assert items[-1] == {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Only Egypt, please."}]}


def test_arguments_that_are_not_json_are_refused_without_running_the_tool(tmp_path):
    bad = {"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "call_1",
                                                         "name": "nerp_run_report", "arguments": "{\"report_id\": "}}
    fake = FakeOpenAI([[bad, done()], [*said("Done."), done()]])
    runtime, request, _ = make(tmp_path, fake)
    bridge = Bridge()
    run(runtime, request, bridge)
    assert not bridge.calls
    assert json.loads(fake.requests[1]["input"][-1]["output"])["error"]["code"] == "invalid_arguments"


def test_two_empty_turns_in_a_row_end_the_run(tmp_path):
    fake = FakeOpenAI([[done()], [{"type": "response.incomplete", "response": {"incomplete_details": {"reason": "max_output_tokens"}}}]])
    runtime, request, _ = make(tmp_path, fake)
    with pytest.raises(AgentFailure) as failure:
        run(runtime, request, Bridge())
    assert failure.value.code == "empty_answer" and "max_output_tokens" in failure.value.details["How the turn ended"]


def test_a_new_chat_is_named_in_one_small_request(tmp_path):
    fake = FakeOpenAI([[*said("Egypt marketing return, Q3"), done()]])
    runtime, request, _ = make(tmp_path, fake)
    title = asyncio.run(runtime.title(request.user_home, "u-ceo", "run_1", "Which market gave the best return?"))
    assert title == "Egypt marketing return, Q3"
    body = fake.requests[0]
    assert body["reasoning"]["effort"] == "low" and "tools" not in body and "Which market gave the best return?" in json.dumps(body)


def test_tokens_never_appear_in_what_wizard_shows():
    assert ACCESS not in redact(f"Bearer {ACCESS} failed") and "sk-ant-api03-abcdefghijklmnopqrstuvwxyz" not in redact(
        "key sk-ant-api03-abcdefghijklmnopqrstuvwxyz refused")


def test_the_browser_comes_back_to_the_listener_which_then_closes():
    async def scenario():
        got: list[tuple[str, str]] = []

        async def on_code(code: str, state: str) -> tuple[bool, str]:
            got.append((code, state))
            return True, ""

        callback = openai_oauth.Callback(on_code, port=0)
        assert await callback.start() and callback.listening
        async with httpx.AsyncClient(trust_env=False) as http:
            stray = await http.get(f"http://127.0.0.1:{callback.port}/elsewhere")
            failed = await http.get(f"http://127.0.0.1:{callback.port}/auth/callback?error=access_denied")
            page = await http.get(f"http://127.0.0.1:{callback.port}/auth/callback?code=the-code&state=the-state")
        await asyncio.sleep(0.05)
        return got, stray, failed, page, callback.listening

    got, stray, failed, page, listening = asyncio.run(scenario())
    assert stray.status_code == 404 and failed.status_code == 400 and "access_denied" in failed.text
    assert got == [("the-code", "the-state")] and page.status_code == 200 and "signed in to ChatGPT" in page.text
    assert not listening, "nothing listens once the sign-in is done"


def test_a_taken_port_means_the_address_is_pasted_instead():
    async def scenario():
        async def on_code(code: str, state: str) -> tuple[bool, str]:
            return True, ""

        first = openai_oauth.Callback(on_code, port=0)
        await first.start()
        second = openai_oauth.Callback(on_code, port=first.port)
        started = await second.start()
        await first.stop()
        return started

    assert asyncio.run(scenario()) is False


# What each step used (the usage guard), and the two tool-less requests of an Eco run -------------------------------------
def spent(input_tokens: int, cached: int, output_tokens: int) -> dict:
    return {"type": "response.completed", "response": {"usage": {
        "input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": cached}, "output_tokens": output_tokens}}}


def test_every_step_reports_what_it_used(tmp_path):
    """The owner (14 Dec 2026): "How can we prevent blowing up usage?" Wizard can only limit what it can count."""
    fake = FakeOpenAI([[*called("nerp_run_report", {"report_id": "r"}), spent(21_000, 0, 150)],
                       [*said("Egypt led."), spent(24_000, 20_480, 300)]])
    runtime, request, _ = make(tmp_path, fake)
    events = run(runtime, request, Bridge())
    used = [payload for kind, payload in events if kind == "model_usage"]
    assert used == [{"provider": "chatgpt", "model": "gpt-5.5", "input": 21_000, "cached": 0, "output": 150},
                    {"provider": "chatgpt", "model": "gpt-5.5", "input": 24_000, "cached": 20_480, "output": 300}]


def test_the_plans_own_windows_are_read_from_the_response_headers(tmp_path):
    headers = {"content-type": "text/event-stream", "x-codex-primary-used-percent": "41.5",
               "x-codex-primary-window-minutes": "300", "x-codex-primary-reset-at": "1797300000",
               "x-codex-secondary-used-percent": "12", "x-codex-secondary-window-minutes": "10080"}
    text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in [*said("Egypt led."), done()])
    fake = FakeOpenAI([httpx.Response(200, text=text, headers=headers)])
    runtime, request, _ = make(tmp_path, fake)
    used = [payload for kind, payload in run(runtime, request, Bridge()) if kind == "model_usage"]
    assert used[0]["limits"] == {"primary": {"used_percent": 41.5, "window_minutes": 300, "reset_at": 1797300000},
                                 "secondary": {"used_percent": 12.0, "window_minutes": 10080}}
    assert chatgpt.plan_limits({}) == {} and chatgpt.plan_limits({"x-codex-primary-used-percent": "soon"}) == {}
    assert chatgpt.plan_limits({"x-codex-primary-used-percent": "-3", "x-codex-primary-reset-at": "later"}) == {
        "primary": {"used_percent": 0.0}}


def think(runtime: ChatGPTRuntime, request: AgentRequest, **how) -> tuple[str, list[tuple[str, dict]]]:
    events: list[tuple[str, dict]] = []

    async def emit(kind, payload):
        events.append((kind, payload))

    text = asyncio.run(runtime.think(request, "You plan.", "The request and the tools.", emit, lambda: False, **how))
    return text, events


def test_a_plan_is_one_request_without_tools_under_the_persons_sign_in(tmp_path):
    fake = FakeOpenAI([[*said("Read NERP first."), spent(4_000, 0, 120)]])
    runtime, request, _ = make(tmp_path, fake)
    text, events = think(runtime, request, part="plan", effort="medium", stream=False)
    assert text == "Read NERP first."
    body = fake.requests[0]
    assert body["instructions"] == "You plan." and not body.get("tools") and body["reasoning"]["effort"] == "medium"
    assert body["input"] == [{"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": "The request and the tools."}]}]
    assert body["prompt_cache_key"] == "run_1-plan" and fake.headers[0]["session_id"] == "run_1-plan"
    assert fake.headers[0]["authorization"] == f"Bearer {ACCESS}" and fake.headers[0]["chatgpt-account-id"] == "acct-1"
    assert [kind for kind, _ in events] == ["model_usage"], "a plan is not streamed to the page as an answer"
    assert events[0][1]["input"] == 4_000 and events[0][1]["output"] == 120


def test_the_final_answer_streams_and_an_empty_one_is_asked_for_again_then_fails(tmp_path):
    fake = FakeOpenAI([[*said("Egypt led [E1]."), done()]])
    runtime, request, _ = make(tmp_path, fake)
    text, events = think(runtime, request, part="answer")
    assert text == "Egypt led [E1]." and ("text_delta", {"text": "Egypt led [E1].", "delta": True}) in events

    fake = FakeOpenAI([[done()], [done()]])
    runtime, request, _ = make(tmp_path, fake)
    with pytest.raises(AgentFailure) as failed:
        think(runtime, request, part="answer")
    assert failed.value.code == "empty_answer" and "for the answer" in failed.value.message and len(fake.requests) == 2


def test_thinking_without_a_sign_in_is_a_sign_in_failure(tmp_path):
    fake = FakeOpenAI([])
    runtime, request, box = make(tmp_path, fake)
    ChatGPTRuntime.token_path(request.user_home).unlink()
    with pytest.raises(AgentFailure) as failed:
        think(runtime, request, part="plan")
    assert failed.value.code == "chatgpt_signin_required" and fake.requests == []
