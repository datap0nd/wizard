"""The ChatGPT sign-in, the Anthropic API key and the model choice, through the API, against scripted fakes (no network).
Claude Code, the way a Claude plan answers, is in test_claude_code_route.py."""
from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from tests.helpers import HEADERS, ask, login, make_settings, wait_run

from wizard_agent import openai_oauth
from wizard_agent.chatgpt import ChatGPTRuntime
from wizard_agent.claude import ClaudeRuntime
from wizard_api.app import create_app

KEY = "sk-ant-api03-test-key-0000000000000000"


def jwt(claims: dict) -> str:
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'none'})}.{part(claims)}.signature-part"


ACCESS = jwt({openai_oauth.AUTH_CLAIM: {"chatgpt_account_id": "acct-1", "chatgpt_plan_type": "plus"}})


# What the service lists for an account, as Codex reads it: its own order is `priority`, and only "list" ones are shown.
CATALOG = [
    {"slug": "gpt-6.1-terra", "display_name": "GPT-6.1 Terra", "visibility": "list", "priority": 3},
    {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2 Sol", "visibility": "list", "priority": 1},
    {"slug": "gpt-6.1-luna", "display_name": "GPT-6.1 Luna", "visibility": "list", "priority": 4},
    {"slug": "codex-auto-review", "display_name": "Auto review", "visibility": "hide", "priority": 2},
    {"slug": "not a model id", "display_name": "Broken", "visibility": "list", "priority": 0}]


class FakeOpenAI:
    def __init__(self, email: str = "ceo@wizard.test"):
        self.email = email
        self.models: list[str] = []
        self.accounts: list[str] = []
        self.catalog: list[dict] | None = CATALOG  # None: the service does not answer the list
        self.listed: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == openai_oauth.TOKEN_ENDPOINT:
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["authorization_code"] and form["code"] != ["good-code"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": ACCESS, "refresh_token": "refresh-1", "expires_in": 3600,
                                             "id_token": jwt({"email": self.email})})
        if request.method == "GET":
            assert request.url.path == "/backend-api/codex/models" and request.headers["authorization"] == f"Bearer {ACCESS}"
            self.listed.append({"account": request.headers["chatgpt-account-id"], **dict(request.url.params)})
            return httpx.Response(200, json={"models": self.catalog}) if self.catalog is not None else httpx.Response(503)
        body = json.loads(request.content)
        self.models.append(body["model"])
        self.accounts.append(request.headers["chatgpt-account-id"])
        text = "Egypt marketing return" if "Name this analysis" in json.dumps(body["input"]) else "Egypt led last quarter."
        events = [{"type": "response.output_text.delta", "delta": text},
                  {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant",
                                                                 "content": [{"type": "output_text", "text": text}]}},
                  {"type": "response.completed", "response": {"usage": {"input_tokens": 10, "output_tokens": 5}}}]
        return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events),
                              headers={"content-type": "text/event-stream"})


def anthropic_api(request: httpx2.Request) -> httpx2.Response:
    if request.headers.get("authorization") != f"Bearer {KEY}":
        return httpx2.Response(401, json={"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})
    return httpx2.Response(200, json={"id": "claude-opus-5-5", "type": "model", "display_name": "Claude Opus 5.5",
                                      "created_at": "2026-09-01T00:00:00Z"})


@pytest.fixture
def served(tmp_path):
    fake = FakeOpenAI()
    app = create_app(make_settings(tmp_path, WIZARD_AGENT_RUNTIME="code-assist"), chatgpt_transport=httpx.MockTransport(fake),
                     claude_transport=httpx2.MockTransport(anthropic_api))
    with TestClient(app) as client:
        login(client, "u-ceo")
        yield client, app, fake


def provider(status: dict, name: str) -> dict:
    return next(p for p in status["providers"] if p["id"] == name)


def sign_in_with_chatgpt(client: TestClient) -> dict:
    started = client.post("/api/v1/account/chatgpt/link", headers=HEADERS).json()
    assert started["authorize_url"].startswith("https://auth.openai.com/oauth/authorize?") and started["listening"] is False
    pasted = f"http://localhost:1455/auth/callback?code=good-code&state={started['state']}"
    done = client.post("/api/v1/account/chatgpt/link/complete", json={"state": started["state"], "code": pasted}, headers=HEADERS)
    assert done.status_code == 200, done.text
    return dict(done.json())


def ids(entry: dict) -> list[str]:
    return [m["id"] for m in entry["models"]]


def test_account_offers_the_sign_ins_and_gemini_answers_until_another_is_chosen(served):
    client, _, _ = served
    status = client.get("/api/v1/account/models").json()
    # Claude Code is the PC owner's own sign-in: a person who is not at their own PC is not offered it.
    assert status["enabled"] and [p["id"] for p in status["providers"]] == ["gemini", "chatgpt", "claude"]
    assert status["provider"] == "gemini" and status["model"] == "gemini-3.8-flash"
    gemini, chatgpt, claude = (provider(status, name) for name in ("gemini", "chatgpt", "claude"))
    assert gemini["models"] == [{"id": m, "name": m} for m in ("gemini-3.8-flash", "gemini-3.1-pro-preview")]
    assert not gemini["custom"] and chatgpt["custom"] and claude["custom"]
    assert ids(chatgpt)[0] == "gpt-6.2-sol" and chatgpt["models_source"] == "built-in" and not chatgpt["signed_in"]
    assert ids(claude)[0] == "claude-opus-5-5" and claude["name"] == "Claude API"
    boot = client.get("/api/v1/bootstrap").json()
    assert boot["runtime"]["kind"] == "code-assist" and boot["models"] == status
    assert client.get("/api/v1/ready").json()["checks"]["runtime"] == "code-assist"


def test_replay_mode_has_nothing_to_choose(tmp_path):
    with TestClient(create_app(make_settings(tmp_path))) as client:
        login(client, "u-ceo")
        status = client.get("/api/v1/account/models").json()
        assert not status["enabled"] and [p["id"] for p in status["providers"]] == ["gemini"]
        assert client.post("/api/v1/account/chatgpt/link", headers=HEADERS).status_code == 404
        assert client.put("/api/v1/account/models", json={"provider": "chatgpt"}, headers=HEADERS).status_code == 400


def test_sign_in_with_chatgpt_keeps_the_tokens_in_the_persons_own_home_and_answers_with_it(served):
    client, app, fake = served
    status = sign_in_with_chatgpt(client)
    chatgpt = provider(status, "chatgpt")
    assert chatgpt["signed_in"] and chatgpt["account"] == "ceo@wizard.test" and chatgpt["detail"] == "plus"
    assert status["provider"] == "chatgpt" and status["model"] == "gpt-6.2-sol", "the sign-in just made answers"
    assert "refresh-1" not in json.dumps(status) and ACCESS not in json.dumps(status)
    settings = app.state.settings
    assert ChatGPTRuntime.token_path(settings.user_home("u-ceo")).is_file()
    assert not ChatGPTRuntime.token_path(settings.user_home("u-cfo")).exists()
    boot = client.get("/api/v1/bootstrap").json()
    assert boot["runtime"]["kind"] == "chatgpt" and boot["runtime"]["ready"] and boot["runtime"]["steering"]
    assert client.get("/api/v1/account/gemini/quota").json()["available"] is False

    run = wait_run(client, ask(client, "Which market led last quarter?")["id"])
    assert run["status"] == "succeeded", run
    assert run["runtime"] == "chatgpt" and run["model"] == "gpt-6.2-sol" and "Egypt led last quarter." in json.dumps(run)
    assert set(fake.accounts) == {"acct-1"}

    login(client, "u-cfo")  # another person: not signed in, and never answered under the CEO's sign-in
    other = client.get("/api/v1/account/models").json()
    assert not provider(other, "chatgpt")["signed_in"] and other["provider"] == "gemini"
    asked = len(fake.models)
    failed = wait_run(client, ask(client, "Which market led last quarter?")["id"])
    assert failed["status"] == "failed" and failed["error_code"] == "gemini_signin_required" and len(fake.models) == asked


def test_the_chatgpt_models_are_the_accounts_own_list(served):
    """The owner signed in and saw models Wizard had built in, not the ones their account has (11 Dec 2026)."""
    client, app, fake = served
    status = sign_in_with_chatgpt(client)
    chatgpt = provider(status, "chatgpt")
    assert chatgpt["models_source"] == "account"
    assert chatgpt["models"] == [{"id": "gpt-6.2-sol", "name": "GPT-6.2 Sol"}, {"id": "gpt-6.1-terra", "name": "GPT-6.1 Terra"},
                                 {"id": "gpt-6.1-luna", "name": "GPT-6.1 Luna"}], "the service's order; hidden ones left out"
    assert fake.listed == [{"account": "acct-1", "client_version": "0.166.0"}], "asked as Codex asks, under the person's sign-in"
    client.get("/api/v1/account/models")
    assert len(fake.listed) == 1, "kept for some minutes, not read on every look at the page"
    fake.catalog = [{"slug": "gpt-7-nova", "display_name": "GPT-7 Nova", "visibility": "list", "priority": 1}, *CATALOG]
    again = provider(client.get("/api/v1/account/models", params={"fresh": "true"}).json(), "chatgpt")
    assert ids(again)[0] == "gpt-7-nova" and len(fake.listed) == 2
    fake.catalog = None  # the service does not answer: the last list stays
    kept = provider(client.get("/api/v1/account/models", params={"fresh": "true"}).json(), "chatgpt")
    assert ids(kept) == ids(again) and kept["models_source"] == "account"

    login(client, "u-cfo")  # the list is that person's own: another person sees the built-in one
    other = provider(client.get("/api/v1/account/models").json(), "chatgpt")
    assert other["models_source"] == "built-in" and "gpt-7-nova" not in ids(other) and len(fake.listed) == 3
    login(client, "u-ceo")
    home = app.state.settings.user_home("u-ceo")
    assert ChatGPTRuntime.catalog_path(home).is_file()
    out = client.delete("/api/v1/account/chatgpt", headers=HEADERS).json()
    assert provider(out, "chatgpt")["models_source"] == "built-in" and not ChatGPTRuntime.catalog_path(home).exists()


def test_the_codex_version_named_for_the_model_list_is_a_setting(tmp_path):
    fake = FakeOpenAI()
    app = create_app(make_settings(tmp_path, WIZARD_AGENT_RUNTIME="code-assist", WIZARD_CODEX_CLIENT_VERSION="0.200.1"),
                     chatgpt_transport=httpx.MockTransport(fake))
    with TestClient(app) as client:
        login(client, "u-ceo")
        sign_in_with_chatgpt(client)
        assert fake.listed == [{"account": "acct-1", "client_version": "0.200.1"}]


def test_a_sign_in_still_works_when_the_model_list_cannot_be_read(served):
    client, _, fake = served
    fake.catalog = None
    status = sign_in_with_chatgpt(client)
    chatgpt = provider(status, "chatgpt")
    assert chatgpt["signed_in"] and chatgpt["models_source"] == "built-in" and status["model"] == "gpt-6.2-sol"
    run = wait_run(client, ask(client, "Which market led last quarter?")["id"])
    assert run["status"] == "succeeded" and run["model"] == "gpt-6.2-sol"


def test_people_choose_the_model_or_type_one_the_list_does_not_have(served):
    client, _, fake = served
    sign_in_with_chatgpt(client)
    chosen = client.put("/api/v1/account/models", json={"provider": "chatgpt", "model": "gpt-6.1-terra"}, headers=HEADERS)
    assert chosen.status_code == 200 and chosen.json()["model"] == "gpt-6.1-terra"
    assert client.get("/api/v1/bootstrap").json()["runtime"]["model"] == "gpt-6.1-terra"
    run = wait_run(client, ask(client, "Which market led last quarter?")["id"])
    assert run["status"] == "succeeded" and run["model"] == "gpt-6.1-terra" and "gpt-6.1-terra" in fake.models
    # A model the list does not have yet: the person types its id, and the service is what accepts or refuses it.
    typed = client.put("/api/v1/account/models", json={"provider": "chatgpt", "model": "gpt-9-preview"}, headers=HEADERS)
    assert typed.status_code == 200 and typed.json()["model"] == "gpt-9-preview"
    assert {"id": "gpt-9-preview", "name": "gpt-9-preview"} in provider(typed.json(), "chatgpt")["models"]
    run = wait_run(client, ask(client, "Which market led last quarter?")["id"])
    assert run["model"] == "gpt-9-preview" and fake.models[-1] == "gpt-9-preview"
    unknown = client.put("/api/v1/account/models", json={"provider": "chatgpt", "model": "not a model"}, headers=HEADERS)
    assert unknown.status_code == 400 and "does not offer the model" in unknown.json()["error"]
    not_signed_in = client.put("/api/v1/account/models", json={"provider": "claude"}, headers=HEADERS)
    assert not_signed_in.status_code == 400 and "Sign in with Claude API first" in not_signed_in.json()["error"]
    not_here = client.put("/api/v1/account/models", json={"provider": "claude-code"}, headers=HEADERS)
    assert not_here.status_code == 400 and "does not offer Claude Code" in not_here.json()["error"]
    gemini = client.put("/api/v1/account/models", json={"provider": "gemini", "model": "gemini-3.1-pro-preview"}, headers=HEADERS)
    assert gemini.json()["provider"] == "gemini" and gemini.json()["model"] == "gemini-3.1-pro-preview"
    typed_gemini = client.put("/api/v1/account/models", json={"provider": "gemini", "model": "gemini-9"}, headers=HEADERS)
    assert typed_gemini.status_code == 400, "Gemini's models are the ones the installation is set up with"
    boot = client.get("/api/v1/bootstrap").json()
    assert boot["runtime"]["kind"] == "code-assist" and boot["runtime"]["model"] == "gemini-3.1-pro-preview"
    back = client.put("/api/v1/account/models", json={"provider": "chatgpt"}, headers=HEADERS).json()
    assert back["model"] == "gpt-9-preview", "each provider remembers the model chosen for it"


def test_a_chosen_sign_in_that_is_gone_fails_the_run_and_nothing_else_answers(served):
    client, app, fake = served
    sign_in_with_chatgpt(client)
    ChatGPTRuntime.token_path(app.state.settings.user_home("u-ceo")).unlink()  # the stored sign-in is lost
    boot = client.get("/api/v1/bootstrap").json()
    assert boot["runtime"]["kind"] == "chatgpt" and not boot["runtime"]["ready"]
    assert boot["runtime"]["code"] == "chatgpt_signin_required"
    asked = len(fake.models)
    run = wait_run(client, ask(client, "Which market led last quarter?")["id"])
    assert run["status"] == "failed" and run["error_code"] == "chatgpt_signin_required" and len(fake.models) == asked


def test_signing_out_of_chatgpt_removes_the_tokens_and_gemini_answers_again(served):
    client, app, _ = served
    sign_in_with_chatgpt(client)
    status = client.delete("/api/v1/account/chatgpt", headers=HEADERS).json()
    assert not provider(status, "chatgpt")["signed_in"] and provider(status, "chatgpt")["account"] is None
    assert status["provider"] == "gemini"
    assert not ChatGPTRuntime.token_path(app.state.settings.user_home("u-ceo")).exists()


def test_a_chatgpt_sign_in_is_used_once_and_only_with_its_own_address(served):
    client, _, _ = served
    started = client.post("/api/v1/account/chatgpt/link", headers=HEADERS).json()
    other_state = "0" * 64
    wrong = client.post("/api/v1/account/chatgpt/link/complete", headers=HEADERS, json={
        "state": started["state"], "code": f"http://localhost:1455/auth/callback?code=good-code&state={other_state}"})
    assert wrong.status_code == 400 and "not this sign-in's address" in wrong.json()["error"]
    refused = client.post("/api/v1/account/chatgpt/link/complete", json={"state": started["state"], "code": "bad-code"},
                          headers=HEADERS)
    assert refused.status_code == 400 and "did not accept" in refused.json()["error"]
    replayed = client.post("/api/v1/account/chatgpt/link/complete", json={"state": started["state"], "code": "good-code"},
                           headers=HEADERS)
    assert replayed.status_code == 400 and "expired" in replayed.json()["error"], "a sign-in attempt can be used once"
    assert not provider(client.get("/api/v1/account/models").json(), "chatgpt")["signed_in"]


def test_another_persons_chatgpt_account_is_not_kept(tmp_path):
    fake = FakeOpenAI(email="someone.else@wizard.test")
    app = create_app(make_settings(tmp_path, WIZARD_AGENT_RUNTIME="code-assist"), chatgpt_transport=httpx.MockTransport(fake))
    with TestClient(app) as client:
        login(client, "u-ceo")
        state = client.post("/api/v1/account/chatgpt/link", headers=HEADERS).json()["state"]
        refused = client.post("/api/v1/account/chatgpt/link/complete", json={"state": state, "code": "good-code"}, headers=HEADERS)
        assert refused.status_code == 403 and "another person's account" in refused.json()["error"]
        assert not ChatGPTRuntime.token_path(app.state.settings.user_home("u-ceo")).exists()


def test_wizard_has_no_claude_sign_in_of_its_own(served):
    """A Claude plan is signed in to in Anthropic's own program (Claude Code), never in Wizard."""
    client, _, _ = served
    assert client.post("/api/v1/account/claude/link", headers=HEADERS).status_code in (404, 405)
    assert client.post("/api/v1/account/claude/link/complete", headers=HEADERS,
                       json={"state": "0" * 64, "code": "x"}).status_code in (404, 405)


def test_an_anthropic_api_key_is_checked_before_it_is_kept_and_never_shown_again(served):
    client, app, _ = served
    home = app.state.settings.user_home("u-ceo")
    refused = client.put("/api/v1/account/claude/key", json={"key": "sk-ant-api03-mistyped-0000000000000000"}, headers=HEADERS)
    assert refused.status_code == 400 and "did not accept that API key" in refused.json()["error"]
    assert not ClaudeRuntime.key_path(home).exists(), "a refused key is not kept"
    saved = client.put("/api/v1/account/claude/key", json={"key": KEY}, headers=HEADERS)
    assert saved.status_code == 200, saved.text
    claude = provider(saved.json(), "claude")
    assert claude["signed_in"] and claude["account"] == "API key …0000" and claude["method"] == "API key"
    assert KEY not in saved.text and KEY not in client.get("/api/v1/bootstrap").text
    assert ClaudeRuntime.key_path(home).read_text() == KEY
    audit = app.state.store.audit_entries("u-ceo")
    assert [a["action"] for a in audit[:2]] == ["claude:key", "claude:key"] and KEY not in json.dumps(audit)
    assert saved.json()["provider"] == "claude" and client.get("/api/v1/bootstrap").json()["runtime"]["label"] == "Claude API · claude-opus-5-5"
    out = client.delete("/api/v1/account/claude", headers=HEADERS).json()
    assert not provider(out, "claude")["signed_in"] and not ClaudeRuntime.key_path(home).exists() and out["provider"] == "gemini"


def test_a_company_can_allow_gemini_only(tmp_path):
    app = create_app(make_settings(tmp_path, WIZARD_AGENT_RUNTIME="code-assist", WIZARD_MODEL_PROVIDERS="gemini"))
    with TestClient(app) as client:
        login(client, "u-ceo")
        assert [p["id"] for p in client.get("/api/v1/account/models").json()["providers"]] == ["gemini"]
        assert client.post("/api/v1/account/chatgpt/link", headers=HEADERS).status_code == 404
        assert client.put("/api/v1/account/claude/key", json={"key": KEY}, headers=HEADERS).status_code == 404


def test_model_settings_are_checked_at_start_up(tmp_path):
    from wizard_api.config import ConfigError
    with pytest.raises(ConfigError, match="WIZARD_MODEL_PROVIDERS"):
        make_settings(tmp_path, WIZARD_MODEL_PROVIDERS="chatgpt")
    with pytest.raises(ConfigError, match="WIZARD_CLAUDE_MODELS"):
        make_settings(tmp_path, WIZARD_CLAUDE_MODELS="claude opus")
    with pytest.raises(ConfigError, match="WIZARD_CODEX_CLIENT_VERSION"):
        make_settings(tmp_path, WIZARD_CODEX_CLIENT_VERSION="latest")
    with pytest.raises(ConfigError, match="WIZARD_CLAUDE_CODE_MODELS"):
        make_settings(tmp_path, WIZARD_CLAUDE_CODE_MODELS="opus; rm")
    settings = make_settings(tmp_path, WIZARD_CHATGPT_MODELS="gpt-5.5, gpt-6", WIZARD_MODEL_PROVIDERS="gemini, Claude-Code, Claude")
    assert settings.chatgpt_models == ("gpt-5.5", "gpt-6") and settings.model_providers == ("gemini", "claude-code", "claude")
    assert make_settings(tmp_path).model_providers == ("gemini", "chatgpt", "claude-code", "claude")
